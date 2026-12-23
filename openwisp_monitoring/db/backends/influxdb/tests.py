from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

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
from openwisp_monitoring.monitoring.tests import (
    RequireTimeseriesBackendMixin,
    TestMonitoringMixin,
)
from openwisp_monitoring.settings import MONITORING_TIMESERIES_RETRY_OPTIONS
from openwisp_utils.tests import capture_stderr

from ...exceptions import TimeseriesWriteException
from .. import get_timeseries_database, timeseries_db

Chart = load_model("monitoring", "Chart")
Notification = load_model("openwisp_notifications", "Notification")


@tag("timeseries_client", "influxdb1")
class TestDatabaseClient(RequireTimeseriesBackendMixin, TestMonitoringMixin, TestCase):
    expected_backend = "influxdb"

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

    def test_get_device_data_query(self):
        query = timeseries_db.get_device_data_query(
            SHORT_RP,
            "device_data",
            "device'id",
        )
        self.assertEqual(
            query,
            "SELECT data FROM short.device_data WHERE pk = 'device\\'id' "
            "ORDER BY time DESC LIMIT 1",
        )

    def test_read_escapes_string_literals(self):
        result = MagicMock()
        result.get_points.return_value = []
        with patch.object(timeseries_db, "query", return_value=result) as mocked_query:
            timeseries_db.read(
                "device_data",
                fields="data",
                tags={"hostname": "ap'01"},
                where=[("status", "=", "warn'ing")],
            )
        mocked_query.assert_called_once_with(
            "SELECT data FROM device_data WHERE status = 'warn\\'ing' "
            "AND hostname = 'ap\\'01'",
            precision="s",
        )

    def test_read_preserves_regex_literals(self):
        for operator in ("=~", "!~"):
            with self.subTest(operator=operator):
                with patch.object(timeseries_db, "ensure_synced"):
                    with patch.object(timeseries_db, "query") as mocked_query:
                        timeseries_db.read(
                            "device_data",
                            fields="data",
                            tags={},
                            where=[("status", operator, "/warn.*/")],
                        )
                mocked_query.assert_called_once_with(
                    f"SELECT data FROM device_data WHERE status {operator} /warn.*/",
                    precision="s",
                )

    def test_write(self):
        timeseries_db.write("test_write", dict(value=2), database=self.TEST_DB)
        measurement = list(
            timeseries_db.query(
                "select * from test_write", database=self.TEST_DB
            ).get_points()
        )[0]
        self.assertEqual(measurement["value"], 2)

    @patch.object(timeseries_db, "_write")
    def test_write_preserves_zero_timestamp(self, mocked_write):
        with self.subTest("write"):
            timeseries_db.write("test_write", {"value": 2}, timestamp=0)
            point = mocked_write.call_args[1]["points"][0]
            self.assertEqual(point["time"], 0)

        with self.subTest("batch_write"):
            mocked_write.reset_mock()
            timeseries_db.batch_write(
                [{"name": "test_write", "values": {"value": 2}, "timestamp": 0}]
            )
            point = mocked_write.call_args[1]["points"][0]
            self.assertEqual(point["time"], 0)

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

    def test_delete_metric_data_at_timestamp(self):
        m = self._create_general_metric(name="test_metric")
        first = now() - timedelta(days=2)
        second = now() - timedelta(days=1)
        m.write(100, time=first)
        m.write(200, time=second)
        self.assertEqual(
            sorted(point["value"] for point in m.read()),
            [100, 200],
        )
        timeseries_db.delete_metric_data(key=m.key, timestamp=second)
        self.assertEqual([point["value"] for point in m.read()], [100])

    def test_delete_metric_data_at_timestamp_with_tags(self):
        m = self._create_object_metric(name="dummy")
        timestamp = now() - timedelta(days=1)
        m.write(100, time=timestamp)
        self.assertEqual([point["value"] for point in m.read()], [100])
        timeseries_db.delete_metric_data(key=m.key, tags=m.tags, timestamp=timestamp)
        self.assertEqual(m.read(), [])

    def test_delete_metric_data_at_timestamp_escapes_tags(self):
        timestamp = make_aware(datetime(2026, 8, 19, 10, 30))
        tag_value = r"aa\'bb"
        expected_tag = "'{}'".format(
            tag_value.replace("\\", "\\\\").replace("'", "\\'")
        )
        self.assertEqual(expected_tag, r"'aa\\\'bb'")
        with patch.object(timeseries_db, "query") as mocked_query:
            timeseries_db.delete_metric_data(
                key="radius_acc",
                tags={"calling_station_id": tag_value},
                timestamp=timestamp,
            )
        self.assertEqual(
            mocked_query.call_args[0][0],
            'DELETE FROM "radius_acc" WHERE '
            f"time = '{timestamp.isoformat(sep='T', timespec='microseconds')}' "
            f'AND "calling_station_id" = {expected_tag}',
        )

    def test_delete_metric_data_formats_timestamp(self):
        cases = (
            (0, "0"),
            (1000, "1000"),
            ("2026-08-19T10:30:00", "'2026-08-19T10:30:00'"),
        )
        for timestamp, expected_time in cases:
            with self.subTest(timestamp=timestamp):
                with patch.object(timeseries_db, "query") as mocked_query:
                    timeseries_db.delete_metric_data(
                        key="radius_acc", timestamp=timestamp
                    )
                mocked_query.assert_called_once_with(
                    f'DELETE FROM "radius_acc" WHERE time = {expected_time}'
                )

    def test_delete_metric_data_escapes_identifiers(self):
        cases = (
            (
                "ordinary identifiers",
                "radius_acc",
                {"calling_station_id": "value"},
                'DELETE FROM "radius_acc" WHERE time = 0 '
                "AND \"calling_station_id\" = 'value'",
            ),
            (
                "quoted identifiers",
                'radius"acc',
                {'calling"station_id': "value"},
                r"""DELETE FROM "radius\"acc" WHERE time = 0 """
                r"""AND "calling\"station_id" = 'value'""",
            ),
            (
                "backslash identifiers",
                r"radius\acc",
                {r"calling\station_id": "value"},
                r"""DELETE FROM "radius\\acc" WHERE time = 0 """
                r"""AND "calling\\station_id" = 'value'""",
            ),
            ("missing measurement", None, None, "DELETE WHERE time = 0"),
        )
        for name, key, tags, expected_query in cases:
            with self.subTest(name=name):
                with patch.object(timeseries_db, "query") as mocked_query:
                    timeseries_db.delete_metric_data(key=key, tags=tags, timestamp=0)
                mocked_query.assert_called_once_with(expected_query)

    def test_delete_point_uses_query_retry_boundary(self):
        with patch.object(
            timeseries_db, "query", side_effect=RuntimeError("query failed")
        ) as mocked_query:
            with patch("openwisp_monitoring.utils.sleep"):
                with patch("openwisp_monitoring.utils.logger.info"):
                    with self.assertRaisesMessage(RuntimeError, "query failed"):
                        timeseries_db.delete_metric_data(key="radius_acc", timestamp=0)
        mocked_query.assert_called_once()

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
                'Error while executing method "_query":\nServer error\nAttempt '
                f"{max_retries} out of {max_retries}.\n"
            )

    def test_query_syncs_once_and_retries_query(self):
        with patch(
            "openwisp_monitoring.monitoring.utils.sync_timeseries_database",
            side_effect=RuntimeError("sync failed"),
        ) as mock_sync:
            with self.assertRaisesMessage(RuntimeError, "sync failed"):
                timeseries_db.query("SELECT value FROM test_measurement")
            mock_sync.assert_called_once_with()

        with patch(
            "openwisp_monitoring.monitoring.utils.sync_timeseries_database"
        ) as mock_sync:
            with patch.object(
                InfluxDBClient,
                "query",
                side_effect=InfluxDBServerError("query failed"),
            ) as mock_query:
                with patch("openwisp_monitoring.utils.sleep"):
                    with patch("logging.Logger.info"):
                        with self.assertRaisesMessage(
                            InfluxDBServerError, "query failed"
                        ):
                            timeseries_db.query("SELECT value FROM test_measurement")
            mock_sync.assert_called_once_with()
            self.assertEqual(
                mock_query.call_count,
                MONITORING_TIMESERIES_RETRY_OPTIONS["max_retries"],
            )


@tag("timeseries_client", "influxdb1")
class TestDatabaseClientUdp(
    RequireTimeseriesBackendMixin, TestMonitoringMixin, TestCase
):
    expected_backend = "influxdb"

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
