import math
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from celery.exceptions import Retry
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase, tag
from django.utils.timezone import make_aware, now
from freezegun import freeze_time
from influxdb import InfluxDBClient
from influxdb.exceptions import InfluxDBClientError, InfluxDBServerError
from pytz import timezone as tz
from swapper import load_model

from openwisp_monitoring.device.settings import (
    DEFAULT_RETENTION_POLICY,
    SHORT_RETENTION_POLICY,
)
from openwisp_monitoring.device.utils import (
    DEFAULT_RP,
    SHORT_RP,
    manage_default_retention_policy,
    manage_short_retention_policy,
)
from openwisp_monitoring.monitoring.tests import TestMonitoringMixin
from openwisp_monitoring.settings import MONITORING_TIMESERIES_RETRY_OPTIONS
from openwisp_utils.tests import capture_stderr

from ...exceptions import TimeseriesWriteException
from .. import get_timeseries_database, timeseries_db

Chart = load_model("monitoring", "Chart")
Notification = load_model("openwisp_notifications", "Notification")


@tag("timeseries_client")
class TestDatabaseClient(TestMonitoringMixin, TestCase):
    def test_timeseries_database_setting_is_required(self):
        with self.settings(TIMESERIES_DATABASE=None):
            with self.assertRaisesRegex(
                ImproperlyConfigured,
                "TIMESERIES_DATABASE must be configured.",
            ):
                get_timeseries_database()

    def test_forbidden_queries(self):
        queries = [
            "DROP DATABASE openwisp2",
            "DROP MEASUREMENT test_metric",
            "CREATE DATABASE test",
            "DELETE MEASUREMENT test_metric",
            "ALTER RETENTION POLICY policy",
            "SELECT * INTO metric2 FROM test_metric",
        ]
        for q in queries:
            try:
                timeseries_db.validate_query(q)
            except ValidationError as e:
                self.assertIn("configuration", e.message_dict)
            else:
                self.fail("ValidationError not raised")

    def test_get_custom_query(self):
        c = self._create_chart(test_data=None)
        custom_q = c._default_query.replace("{field_name}", "{fields}")
        q = c.get_query(query=custom_q, fields=["SUM(*)"])
        self.assertIn("SELECT SUM(*) FROM", q)

    def test_is_aggregate_bug(self):
        m = self._create_object_metric(name="summary_avg")
        c = Chart(metric=m, configuration="dummy")
        self.assertFalse(timeseries_db._is_aggregate(c.query))

    def test_is_aggregate_fields_function(self):
        m = self._create_object_metric(name="is_aggregate_func")
        c = Chart(metric=m, configuration="uptime")
        self.assertTrue(timeseries_db._is_aggregate(c.query))

    def test_get_query_fields_function(self):
        c = self._create_chart(test_data=None, configuration="histogram")
        q = c.get_query(fields=["ssh", "http2", "apple-music"])
        expected = (
            'SELECT SUM("ssh") / 1 AS ssh, '
            'SUM("http2") / 1 AS http2, '
            'SUM("apple-music") / 1 AS apple_music FROM'
        )
        self.assertIn(expected, q)

    def test_default_query(self):
        c = self._create_chart(test_data=False)
        q = (
            "SELECT {field_name} FROM {key} WHERE time >= '{time}' {end_date} AND "
            "content_type = '{content_type}' AND object_id = '{object_id}'"
        )
        self.assertEqual(c.query, q)

    def test_write(self):
        timeseries_db.write("test_write", dict(value=2), database=self.TEST_DB)
        measurement = list(
            timeseries_db.query(
                "select * from test_write", database=self.TEST_DB
            ).get_points()
        )[0]
        self.assertEqual(measurement["value"], 2)

    def test_general_write(self):
        m = self._create_general_metric(name="Sync test")
        m.write(1)
        measurement = list(timeseries_db.query("select * from sync_test").get_points())[
            0
        ]
        self.assertEqual(measurement["value"], 1)

    def test_object_write(self):
        om = self._create_object_metric()
        om.write(3)
        content_type = ".".join(om.content_type.natural_key())
        q = (
            f"select * from test_metric WHERE object_id = '{om.object_id}'"
            f" AND content_type = '{content_type}'"
        )
        measurement = timeseries_db.get_list_query(q)[0]
        self.assertEqual(measurement["value"], 3)

    def test_general_same_key_different_fields(self):
        down = self._create_general_metric(
            name="traffic (download)", key="traffic", field_name="download"
        )
        down.write(200)
        up = self._create_general_metric(
            name="traffic (upload)", key="traffic", field_name="upload"
        )
        up.write(100)
        measurement = list(
            timeseries_db.query("select download from traffic").get_points()
        )[0]
        self.assertEqual(measurement["download"], 200)
        measurement = list(
            timeseries_db.query("select upload from traffic").get_points()
        )[0]
        self.assertEqual(measurement["upload"], 100)

    def test_object_same_key_different_fields(self):
        user = self._create_user()
        user_down = self._create_object_metric(
            name="traffic (download)",
            key="traffic",
            field_name="download",
            content_object=user,
        )
        user_down.write(200)
        user_up = self._create_object_metric(
            name="traffic (upload)",
            key="traffic",
            field_name="upload",
            content_object=user,
        )
        user_up.write(100)
        content_type = ".".join(user_down.content_type.natural_key())
        q = (
            f"select download from traffic WHERE object_id = '{user_down.object_id}'"
            f" AND content_type = '{content_type}'"
        )
        measurement = timeseries_db.get_list_query(q)[0]
        self.assertEqual(measurement["download"], 200)
        q = (
            f"select upload from traffic WHERE object_id = '{user_up.object_id}'"
            f" AND content_type = '{content_type}'"
        )
        measurement = timeseries_db.get_list_query(q)[0]
        self.assertEqual(measurement["upload"], 100)

    def test_delete_metric_data(self):
        m = self._create_general_metric(name="test_metric")
        m.write(100)
        self.assertEqual(m.read()[0]["value"], 100)
        timeseries_db.delete_metric_data(key=m.key)
        self.assertEqual(m.read(), [])
        om = self._create_object_metric(name="dummy")
        om.write(50)
        m.write(100)
        self.assertEqual(m.read()[0]["value"], 100)
        self.assertEqual(om.read()[0]["value"], 50)
        timeseries_db.delete_metric_data()
        self.assertEqual(m.read(), [])
        self.assertEqual(om.read(), [])

    def test_get_query_1d(self):
        c = self._create_chart(test_data=None, configuration="uptime")
        q = c.get_query(time="1d")
        last24 = now() - timedelta(days=1)
        self.assertIn(str(last24)[0:14], q)
        self.assertIn("group by time(10m)", q.lower())

    def test_get_query_30d(self):
        c = self._create_chart(test_data=None, configuration="uptime")
        q = c.get_query(time="30d")
        last30d = now() - timedelta(days=30)
        self.assertIn(str(last30d)[0:10], q)
        self.assertIn("group by time(24h)", q.lower())

    def test_group_by_tags(self):
        self.assertEqual(
            timeseries_db._group_by(
                "SELECT COUNT(item) FROM measurement GROUP BY time(1d)",
                time="30d",
                chart_type="stackedbar+lines",
                group_map={"30d": "30d"},
                strip=False,
            ),
            "SELECT COUNT(item) FROM measurement GROUP BY time(30d)",
        )
        self.assertEqual(
            timeseries_db._group_by(
                "SELECT COUNT(item) FROM measurement GROUP BY time(1d)",
                time="30d",
                chart_type="stackedbar+lines",
                group_map={"30d": "30d"},
                strip=True,
            ),
            "SELECT COUNT(item) FROM measurement ",
        )
        self.assertEqual(
            timeseries_db._group_by(
                "SELECT COUNT(item) FROM measurement GROUP BY time(1d), tag",
                time="30d",
                chart_type="stackedbar+lines",
                group_map={"30d": "30d"},
                strip=False,
            ),
            "SELECT COUNT(item) FROM measurement GROUP BY time(30d), tag",
        )
        self.assertEqual(
            timeseries_db._group_by(
                "SELECT COUNT(item) FROM measurement GROUP BY time(1d), tag",
                time="30d",
                chart_type="stackedbar+lines",
                group_map={"30d": "30d"},
                strip=True,
            ),
            "SELECT COUNT(item) FROM measurement GROUP BY tag",
        )

    def test_retention_policy(self):
        manage_short_retention_policy()
        manage_default_retention_policy()
        rp = timeseries_db.get_list_retention_policies()
        self.assertEqual(len(rp), 2)
        self.assertEqual(rp[0]["name"], DEFAULT_RP)
        self.assertEqual(rp[0]["default"], True)
        self.assertEqual(rp[0]["duration"], DEFAULT_RETENTION_POLICY)
        self.assertEqual(rp[1]["name"], SHORT_RP)
        self.assertEqual(rp[1]["default"], False)
        self.assertEqual(rp[1]["duration"], SHORT_RETENTION_POLICY)

    def test_query_set(self):
        c = self._create_chart(configuration="histogram")
        expected = (
            "SELECT {fields|SUM|/ 1} FROM {key} "
            "WHERE time >= '{time}' AND content_type = "
            "'{content_type}' AND object_id = '{object_id}'"
        )
        self.assertEqual(c.query, expected)
        self.assertEqual(
            "".join(timeseries_db.queries.default_chart_query[0:2]), c._default_query
        )
        c.metric.object_id = None
        self.assertEqual(timeseries_db.queries.default_chart_query[0], c._default_query)

    def test_read_order(self):
        m = self._create_general_metric(name="dummy")
        m.write(30)
        m.write(40, time=now() - timedelta(days=2))
        with self.subTest("Test ascending read order"):
            metric_data = m.read(limit=2, order="time")
            self.assertEqual(metric_data[0]["value"], 40)
            self.assertEqual(metric_data[1]["value"], 30)
        with self.subTest("Test descending read order"):
            metric_data = m.read(limit=2, order="-time")
            self.assertEqual(metric_data[0]["value"], 30)
            self.assertEqual(metric_data[1]["value"], 40)
        with self.subTest("Test invalid read order"):
            with self.assertRaises(timeseries_db.client_error) as e:
                metric_data = m.read(limit=2, order="invalid")
                self.assertIn('Invalid order "invalid" passed.', str(e))

    def test_read_with_rp(self):
        self._create_admin()
        manage_short_retention_policy()
        with self.subTest(
            "Test metric write on short retention_policy immediate alert"
        ):
            m = self._create_general_metric(name="dummy")
            self._create_alert_settings(
                metric=m, custom_operator="<", custom_threshold=1, custom_tolerance=0
            )
            m.write(0, retention_policy=SHORT_RP)
            self.assertEqual(m.read(retention_policy=SHORT_RP)[0][m.field_name], 0)
            m.refresh_from_db()
            self.assertEqual(m.is_healthy, False)
            self.assertEqual(m.is_healthy_tolerant, False)
            self.assertEqual(Notification.objects.count(), 1)
        with self.subTest(
            "Test metric write on short retention_policy with deferred alert"
        ):
            m2 = self._create_general_metric(name="dummy2")
            self._create_alert_settings(
                metric=m2, custom_operator="<", custom_threshold=1, custom_tolerance=1
            )
            m.write(0, retention_policy=SHORT_RP, time=now() - timedelta(minutes=2))
            self.assertEqual(m.read(retention_policy=SHORT_RP)[0][m.field_name], 0)
            m.refresh_from_db()
            self.assertEqual(m.is_healthy, False)
            self.assertEqual(m.is_healthy_tolerant, False)
            self.assertEqual(Notification.objects.count(), 1)

    def test_metric_write_microseconds_precision(self):
        m = self._create_object_metric(
            name="wlan0", key="wlan0", configuration="clients"
        )
        m.write(
            "00:14:5c:00:00:00",
            time=make_aware(datetime(2020, 7, 31, 22, 5, 47, 235142)),
        )
        m.write(
            "00:23:4a:00:00:00",
            time=make_aware(datetime(2020, 7, 31, 22, 5, 47, 235152)),
        )
        self.assertEqual(len(m.read()), 2)

    @patch.object(
        InfluxDBClient, "write", side_effect=InfluxDBServerError("Server error")
    )
    @capture_stderr()
    def test_write_retry(self, mock_write):
        with self.assertRaises(TimeseriesWriteException):
            timeseries_db.write("test_write", {"value": 1})
        m = self._create_general_metric(name="Test metric")
        with self.assertRaises(Retry):
            m.write(1)

    @patch.object(
        InfluxDBClient,
        "write",
        side_effect=InfluxDBClientError(
            content='{"error":"partial write: points beyond retention policy dropped=1"}',
            code=400,
        ),
    )
    @capture_stderr()
    def test_write_skip_retry_for_retention_policy(self, mock_write):
        try:
            timeseries_db.write("test_write", {"value": 1})
        except TimeseriesWriteException:
            self.fail(
                "TimeseriesWriteException should not be raised when data "
                "points crosses retention policy"
            )
        m = self._create_general_metric(name="Test metric")
        try:
            m.write(1)
        except Retry:
            self.fail(
                "Writing metric should not be retried when data "
                "points crosses retention policy"
            )

    def test_write_retries_on_memory_field_type_conflict(self):
        side_effects = [
            InfluxDBClientError(
                content=(
                    '{"error":"partial write: field type conflict: input field '
                    '\\"buffered_memory\\" on measurement \\"memory\\" is type '
                    'integer, already exists as type float dropped=1"}'
                ),
                code=400,
            ),
            InfluxDBClientError(
                content=(
                    '{"error":"partial write: field type conflict: input field '
                    '\\"total_memory\\" on measurement \\"memory\\" is type '
                    'integer, already exists as type float dropped=1"}'
                ),
                code=400,
            ),
            True,
        ]
        with patch.object(
            InfluxDBClient, "write", side_effect=side_effects
        ) as mock_write:
            timeseries_db.write(
                "memory",
                {
                    "total_memory": 4000,
                    "buffered_memory": 1000,
                    "percent_used": 25.0,
                },
            )
        self.assertEqual(mock_write.call_count, 3)
        final_lines = mock_write.call_args.kwargs["data"]
        self.assertIn("buffered_memory=1000.0", final_lines[0])
        self.assertIn("total_memory=4000.0", final_lines[0])

    def test_write_retries_on_disk_float_to_int_conflict(self):
        side_effects = [
            InfluxDBClientError(
                content=(
                    '{"error":"partial write: field type conflict: input field '
                    '\\"used_disk\\" on measurement \\"disk\\" is type '
                    'float, already exists as type integer dropped=1"}'
                ),
                code=400,
            ),
            True,
        ]
        with patch.object(
            InfluxDBClient, "write", side_effect=side_effects
        ) as mock_write:
            timeseries_db.write("disk", {"used_disk": 100.0})
        self.assertEqual(mock_write.call_count, 2)
        final_lines = mock_write.call_args.kwargs["data"]
        self.assertIn("used_disk=100i", final_lines[0])

    @capture_stderr()
    def test_write_stops_retrying_after_field_already_coerced(self):
        err = InfluxDBClientError(
            content=(
                '{"error":"partial write: field type conflict: input field '
                '\\"used_disk\\" on measurement \\"disk\\" is type '
                'integer, already exists as type float dropped=1"}'
            ),
            code=400,
        )
        with patch.object(InfluxDBClient, "write", side_effect=err) as mock_write:
            timeseries_db.write("disk", {"used_disk": 100})
        self.assertEqual(mock_write.call_count, 2)

    def test_extract_field_type_conflicts_formats(self):
        bytes_err = SimpleNamespace(
            content=(
                b'{"error":"partial write: field type conflict: input field '
                b'\\"used_disk\\" on measurement \\"disk\\" is type '
                b'integer, already exists as type float dropped=1"}'
            )
        )
        malformed_json_err = SimpleNamespace(
            content=(
                '{invalid json field type conflict: input field "used_disk" '
                'on measurement "disk" is type integer, already exists as type float'
            )
        )
        plain_str_err = Exception(
            'field type conflict: input field \\"used_disk\\" on measurement '
            '\\"disk\\" is type integer, already exists as type float'
        )
        expected = {("disk", "used_disk"): "float"}
        for err in (bytes_err, malformed_json_err, plain_str_err):
            self.assertEqual(
                timeseries_db._extract_field_type_conflicts(err), expected
            )

    def test_coerce_field_value_and_points_edge_cases(self):
        self.assertIs(timeseries_db._coerce_field_value(True, "float"), True)
        self.assertTrue(
            math.isnan(timeseries_db._coerce_field_value(float("nan"), "integer"))
        )
        self.assertEqual(timeseries_db._coerce_field_value("ok", "integer"), "ok")
        conflicts = {("disk", "used_disk"): "integer"}
        points = [
            {"measurement": "disk", "fields": None},
            {"measurement": "disk", "fields": {"other": 1}},
            {
                "measurement": "disk",
                "fields": {"used_disk": 100.0, "flag": True, "label": "ok"},
            },
        ]
        coerced_fields = set()
        coerced = timeseries_db._coerce_conflicting_points(
            points, conflicts, coerced_fields
        )
        self.assertIsNotNone(coerced)
        self.assertIsNone(coerced[0]["fields"])
        self.assertEqual(coerced[1]["fields"], {"other": 1})
        self.assertEqual(type(coerced[2]["fields"]["used_disk"]), int)
        self.assertEqual(coerced[2]["fields"]["used_disk"], 100)
        self.assertIs(coerced[2]["fields"]["flag"], True)
        self.assertIsNone(
            timeseries_db._coerce_conflicting_points(
                [{"measurement": "disk", "fields": {"flag": True}}],
                {("disk", "flag"): "float"},
                set(),
            )
        )

    def test_batch_write_retries_with_non_conflicting_and_bool_fields(self):
        err = InfluxDBClientError(
            content=(
                '{"error":"partial write: field type conflict: input field '
                '\\"used_disk\\" on measurement \\"disk\\" is type '
                'float, already exists as type integer dropped=1"}'
            ),
            code=400,
        )
        with patch.object(
            InfluxDBClient, "write", side_effect=[err, True]
        ) as mock_write:
            timeseries_db.batch_write(
                [
                    {"name": "disk", "values": {"other": 1}},
                    {"name": "disk", "values": {"used_disk": 100.0, "flag": True}},
                ]
            )
        self.assertEqual(mock_write.call_count, 2)
        final_lines = mock_write.call_args.kwargs["data"]
        self.assertEqual(len(final_lines), 2)
        self.assertIn("other=1i", final_lines[0])
        self.assertIn("used_disk=100i", final_lines[1])
        self.assertRegex(final_lines[1], r"flag=(?:True|true|t)\b")

    @patch.object(
        InfluxDBClient, "write", side_effect=InfluxDBServerError("Server error")
    )
    @capture_stderr()
    def test_timeseries_write_params(self, mock_write):
        with freeze_time("Jan 14th, 2020") as frozen_datetime:
            m = self._create_general_metric(name="Test metric")
            with self.assertRaises(Retry) as e:
                m.write(1)
            frozen_datetime.tick(delta=timedelta(minutes=10))
            self.assertEqual(
                now(), datetime(2020, 1, 14, tzinfo=tz("UTC")) + timedelta(minutes=10)
            )
            task_signature = e.exception.sig
            with patch.object(timeseries_db, "write") as mock_write:
                self._retry_task(task_signature)
            mock_write.assert_called_with(
                "test_metric",
                {"value": 1},
                database=None,
                retention_policy=None,
                tags={},
                # this should be the original time at the moment of first failure
                timestamp=datetime(2020, 1, 14, tzinfo=tz("UTC")).isoformat(),
                current=False,
            )

    def _retry_task(self, task_signature):
        task_kwargs = task_signature.kwargs
        task_signature.type.run(**task_kwargs)

    @patch.object(
        InfluxDBClient, "query", side_effect=InfluxDBServerError("Server error")
    )
    def test_retry_mechanism(self, mock_query):
        max_retries = MONITORING_TIMESERIES_RETRY_OPTIONS.get("max_retries")
        with patch("logging.Logger.info") as mocked_logger:
            try:
                self.test_get_query_fields_function()
            except Exception:
                pass
            self.assertEqual(mocked_logger.call_count, max_retries)
            mocked_logger.assert_called_with(
                'Error while executing method "query":\nServer error\nAttempt '
                f"{max_retries} out of {max_retries}.\n"
            )


class TestDatabaseClientUdp(TestMonitoringMixin, TestCase):
    def test_exceed_udp_packet_limit(self):
        # When using UDP to write data to InfluxDB, writing
        # huge data that exceeds UDP packet limit should not raise
        # an error. Instead, the client should fallback to the
        # TCP connection.
        timeseries_db.write(
            "test_udp_write", dict(value="O" * 66000), database=self.TEST_DB
        )
        measurement = list(
            timeseries_db.query(
                "select * from test_udp_write", database=self.TEST_DB
            ).get_points()
        )
        self.assertEqual(len(measurement), 1)
