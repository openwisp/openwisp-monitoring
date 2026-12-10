from unittest.mock import patch

from django.apps import apps
from django.test import TestCase, tag
from requests.exceptions import ConnectionError

from openwisp_monitoring.db import timeseries_db
from openwisp_monitoring.db.exceptions import TimeseriesWriteException
from openwisp_monitoring.monitoring.apps import post_migrate_sync_timeseries
from openwisp_monitoring.monitoring.utils import sync_timeseries_database
from openwisp_monitoring.settings import MONITORING_TIMESERIES_RETRY_OPTIONS

from . import RequireTimeseriesBackendMixin


class TestDatabaseRetryMixin(RequireTimeseriesBackendMixin, TestCase):
    app = "monitoring"
    expected_backend = None

    def _assert_check_retry(self, mock, sleep_mock):
        max_retries = MONITORING_TIMESERIES_RETRY_OPTIONS.get("max_retries")
        delay = MONITORING_TIMESERIES_RETRY_OPTIONS.get("delay")
        with patch("logging.Logger.info") as mocked_logger:
            with self.assertRaises(ConnectionError):
                timeseries_db.create_database()
            self.assertEqual(mocked_logger.call_count, max_retries)
            mocked_logger.assert_called_with(
                'Error while executing method "create_database":'
                f"\n\nAttempt {max_retries} out of {max_retries}.\n"
            )
        self.assertEqual(mock.call_count, max_retries)
        self.assertEqual(sleep_mock.call_count, max_retries - 3)
        sleep_mock.assert_called_with(delay)


class TestSyncTimeseriesDatabase(TestCase):
    @patch.object(timeseries_db, "ensure_synced", side_effect=ConnectionError)
    def test_ensure_synced_for_write_wraps_sync_failure(self, mock_ensure_synced):
        with self.assertLogs("openwisp_monitoring.db.backends.base", level="WARNING"):
            with self.assertRaises(TimeseriesWriteException) as context:
                timeseries_db.ensure_synced_for_write()
        mock_ensure_synced.assert_called_once()
        self.assertIsInstance(context.exception.__cause__, ConnectionError)

    @patch("openwisp_monitoring.db.timeseries_db.create_database")
    @patch("openwisp_monitoring.device.utils.manage_default_retention_policy")
    @patch("openwisp_monitoring.device.utils.manage_short_retention_policy")
    def test_sync_timeseries_database_idempotent(
        self, mock_short_rp, mock_default_rp, mock_create_db
    ):
        with patch("openwisp_monitoring.monitoring.utils._TIMESERIES_SYNCED", False):
            sync_timeseries_database()
            self.assertEqual(mock_create_db.call_count, 1)
            self.assertEqual(mock_default_rp.call_count, 1)
            self.assertEqual(mock_short_rp.call_count, 1)

            # Subsequent call without force should be a no-op
            sync_timeseries_database()
            self.assertEqual(mock_create_db.call_count, 1)
            self.assertEqual(mock_default_rp.call_count, 1)
            self.assertEqual(mock_short_rp.call_count, 1)

            # Calling with force=True should re-run sync
            sync_timeseries_database(force=True)
            self.assertEqual(mock_create_db.call_count, 2)
            self.assertEqual(mock_default_rp.call_count, 2)
            self.assertEqual(mock_short_rp.call_count, 2)

    @patch("openwisp_monitoring.monitoring.utils.sync_timeseries_database")
    def test_post_migrate_signal_triggers_sync(self, mock_sync):
        monitoring_config = apps.get_app_config("monitoring")
        post_migrate_sync_timeseries(sender=monitoring_config)
        mock_sync.assert_called_once_with(force=True)

    @patch("openwisp_monitoring.monitoring.utils.sync_timeseries_database")
    def test_post_migrate_signal_handles_exception_gracefully(self, mock_sync):
        mock_sync.side_effect = Exception("TSDB unavailable")
        monitoring_config = apps.get_app_config("monitoring")
        with self.assertLogs(
            "openwisp_monitoring.monitoring.apps", level="WARNING"
        ) as log:
            post_migrate_sync_timeseries(sender=monitoring_config)
            self.assertIn(
                "Failed to synchronize time series database on post_migrate",
                log.output[0],
            )


@tag("influxdb1")
class TestDatabaseInfluxDb(TestDatabaseRetryMixin):
    expected_backend = "influxdb"

    @patch("openwisp_monitoring.utils.sleep")
    @patch("influxdb.InfluxDBClient.create_database", side_effect=ConnectionError())
    def test_check_retry(self, mock, sleep_mock):
        self._assert_check_retry(mock, sleep_mock)


@tag("influxdb2")
class TestDatabaseInfluxDb2(TestDatabaseRetryMixin):
    expected_backend = "influxdb2"

    @patch("openwisp_monitoring.utils.sleep")
    @patch(
        "openwisp_monitoring.db.backends.influxdb2.client.InfluxDBClient.buckets_api",
        side_effect=ConnectionError(),
    )
    def test_check_retry(self, mock, sleep_mock):
        self._assert_check_retry(mock, sleep_mock)


@tag("elasticsearch")
class TestDatabaseElasticsearch(TestDatabaseRetryMixin):
    expected_backend = "elasticsearch"

    @patch("openwisp_monitoring.utils.sleep")
    @patch(
        "openwisp_monitoring.db.backends.elasticsearch.client.DatabaseClient._ensure_data_stream_resources",
        side_effect=ConnectionError(),
    )
    def test_check_retry(self, mock, sleep_mock):
        self._assert_check_retry(mock, sleep_mock)
