"""
InfluxDB 2.x Database Client Tests
"""

import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from celery.exceptions import Retry
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase, TransactionTestCase, tag
from django.utils.timezone import now
from freezegun import freeze_time
from influxdb_client.rest import ApiException
from swapper import load_model

from openwisp_monitoring.check import settings as check_settings
from openwisp_monitoring.check.tests import AutoDataCollectedCheck, AutoWifiClientCheck
from openwisp_monitoring.db.backends.influxdb2.client import (
    OPEN_RANGE_STOP,
    DatabaseClient,
    QueryResultSet,
)
from openwisp_monitoring.db.backends.influxdb2.queries import chart_query, summary_query
from openwisp_monitoring.device import tasks as device_tasks
from openwisp_monitoring.device.tests import TestDeviceMonitoringMixin
from openwisp_monitoring.device.utils import (
    DEFAULT_RP,
    SHORT_RP,
    manage_default_retention_policy,
    manage_short_retention_policy,
)
from openwisp_monitoring.monitoring import settings as monitoring_settings
from openwisp_monitoring.monitoring import tasks as monitoring_tasks
from openwisp_monitoring.monitoring.tests import (
    RequireTimeseriesBackendMixin,
    TestMonitoringMixin,
)
from openwisp_utils.tests import capture_stderr

from ... import timeseries_db
from ...exceptions import TimeseriesWriteException

Chart = load_model("monitoring", "Chart")
Check = load_model("check", "Check")
Device = load_model("config", "Device")
DeviceData = load_model("device_monitoring", "DeviceData")
Metric = load_model("monitoring", "Metric")
Notification = load_model("openwisp_notifications", "Notification")


@tag("timeseries_client", "influxdb2")
class TestInfluxDb2Client(RequireTimeseriesBackendMixin, TestCase):
    """Tests for InfluxDB 2.0 client."""

    expected_backend = "influxdb2"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        assert settings.TIMESERIES_DATABASE["BACKEND"].endswith("influxdb2")

    def setUp(self):
        super().setUp()
        # Avoid leaking cached API handles or patches from one test to another.
        self.timeseries_db = DatabaseClient().attach_queries(timeseries_db.queries)
        self.addCleanup(self.timeseries_db.close)

    def test_backend_name(self):
        self.assertEqual(self.timeseries_db.backend_name, "influxdb2")

    def test_validate_settings_rejects_missing_configuration(self):
        with self.assertRaisesMessage(
            ImproperlyConfigured, "No TIMESERIES_DATABASE specified in settings"
        ):
            DatabaseClient.validate_settings(None)
        config = {
            "BACKEND": "openwisp_monitoring.db.backends.influxdb2",
            "USER": "openwisp",
            "PASSWORD": "token",
            "URL": "http://localhost:8086",
        }
        with self.assertRaisesMessage(
            ImproperlyConfigured,
            '"NAME" field is not declared in TIMESERIES_DATABASE',
        ):
            DatabaseClient.validate_settings(config)

    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.debug")
    def test_reset_ignores_client_close_errors(self, mocked_debug):
        client = DatabaseClient()
        mock_client = MagicMock()
        mock_client.close.side_effect = RuntimeError("close failed")
        client.__dict__["db"] = mock_client

        client.reset()

        mocked_debug.assert_called_once()
        self.assertNotIn("db", client.__dict__)

    def test_forbidden_queries(self):
        """Test that forbidden words are rejected in Flux queries."""
        queries = [
            'drop(bucket: "openwisp2")',
            "delete data from measurement",
            "alter bucket settings",
            "into other_measurement",
        ]
        for q in queries:
            with self.assertRaises(ValidationError):
                self.timeseries_db.validate_query(q)

    def test_validate_query_rejects_flux_write_side_effects(self):
        """Reject Flux pipelines that turn chart reads into TSDB writes."""
        query = (
            'from(bucket: "openwisp2") '
            "|> range(start: -24h) "
            "|> mean() "
            '|> to(bucket: "evil")'
        )
        with self.assertRaises(ValidationError):
            self.timeseries_db.validate_query(query)

    def test_validate_query_allowed(self):
        """Test that valid Flux queries pass validation."""
        query = 'from(bucket: "openwisp2") |> range(start: -24h)'
        # Should not raise
        result = self.timeseries_db.validate_query(query)
        self.assertFalse(result)  # No aggregate functions

    def test_validate_query_aggregate(self):
        """Test detection of aggregate functions in Flux queries."""
        aggregate_queries = [
            'from(bucket: "test") |> mean()',
            'from(bucket: "test") |> sum()',
            'from(bucket: "test") |> count()',
            'from(bucket: "test") |> max()',
            'from(bucket: "test") |> min()',
            'from(bucket: "test") |> stddev()',
        ]
        for query in aggregate_queries:
            result = self.timeseries_db.validate_query(query)
            self.assertTrue(result, f"Query should be detected as aggregate: {query}")

    def test_validate_query_aggregate_window(self):
        aggregate_queries = [
            'from(bucket: "test") |> aggregateWindow(every: 10m, fn: mean)',
            'from(bucket: "test") |> aggregateWindow(every: 10m, fn: sum)',
            'from(bucket: "test") |> aggregateWindow(every: 10m, fn: count)',
        ]
        for query in aggregate_queries:
            result = self.timeseries_db.validate_query(query)
            self.assertTrue(result, f"aggregateWindow query not detected: {query}")

    def test_validate_chart_config_builtin_ok(self):
        self.timeseries_db.validate_chart_config({"query": chart_query["cpu"]})

    def test_validate_chart_config_ignores_non_mapping_query(self):
        self.assertIsNone(self.timeseries_db.validate_chart_config({"query": "query"}))

    def test_validate_chart_config_builtin_missing_bundle_summary(self):
        queries = replace(
            self.timeseries_db.queries,
            summary_query={
                key: value for key, value in summary_query.items() if key != "cpu"
            },
        )
        with patch.object(self.timeseries_db, "queries", queries):
            with self.assertRaisesMessage(
                ImproperlyConfigured,
                'InfluxDB2 chart query "cpu" must define a matching summary query.',
            ):
                self.timeseries_db.validate_chart_config({"query": chart_query["cpu"]})

    def test_validate_chart_config_allows_custom_window_query_with_summary(self):
        self.timeseries_db.validate_chart_config(
            {
                "query": {
                    "influxdb2": (
                        'from(bucket: "{bucket}") |> range(start: {time_start})'
                        " |> aggregateWindow(every: {window}, fn: mean)"
                    )
                },
                "summary_query": {
                    "influxdb2": (
                        'from(bucket: "{bucket}") |> range(start: {time_start})'
                        " |> mean()"
                    )
                },
            }
        )

    def test_validate_chart_config_rejects_custom_window_query_without_summary(self):
        with self.assertRaisesMessage(
            ImproperlyConfigured,
            'summary_query["influxdb2"]',
        ):
            self.timeseries_db.validate_chart_config(
                {
                    "query": {
                        "influxdb2": (
                            'from(bucket: "{bucket}") |> range(start: {time_start})'
                            " |> window(every: {window})"
                        )
                    }
                }
            )

    def test_validate_chart_configuration_rejects_custom_window_query(self):
        from openwisp_monitoring.monitoring.configuration import (
            _validate_chart_configuration,
        )

        with self.assertRaisesMessage(
            ImproperlyConfigured,
            'summary_query["influxdb2"]',
        ):
            _validate_chart_configuration(
                {
                    "type": "line",
                    "title": "Custom window chart",
                    "description": "Custom window chart",
                    "order": 10,
                    "query": {
                        "influxdb2": (
                            'from(bucket: "{bucket}") |> range(start: {time_start})'
                            " |> aggregateWindow(every: {window}, fn: mean)"
                        )
                    },
                }
            )

    def test_duration_to_seconds(self):
        """Test duration string conversion to seconds."""
        test_cases = [
            ("30s", 30),
            ("5m", 300),
            ("2h", 7200),
            ("7d", 604800),
            ("1w", 604800),
        ]
        for duration_str, expected_seconds in test_cases:
            result = self.timeseries_db._duration_to_seconds(duration_str)
            self.assertEqual(result, expected_seconds)

    def test_scalar_helpers_reject_invalid_values_and_preserve_types(self):
        with self.assertRaisesMessage(ValueError, 'Invalid duration "invalid"'):
            self.timeseries_db._duration_to_seconds("invalid")
        with self.assertRaisesMessage(
            self.timeseries_db.client_error, 'Invalid operator "contains" passed.'
        ):
            self.timeseries_db._clean_operator("contains")
        timestamp = datetime(2024, 3, 25, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            self.timeseries_db._format_flux_value(timestamp),
            '"2024-03-25T12:00:00+00:00"',
        )
        self.assertEqual(self.timeseries_db._format_flux_value(True), "true")
        self.assertEqual(self.timeseries_db._format_flux_value(10), 10)
        self.assertEqual(self.timeseries_db._format_flux_time(10), 10)
        self.assertEqual(self.timeseries_db._normalize_chart_start_range(5), "-5m")

    def test_record_time_normalization_supports_all_precisions(self):
        timestamp = datetime(2024, 3, 25, 12, 0, tzinfo=timezone.utc)
        cases = (
            ("unchanged", "s", "unchanged"),
            (timestamp, None, "2024-03-25T12:00:00Z"),
            (timestamp, "ms", 1711368000000),
            (timestamp, "u", 1711368000000000),
            (timestamp, "ns", 1711368000000000000),
            (timestamp, "minutes", 1711368000.0),
        )
        for value, precision, expected in cases:
            with self.subTest(precision=precision):
                self.assertEqual(
                    self.timeseries_db._normalize_record_time(value, precision),
                    expected,
                )

    def test_bucket_name_and_retention_defaults(self):
        self.assertEqual(
            self.timeseries_db._get_retention_policy_name("external"), "external"
        )
        self.assertEqual(self.timeseries_db._get_bucket_retention_duration(None), "0s")

    def test_timestamp_format_datetime(self):
        """Test ISO format timestamp generation from datetime."""
        dt = datetime(2024, 3, 25, 12, 30, 45)
        timestamp = self.timeseries_db._get_timestamp(dt)
        self.assertIsInstance(timestamp, str)
        self.assertIn("2024-03-25T12:30:45", timestamp)

    def test_timestamp_format_string(self):
        """Test timestamp passthrough for string input."""
        timestamp_str = "2024-03-25T12:30:45"
        result = self.timeseries_db._get_timestamp(timestamp_str)
        self.assertEqual(result, timestamp_str)

    def test_format_flux_string_edge_cases(self):
        test_cases = [
            ("plain text", '"plain text"'),
            ('quote"slash\\', '"quote\\"slash\\\\"'),
            ("${name}", '"\\${name}"'),
            ("line1\nline2\ttab\rreturn", '"line1\\nline2\\ttab\\rreturn"'),
            ("café", '"café"'),
            ("\x01", '"\\x01"'),
            ("\x00\x1f\x7f", '"\\x00\\x1f\\x7f"'),
            ('café "${name}"\n\\', '"café \\"\\${name}\\"\\n\\\\"'),
        ]
        for value, expected in test_cases:
            with self.subTest(value=value):
                self.assertEqual(
                    self.timeseries_db._format_flux_string(value),
                    expected,
                )

    @patch.object(DatabaseClient, "_write_api")
    def test_write_single_point(self, mock_write_api):
        """Test writing a single data point."""
        self.timeseries_db.write(
            name="test_measurement",
            values={"field1": 10, "field2": 20},
            tags={"host": "localhost"},
        )
        mock_write_api.write.assert_called()
        call_args = mock_write_api.write.call_args
        record = call_args[1]["record"]
        self.assertEqual(record["measurement"], "test_measurement")
        self.assertEqual(record["fields"], {"field1": 10, "field2": 20})
        self.assertEqual(call_args[1]["bucket"], settings.TIMESERIES_DATABASE["NAME"])

    @patch.object(DatabaseClient, "_write_api")
    def test_write_sync_failure_prevents_http_write(self, mock_write_api):
        with patch.object(self.timeseries_db, "use_udp", False):
            with patch.object(
                self.timeseries_db,
                "ensure_synced",
                side_effect=RuntimeError("sync failed"),
            ):
                with self.assertLogs(
                    "openwisp_monitoring.db.backends.base", level="WARNING"
                ):
                    with self.assertRaises(TimeseriesWriteException):
                        self.timeseries_db.write("test_measurement", {"field1": 10})
        mock_write_api.write.assert_not_called()

    @patch.object(DatabaseClient, "_write_api")
    def test_batch_write_sync_failure_prevents_http_write(self, mock_write_api):
        with patch.object(self.timeseries_db, "use_udp", False):
            with patch.object(
                self.timeseries_db,
                "ensure_synced",
                side_effect=RuntimeError("sync failed"),
            ):
                with self.assertLogs(
                    "openwisp_monitoring.db.backends.base", level="WARNING"
                ):
                    with self.assertRaises(TimeseriesWriteException):
                        self.timeseries_db.batch_write(
                            [{"name": "test_measurement", "values": {"field1": 10}}]
                        )
        mock_write_api.write.assert_not_called()

    def test_udp_writes_do_not_synchronize(self):
        with patch.object(self.timeseries_db, "use_udp", True):
            with patch.object(self.timeseries_db, "ensure_synced_for_write") as sync:
                with patch.object(self.timeseries_db, "_write_udp") as udp_write:
                    self.timeseries_db.write("test_measurement", {"field1": 10})
                    self.timeseries_db.batch_write(
                        [{"name": "test_measurement", "values": {"field1": 20}}]
                    )
        sync.assert_not_called()
        self.assertEqual(udp_write.call_count, 2)

    def test_empty_batch_write_does_not_synchronize(self):
        with patch.object(self.timeseries_db, "ensure_synced_for_write") as sync:
            with patch.object(self.timeseries_db, "_write") as write:
                self.timeseries_db.batch_write([])
        sync.assert_not_called()
        write.assert_not_called()

    @patch.object(DatabaseClient, "_write")
    def test_write_preserves_zero_timestamp(self, mocked_write):
        with self.subTest("write"):
            self.timeseries_db.write("test_measurement", {"field1": 10}, timestamp=0)
            point = mocked_write.call_args[1]["points"]
            self.assertEqual(point["time"], 0)

        with self.subTest("batch_write"):
            mocked_write.reset_mock()
            self.timeseries_db.batch_write(
                [
                    {
                        "name": "test_measurement",
                        "values": {"field1": 10},
                        "timestamp": 0,
                    }
                ]
            )
            point = mocked_write.call_args[1]["points"][0]
            self.assertEqual(point["time"], 0)

    @patch.object(DatabaseClient, "_write_api")
    def test_write_uses_retention_policy_bucket(self, mock_write_api):
        """Test writing with a retention policy uses the mapped bucket."""
        self.timeseries_db.write(
            name="test_measurement",
            values={"field1": 10},
            retention_policy=SHORT_RP,
        )
        call_args = mock_write_api.write.call_args
        self.assertEqual(
            call_args[1]["bucket"], f'{settings.TIMESERIES_DATABASE["NAME"]}_short'
        )

    def test_write_with_database_parameter_warning(self):
        """Test that database parameter triggers warning."""
        with patch(
            "openwisp_monitoring.db.backends.influxdb2.client.logger"
        ) as mock_logger:
            with patch.object(self.timeseries_db, "_write_api"):
                self.timeseries_db.write(
                    name="test",
                    values={"value": 1},
                    database="different_db",
                )
                # Should log warning about database parameter being ignored
                mock_logger.warning.assert_called()

    @patch.object(DatabaseClient, "_write_api")
    def test_batch_write(self, mock_write_api):
        """Test batch writing multiple data points."""
        metric_data = [
            {
                "name": "test_measurement",
                "values": {"field1": 10},
                "tags": {"host": "localhost"},
            },
            {
                "name": "test_measurement",
                "values": {"field1": 20},
                "tags": {"host": "localhost"},
            },
        ]
        self.timeseries_db.batch_write(metric_data)
        mock_write_api.write.assert_called()
        call_args = mock_write_api.write.call_args
        records = call_args[1]["record"]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["fields"]["field1"], 10)
        self.assertEqual(records[1]["fields"]["field1"], 20)

    @patch.object(DatabaseClient, "ensure_synced_for_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    @patch.object(DatabaseClient, "_write_api")
    def test_rejected_batch_retries_points_individually(
        self, mock_write_api, warning, _mock_sync
    ):
        error = ApiException(status=400)
        error.body = json.dumps(
            {"message": "unable to parse 'disk value=bad': invalid number"}
        )
        mock_write_api.write.side_effect = [error, None, error]
        self.timeseries_db.batch_write(
            [
                {"name": "cpu", "values": {"value": 98.0}},
                {"name": "disk", "values": {"value": "invalid"}},
            ]
        )
        warning.assert_called_once()
        self.assertEqual(mock_write_api.write.call_count, 3)
        records = [
            call.kwargs["record"] for call in mock_write_api.write.call_args_list
        ]
        self.assertEqual(records[1]["measurement"], "cpu")
        self.assertEqual(records[2]["measurement"], "disk")

    @patch.object(DatabaseClient, "ensure_synced_for_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    @patch.object(DatabaseClient, "_write_api")
    def test_rejected_batch_retries_if_an_individual_write_fails_temporarily(
        self, mock_write_api, warning, _mock_sync
    ):
        error = ApiException(status=400)
        error.body = json.dumps(
            {"message": "unable to parse 'disk value=bad': invalid number"}
        )
        mock_write_api.write.side_effect = [error, ApiException(status=503)]
        with self.assertRaises(TimeseriesWriteException):
            self.timeseries_db.batch_write(
                [
                    {"name": "cpu", "values": {"value": 98.0}},
                    {"name": "disk", "values": {"value": "invalid"}},
                ]
            )
        warning.assert_called_once()
        self.assertEqual(mock_write_api.write.call_count, 2)

    @patch.object(DatabaseClient, "ensure_synced_for_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    @patch.object(DatabaseClient, "_write_api")
    def test_write_retries_connection_and_service_errors(
        self, mock_write_api, warning, _mock_sync
    ):
        for status in (401, 403, 429, 500, 503):
            with self.subTest(status=status):
                warning.reset_mock()
                mock_write_api.write.side_effect = ApiException(status=status)
                with self.assertRaises(TimeseriesWriteException):
                    self.timeseries_db.write("cpu", {"value": 98.0})
                warning.assert_called_once()

    @patch.object(DatabaseClient, "ensure_synced_for_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    @patch.object(DatabaseClient, "_write_api")
    def test_batch_write_retries_request_level_bad_request(
        self, mock_write_api, warning, _mock_sync
    ):
        bodies = (
            '{"code":"invalid","message":"invalid precision"}',
            '{"code":"invalid","message":"Please provide either orgID or org"}',
            '{"code":"invalid","message":"unable to parse organization identifier"}',
            None,
            "invalid json",
            '{"message": null}',
            "[]",
        )
        for body in bodies:
            with self.subTest(body=body):
                warning.reset_mock()
                mock_write_api.write.reset_mock()
                error = ApiException(status=400)
                error.body = body
                mock_write_api.write.side_effect = error
                with self.assertRaises(TimeseriesWriteException) as caught:
                    self.timeseries_db.batch_write(
                        [
                            {"name": "cpu", "values": {"value": 98.0}},
                            {"name": "disk", "values": {"value": 50.0}},
                        ]
                    )
                self.assertIs(caught.exception.__cause__, error)
                mock_write_api.write.assert_called_once()
                warning.assert_called_once()

    @patch.object(DatabaseClient, "ensure_synced_for_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    @patch.object(DatabaseClient, "_write_api")
    def test_partial_bad_request_does_not_retry_accepted_points(
        self, mock_write_api, warning, _mock_sync
    ):
        error = ApiException(status=400)
        error.body = (
            '{"code":"invalid","message":"partial write error '
            '(1 accepted): 1 point rejected"}'
        )
        mock_write_api.write.side_effect = error
        self.timeseries_db.batch_write(
            [
                {"name": "cpu", "values": {"value": 98.0}},
                {"name": "disk", "values": {"value": "invalid"}},
            ]
        )
        mock_write_api.write.assert_called_once()
        warning.assert_called_once()

    @patch.object(DatabaseClient, "_write_api")
    def test_batch_write_groups_by_retention_policy_bucket(self, mock_write_api):
        """Test batch writing separates default and short retention buckets."""
        metric_data = [
            {
                "name": "default_measurement",
                "values": {"field1": 10},
                "tags": {},
            },
            {
                "name": "short_measurement",
                "values": {"field1": 20},
                "tags": {},
                "retention_policy": SHORT_RP,
            },
        ]
        self.timeseries_db.batch_write(metric_data)

        calls = mock_write_api.write.call_args_list
        buckets = [call[1]["bucket"] for call in calls]
        self.assertEqual(
            buckets,
            [
                settings.TIMESERIES_DATABASE["NAME"],
                f'{settings.TIMESERIES_DATABASE["NAME"]}_short',
            ],
        )

    @patch.object(DatabaseClient, "_write")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    def test_batch_write_warns_for_different_database(self, mocked_warning, mock_write):
        self.timeseries_db.batch_write(
            [{"name": "cpu", "values": {"usage": 10}, "database": "other"}]
        )
        mocked_warning.assert_called_once()
        mock_write.assert_called_once()

    def test_query_result_set_get_points(self):
        """Test QueryResultSet.get_points() generator."""
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 50,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 55,
                "time": "2024-03-25T12:01:00Z",
                "host": "server1",
            },
        ]
        resultset = QueryResultSet(points)
        result_points = list(resultset.get_points())
        self.assertEqual(len(result_points), 2)
        self.assertEqual(result_points[0]["_value"], 50)

    def test_query_result_set_keys(self):
        """Test QueryResultSet.keys() returns (measurement, tags) tuples."""
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 50,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
        ]
        resultset = QueryResultSet(points)
        keys = resultset.keys()
        self.assertEqual(len(keys), 1)
        measurement, tags = keys[0]
        self.assertEqual(measurement, "cpu")
        self.assertIn("host", tags)

    def test_query_result_set_get_points_filtered(self):
        """Test QueryResultSet.get_points() with filters."""
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 50,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
            {
                "_measurement": "memory",
                "_field": "usage",
                "_value": 70,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
        ]
        resultset = QueryResultSet(points)
        cpu_points = list(resultset.get_points(measurement="cpu"))
        self.assertEqual(len(cpu_points), 1)
        self.assertEqual(cpu_points[0]["_measurement"], "cpu")

    def test_query_result_set_items(self):
        """Test QueryResultSet.items() returns (key, generator) tuples."""
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 50,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
        ]
        resultset = QueryResultSet(points)
        items = resultset.items()
        self.assertEqual(len(items), 1)
        key, points_gen = items[0]
        self.assertEqual(key[0], "cpu")
        # Generator should be iterable
        generated_points = list(points_gen)
        self.assertEqual(len(generated_points), 1)

    def test_query_result_set_tag_filter_and_repr(self):
        point = {
            "_measurement": "cpu",
            "_field": "usage",
            "_value": 50,
            "time": "2024-03-25T12:00:00Z",
            "host": "server1",
        }
        resultset = QueryResultSet([point])
        self.assertEqual(list(resultset.get_points(tags={"host": "server1"})), [point])
        self.assertEqual(list(resultset.get_points(tags={"host": "missing"})), [])
        self.assertIn("ResultSet", repr(resultset))

    def test_query_does_not_catch_result_processing_errors(self):
        record = MagicMock()
        record.values = None
        table = MagicMock(records=[record])
        with patch.object(self.timeseries_db, "_query_api") as mock_query_api:
            mock_query_api.query.return_value = [table]
            with patch(
                "openwisp_monitoring.db.backends.influxdb2.client.logger.warning"
            ) as mocked_warning:
                with self.assertRaises(AttributeError):
                    self.timeseries_db.query('from(bucket: "openwisp2")')
        mocked_warning.assert_not_called()

    def test_query_retries_api_once_after_sync(self):
        with patch.object(self.timeseries_db, "ensure_synced") as mocked_sync:
            with patch.object(self.timeseries_db, "_query_api") as mocked_query_api:
                mocked_query_api.query.side_effect = [RuntimeError("retry"), []]
                with patch(
                    "openwisp_monitoring.utils.MONITORING_TIMESERIES_RETRY_OPTIONS",
                    {"max_retries": 2, "delay": 0},
                ):
                    with patch("openwisp_monitoring.utils.sleep"):
                        self.assertEqual(
                            list(self.timeseries_db.query("from(bucket: 'test')")),
                            [],
                        )
        mocked_sync.assert_called_once()
        self.assertEqual(mocked_query_api.query.call_count, 2)

    def test_query_result_set_iter_does_not_duplicate_points(self):
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 50,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
            {
                "_measurement": "memory",
                "_field": "usage",
                "_value": 70,
                "time": "2024-03-25T12:00:00Z",
                "host": "server1",
            },
        ]
        resultset = QueryResultSet(points)
        iterated_points = list(resultset)
        self.assertEqual(len(iterated_points), 2)
        self.assertEqual(iterated_points, points)

    @patch.object(DatabaseClient, "query")
    def test_read_count_distinct_single_field(self, mock_query):
        """Test read() supports COUNT(DISTINCT(field)) for wifi clients."""
        result = QueryResultSet(
            [
                {
                    "_measurement": "wifi_clients",
                    "_field": "clients",
                    "_value": 3,
                    "time": "2024-03-25T12:00:00Z",
                    "content_type": "test.device",
                    "object_id": "1",
                },
            ]
        )
        mock_query.return_value = result
        values = self.timeseries_db.read(
            key="wifi_clients",
            fields=["clients"],
            distinct_fields=["clients"],
            count_fields=["clients"],
            tags={"content_type": "test.device", "object_id": "1"},
        )
        self.assertEqual(values[0]["count"], 3)
        flux_query = mock_query.call_args[0][0]
        self.assertIn('distinct(column: "_value")', flux_query)
        self.assertIn("|> count()", flux_query)

    def test_read_count_distinct_unsupported_shape(self):
        """Test read() still rejects unsupported distinct/count combinations."""
        with self.assertRaises(NotImplementedError):
            self.timeseries_db.read(
                key="wifi_clients",
                fields=["clients"],
                distinct_fields=["clients"],
                count_fields=[],
                tags={},
            )

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_supports_order_by_alias(self, mock_query):
        """Test read() accepts order_by as an alias for order."""
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={},
            order_by="-time",
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('|> sort(columns: ["_time"], desc: true)', flux_query)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_supports_where_filters(self, mock_query):
        """Test read() translates simple WHERE conditions into Flux filters."""
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={},
            where=[("usage", ">=", 80)],
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('r._field == "usage" and r._value >= 80', flux_query)

    def test_read_applies_limit_in_flux_when_where_filter_is_server_side(self):
        with patch.object(self.timeseries_db, "ensure_synced"):
            with patch.object(
                DatabaseClient, "query", return_value=QueryResultSet([])
            ) as mock_query:
                self.timeseries_db.read("cpu", ["usage"], {}, limit=1)
        flux_query = mock_query.call_args.args[0]
        self.assertIn("|> limit(n: 1)", flux_query)

    def test_read_does_not_apply_flux_limit_before_post_read_filter(self):
        with patch.object(self.timeseries_db, "ensure_synced"):
            with patch.object(
                DatabaseClient, "query", return_value=QueryResultSet([])
            ) as mock_query:
                self.timeseries_db.read(
                    "cpu", "*", {}, where=[("usage", ">", 10)], limit=1
                )
        flux_query = mock_query.call_args.args[0]
        self.assertNotIn("|> limit(n:", flux_query)

    def test_read_sorts_sparse_series_before_applying_limit(self):
        older = datetime(2024, 3, 25, 12, tzinfo=timezone.utc)
        newest = datetime(2024, 3, 25, 14, tzinfo=timezone.utc)
        points = [
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 10,
                "time": 1711368000,
                "__raw_time": older,
                "host": "router-a",
            },
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 20,
                "time": 1711375200,
                "__raw_time": newest,
                "host": "router-a",
            },
            {
                "_measurement": "cpu",
                "_field": "load",
                "_value": 5,
                "time": 1711368000,
                "__raw_time": older,
                "host": "router-b",
            },
        ]
        with patch.object(self.timeseries_db, "ensure_synced"):
            with patch.object(
                DatabaseClient, "query", return_value=QueryResultSet(points)
            ):
                result = self.timeseries_db.read(
                    "cpu", ["usage", "load"], {}, order="-time", limit=1
                )
        self.assertEqual(result[0]["time"], 1711375200)
        self.assertEqual(result[0]["host"], "router-a")

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_supports_wildcard_fields(self, mock_query):
        """Test read() treats '*' as all fields and skips field filtering."""
        self.timeseries_db.read(
            key="cpu",
            fields="*",
            tags={},
        )
        flux_query = mock_query.call_args[0][0]
        self.assertNotIn('r._field == "*"', flux_query)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_supports_multiple_measurements(self, mock_query):
        """Test read() translates comma-separated measurements to Flux OR filter."""
        self.timeseries_db.read(
            key="cpu,memory,disk",
            fields="*",
            tags={},
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('r._measurement == "cpu" or', flux_query)
        self.assertIn('r._measurement == "memory" or', flux_query)
        self.assertIn('r._measurement == "disk"', flux_query)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_formats_naive_datetime_since_as_utc(self, mock_query):
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={},
            since=datetime(2000, 1, 1),
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('start: time(v: "2000-01-01T00:00:00Z")', flux_query)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_escapes_flux_string_literals(self, mock_query):
        self.timeseries_db.read(
            key='cpu"main',
            fields=['usage"value'],
            tags={"host": 'server"1'},
            where=[('usage"value', "=", 'warn"ing')],
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn(r'r._measurement == "cpu\"main"', flux_query)
        self.assertIn(r'r["host"] == "server\"1"', flux_query)
        self.assertIn(r'r._field == "usage\"value"', flux_query)
        self.assertIn(
            r'r._field == "usage\"value" and r._value == "warn\"ing"',
            flux_query,
        )

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_uses_bracket_access_for_unsafe_tag_keys(self, mock_query):
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={"client-id": 'server"1'},
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn(r'r["client-id"] == "server\"1"', flux_query)

    def test_read_rejects_none_tag_value(self):
        with self.assertRaises(self.timeseries_db.client_error) as context:
            self.timeseries_db.read(
                key="cpu",
                fields=["usage"],
                tags={"host": None},
            )
        self.assertEqual(
            str(context.exception), "None is not a valid Flux filter value"
        )

    def test_read_rejects_none_where_value(self):
        with self.assertRaises(self.timeseries_db.client_error) as context:
            self.timeseries_db.read(
                key="cpu",
                fields=["usage"],
                tags={},
                where=[("usage", "=", None)],
            )
        self.assertEqual(
            str(context.exception), "None is not a valid Flux filter value"
        )

    def test_where_filter_helpers_reject_mismatches_and_support_wildcards(self):
        point = {"value": 10}
        cases = (
            ([("missing", "==", 10)], False),
            ([("value", "!=", 10)], False),
            ([("value", ">", 10)], False),
            ([("value", ">=", 11)], False),
            ([("value", "<", 10)], False),
            ([("value", "<=", 9)], False),
            ([("value", "==", 10)], True),
        )
        for where, expected in cases:
            with self.subTest(where=where):
                self.assertEqual(
                    self.timeseries_db._matches_where(point, where), expected
                )
        points = [{"time": 1, "value": 10}]
        self.assertEqual(
            self.timeseries_db._filter_normalized_read_points(
                points, ["*"], [("value", "==", 10)]
            ),
            points,
        )

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_supports_string_extra_field_and_rejects_invalid_order(
        self, mock_query
    ):
        self.timeseries_db.read("cpu", "usage", {}, extra_fields="load")
        flux_query = mock_query.call_args.args[0]
        self.assertIn('r._field == "usage"', flux_query)
        self.assertIn('r._field == "load"', flux_query)
        with self.assertRaisesMessage(
            self.timeseries_db.client_error, 'Invalid order "value" passed.'
        ):
            self.timeseries_db.read("cpu", "usage", {}, order="value")

    def test_result_normalization_and_field_extraction_edge_cases(self):
        raw_time = datetime(2024, 3, 25, 12, 0, tzinfo=timezone.utc)
        points = [
            {"_measurement": "cpu", "time": 1},
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 1,
                "time": 1,
                "__raw_time": raw_time,
            },
            {
                "_measurement": "cpu",
                "_field": "usage",
                "_value": 2,
                "time": 1,
                "__raw_time": raw_time,
            },
        ]
        self.assertEqual(
            self.timeseries_db._normalize_read_points(points, include_tags=False),
            [{"time": 1, "usage": 3}],
        )
        self.assertEqual(
            self.timeseries_db._extract_expected_fields(
                'filter(fn: (r) => r._field in ("usage", "load"))'
            ),
            ["usage", "load"],
        )
        self.assertEqual(
            self.timeseries_db._extract_expected_fields(
                "filter(fn: (r) => r._field =~ /^(usage|load)$/)"
            ),
            ["usage", "load"],
        )

    def test_access_tech_window_range_validation_and_naive_times(self):
        query_template = (
            'r._field == "access_tech" '
            '|> range(start: time(v: "{start}"), stop: time(v: "{stop}")) '
            "|> window(every: {window})"
        )
        self.assertIsNone(
            self.timeseries_db._get_access_tech_window_range(
                query_template.format(
                    start="2024-03-25T12:00:00",
                    stop="2024-03-25T13:00:00",
                    window="invalid",
                )
            )
        )
        self.assertIsNone(
            self.timeseries_db._get_access_tech_window_range(
                query_template.format(
                    start="2024-03-25T13:00:00",
                    stop="2024-03-25T12:00:00",
                    window="10m",
                )
            )
        )
        start, stop, window, window_timezone = (
            self.timeseries_db._get_access_tech_window_range(
                query_template.format(
                    start="2024-03-25T12:00:00",
                    stop="2024-03-25T13:00:00",
                    window="10m",
                )
            )
        )
        self.assertEqual(start.tzinfo, timezone.utc)
        self.assertEqual(stop.tzinfo, timezone.utc)
        self.assertEqual(window, 600)
        self.assertEqual(window_timezone, timezone.utc)

    @freeze_time("2024-03-25T13:00:00Z")
    def test_access_tech_window_range_without_stop_uses_current_time(self):
        query = (
            'r._field == "access_tech" '
            '|> range(start: time(v: "2024-03-25T12:00:00")) '
            "|> window(every: 10m)"
        )
        start, stop, window, _ = self.timeseries_db._get_access_tech_window_range(query)
        self.assertEqual(start, datetime(2024, 3, 25, 12, tzinfo=timezone.utc))
        self.assertEqual(stop, datetime(2024, 3, 25, 13, tzinfo=timezone.utc))
        self.assertEqual(window, 600)

    def test_backfill_access_tech_windows_uses_query_timezone(self):
        query = (
            'r._field == "access_tech" '
            '|> range(start: time(v: "2024-03-24T18:30:00Z"), '
            'stop: time(v: "2024-03-26T18:30:00Z")) '
            '|> window(every: 1d, location: timezone.location(name: "Asia/Kolkata"))'
        )
        points = self.timeseries_db._backfill_access_tech_windows([], query)
        expected = [
            int(datetime(2024, 3, day, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp())
            for day in (25, 26)
        ]
        self.assertEqual([point["time"] for point in points], expected)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_escapes_mixed_flux_string_edge_cases(self, mock_query):
        key = 'cpu${foo}"\\'
        field = 'status${x}"\\'
        host = 'server${1}"\\'
        note = "\x01"
        where_value = 'warn${y}"\\\n'
        self.timeseries_db.read(
            key=key,
            fields=[field],
            tags={"host": host, "note": note},
            where=[(field, "=", where_value)],
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn(
            f"r._measurement == {self.timeseries_db._format_flux_string(key)}",
            flux_query,
        )
        self.assertIn(
            f"r._field == {self.timeseries_db._format_flux_string(field)}",
            flux_query,
        )
        self.assertIn(
            f'{self.timeseries_db._format_flux_property_access("host")} == '
            f"{self.timeseries_db._format_flux_string(host)}",
            flux_query,
        )
        self.assertIn(
            f'{self.timeseries_db._format_flux_property_access("note")} == '
            f"{self.timeseries_db._format_flux_string(note)}",
            flux_query,
        )
        self.assertIn(
            "r._field == "
            f"{self.timeseries_db._format_flux_string(field)} "
            f"and r._value == {self.timeseries_db._format_flux_string(where_value)}",
            flux_query,
        )

    def test_http_write_does_not_build_udp_payload(self):
        with patch.object(self.timeseries_db, "use_udp", False):
            with patch.object(self.timeseries_db, "ensure_synced_for_write"):
                with patch(
                    "openwisp_monitoring.db.backends.influxdb2.client.make_lines"
                ) as mocked_make_lines:
                    with patch.object(self.timeseries_db, "_write_api") as write_api:
                        self.timeseries_db._write(
                            bucket="openwisp2",
                            points={"measurement": "cpu", "fields": {"usage": 1}},
                        )
        mocked_make_lines.assert_not_called()
        write_api.write.assert_called_once()

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_uses_retention_policy_bucket(self, mock_query):
        """Test read() uses the mapped retention policy bucket."""
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={},
            retention_policy=SHORT_RP,
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn(
            f'from(bucket: "{settings.TIMESERIES_DATABASE["NAME"]}_short")',
            flux_query,
        )

    def test_read_escapes_bucket_name(self):
        with patch.object(self.timeseries_db, "db_name", 'open"wisp\\bucket'):
            with patch.object(
                self.timeseries_db, "query", return_value=QueryResultSet([])
            ) as mock_query:
                self.timeseries_db.read(
                    key="cpu",
                    fields=["usage"],
                    tags={},
                    retention_policy=SHORT_RP,
                )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('from(bucket: "open\\"wisp\\\\bucket_short")', flux_query)

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_all(self, mock_delete_api):
        """Test deleting all metric data."""
        self.timeseries_db.delete_metric_data()
        self.assertEqual(mock_delete_api.delete.call_count, 2)
        calls = mock_delete_api.delete.call_args_list
        self.assertEqual(calls[0][0][2], "")
        self.assertEqual(calls[1][0][2], "")
        self.assertEqual(calls[0][1]["bucket"], settings.TIMESERIES_DATABASE["NAME"])
        self.assertEqual(
            calls[1][1]["bucket"],
            f'{settings.TIMESERIES_DATABASE["NAME"]}_short',
        )

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_by_key(self, mock_delete_api):
        """Test deleting metric data by measurement key."""
        self.timeseries_db.delete_metric_data(key="cpu")
        mock_delete_api.delete.assert_called()
        call_args = mock_delete_api.delete.call_args
        predicate = call_args[0][2]
        self.assertIn('_measurement="cpu"', predicate)

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_by_tags(self, mock_delete_api):
        """Test deleting metric data by tags."""
        self.timeseries_db.delete_metric_data(tags={"host": "server1"})
        mock_delete_api.delete.assert_called()
        call_args = mock_delete_api.delete.call_args
        predicate = call_args[0][2]
        self.assertIn('host="server1"', predicate)

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_uses_fixed_future_stop(self, mock_delete_api):
        self.timeseries_db.delete_metric_data(key="cpu")
        stop = mock_delete_api.delete.call_args[0][1]
        self.assertEqual(
            stop,
            datetime(2262, 4, 11, 23, 47, 16, 854775, tzinfo=timezone.utc),
        )

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_at_timestamp(self, mock_delete_api):
        timestamp = datetime(2026, 8, 19, 10, 30, tzinfo=timezone.utc)
        self.timeseries_db.delete_metric_data(key="cpu", timestamp=timestamp)
        start, stop, predicate = mock_delete_api.delete.call_args[0][:3]
        self.assertEqual(start, timestamp)
        # the stop of the range is exclusive
        self.assertEqual(stop, "2026-08-19T10:30:00.000000001Z")
        self.assertIn('_measurement="cpu"', predicate)

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_at_naive_timestamp(self, mock_delete_api):
        self.timeseries_db.delete_metric_data(
            key="cpu", timestamp=datetime(2026, 8, 19, 10, 30)
        )
        start = mock_delete_api.delete.call_args[0][0]
        stop = mock_delete_api.delete.call_args[0][1]
        self.assertEqual(start, datetime(2026, 8, 19, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(stop, "2026-08-19T10:30:00.000000001Z")

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_at_string_timestamp(self, mock_delete_api):
        self.timeseries_db.delete_metric_data(
            key="cpu", timestamp="2026-08-19T10:30:00+00:00"
        )
        start = mock_delete_api.delete.call_args[0][0]
        stop = mock_delete_api.delete.call_args[0][1]
        self.assertEqual(start, datetime(2026, 8, 19, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(stop, "2026-08-19T10:30:00.000000001Z")

    def test_delete_metric_data_rejects_invalid_timestamp(self):
        with patch.object(self.timeseries_db, "_delete_api") as mock_delete_api:
            with self.assertRaises(ValueError):
                self.timeseries_db.delete_metric_data(key="cpu", timestamp="invalid")
        mock_delete_api.delete.assert_not_called()

    def test_delete_metric_data_rejects_unsafe_tag_keys(self):
        with patch.object(self.timeseries_db, "_delete_api") as mock_delete_api:
            with self.assertRaises(ValueError):
                self.timeseries_db.delete_metric_data(tags={"host-name": "server1"})
        mock_delete_api.delete.assert_not_called()

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_series_by_key(self, mock_delete_api):
        """Test InfluxDB 1.x compatible delete_series by measurement."""
        self.timeseries_db.delete_series(key="cpu")
        self.assertEqual(mock_delete_api.delete.call_count, 2)
        call_args = mock_delete_api.delete.call_args_list[0]
        predicate = call_args[0][2]
        self.assertIn('_measurement="cpu"', predicate)

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_metric_data_escapes_predicate_literals(self, mock_delete_api):
        self.timeseries_db.delete_metric_data(key='cpu"main', tags={"host": 'server"1'})
        predicate = mock_delete_api.delete.call_args[0][2]
        self.assertIn(r'_measurement="cpu\"main"', predicate)
        self.assertIn(r'host="server\"1"', predicate)

    @patch("openwisp_monitoring.utils.sleep")
    def test_delete_metric_data_surfaces_delete_failures(self, mocked_sleep):
        with patch.object(self.timeseries_db, "_delete_api") as mock_delete_api:
            mock_delete_api.delete.side_effect = self.timeseries_db.client_error(
                message="delete failed"
            )
            with self.assertRaises(self.timeseries_db.client_error):
                self.timeseries_db.delete_metric_data(key="cpu")
        mocked_sleep.assert_called()

    @patch.object(DatabaseClient, "_delete_api")
    def test_delete_series_requires_filter(self, mock_delete_api):
        """Test delete_series rejects unfiltered deletes."""
        with self.assertRaises(ValueError):
            self.timeseries_db.delete_series()
        mock_delete_api.delete.assert_not_called()

    @patch("openwisp_monitoring.utils.sleep")
    def test_delete_series_surfaces_delete_failures(self, mocked_sleep):
        with patch.object(self.timeseries_db, "_delete_api") as mock_delete_api:
            mock_delete_api.delete.side_effect = self.timeseries_db.client_error(
                message="delete failed"
            )
            with self.assertRaises(self.timeseries_db.client_error):
                self.timeseries_db.delete_series(key="cpu")
        mocked_sleep.assert_called()

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields(self, mock_query):
        """Test top field selection uses summed field values."""
        query = self.timeseries_db.get_default_chart_query(has_object_scope=True)
        result = QueryResultSet(
            [
                {
                    "_measurement": "applications",
                    "_field": "http2",
                    "_value": 100,
                    "time": "2024-03-25T12:00:00Z",
                },
                {
                    "_measurement": "applications",
                    "_field": "ssh",
                    "_value": 90,
                    "time": "2024-03-25T12:00:00Z",
                },
            ]
        )
        mock_query.return_value = result
        fields = self.timeseries_db._get_top_fields(
            query=query,
            params={
                "key": "applications",
                "content_type": "test",
                "object_id": "1",
                "field_name": "app",
            },
            chart_type="histogram",
            group_map={"30d": "30d"},
            number=2,
            time="30d",
        )
        self.assertEqual(fields, ["http2", "ssh"])
        flux_query = mock_query.call_args[0][0]
        self.assertIn('group(columns: ["_field"])', flux_query)
        self.assertIn("sum()", flux_query)

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_get_top_fields_supports_multi_value_scopes(self, mock_query):
        self.timeseries_db._get_top_fields(
            query=chart_query["general_traffic"]["influxdb2"],
            params={
                "key": "traffic",
                "organization_id": ["__all__", "org1", "org2"],
                "location_id": ["loc1", "loc2"],
                "floorplan_id": ["fp1", "fp2"],
            },
            chart_type="general_traffic",
            group_map={"30d": "30d"},
            number=2,
            time="30d",
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn(
            'contains(value: r.organization_id, set: ["__all__", "org1", "org2"])',
            flux_query,
        )
        self.assertIn(
            'contains(value: r.location_id, set: ["loc1", "loc2"])',
            flux_query,
        )
        self.assertIn(
            'contains(value: r.floorplan_id, set: ["fp1", "fp2"])',
            flux_query,
        )

    def test_get_top_fields_empty_result(self):
        """Test top field selection returns empty list when no data is found."""
        query = self.timeseries_db.get_default_chart_query(has_object_scope=False)
        with patch.object(self.timeseries_db, "query", return_value=QueryResultSet([])):
            fields = self.timeseries_db._get_top_fields(
                query=query,
                params={"key": "applications", "field_name": "app"},
                chart_type="histogram",
                group_map={"30d": "30d"},
                number=3,
                time="30d",
            )
            self.assertEqual(fields, [])

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields_preserves_supplied_chart_query_semantics(self, mock_query):
        result = QueryResultSet(
            [
                {
                    "_measurement": "cpu",
                    "_field": "CPU_load",
                    "_value": 75,
                    "time": "2024-03-25T12:00:00Z",
                }
            ]
        )
        mock_query.return_value = result
        fields = self.timeseries_db._get_top_fields(
            query=chart_query["cpu"]["influxdb2"],
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "content_type": "config.device",
                "object_id": "device-id",
            },
            chart_type="scatter",
            group_map={"1h": "5m"},
            number=1,
            time="1h",
        )
        self.assertEqual(fields, ["CPU_load"])
        flux_query = mock_query.call_args[0][0]
        self.assertIn('r._field == "cpu_usage"', flux_query)
        self.assertIn('map(fn: (r) => ({r with _field: "CPU_load"}))', flux_query)
        self.assertIn("|> mean()", flux_query)

    @patch("influxdb_client.InfluxDBClient.buckets_api")
    def test_get_list_retention_policies(self, mock_buckets_api):
        """Test retrieving list of retention policies."""
        mock_api = MagicMock()
        mock_buckets_api.return_value = mock_api

        default_bucket = MagicMock()
        default_rule = MagicMock()
        default_rule.every_seconds = 94608000  # 3 years
        default_bucket.retention_rules = [default_rule]
        short_bucket = MagicMock()
        short_rule = MagicMock()
        short_rule.every_seconds = 86400  # 24 hours
        short_bucket.retention_rules = [short_rule]
        mock_api.find_bucket_by_name.side_effect = [default_bucket, short_bucket]
        policies = self.timeseries_db.get_list_retention_policies()
        self.assertEqual(len(policies), 2)
        self.assertEqual(policies[0]["name"], DEFAULT_RP)
        self.assertEqual(policies[0]["default"], True)
        self.assertEqual(policies[0]["duration"], "94608000s")
        self.assertEqual(policies[1]["name"], SHORT_RP)
        self.assertEqual(policies[1]["default"], False)
        self.assertEqual(policies[1]["duration"], "86400s")
        self.assertEqual(policies[0]["replication"], 1)

    @patch("influxdb_client.InfluxDBClient.buckets_api")
    def test_get_list_retention_policies_skips_missing_buckets(self, mock_buckets_api):
        mock_buckets_api.return_value.find_bucket_by_name.return_value = None
        self.assertEqual(self.timeseries_db.get_list_retention_policies(), [])

    @patch("influxdb_client.InfluxDBClient.buckets_api")
    def test_create_or_alter_retention_policy_creates_short_bucket(
        self, mock_buckets_api
    ):
        """Test short retention policy creates the mapped short bucket."""
        mock_api = MagicMock()
        mock_buckets_api.return_value = mock_api
        mock_api.find_bucket_by_name.return_value = None
        self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
        mock_api.create_bucket.assert_called_once()
        call_kwargs = mock_api.create_bucket.call_args[1]
        self.assertEqual(
            call_kwargs["bucket_name"],
            f'{settings.TIMESERIES_DATABASE["NAME"]}_short',
        )

    @patch("influxdb_client.InfluxDBClient.buckets_api")
    def test_create_or_alter_retention_policy_handles_missing_bucket_error(
        self, mock_buckets_api
    ):
        mock_api = MagicMock()
        mock_buckets_api.return_value = mock_api
        mock_api.find_bucket_by_name.side_effect = self.timeseries_db.client_error(
            message="could not find bucket"
        )
        self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
        mock_api.create_bucket.assert_called_once()

    @patch("openwisp_monitoring.utils.sleep")
    def test_create_or_alter_retention_policy_surfaces_lookup_failures(
        self, mocked_sleep
    ):
        with patch.object(self.timeseries_db.db, "buckets_api") as mock_buckets_api:
            mock_api = MagicMock()
            mock_buckets_api.return_value = mock_api
            mock_api.find_bucket_by_name.side_effect = self.timeseries_db.client_error(
                message="lookup failed"
            )
            with self.assertRaises(self.timeseries_db.client_error):
                self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
            mock_api.create_bucket.assert_not_called()
        mocked_sleep.assert_called()

    @patch("openwisp_monitoring.utils.sleep")
    def test_create_or_alter_retention_policy_surfaces_update_failures(
        self, mocked_sleep
    ):
        with patch.object(self.timeseries_db.db, "buckets_api") as mock_buckets_api:
            mock_api = MagicMock()
            mock_buckets_api.return_value = mock_api
            mock_bucket = MagicMock()
            mock_api.find_bucket_by_name.return_value = mock_bucket
            mock_api.update_bucket.side_effect = self.timeseries_db.client_error(
                message="update failed"
            )
            with self.assertRaises(self.timeseries_db.client_error):
                self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
            mock_api.create_bucket.assert_not_called()
        mocked_sleep.assert_called()

    def test_get_query_basic(self):
        """Test basic Flux query generation for charts."""
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu"},
            time="1h",
            group_map={"1h": "5m"},
        )
        self.assertIn('from(bucket: "', query)
        self.assertIn("range(start: -1h)", query)
        self.assertIn('_measurement == "cpu"', query)

    def test_chart_query_helpers_apply_scope_and_handle_invalid_window(self):
        query = self.timeseries_db._build_chart_base_query(
            {
                "key": "cpu",
                "content_type": "config.device",
                "object_id": "device-1",
            },
            "1h",
            {"1h": "5m"},
        )
        self.assertIn('r.content_type == "config.device"', query)
        self.assertIn('r.object_id == "device-1"', query)
        formatted = self.timeseries_db._format_chart_query(
            "{window_timezone}",
            {},
            "invalid",
            {},
            False,
            None,
            "Asia/Kolkata",
        )
        self.assertEqual(formatted, "")

        with patch.object(
            self.timeseries_db,
            "queries",
            replace(self.timeseries_db.queries, summary_query={}),
        ):
            self.assertEqual(
                self.timeseries_db._get_summary_chart_query("query"), "query"
            )

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields_ignores_non_positive_limit(self, mock_query):
        self.assertEqual(
            self.timeseries_db._get_top_fields(
                query=None,
                params={},
                chart_type="histogram",
                group_map={},
                number=0,
                time="1d",
            ),
            [],
        )
        mock_query.assert_not_called()

    def test_get_query_keeps_chart_range_separate_from_window(self):
        query = self.timeseries_db.get_query(
            chart_type="scatter",
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "content_type": "config.device",
                "object_id": "device-id",
            },
            time="1h",
            group_map={"1h": "5m"},
            query=chart_query["cpu"]["influxdb2"],
        )

        self.assertIn("range(start: -1h)", query)
        self.assertIn('aggregateWindow(every: 5m, fn: mean, timeSrc: "_start")', query)

    def test_generated_chart_query_escapes_bucket_name(self):
        with patch.object(self.timeseries_db, "db_name", 'open"wisp\\bucket'):
            query = self.timeseries_db.get_query(
                chart_type="line",
                params={"key": "cpu"},
                time="1h",
                group_map={"1h": "5m"},
            )
        self.assertIn('from(bucket: "open\\"wisp\\\\bucket")', query)

    def test_custom_chart_query_escapes_bucket_name(self):
        with patch.object(self.timeseries_db, "db_name", 'open"wisp\\bucket'):
            query = self.timeseries_db.get_query(
                chart_type="scatter",
                params={
                    "key": "cpu",
                    "field_name": "cpu_usage",
                },
                time="1h",
                group_map={"1h": "5m"},
                query=chart_query["cpu"]["influxdb2"],
            )
        self.assertIn('from(bucket: "open\\"wisp\\\\bucket")', query)

    def test_query_bundle_matches_backend_contract(self):
        self.timeseries_db.queries.validate(self.timeseries_db.backend_name)
        for config in self.timeseries_db.queries.chart_query.values():
            self.assertIn("influxdb2", config)
            self.assertIn('from(bucket: "{bucket}")', config["influxdb2"])

    def test_get_query_uses_flux_chart_template(self):
        query = self.timeseries_db.get_query(
            chart_type="scatter",
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "time": "2024-03-25 00:00:00",
                "end_date": "2024-03-26 00:00:00",
                "content_type": "config.device",
                "object_id": "device-id",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["cpu"]["influxdb2"],
            timezone="UTC",
        )
        self.assertIn(f'from(bucket: "{self.timeseries_db.db_name}")', query)
        self.assertIn('start: time(v: "2024-03-25T00:00:00Z")', query)
        self.assertIn('stop: time(v: "2024-03-26T00:00:00.000001Z")', query)
        self.assertIn('r.content_type == "config.device"', query)
        self.assertIn('r.object_id == "device-id"', query)
        self.assertIn('r._field == "cpu_usage"', query)
        self.assertIn('aggregateWindow(every: 10m, fn: mean, timeSrc: "_start")', query)
        self.assertIn(
            "date.truncate(t: r._time, unit: 10m)",
            query,
        )
        self.assertIn('_field: "CPU_load"', query)

    def test_get_query_converts_naive_chart_range_from_timezone_to_utc(self):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={
                "key": "ping",
                "field_name": "reachable",
                "time": "2024-03-25 10:00:00",
                "end_date": "2024-03-25 11:00:00",
                "content_type": "config.device",
                "object_id": "device-id",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["influxdb2"],
            timezone="Asia/Kolkata",
        )

        self.assertIn('start: time(v: "2024-03-25T04:30:00Z")', query)
        self.assertIn('stop: time(v: "2024-03-25T05:30:00.000001Z")', query)

    def test_generated_query_converts_naive_chart_range_from_timezone_to_utc(self):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "time": "2024-03-25 10:00:00",
                "end_date": "2024-03-25 11:00:00",
            },
            time="1d",
            group_map={"1d": "10m"},
            timezone="Asia/Kolkata",
        )
        self.assertIn('range(start: time(v: "2024-03-25T04:30:00Z")', query)
        self.assertIn('stop: time(v: "2024-03-25T05:30:00.000001Z"))', query)

    def test_get_query_escapes_default_chart_filters(self):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={
                "key": 'cpu"main',
                "content_type": 'config"device',
                "object_id": 'device"id',
            },
            time="1h",
            group_map={"1h": "5m"},
            fields=['usage"value'],
            query="".join(self.timeseries_db.queries.default_chart_query[0:2]),
        )
        self.assertIn(r'r._measurement == "cpu\"main"', query)
        self.assertIn(r'r.content_type == "config\"device"', query)
        self.assertIn(r'r.object_id == "device\"id"', query)
        self.assertIn(r'contains(value: r._field, set: ["usage\"value"])', query)

    def test_get_query_escapes_flux_chart_template_literals(self):
        query = self.timeseries_db.get_query(
            chart_type="scatter",
            params={
                "key": 'ping"main',
                "field_name": 'reachable"value',
                "time": "2024-03-25 00:00:00",
                "end_date": "2024-03-26 00:00:00",
                "content_type": 'config"device',
                "object_id": 'device"id',
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["influxdb2"],
        )
        self.assertIn(r'r._measurement == "ping\"main"', query)
        self.assertIn(r'r.content_type == "config\"device"', query)
        self.assertIn(r'r.object_id == "device\"id"', query)
        self.assertIn(r'r._field == "reachable\"value"', query)

    def test_format_flux_time_date_only(self):
        self.assertEqual(
            self.timeseries_db._format_flux_time("2024-03-26"),
            'time(v: "2024-03-26T00:00:00Z")',
        )

    def test_get_query_includes_the_end_date(self):
        """The stop of a Flux range is exclusive, unlike InfluxDB 1."""
        params = {
            "key": "cpu",
            "field_name": "cpu_usage",
            "time": "2024-03-25 00:00:00",
            "end_date": "2024-03-26 00:00:00",
        }
        templated_query = self.timeseries_db.get_query(
            chart_type="scatter",
            params=params,
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["cpu"]["influxdb2"],
            timezone="UTC",
        )
        default_query = self.timeseries_db.get_query(
            chart_type="scatter",
            params=params,
            time="1d",
            group_map={"1d": "10m"},
            timezone="UTC",
        )
        for query in (templated_query, default_query):
            self.assertIn('stop: time(v: "2024-03-26T00:00:00.000001Z")', query)

    def test_get_query_does_not_interpolate_unsafe_end_date(self):
        """Prevent end-date injection from appending malicious Flux stages."""
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "time": "2024-03-25 00:00:00",
                "end_date": '2024-03-26T00:00:00Z") |> to(bucket: "evil") //',
            },
            time="1d",
            group_map={"1d": "10m"},
        )
        self.assertNotIn('|> to(bucket: "evil")', query)

    def test_open_range_stop_uses_fixed_future_datetime(self):
        self.assertEqual(
            OPEN_RANGE_STOP,
            datetime(2262, 4, 11, 23, 47, 16, 854775, tzinfo=timezone.utc),
        )

    @patch.object(DatabaseClient, "query", return_value=QueryResultSet([]))
    def test_read_uses_fixed_future_stop_for_datetime_since(self, mock_query):
        self.timeseries_db.read(
            key="cpu",
            fields=["usage"],
            tags={},
            since=datetime(2000, 1, 1),
        )
        flux_query = mock_query.call_args[0][0]
        self.assertIn('stop: time(v: "2262-04-11T23:47:16.854775+00:00")', flux_query)

    def test_get_query_summary_uses_whole_range_aggregate(self):
        query = self.timeseries_db.get_query(
            chart_type="scatter",
            params={
                "key": "cpu",
                "field_name": "cpu_usage",
                "time": "2024-03-25 00:00:00",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["cpu"]["influxdb2"],
            summary=True,
        )
        self.assertIn("|> mean()", query)
        self.assertNotIn("aggregateWindow", query)
        self.assertNotIn("date.truncate", query)
        self.assertNotIn('|> duplicate(column: "_start", as: "_time")', query)

    def test_get_query_chart_uses_window_start_as_time(self):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={
                "key": "ping",
                "field_name": "reachable",
                "time": "2024-03-25 00:00:00",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["influxdb2"],
        )

        self.assertIn('aggregateWindow(every: 10m, fn: mean, timeSrc: "_start")', query)
        self.assertIn('timeSrc: "_start"', query)
        self.assertIn("date.truncate(t: r._time, unit: 10m)", query)

    def test_get_query_summary_uses_whole_range_wifi_clients_count(self):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={
                "key": "wifi_clients",
                "field_name": "clients",
                "time": "2024-03-25 00:00:00",
            },
            time="1d",
            group_map={"1d": "1h"},
            query=chart_query["wifi_clients"]["influxdb2"],
            summary=True,
        )

        self.assertIn('|> unique(column: "_value")', query)
        self.assertIn("|> count()", query)
        self.assertNotIn("|> window(", query)
        self.assertNotIn('|> duplicate(column: "_start", as: "_time")', query)

    def test_get_query_summary_uses_access_tech_mode(self):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={
                "key": "signal",
                "field_name": "access_tech",
                "time": "2024-03-25 00:00:00",
            },
            time="1d",
            group_map={"1d": "1h"},
            query=chart_query["access_tech"]["influxdb2"],
            summary=True,
        )
        self.assertIn('duplicate(column: "_value", as: "mode_value")', query)
        self.assertIn('group(columns: ["_field", "mode_value"])', query)
        self.assertIn("|> count()", query)
        self.assertNotIn("|> last()", query)

    def test_built_in_chart_queries_have_explicit_summary_queries(self):
        self.assertEqual(set(chart_query.keys()), set(summary_query.keys()))

    def test_get_query_summary_does_not_rewrite_custom_flux_query(self):
        custom_query = (
            'from(bucket: "{bucket}") |> range(start: {time_start}{end_range})'
            ' |> filter(fn: (r) => r._measurement == "{key}")'
            " |> aggregateWindow(every: {window}, fn: mean)"
            ' |> map(fn: (r) => ({{r with _field: "custom_mean"}}))'
        )
        query = self.timeseries_db.get_query(
            chart_type="scatter",
            params={
                "key": "cpu",
                "time": "2024-03-25 00:00:00",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=custom_query,
            summary=True,
        )
        self.assertIn("aggregateWindow(every: 10m, fn: mean)", query)
        self.assertIn('map(fn: (r) => ({r with _field: "custom_mean"}))', query)

    def test_device_data_query_uses_configured_bucket(self):
        query = timeseries_db.get_device_data_query(
            SHORT_RP,
            "device_data",
            "device-id",
        )
        self.assertIn(
            f'from(bucket: "{settings.TIMESERIES_DATABASE["NAME"]}_short")', query
        )
        self.assertNotIn(f'from(bucket: "{SHORT_RP}")', query)
        self.assertIn('r._measurement == "device_data"', query)
        self.assertIn('r.pk == "device-id"', query)
        self.assertIn("|> range(start: 0)", query)

    def test_device_data_query_escapes_flux_string_literals(self):
        with patch.object(timeseries_db, "db_name", 'open"wisp\\bucket'):
            query = timeseries_db.get_device_data_query(
                SHORT_RP,
                'device"data',
                'device\\id"',
            )
        self.assertIn('from(bucket: "open\\"wisp\\\\bucket_short")', query)
        self.assertIn('r._measurement == "device\\"data"', query)
        self.assertIn('r.pk == "device\\\\id\\""', query)

    def test_get_query_with_fields(self):
        """Test Flux query generation with field filtering."""
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu"},
            time="1h",
            group_map={"1h": "5m"},
            fields=["usage", "load"],
        )
        self.assertIn('contains(value: r._field, set: ["usage", "load"])', query)

    def test_get_query_with_summary(self):
        """Test Flux query generation with aggregation."""
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu"},
            time="1h",
            group_map={"1h": "5m"},
            summary=True,
        )
        self.assertIn("mean()", query)

    def test_get_query_traffic_gb_conversion(self):
        """Test Flux query for traffic with GB conversion (divide by 1e9)."""
        query = self.timeseries_db.get_query(
            chart_type="traffic",
            params={"key": "traffic", "ifname": "eth0"},
            time="24h",
            group_map={"24h": "1d"},
            fields=["rx_bytes", "tx_bytes"],
        )
        self.assertIn('_measurement == "traffic"', query)
        self.assertIn('ifname == "eth0"', query)
        self.assertIn('contains(value: r._field, set: ["rx_bytes", "tx_bytes"])', query)
        self.assertIn("|> sum()", query)
        # Check for GB conversion (divide by 1e9)
        self.assertIn("float(v: r._value) / 1000000000.0", query)

    def test_get_query_general_traffic_gb_conversion(self):
        """Test Flux query for general traffic with GB conversion."""
        query = self.timeseries_db.get_query(
            chart_type="general_traffic",
            params={
                "key": "traffic",
                "organization_id": "org1",
                "location_id": "loc1",
                "floorplan_id": "fp1",
            },
            time="24h",
            group_map={"24h": "1d"},
            fields=["rx_bytes", "tx_bytes"],
        )
        self.assertIn('_measurement == "traffic"', query)
        self.assertIn('organization_id == "org1"', query)
        self.assertIn('location_id == "loc1"', query)
        self.assertIn('floorplan_id == "fp1"', query)
        self.assertIn("|> sum()", query)
        self.assertIn("float(v: r._value) / 1000000000.0", query)

    def test_get_query_general_traffic_supports_multi_value_scopes(self):
        query = self.timeseries_db.get_query(
            chart_type="general_traffic",
            params={
                "key": "traffic",
                "organization_id": ["__all__", "org1", "org2"],
                "location_id": ["loc1", "loc2"],
                "floorplan_id": ["fp1", "fp2"],
            },
            time="24h",
            group_map={"24h": "1d"},
            fields=["rx_bytes", "tx_bytes"],
        )
        self.assertIn(
            'contains(value: r.organization_id, set: ["__all__", "org1", "org2"])',
            query,
        )
        self.assertIn('contains(value: r.location_id, set: ["loc1", "loc2"])', query)
        self.assertIn(
            'contains(value: r.floorplan_id, set: ["fp1", "fp2"])',
            query,
        )

    def test_get_query_wifi_clients_count_distinct(self):
        """Test Flux query for wifi_clients using distinct() + count()."""
        query = self.timeseries_db.get_query(
            chart_type="wifi_clients",
            params={"key": "wifi_clients", "ifname": "wlan0"},
            time="24h",
            group_map={"24h": "1d"},
        )
        self.assertIn('_measurement == "wifi_clients"', query)
        self.assertIn('ifname == "wlan0"', query)
        # Check for COUNT(DISTINCT) simulation: distinct() + count()
        self.assertIn('|> distinct(column: "_value")', query)
        self.assertIn("|> count()", query)

    def test_get_query_general_wifi_clients_count_distinct(self):
        """Test Flux query for general_wifi_clients with org/location filters."""
        query = self.timeseries_db.get_query(
            chart_type="general_wifi_clients",
            params={
                "key": "wifi_clients",
                "organization_id": "org1",
                "location_id": "loc1",
                "floorplan_id": "fp1",
            },
            time="24h",
            group_map={"24h": "1d"},
        )
        self.assertIn('_measurement == "wifi_clients"', query)
        self.assertIn('organization_id == "org1"', query)
        self.assertIn('location_id == "loc1"', query)
        self.assertIn('floorplan_id == "fp1"', query)
        # Check for COUNT(DISTINCT) simulation
        self.assertIn('|> distinct(column: "_value")', query)
        self.assertIn("|> count()", query)

    def test_get_query_rtt_multiple_fields(self):
        """Test Flux query for RTT with multiple field aggregations."""
        query = self.timeseries_db.get_query(
            chart_type="rtt",
            params={"key": "ping"},
            time="24h",
            group_map={"24h": "1d"},
            fields=["rtt_avg", "rtt_max", "rtt_min"],
        )
        self.assertIn('_measurement == "ping"', query)
        self.assertIn(
            'contains(value: r._field, set: ["rtt_avg", "rtt_max", "rtt_min"])',
            query,
        )
        # RTT should have mean aggregation
        self.assertIn("|> mean()", query)

    def test_query_result_set_pivoting_multifield(self):
        """Test QueryResultSet pivoting for multi-field results like RTT."""
        # Simulating how Flux returns multi-field data after pivoting
        points = [
            {
                "_measurement": "ping",
                "_field": "rtt_avg",
                "_value": 25.5,
                "time": "2024-03-25T12:00:00Z",
                "host": "device1",
            },
            {
                "_measurement": "ping",
                "_field": "rtt_max",
                "_value": 35.2,
                "time": "2024-03-25T12:00:00Z",
                "host": "device1",
            },
            {
                "_measurement": "ping",
                "_field": "rtt_min",
                "_value": 20.1,
                "time": "2024-03-25T12:00:00Z",
                "host": "device1",
            },
        ]
        resultset = QueryResultSet(points)
        # Get all points for ping measurement
        ping_points = list(resultset.get_points(measurement="ping"))
        self.assertEqual(len(ping_points), 3)
        # Verify field values
        fields_found = {p["_field"]: p["_value"] for p in ping_points}
        self.assertEqual(fields_found["rtt_avg"], 25.5)
        self.assertEqual(fields_found["rtt_max"], 35.2)
        self.assertEqual(fields_found["rtt_min"], 20.1)

    def test_get_list_query_backfills_missing_multifield_summary_values(self):
        query = (
            'from(bucket: "openwisp2")'
            " |> filter(fn: (r) => r._field =~ /^(signal_strength|signal_power)$/)"
        )
        result = QueryResultSet(
            [
                {
                    "_measurement": "signal",
                    "_field": "signal_power",
                    "_value": -70.0,
                    "time": "2024-03-25T12:00:00Z",
                }
            ]
        )
        with patch.object(self.timeseries_db, "query", return_value=result):
            points = self.timeseries_db.get_list_query(query)
        self.assertEqual(
            points,
            [
                {
                    "time": "2024-03-25T12:00:00Z",
                    "signal_power": -70.0,
                    "signal_strength": None,
                }
            ],
        )

    def test_get_list_query_backfills_missing_remapped_summary_values(self):
        query = (
            'from(bucket: "openwisp2")'
            " |> filter(fn: (r) => r._field =~ /^(signal_quality|snr)$/)"
            " |> map(fn: (r) => ({r with "
            '_field: if r._field == "snr" then "signal_to_noise_ratio" '
            'else "signal_quality"}))'
        )
        result = QueryResultSet(
            [
                {
                    "_measurement": "signal",
                    "_field": "signal_quality",
                    "_value": -7.0,
                    "time": "2024-03-25T12:00:00Z",
                }
            ]
        )

        with patch.object(self.timeseries_db, "query", return_value=result):
            points = self.timeseries_db.get_list_query(query)
        self.assertEqual(
            points,
            [
                {
                    "time": "2024-03-25T12:00:00Z",
                    "signal_quality": -7.0,
                    "signal_to_noise_ratio": None,
                }
            ],
        )

    def test_get_list_query_normalizes_field_grouped_summary(self):
        query = (
            'from(bucket: "openwisp2")'
            ' |> filter(fn: (r) => r._field == "access_tech")'
            ' |> group(columns: ["_field"]) |> mode()'
        )
        result = QueryResultSet(
            [
                {
                    "_measurement": "signal",
                    "_field": "access_tech",
                    "_value": 4,
                    "time": "2024-03-25T12:00:00Z",
                    "content_type": "config.device",
                    "object_id": "device-id",
                    "ifname": "mobile0",
                }
            ]
        )
        with patch.object(self.timeseries_db, "query", return_value=result):
            points = self.timeseries_db.get_list_query(query)
        self.assertEqual(
            points,
            [
                {
                    "time": "2024-03-25T12:00:00Z",
                    "access_tech": 4,
                }
            ],
        )

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_ignores_grouped_points_without_time(self, mock_query):
        mock_query.return_value = QueryResultSet(
            [
                {
                    "_measurement": "radius_acc",
                    "_field": "count",
                    "_value": 1,
                    "time": None,
                    "method": "mobile_phone",
                }
            ]
        )
        query = (
            'from(bucket: "openwisp2") '
            '|> group(columns: ["method"]) '
            '|> filter(fn: (r) => r._field == "count")'
        )
        self.assertEqual(self.timeseries_db.get_list_query(query), [])


@tag("influxdb2")
class TestInfluxDb2UdpDelivery(
    RequireTimeseriesBackendMixin, TestMonitoringMixin, TestCase
):
    """Will fail if UDP is not working"""

    expected_backend = "influxdb2"

    def test_udp_write_reaches_influxdb2(self):
        if not timeseries_db.use_udp:
            self.skipTest(
                "Skipped InfluxDB 2.x UDP delivery test (not running in UDP mode)."
            )
        test_id = f"udp-delivery-{uuid4()}"
        timeseries_db.write(
            "udp_delivery_test", {"value": 42}, tags={"test_id": test_id}
        )
        points = []
        for _attempt in range(self._udp_read_max_retries):
            points = timeseries_db.read(
                "udp_delivery_test",
                "value",
                {"test_id": test_id},
                limit=1,
            )
            if points:
                break
            time.sleep(self._udp_read_retry_delay)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["value"], 42)


class InfluxDb2IntegrationMixin:
    @classmethod
    def _get_class_patchers(cls):
        return (
            patch.object(
                monitoring_tasks.timeseries_write,
                "delay",
                side_effect=monitoring_tasks.timeseries_write.run,
            ),
            patch.object(
                monitoring_tasks.timeseries_batch_write,
                "delay",
                side_effect=monitoring_tasks.timeseries_batch_write.run,
            ),
        )

    @classmethod
    def setUpClass(cls):
        cls._class_patchers = cls._get_class_patchers()
        started_patchers = []
        super_setup_completed = False
        try:
            for patcher in cls._class_patchers:
                patcher.start()
                started_patchers.append(patcher)
            super().setUpClass()
            super_setup_completed = True
            manage_short_retention_policy()
        except Exception:
            for patcher in reversed(started_patchers):
                patcher.stop()
            if super_setup_completed:
                super().tearDownClass()
            raise
        assert settings.TIMESERIES_DATABASE["BACKEND"].endswith("influxdb2")

    @classmethod
    def tearDownClass(cls):
        for patcher in reversed(cls._class_patchers):
            patcher.stop()
        super().tearDownClass()


@tag("timeseries_client", "influxdb2")
class TestInfluxDb2ClientIntegration(
    InfluxDb2IntegrationMixin,
    RequireTimeseriesBackendMixin,
    TestMonitoringMixin,
    TestCase,
):
    expected_backend = "influxdb2"

    @classmethod
    def _get_class_patchers(cls):
        return super()._get_class_patchers() + (
            patch.object(
                device_tasks.write_device_metrics,
                "delay",
                side_effect=device_tasks.write_device_metrics.run,
            ),
        )

    def test_metric_write_and_read_round_trip(self):
        metric = self._create_general_metric(name="load")
        self._write_metric(metric, 50, check=False)
        points = self._read_metric(metric)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 50)

    def test_metric_read_omit_since(self):
        """Metric.read() should not hide stored data older than 24 hours if ``since`` is omitted."""
        metric = self._create_general_metric(name="historical-load")
        metric.write(
            50,
            time=now() - timedelta(days=2),
            current=False,
        )
        points = self._read_metric(metric, limit=None)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 50)

    def test_metric_read_order_and_same_key_different_fields(self):
        metric = self._create_general_metric(name="load")
        self._write_metric(metric, 30, check=False)
        self._write_metric(metric, 40, check=False, time=now() - timedelta(hours=2))
        ascending = self._read_metric(metric, limit=2, order="time")
        descending = self._read_metric(metric, limit=2, order="-time")
        self.assertEqual([point["value"] for point in ascending], [40, 30])
        self.assertEqual([point["value"] for point in descending], [30, 40])
        download = self._create_general_metric(
            name="traffic (download)",
            key="traffic",
            field_name="download",
        )
        upload = self._create_general_metric(
            name="traffic (upload)",
            key="traffic",
            field_name="upload",
        )
        timestamp = now() - timedelta(hours=1)
        self._write_metric(download, 200, check=False, time=timestamp)
        self._write_metric(upload, 100, check=False, time=timestamp)
        self.assertEqual(self._read_metric(download, order="-time")[0]["download"], 200)
        self.assertEqual(self._read_metric(upload, order="-time")[0]["upload"], 100)

    def test_metric_read_limit_applies_to_latest_point_only(self):
        """limit=1 should return one latest point, not one row per Flux field."""
        metric = self._create_general_metric(
            name="optional-field-metric",
            configuration="test_alert_field",
        )
        old_time = now() - timedelta(hours=2)
        new_time = now() - timedelta(hours=1)
        metric.write(
            10,
            extra_values={"test_related_1": 100},
            time=old_time,
            check=False,
        )
        metric.write(20, time=new_time, check=False)
        points = self._read_metric(
            metric,
            limit=1,
            order="-time",
            extra_fields="*",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 20)
        self.assertNotIn("test_related_1", points[0])

    def test_metric_batch_write_round_trip(self):
        metric = self._create_general_metric(name="batch-load")
        Metric.batch_write(
            [
                (
                    metric,
                    {
                        "value": 11,
                        "time": now() - timedelta(minutes=5),
                        "current": False,
                    },
                ),
                (
                    metric,
                    {
                        "value": 22,
                        "time": now(),
                        "current": False,
                    },
                ),
            ]
        )
        values = self._read_metric(metric, limit=2, order="time")
        self.assertEqual([point["value"] for point in values], [11, 22])

    @patch.object(Metric, "_notify_users")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    def test_rejected_batch_point_does_not_block_other_metric_alerts(
        self, warning, notify
    ):
        cpu = self._create_general_metric(name="batch-cpu")
        disk = self._create_general_metric(name="batch-disk")
        self._create_alert_settings(
            metric=cpu, custom_operator=">", custom_threshold=90, custom_tolerance=0
        )
        disk.write(20.0, check=False)
        Metric.batch_write(
            [
                (cpu, {"value": 98.0}),
                (disk, {"value": 100, "check": False}),
            ]
        )
        warning.assert_called_once()
        notify.assert_called_once()
        cpu.refresh_from_db()
        self.assertFalse(cpu.is_healthy)
        self.assertEqual(self._read_metric(cpu)[0][cpu.field_name], 98.0)
        self.assertEqual(self._read_metric(disk)[0][disk.field_name], 20.0)

    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    def test_malformed_batch_point_does_not_discard_valid_point(self, warning):
        cpu = self._create_general_metric(name="valid-cpu")
        timeseries_db.batch_write(
            [
                {"name": cpu.key, "values": {cpu.field_name: 98.0}, "tags": cpu.tags},
                {"name": "invalid-integer", "values": {"value": 2**63}},
            ]
        )
        warning.assert_called_once()
        error = warning.call_args.args[1]
        self.assertEqual(error.status, 400)
        self.assertIn("unable to parse", error.body)
        self.assertEqual(self._read_metric(cpu)[0][cpu.field_name], 98.0)
        self.assertEqual(timeseries_db.read("invalid-integer", "value", {}), [])

    @patch.object(monitoring_tasks.timeseries_batch_write, "retry", side_effect=Retry())
    @patch.object(Metric, "_notify_users")
    @patch("openwisp_monitoring.db.backends.influxdb2.client.logger.warning")
    def test_request_level_bad_request_retries_task(self, warning, notify, retry):
        cpu = self._create_general_metric(name="request-error-cpu")
        self._create_alert_settings(
            metric=cpu, custom_operator=">", custom_threshold=90, custom_tolerance=0
        )
        service = timeseries_db._write_api._write_service
        post_write = service.post_write

        def invalid_precision(*args, **kwargs):
            kwargs["precision"] = "invalid"
            return post_write(*args, **kwargs)

        data = [
            {
                "name": cpu.key,
                "values": {cpu.field_name: 98.0},
                "tags": cpu.tags,
                "metric": cpu.pk,
                "check_threshold_kwargs": {"value": 98.0},
            }
        ]
        with patch.object(service, "post_write", side_effect=invalid_precision) as post:
            with self.assertRaises(Retry):
                monitoring_tasks.timeseries_batch_write.run(data)
        post.assert_called_once()
        retry.assert_called_once()
        error = retry.call_args.kwargs["exc"]
        self.assertIsInstance(error, TimeseriesWriteException)
        self.assertEqual(error.__cause__.status, 400)
        self.assertIn("invalid precision", error.__cause__.body)
        warning.assert_called_once()
        self.assertIn("invalid precision", warning.call_args.args[0])
        cpu.refresh_from_db()
        self.assertTrue(cpu.is_healthy)
        notify.assert_not_called()
        self.assertEqual(self._read_metric(cpu), [])

    @patch.object(monitoring_settings, "TOLERANCE_INTERVAL", 300)
    def test_alert_tolerance_uses_read_contract(self):
        self._create_admin()
        metric = self._create_general_metric(name="load")
        self._create_alert_settings(
            metric=metric,
            custom_operator=">",
            custom_threshold=90,
            custom_tolerance=5,
        )
        base_time = now().replace(second=0, microsecond=0)
        with freeze_time(base_time):
            metric.write(99)
        with freeze_time(base_time + timedelta(minutes=2)):
            metric.write(99)
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, True)
        self.assertEqual(Notification.objects.count(), 0)
        with freeze_time(base_time + timedelta(minutes=6)):
            metric.write(99)
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, False)
        self.assertEqual(Notification.objects.count(), 1)

    def test_chart_read_default_query_round_trip(self):
        chart = self._create_chart(configuration="dummy")
        data = self._read_chart(chart)
        self.assertIn("x", data)
        self.assertIn("traces", data)
        self.assertEqual(len(data["x"]), 3)
        self.assertEqual(data["traces"], [("value", [3, 6, 9])])
        self.assertEqual(data["summary"], {"value": None})

    def test_ping_uptime_chart_summary_round_trip(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        timestamp = now()
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.2, "rtt_avg": 2.4, "rtt_max": 3.6},
            time=timestamp - timedelta(days=2),
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.1, "rtt_avg": 2.1, "rtt_max": 3.1},
            time=timestamp - timedelta(days=1),
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=timestamp,
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_chart_summary_does_not_sum_split_tag_series(self):
        """Unexpected tags must not make split-series summary means get summed."""
        metric = self._create_object_metric(name="disk", configuration="disk")
        timestamp = now()
        timeseries_db.write(
            metric.key,
            {metric.field_name: 75},
            tags=metric.tags,
            timestamp=timestamp - timedelta(days=2),
        )
        tags = {**metric.tags, "host": "openwisp-staging"}
        timeseries_db.write(
            metric.key,
            {metric.field_name: 76},
            tags=tags,
            timestamp=timestamp,
        )
        chart = Chart(metric=metric, configuration="disk")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        self.assertEqual(data["summary"], {"disk_usage": 75.5})

    def test_chart_read_does_not_hide_split_tag_series(self):
        """Unexpected tags must not make chart data look like a new series."""
        metric = self._create_object_metric(name="disk", configuration="disk")
        timestamp = now()
        timeseries_db.write(
            metric.key,
            {metric.field_name: 75},
            tags=metric.tags,
            timestamp=timestamp - timedelta(days=2),
        )
        tags = {**metric.tags, "host": "openwisp-staging"}
        timeseries_db.write(
            metric.key,
            {metric.field_name: 76},
            tags=tags,
            timestamp=timestamp,
        )
        chart = Chart(metric=metric, configuration="disk")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        values = [value for value in data["traces"][0][1] if value is not None]
        self.assertEqual(values, [75.0, 76.0])

    def test_ping_uptime_chart_uses_uniform_10_minute_buckets_for_1d(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        base_time = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=5, second=0, microsecond=0)
        )
        range_start = base_time - timedelta(days=1) + timedelta(minutes=2)
        range_end = base_time + timedelta(minutes=2)
        timestamps = [
            base_time - timedelta(minutes=30),
            base_time - timedelta(minutes=20),
            base_time - timedelta(minutes=10),
            base_time,
        ]
        for timestamp in timestamps:
            metric.write(
                1,
                extra_values={
                    "loss": 0,
                    "rtt_min": 1.0,
                    "rtt_avg": 2.0,
                    "rtt_max": 3.0,
                },
                time=timestamp,
            )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=range_end.strftime("%Y-%m-%d %H:%M:%S"),
            timezone="UTC",
        )
        non_null_points = [
            datetime.strptime(timestamp, "%Y-%m-%d %H:%M")
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]

        self.assertGreaterEqual(len(non_null_points), 1)
        self.assertTrue(all(point.minute % 10 == 0 for point in non_null_points))
        if len(non_null_points) > 1:
            self.assertEqual(
                {
                    int((current - previous).total_seconds())
                    for previous, current in zip(non_null_points, non_null_points[1:])
                },
                {600},
            )
        self.assertEqual(
            non_null_points[-1].strftime("%Y-%m-%d %H:%M"),
            base_time.replace(minute=0).strftime("%Y-%m-%d %H:%M"),
        )
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_wifi_clients_chart_uses_uniform_10_minute_buckets_for_1d(self):
        metric = self._create_object_metric(
            name="wifi associations",
            key="hostapd",
            field_name="mac",
            extra_tags={"ifname": "wlan0"},
        )
        range_start = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=7, second=0, microsecond=0)
        )
        for minutes, mac in (
            (1, "00:14:5c:00:00:01"),
            (11, "00:14:5c:00:00:02"),
            (21, "00:14:5c:00:00:03"),
        ):
            metric.write(mac, time=range_start + timedelta(minutes=minutes))
        chart = Chart(metric=metric, configuration="wifi_clients")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=(range_start + timedelta(minutes=30)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            timezone="UTC",
        )
        non_null_points = [
            datetime.strptime(timestamp, "%Y-%m-%d %H:%M")
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]

        self.assertGreaterEqual(len(non_null_points), 1)
        self.assertTrue(all(point.minute % 10 == 0 for point in non_null_points), data)
        self.assertEqual(data["summary"], {"wifi_clients": 3})

    def test_access_tech_chart_keeps_sparse_range_buckets(self):
        metric = self._create_object_metric(
            name="access technology",
            key="signal",
            field_name="access_tech",
            configuration="access_tech",
            extra_tags={"ifname": "wwan0"},
        )
        range_start = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=7, second=0, microsecond=0)
        )
        metric.write(4, time=range_start + timedelta(minutes=1))
        metric.write(4, time=range_start + timedelta(minutes=11))
        chart = Chart(metric=metric, configuration="access_tech")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=(range_start + timedelta(minutes=60)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            timezone="UTC",
        )
        non_null_values = [value for value in data["traces"][0][1] if value is not None]
        self.assertEqual(non_null_values, [4, 4])
        self.assertGreaterEqual(len(data["x"]), 6, data)

    def test_access_tech_chart_aligns_with_other_charts(self):
        access = self._create_object_metric(
            name="access technology",
            key="signal",
            field_name="access_tech",
            configuration="access_tech",
            extra_tags={"ifname": "wwan0"},
        )
        disk = self._create_object_metric(
            name="disk", configuration="disk", content_object=access.content_object
        )
        end = now().replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 10 + 10)
        for hours in (20, 10, 1):
            timestamp = end - timedelta(hours=hours)
            access.write(4, time=timestamp, check=False)
            disk.write(20.0, time=timestamp, check=False)
        access_chart = self._create_chart(
            metric=access, test_data=False, configuration="access_tech"
        )
        disk_chart = self._create_chart(
            metric=disk, test_data=False, configuration="disk"
        )
        cases = (
            {},
            {
                "start_date": (end - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
                "end_date": end.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        with freeze_time(now()):
            for dates in cases:
                with self.subTest(dates=dates):
                    access_data = self._read_chart(
                        access_chart, time="1d", timezone="UTC", **dates
                    )
                    disk_data = self._read_chart(
                        disk_chart, time="1d", timezone="UTC", **dates
                    )
                    self.assertEqual(access_data["x"], disk_data["x"])
                    self.assertEqual(
                        len(access_data["traces"][0][1]), len(disk_data["x"])
                    )
                    self.assertEqual(
                        [
                            value
                            for value in access_data["traces"][0][1]
                            if value is not None
                        ],
                        [4, 4, 4],
                    )

    def test_ping_uptime_chart_zoom_range_uses_request_timezone(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        request_day = (now() - timedelta(days=1)).astimezone(timezone.utc).date()
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=datetime(
                request_day.year,
                request_day.month,
                request_day.day,
                4,
                40,
                tzinfo=timezone.utc,
            ),
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=f"{request_day:%Y-%m-%d} 10:00:00",
            end_date=f"{request_day:%Y-%m-%d} 11:00:00",
            timezone="Asia/Kolkata",
        )
        self.assertIn("x", data)
        self.assertTrue(data["traces"], data)
        self.assertEqual(data["traces"][0][0], "uptime")
        self.assertIn(100.0, data["traces"][0][1])
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_ping_uptime_chart_daily_window_uses_request_timezone(self):
        """Daily buckets should align to the request timezone midnight."""
        metric = self._create_object_metric(name="ping", configuration="ping")
        india_timezone = timezone(timedelta(hours=5, minutes=30))
        write_day = (now() - timedelta(days=2)).astimezone(timezone.utc).date()
        write_time = datetime(
            write_day.year,
            write_day.month,
            write_day.day,
            20,
            0,
            tzinfo=timezone.utc,
        )
        local_midnight = write_time.astimezone(india_timezone).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        window_start = local_midnight - timedelta(days=1)
        window_end = local_midnight + timedelta(
            days=1, hours=23, minutes=59, seconds=59
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=write_time,
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="30d",
            start_date=window_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=window_end.strftime("%Y-%m-%d %H:%M:%S"),
            timezone="Asia/Kolkata",
        )
        self.assertIn("x", data)
        self.assertTrue(data["traces"], data)
        non_null_points = [
            timestamp
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]
        self.assertEqual(
            non_null_points,
            [local_midnight.strftime("%Y-%m-%d %H:%M")],
        )

    def test_delete_metric_data_and_delete_series_round_trip(self):
        general_metric = self._create_general_metric(name="delete-general")
        object_metric = self._create_object_metric(name="delete-object")
        short_metric = self._create_general_metric(name="delete-short")
        self._write_metric(general_metric, 100, check=False)
        self._write_metric(object_metric, 50, check=False)
        self._write_metric(short_metric, 75, check=False, retention_policy=SHORT_RP)
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(self._read_metric(object_metric)[0]["value"], 50)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"], 75
        )
        timeseries_db.delete_series(key=object_metric.key, tags=object_metric.tags)
        self.assertEqual(self._read_metric(object_metric), [])
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"], 75
        )
        timeseries_db.delete_metric_data(key=general_metric.key)
        self.assertEqual(self._read_metric(general_metric), [])
        timeseries_db.delete_metric_data(key=short_metric.key)
        self.assertEqual(self._read_metric(short_metric, retention_policy=SHORT_RP), [])

    def test_delete_metric_data_at_timestamp_preserves_neighboring_point(self):
        metric = self._create_general_metric(name="delete-neighboring-point")
        timestamp = datetime(2026, 8, 19, 10, 30, tzinfo=timezone.utc)
        self._write_metric(metric, 100, time=timestamp, check=False)
        self._write_metric(
            metric,
            200,
            time=timestamp + timedelta(microseconds=1),
            check=False,
        )
        timeseries_db.delete_metric_data(key=metric.key, timestamp=timestamp)
        points = self._read_metric(metric)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["value"], 200)

    def test_delete_metric_data_without_filters_clears_default_and_short_buckets(self):
        general_metric = self._create_general_metric(name="delete-all-general")
        short_metric = self._create_general_metric(name="delete-all-short")
        self._write_metric(general_metric, 100, check=False)
        self._write_metric(short_metric, 75, check=False, retention_policy=SHORT_RP)
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"], 75
        )
        timeseries_db.delete_metric_data()
        self.assertEqual(self._read_metric(general_metric), [])
        self.assertEqual(self._read_metric(short_metric, retention_policy=SHORT_RP), [])

    def test_retention_policy_utilities_match_current_backend_behavior(self):
        manage_default_retention_policy()
        manage_short_retention_policy()
        policies = timeseries_db.get_list_retention_policies()
        self.assertEqual(len(policies), 2)
        self.assertEqual(policies[0]["name"], DEFAULT_RP)
        self.assertEqual(policies[0]["default"], True)
        self.assertEqual(policies[1]["name"], SHORT_RP)
        self.assertEqual(policies[1]["default"], False)

    @patch.object(timeseries_db, "_write_api")
    @capture_stderr()
    def test_write_failure_raises_timeseries_exception(self, mock_write_api):
        mock_write_api.write.side_effect = RuntimeError("write failed")
        with self.assertRaises(TimeseriesWriteException):
            timeseries_db.write("test_write", {"value": 1})


@tag("timeseries_client", "influxdb2")
class TestInfluxDb2CheckIntegration(
    InfluxDb2IntegrationMixin,
    RequireTimeseriesBackendMixin,
    AutoWifiClientCheck,
    AutoDataCollectedCheck,
    TestDeviceMonitoringMixin,
    TransactionTestCase,
):
    _WIFI_CLIENTS = check_settings.CHECK_CLASSES[3][0]
    _DATA_COLLECTED = check_settings.CHECK_CLASSES[4][0]
    expected_backend = "influxdb2"

    def _create_device(self, monitoring_status="ok", *args, **kwargs):
        device = super()._create_device(*args, **kwargs)
        device.monitoring.status = monitoring_status
        device.monitoring.save()
        return device

    def test_wifi_clients_check_round_trip(self):
        device = self._create_device()
        device_data = DeviceData(pk=device.pk)
        device_data.data = {"interfaces": []}
        sample_data = self._data()
        sample_data.pop("resources")
        device_data.writer.write(sample_data, current=False)
        raw_metric = Metric.objects.filter(
            key="wifi_clients", object_id=device.pk
        ).first()
        self.assertIsNotNone(
            raw_metric,
            list(
                Metric.objects.filter(object_id=device.pk).values_list("key", flat=True)
            ),
        )
        self.assertGreaterEqual(len(self._read_metric(raw_metric, limit=None)), 1)
        check = Check.objects.get(
            name="WiFi Clients",
            check_type=self._WIFI_CLIENTS,
            content_type=ContentType.objects.get_for_model(Device),
            object_id=device.pk,
        )
        result = check.perform_check()
        self.assertEqual(result, {"wifi_clients_min": 3, "wifi_clients_max": 3})
        for key in ("wifi_clients_min", "wifi_clients_max"):
            metric = Metric.objects.get(key=key, object_id=device_data.id)
            points = self._read_metric(metric, limit=None)
            self.assertEqual(len(points), 1)
            self.assertEqual(points[0]["clients"], 3)

    def test_data_collected_check_round_trip(self):
        device = self._create_device()
        device_data = DeviceData(pk=device.pk)
        device_data.data = {"interfaces": []}
        sample_data = self._data()
        sample_data.pop("resources")
        device_data.writer.write(sample_data, current=False)
        cache.clear()
        self.assertGreater(len(DeviceData(pk=device.pk).data["interfaces"]), 0)
        passive_metric = device.monitoring.related_metrics.exclude(
            configuration__in=device.monitoring.get_active_metrics()
        ).first()
        self.assertIsNotNone(
            passive_metric,
            list(
                device.monitoring.related_metrics.values_list(
                    "configuration",
                    "key",
                )
            ),
        )
        self.assertGreaterEqual(len(self._read_metric(passive_metric, limit=None)), 1)
        check = Check.objects.create(
            name="Data Collected",
            check_type=self._DATA_COLLECTED,
            content_type=ContentType.objects.get_for_model(Device),
            object_id=device.pk,
        )
        result = check.perform_check()
        self.assertEqual(result, {"data_collected": 1})
        metric = Metric.objects.get(key="data_collected", object_id=device_data.id)
        points = self._read_metric(metric, retention_policy=SHORT_RP)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["data_collected"], 1)
