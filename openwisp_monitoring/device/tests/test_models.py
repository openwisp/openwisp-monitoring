import json
from copy import deepcopy
from unittest.mock import patch

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.test import TestCase, tag
from django.utils.timezone import now, timedelta
from freezegun import freeze_time
from swapper import load_model

from openwisp_controller.connection.tasks import update_config
from openwisp_controller.connection.tests.base import CreateConnectionsMixin
from openwisp_utils.tests import catch_signal

from ...db import timeseries_db
from ...monitoring import settings as monitoring_settings
from .. import settings as app_settings
from ..signals import health_status_changed
from ..tasks import (
    delete_wifi_clients_and_sessions,
    handle_disabled_organization,
    trigger_device_critical_checks,
    write_device_metrics,
)
from ..utils import get_device_cache_key
from . import (
    DeviceMonitoringTestCase,
    DeviceMonitoringTransactionTestcase,
    TestWifiClientSessionMixin,
)

DeviceMonitoring = load_model("device_monitoring", "DeviceMonitoring")
DeviceData = load_model("device_monitoring", "DeviceData")
WifiClient = load_model("device_monitoring", "WifiClient")
WifiSession = load_model("device_monitoring", "WifiSession")
Metric = load_model("monitoring", "Metric")


class MonitoringTestMixin(object):
    _sample_data = {
        "type": "DeviceMonitoring",
        "general": {
            "hostname": "10-BA-00-FF-E1-9B",
            "local_time": 1519645078,
            "uptime": 1519645078,
        },
        "resources": {
            "load": [10144, 15456, 6624],
            "memory": {
                "buffered": 3334144,
                "cached": 6774784,
                "free": 79429632,
                "shared": 102400,
                "total": 128430080,
            },
            "disk": [
                {
                    "used_bytes": 18792,
                    "available_bytes": 233984,
                    "filesystem": "/dev/root",
                    "mount_point": "/",
                    "used_percent": 7,
                    "size_bytes": 258016,
                }
            ],
            "swap": {"free": 0, "total": 0},
        },
        "interfaces": [
            {
                "name": "wlan0",
                "statistics": {
                    "collisions": 0,
                    "multicast": 0,
                    "rx_bytes": 0,
                    "rx_compressed": 0,
                    "rx_crc_errors": 0,
                    "rx_dropped": 0,
                    "rx_errors": 0,
                    "rx_fifo_errors": 0,
                    "rx_frame_errors": 0,
                    "rx_length_errors": 0,
                    "rx_missed_errors": 0,
                    "rx_over_errors": 0,
                    "rx_packets": 0,
                    "tx_aborted_errors": 0,
                    "tx_bytes": 864,
                    "tx_carrier_errors": 0,
                    "tx_compressed": 0,
                    "tx_dropped": 0,
                    "tx_errors": 0,
                    "tx_fifo_errors": 0,
                    "tx_heartbeat_errors": 0,
                    "tx_packets": 7,
                    "tx_window_errors": 0,
                },
                "wireless": {
                    "channel": 1,
                    "country": "US",
                    "mode": "access_point",
                    "tx_power": 6,
                    "frequency": 5180,
                    "mode": "access_point",
                    "noise": -103,
                    "signal": -56,
                    "ssid": "wifi-test",
                    "htmode": "HT20",
                    "clients": [
                        {
                            "aid": 1,
                            "assoc": True,
                            "auth": True,
                            "authorized": True,
                            "ht": True,
                            "mac": "44:D1:FA:4B:00:00",
                            "mfp": False,
                            "preauth": False,
                            "rrm": [0, 0, 0, 0, 0],
                            "signature": "test_signature",
                            "vht": True,
                            "wds": False,
                            "wmm": True,
                            "wps": False,
                        }
                    ],
                },
            },
            {
                "name": "wlan1",
                "statistics": {
                    "collisions": 0,
                    "multicast": 0,
                    "rx_bytes": 0,
                    "rx_compressed": 0,
                    "rx_crc_errors": 0,
                    "rx_dropped": 0,
                    "rx_errors": 0,
                    "rx_fifo_errors": 0,
                    "rx_frame_errors": 0,
                    "rx_length_errors": 0,
                    "rx_missed_errors": 0,
                    "rx_over_errors": 0,
                    "rx_packets": 0,
                    "tx_aborted_errors": 0,
                    "tx_bytes": 136840,
                    "tx_carrier_errors": 0,
                    "tx_compressed": 0,
                    "tx_dropped": 0,
                    "tx_errors": 0,
                    "tx_fifo_errors": 0,
                    "tx_heartbeat_errors": 0,
                    "tx_packets": 293,
                    "tx_window_errors": 0,
                },
                "wireless": {
                    "channel": 1,
                    "country": "US",
                    "frequency": 2412,
                    "mode": "access_point",
                    "noise": -95,
                    "ssid": "testnet",
                    "tx_power": 6,
                    "signal": -56,
                    "htmode": "VHT80",
                    "clients": [
                        {
                            "aid": 1,
                            "assoc": True,
                            "auth": True,
                            "authorized": True,
                            "ht": True,
                            "mac": "44:D1:FA:4B:00:01",
                            "mfp": False,
                            "preauth": False,
                            "rrm": [0, 0, 0, 0, 0],
                            "signature": "test_signature",
                            "vht": True,
                            "wds": False,
                            "wmm": True,
                            "wps": False,
                        }
                    ],
                },
                "addresses": [
                    {
                        "proto": "static",
                        "family": "ipv4",
                        "address": "192.168.1.1",
                        "mask": 8,
                    },
                    {
                        "proto": "dhcp",
                        "family": "ipv4",
                        "address": "10.0.0.4",
                        "mask": 24,
                    },
                    {
                        "proto": "static",
                        "family": "ipv6",
                        "address": "2001:3238:dfe1:ec63::fefb",
                        "mask": 12,
                    },
                    {
                        "proto": "dhcp",
                        "family": "ipv6",
                        "address": "fd46:9038:f983::1",
                        "mask": 22,
                    },
                ],
            },
        ],
        "dhcp_leases": [
            {
                "expiry": 1586943200,
                "mac": "f2:f1:3e:56:d2:77",
                "ip": "192.168.66.196",
                "client_name": "MyPhone1",
                "client_id": "01:20:f4:78:19:3b:38",
            },
            {
                "expiry": 1586943200,
                "mac": "f2:f1:3e:56:d2:77",
                "ip": "fe80::9683:c4ff:fe02:c2bf",
                "client_name": "MyPhone1",
                "client_id": "01:20:f4:78:19:3b:38",
            },
        ],
        "neighbors": [
            {
                "ip": "fe80::9683:c4ff:fe02:c2bf",
                "mac": "44:D1:FA:4B:00:02",
                "interface": "eth2",
                "state": "REACHABLE",
            },
            {
                "ip": "192.168.56.1",
                "mac": "44:D1:FA:4B:00:03",
                "interface": "br-mng",
                "state": "STALE",
            },
            {
                "ip": "192.168.56.2",
                "mac": "44:D1:FA:4B:00:04",
                "interface": "br-mng",
                "state": "STALE",
            },
        ],
    }

    def _create_device(self, **kwargs):
        if "organization" not in kwargs:
            kwargs["organization"] = self._create_org()
        return super()._create_device(**kwargs)

    def _create_device_data(self, **kwargs):
        d = self._create_device(**kwargs)
        return DeviceData(pk=d.pk)

    def _create_env(self, organization=None):
        if organization is None:
            d = self._create_device()
        else:
            d = self._create_device(organization=organization)
        dm = d.monitoring
        dm.update_status("ok")
        ping = self._create_object_metric(configuration="ping", content_object=d)
        self._create_alert_settings(
            metric=ping, custom_operator="<", custom_threshold=1, custom_tolerance=0
        )
        load = self._create_object_metric(name="load", content_object=d)
        self._create_alert_settings(
            metric=load, custom_operator=">", custom_threshold=90, custom_tolerance=0
        )
        process_count = self._create_object_metric(
            name="process_count", content_object=d
        )
        self._create_alert_settings(
            metric=process_count,
            custom_operator=">",
            custom_threshold=20,
            custom_tolerance=0,
        )
        return dm, ping, load, process_count


class TestDeviceData(MonitoringTestMixin, DeviceMonitoringTestCase):
    """Test openwisp_monitoring.device.models.DeviceData"""

    def test_clean_data_ok(self):
        dd = self._create_device_data()
        dd.data = {"type": "DeviceMonitoring", "interfaces": []}
        dd.validate_data()

    def test_clean_sample_data_ok(self):
        dd = self._create_device_data()
        dd.data = self._sample_data
        dd.validate_data()

    def test_clean_data_fail(self):
        dd = self._create_device_data()
        try:
            dd.data = {"type": "DeviceMonitoring", "interfaces": [{}]}
            dd.validate_data()
        except ValidationError as e:
            self.assertIn("Invalid data in", e.message)
            self.assertIn('"#/interfaces/0"', e.message)
        else:
            self.fail("ValidationError not raised")

    def test_validate_neighbors_data(self):
        dd = self._create_device_data()
        try:
            dd.data = deepcopy(self._sample_data)
            dd.data["neighbors"][0]["ip"] = "invalid"
            dd.validate_data()
        except ValidationError as e:
            self.assertIn("Invalid data in", e.message)
            self.assertIn("is not valid under any of the given schemas", e.message)
        else:
            self.fail("ValidationError not raised")

    def test_save_data(self):
        dd = self._create_device_data()
        dd.data = deepcopy(self._sample_data)
        dd.save_data()
        return dd

    def test_read_data(self):
        dd = self.test_save_data()
        dd = DeviceData(pk=dd.pk)
        self.assertEqual(dd.data, self._sample_data)

    def test_read_data_none(self):
        dd = self._create_device_data()
        self.assertEqual(dd.data, None)

    def test_json(self):
        dd = self._create_device_data()
        dd.data = self._sample_data
        try:
            json.loads(dd.json(indent=True))
        except Exception:
            self.fail("json method did not return valid JSON")

    def test_init(self):
        dd = DeviceData()
        self.assertIsNone(dd.data)
        dd = DeviceData(data=self._sample_data)
        self.assertEqual(dd.data, self._sample_data)

    def test_device_deleted(self):
        d = self._create_device()
        metric = self._create_object_metric(name="test", content_object=d)
        metric.full_clean()
        metric.save()
        d.delete(check_deactivated=False)
        try:
            metric.refresh_from_db()
        except ObjectDoesNotExist:
            pass
        else:
            self.fail("metric was not deleted")

    def test_device_data_time_stamp(self):
        dd = self.test_save_data()
        dd = DeviceData(pk=dd.pk)
        dd.data
        self.assertIsNotNone(dd.data_timestamp)

    def test_local_time_update(self):
        dd = deepcopy(self.test_save_data())
        dd = DeviceData(pk=dd.pk)
        data = dd.data_user_friendly
        self.assertNotEqual(
            data["general"]["local_time"], self._sample_data["general"]["local_time"]
        )

    def test_uptime_update(self):
        dd = deepcopy(self.test_save_data())
        dd = DeviceData(pk=dd.pk)
        data = dd.data_user_friendly
        self.assertNotEqual(
            data["general"]["uptime"], self._sample_data["general"]["uptime"]
        )

    def test_wireless_interface_htmode(self):
        dd = deepcopy(self.test_save_data())
        dd = DeviceData(pk=dd.pk)
        data = dd.data_user_friendly

        with self.subTest("Test wireless interfaces with HT & VHT htmode"):
            self.assertEqual(
                data["interfaces"][0]["wireless"]["htmode"], "WiFi 4 (802.11n): HT20"
            )
            self.assertEqual(
                data["interfaces"][1]["wireless"]["htmode"], "WiFi 5 (802.11ac): VHT80"
            )

        with self.subTest("Test wireless interfaces with HE & VHT htmode"):
            test_data = deepcopy(self._sample_data)
            test_data["interfaces"][0]["wireless"].update({"htmode": "HE40"})
            dd.data = test_data
            dd.save_data()
            data = dd.data_user_friendly
            self.assertEqual(
                data["interfaces"][0]["wireless"]["htmode"], "WiFi 6 (802.11ax): HE40"
            )
            self.assertEqual(
                data["interfaces"][1]["wireless"]["htmode"], "WiFi 5 (802.11ac): VHT80"
            )

        with self.subTest("Test wireless interfaces with NOHT & OTHER htmode"):
            test_data = deepcopy(self._sample_data)
            test_data["interfaces"][0]["wireless"].update({"htmode": "NOHT"})
            test_data["interfaces"][1]["wireless"].update({"htmode": "NEW_MODE"})
            dd.data = test_data
            dd.save_data()
            data = dd.data_user_friendly
            self.assertEqual(
                data["interfaces"][0]["wireless"]["htmode"], "Legacy Mode: NOHT"
            )
            self.assertEqual(
                data["interfaces"][1]["wireless"]["htmode"], "Other: NEW_MODE"
            )

    def test_bad_address_fail(self):
        dd = self._create_device_data()
        data = deepcopy(self._sample_data)
        data["interfaces"][1]["addresses"][0]["address"] = "123"
        try:
            dd.data = data
            dd.validate_data()
        except ValidationError as e:
            self.assertIn("Invalid data in", e.message)
            self.assertIn("is not valid under any of the given schemas", e.message)
        else:
            self.fail("ValidationError not raised")

    def test_bad_dhcp_lease_fail(self):
        dd = self._create_device_data()
        data = deepcopy(self._sample_data)
        data["dhcp_leases"][0]["ip"] = "123"
        try:
            dd.data = data
            dd.validate_data()
        except ValidationError as e:
            self.assertIn("Invalid data in", e.message)
            self.assertIn("is not valid under any of the given schemas", e.message)
        else:
            self.fail("ValidationError not raised")

    def test_cached_memory_optional(self):
        dd = self._create_device_data()
        data = deepcopy(self._sample_data)
        del data["resources"]["memory"]["cached"]
        dd.data = data
        dd.validate_data()

    @patch("openwisp_monitoring.device.settings.MAC_VENDOR_DETECTION", True)
    def test_mac_vendor_info(self):
        dd = self.test_save_data()
        dd = DeviceData(pk=dd.pk)
        vendor = "Shenzhen Yunlink Technology Co., Ltd"
        assert dd.data["interfaces"]
        assert dd.data["neighbors"]
        assert dd.data["dhcp_leases"]
        for interface in dd.data["interfaces"]:
            if "wireless" not in interface and "clients" not in interface["wireless"]:
                continue
            for client in interface["wireless"]["clients"]:
                self.assertIn("vendor", client)
                self.assertEqual(client["vendor"], vendor)
        for neighbor in dd.data["neighbors"]:
            self.assertIn("vendor", neighbor)
            self.assertEqual(neighbor["vendor"], vendor)
        for lease in dd.data["dhcp_leases"]:
            self.assertIn("vendor", lease)

    @patch("openwisp_monitoring.device.settings.MAC_VENDOR_DETECTION", True)
    def test_mac_vendor_info_empty(self):
        dd = self._create_device_data()
        dd.data = deepcopy(self._sample_data)
        dd.data["neighbors"] = [
            {"ip": "2001:db80::1", "interface": "eth2.1", "state": "FAILED"}
        ]
        dd.save_data()
        self.assertEqual(dd.data["neighbors"][0]["vendor"], "")

    def test_bad_disk_fail(self):
        dd = self._create_device_data()
        data = deepcopy(self._sample_data)
        with self.subTest("Incorrect type"):
            data["resources"]["disk"] = dict()
            try:
                dd.data = data
                dd.validate_data()
            except ValidationError as e:
                self.assertIn("Invalid data in", e.message)
                self.assertIn("{} is not of type 'array'", e.message)
            else:
                self.fail("ValidationError not raised")
        with self.subTest("Missing required fields"):
            data["resources"]["disk"] = [{"used_bytes": 18792}]
            try:
                dd.data = data
                dd.validate_data()
            except ValidationError as e:
                self.assertIn("Invalid data in", e.message)
                self.assertIn("'mount_point' is a required property", e.message)
            else:
                self.fail("ValidationError not raised")
        with self.subTest("Incorrect field type"):
            data = deepcopy(self._sample_data)
            data["resources"]["disk"][0]["used_bytes"] = 18792.12
            try:
                dd.data = data
                dd.validate_data()
            except ValidationError as e:
                self.assertIn("Invalid data in", e.message)
                self.assertIn("18792.12 is not of type 'integer'", e.message)
            else:
                self.fail("ValidationError not raised")

    def test_disk_size_bytes_zero(self):
        """Ensures buggy data doesn't crash the writer"""
        dd = self._create_device_data()
        data = deepcopy(self._sample_data)
        data["resources"]["disk"] = [
            {
                "used_bytes": 0,
                "available_bytes": 0,
                "filesystem": "/dev/root",
                "mount_point": "/",
                "used_percent": 100,
                "size_bytes": 0,
            }
        ]
        dd.writer.write(data)
        self.assertEqual(dd.data["resources"]["disk"][0]["used_percent"], 100)

    def test_resources_no_key(self):
        dd = self._create_device_data()
        with self.subTest("Test No Resources"):
            data = deepcopy(self._sample_data)
            del data["resources"]
            dd.data = data
            dd.validate_data()
        with self.subTest("Test No Load"):
            data = deepcopy(self._sample_data)
            del data["resources"]["load"]
            dd.data = data
            dd.validate_data()
        with self.subTest("Test No Memory"):
            data = deepcopy(self._sample_data)
            del data["resources"]["memory"]
            dd.data = data
            dd.validate_data()
        with self.subTest("Test No Disk"):
            data = deepcopy(self._sample_data)
            del data["resources"]["disk"]
            dd.data = data
            dd.validate_data()

    @patch("logging.Logger.warning")
    def test_trigger_device_critical_checks_task_resiliency(self, mock):
        dd = DeviceData(name="Test Device")
        trigger_device_critical_checks.delay(dd.pk)
        mock.assert_called_with(f"The device with uuid {dd.pk} has been deleted")

    def test_device_data_cache_set(self):
        dd = self.create_test_data(no_resources=True)
        cache_key = get_device_cache_key(dd, context="current-data")
        cache_data = cache.get(cache_key)[0]["data"]
        self.assertEqual(json.loads(cache_data), dd.data)
        with patch.object(timeseries_db, "query", side_effect=Exception):
            dd.refresh_from_db()
            self.assertEqual(json.loads(cache_data), dd.data)

    @patch("openwisp_controller.connection.tasks.logger.info")
    def test_can_be_updated(self, mocked_logger_info):
        device = self._create_device_config()
        device.monitoring.update_status("critical")
        update_config.delay(device.pk)
        mocked_logger_info.assert_called_once()

    @patch("openwisp_controller.connection.tasks.logger.info")
    def test_can_be_updated_unknown(self, mocked_logger_info):
        device = self._create_device_config()
        device.monitoring.update_status("unknown")
        update_config.delay(device.pk)
        mocked_logger_info.assert_called_once()

    def test_calculate_increment(self):
        dd = self._create_device_data()
        dd.writer._init_previous_data()
        result = dd.writer._calculate_increment("wlan0", "rx_bytes", 1234.56)
        self.assertEqual(result, 1234)


class TestDeviceMonitoring(
    CreateConnectionsMixin, MonitoringTestMixin, DeviceMonitoringTestCase
):
    """Test openwisp_monitoring.device.models.DeviceMonitoring"""

    def _assert_unknown(self, *metrics):
        for metric in metrics:
            metric.refresh_from_db()
            self.assertIsNone(
                metric.is_healthy,
                "Expected is_healthy to be None because the device status is unknown.",
            )
            self.assertIsNone(
                metric.is_healthy_tolerant,
                "Expected is_healthy_tolerant to be None because the device status is unknown.",
            )

    def test_unknown(self):
        device_monitoring, ping, load, process_count = self._create_env()
        device_monitoring.update_status("unknown")
        self._assert_unknown(ping, load, process_count)

    def test_disabling_critical_check(self):
        Check = load_model("check", "Check")
        dm, ping, load, process_count = self._create_env()
        ping_check_instance = Check.objects.create(
            name="Ping Check",
            check_type="ping",
            content_object=dm.device,
            params={},
        )
        ping.write(1)
        dm.update_status("ok")
        with catch_signal(health_status_changed) as handler:
            with self.captureOnCommitCallbacks(execute=True):
                ping_check_instance.is_active = False
                ping_check_instance.save()
        self.assertEqual(handler.call_count, 1)
        call_args = handler.call_args[1]
        self.assertEqual(call_args["instance"], dm)
        self.assertEqual(call_args["status"], "unknown")
        dm.refresh_from_db()
        self.assertEqual(dm.status, "unknown")
        self._assert_unknown(ping, load, process_count)
        with self.subTest(
            "Ensure status does not change on saving active critical check"
        ):
            ping_check_instance.is_active = True
            ping_check_instance.save()
            dm.refresh_from_db()
            self.assertEqual(dm.status, "unknown")

    def test_saving_non_critical_check(self):
        Check = load_model("check", "Check")
        dm, ping, load, process_count = self._create_env()
        # Ensure initial status is 'ok'
        dm.update_status("ok")
        # Created a non-critical check
        non_critical_check = Check.objects.create(
            name="Configuration Applied",
            check_type="non_critical",
            content_object=dm.device,
            params={},
        )
        with catch_signal(health_status_changed) as handler:
            non_critical_check.is_active = False
            non_critical_check.save()
        self.assertEqual(
            handler.call_count, 0, "Signal should not be fired for non-critical check"
        )
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")

    def test_deleting_critical_check(self):
        Check = load_model("check", "Check")
        dm, ping, load, process_m = self._create_env()
        ping_check_instance = Check.objects.create(
            name="Ping Check",
            check_type="ping",
            content_object=dm.device,
            params={},
        )
        ping.write(1)
        dm.update_status("ok")
        with catch_signal(health_status_changed) as handler:
            with self.captureOnCommitCallbacks(execute=True):
                ping_check_instance.delete()
        self.assertEqual(handler.call_count, 1)
        call_args = handler.call_args[1]
        self.assertEqual(call_args["instance"], dm)
        self.assertEqual(call_args["status"], "unknown")
        dm.refresh_from_db()
        self.assertEqual(dm.status, "unknown")
        self._assert_unknown(ping, load, process_m)

    def test_status_changed(self):
        dm, ping, load, process_count = self._create_env()
        # check signal
        with catch_signal(health_status_changed) as handler:
            with self.captureOnCommitCallbacks(execute=True):
                dm.update_status("problem")
        dm.refresh_from_db()
        self.assertEqual(dm.status, "problem")
        handler.assert_called_once_with(
            instance=dm,
            status="problem",
            sender=DeviceMonitoring,
            signal=health_status_changed,
        )

    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_ok_critical_ok(self, *args):
        dm, ping, load, process_count = self._create_env()
        self.assertEqual(dm.status, "ok")
        ping.check_threshold(0)
        self.assertEqual(dm.status, "critical")
        ping.check_threshold(1)
        self.assertEqual(dm.status, "ok")

    def test_ok_problem_ok(self):
        dm, ping, load, process_count = self._create_env()
        self.assertEqual(dm.status, "ok")
        load.check_threshold(100)
        self.assertEqual(dm.status, "problem")
        load.check_threshold(20)
        self.assertEqual(dm.status, "ok")

    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_ok_problem_critical_problem_ok(self, *args):
        dm, ping, load, process_count = self._create_env()
        self.assertEqual(dm.status, "ok")
        load.check_threshold(100)
        self.assertEqual(dm.status, "problem")
        ping.check_threshold(0)
        self.assertEqual(dm.status, "critical")
        ping.check_threshold(1)
        self.assertEqual(dm.status, "problem")
        load.check_threshold(80)
        self.assertEqual(dm.status, "ok")

    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_ok_critical_critical_critical_ok(
        self,
    ):
        dm, ping, load, process_count = self._create_env()
        self.assertEqual(dm.status, "ok")
        ping.check_threshold(0)
        self.assertEqual(dm.status, "critical")
        load.check_threshold(100)
        self.assertEqual(dm.status, "critical")
        load.check_threshold(80)
        self.assertEqual(dm.status, "critical")
        ping.check_threshold(1)
        self.assertEqual(dm.status, "ok")

    def test_ok_problem_problem_problem_ok(self):
        dm, ping, load, process_count = self._create_env()
        self.assertEqual(dm.status, "ok")
        load.check_threshold(100)
        self.assertEqual(dm.status, "problem")
        process_count.check_threshold(40)
        self.assertEqual(dm.status, "problem")
        process_count.check_threshold(10)
        self.assertEqual(dm.status, "problem")
        load.check_threshold(80)
        self.assertEqual(dm.status, "ok")

    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_management_ip_clear_device_offline(self, *args):
        dm, ping, load, process_count = self._create_env()
        dm.device.management_ip = "10.10.0.5"
        dm.device.save()
        self.assertEqual(dm.status, "ok")
        self.assertEqual(dm.device.management_ip, "10.10.0.5")
        ping.check_threshold(0)
        self.assertEqual(dm.status, "critical")
        self.assertEqual(dm.device.management_ip, "")

    @patch("openwisp_monitoring.device.settings.AUTO_CLEAR_MANAGEMENT_IP", False)
    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_management_ip_not_clear_device_online(self, *args):
        dm, ping, load, process_count = self._create_env()
        dm.device.management_ip = "10.10.0.5"
        dm.device.save()
        self.assertEqual(dm.status, "ok")
        self.assertEqual(dm.device.management_ip, "10.10.0.5")
        ping.check_threshold(0)
        self.assertEqual(dm.status, "critical")
        self.assertIsNotNone(dm.device.management_ip)

    def _set_env_unknown(self, load, process_count, ping, dm):
        dm.update_status("unknown")
        for metric in load, process_count, ping:
            metric.refresh_from_db()

    def test_unknown_ok(self):
        dm, ping, load, process_count = self._create_env()
        self._set_env_unknown(load, process_count, ping, dm)
        load.delete()
        process_count.delete()
        dm.refresh_from_db()
        self.assertEqual(dm.status, "unknown")
        ping.write(1)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")

    @patch.object(
        app_settings,
        "CRITICAL_DEVICE_METRICS",
        [{"key": "ping", "field_name": "reachable"}],
    )
    def test_unknown_critical(self, *args):
        dm, ping, load, process_count = self._create_env()
        self._set_env_unknown(load, process_count, ping, dm)
        load.delete()
        process_count.delete()
        dm.refresh_from_db()
        self.assertEqual(dm.status, "unknown")
        ping.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")

    def test_status_critical_all_critical_metrics_unhealthy(self):
        dm, ping, load, process_count = self._create_env()
        data_collected = self._create_object_metric(
            configuration="data_collected", content_object=dm.device
        )
        self._create_alert_settings(
            metric=data_collected,
            custom_operator="<",
            custom_threshold=1,
            custom_tolerance=0,
        )
        with freeze_time(now() - timedelta(minutes=5)):
            ping.write(1)
            data_collected.write(1)
            load.write(10)

        with freeze_time(now() - timedelta(minutes=1)):
            ping.write(1)
            data_collected.write(1)

        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")

        # Only one critical metric is unhealthy
        data_collected.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "problem")

        # Both critical metrics are unhealthy
        ping.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")

    def test_single_unhealthy_critical_metric_set_status_problem(self):
        """
        1 out of 2 unhealthy critical metrics sets the status to 'problem'

        If the threshold of a critical metric (ping) is exceeded, but the device is
        still sending data for monitoring metrics, its status should change to 'problem'
        instead of 'critical'.
        """
        time_now = now()
        dm, ping, load, process_count = self._create_env()
        self._set_env_unknown(load, process_count, ping, dm)
        with freeze_time(time_now - timedelta(minutes=5)):
            ping.write(1)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")
        load.write(60)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")
        ping.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "problem")

    def test_deleting_device_deletes_tsdb(self):
        dm1, ping1, _, _ = self._create_env()
        device2 = self._create_device(
            name="default.test.device2",
            mac_address="22:33:44:55:66:77",
            organization=dm1.device.organization,
        )
        dm2 = device2.monitoring
        dm2.update_status("ok")
        ping2 = self._create_object_metric(
            name="ping", key="ping", field_name="reachable", content_object=device2
        )
        ping1.write(0)
        ping2.write(0)
        self.assertNotEqual(self._read_metric(ping1), [])
        self.assertNotEqual(self._read_metric(ping2), [])
        dm1.device.delete(check_deactivated=False)
        # Only the metric related to the deleted device
        # is deleted
        self.assertEqual(self._read_metric(ping1, allow_empty=True), [])
        self.assertNotEqual(self._read_metric(ping2), [])

    def test_update_status_does_not_override_deactivated(self):
        device_monitoring, _, _, _ = self._create_env()
        device_monitoring.device.deactivate()

        with self.subTest("Critical status does not replace deactivated"):
            device_monitoring.update_status("critical")
            device_monitoring.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")

        with self.subTest("OK status does not replace deactivated"):
            device_monitoring.update_status("ok")
            device_monitoring.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")

        with self.subTest("Unknown status does not replace deactivated"):
            device_monitoring.update_status("unknown")
            device_monitoring.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")

        device_monitoring.device.activate()
        device_monitoring.refresh_from_db()
        self.assertEqual(device_monitoring.status, "unknown")

    @patch("openwisp_monitoring.device.writer.DeviceDataWriter.write")
    def test_write_device_metrics_skips_deactivated_device(self, write):
        device = self._create_device(organization=self._create_org())
        DeviceData.get_devicedata(str(device.pk))
        device.deactivate()
        write_device_metrics(str(device.pk), self._sample_data)
        write.assert_not_called()

    @patch("openwisp_monitoring.device.writer.DeviceDataWriter.write")
    def test_write_device_metrics_skips_disabled_organization(self, write):
        device = self._create_device(organization=self._create_org())
        DeviceData.get_devicedata(str(device.pk))
        device.organization.is_active = False
        device.organization.save()
        write_device_metrics(str(device.pk), self._sample_data)
        write.assert_not_called()

    def test_handle_deactivate_activate_device(self):
        device_monitoring, ping, load, process_count = self._create_env()
        device = device_monitoring.device
        ping.write(1)
        self.assertEqual(device_monitoring.status, "ok")

        with self.subTest("Test deactivation of device"):
            device.deactivate()
            device_monitoring.refresh_from_db()
            device.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")

        with self.subTest("Test activation of a deactivated device"):
            device.activate()
            device_monitoring.refresh_from_db()
            device.refresh_from_db()
            self.assertEqual(device_monitoring.status, "unknown")
            self._assert_unknown(ping, load, process_count)
            ping.refresh_from_db()
            ping.write(1)
            device_monitoring.refresh_from_db()
            ping.refresh_from_db()
            self.assertTrue(ping.is_healthy)
            self.assertTrue(ping.is_healthy_tolerant)
            self.assertEqual(
                device_monitoring.status,
                "ok",
                "A healthy ping did not restore the status after reactivation.",
            )

    @patch("openwisp_monitoring.device.writer.DeviceDataWriter.write")
    def test_write_device_metrics_reuses_cached_device(self, write):
        device = self._create_device(organization=self._create_org())
        DeviceData.get_devicedata(str(device.pk))
        with patch.object(
            DeviceData, "get_devicedata", wraps=DeviceData.get_devicedata
        ) as get_device:
            with self.assertNumQueries(1):
                write_device_metrics(str(device.pk), self._sample_data)
        get_device.assert_called_once_with(str(device.pk))
        write.assert_called_once()

    @patch("openwisp_monitoring.device.writer.DeviceDataWriter.write")
    def test_write_device_metrics_rechecks_cached_device(self, write):
        organization = self._create_org()
        device = self._create_device(organization=organization)
        DeviceData.get_devicedata(str(device.pk))

        with self.subTest("organization disabled before the cached task runs"):
            organization.__class__.objects.filter(pk=organization.pk).update(
                is_active=False
            )
            write_device_metrics(str(device.pk), self._sample_data)
            write.assert_not_called()

        with self.subTest("device deactivated before the cached task runs"):
            organization.__class__.objects.filter(pk=organization.pk).update(
                is_active=True
            )
            device.__class__.objects.filter(pk=device.pk).update(_is_deactivated=True)
            write_device_metrics(str(device.pk), self._sample_data)
            write.assert_not_called()

    def test_status_update_locks_device_before_monitoring(self):
        device = self._create_device(organization=self._create_org())
        device.management_ip = "10.10.0.5"
        device.save()
        monitoring = device.monitoring
        locked_models = []
        original_select_for_update = QuerySet.select_for_update

        def record_lock(queryset, *args, **kwargs):
            locked_models.append(queryset.model)
            return original_select_for_update(queryset, *args, **kwargs)

        # SQLite does not acquire row locks, so record the requested lock order.
        with patch.object(QuerySet, "select_for_update", new=record_lock):
            monitoring.update_status("critical")

        monitoring.refresh_from_db()
        device.refresh_from_db()
        self.assertEqual(locked_models[:2], [self.device_model, DeviceMonitoring])
        self.assertEqual(monitoring.status, "critical")
        self.assertEqual(device.management_ip, None)

        locked_models.clear()
        with patch.object(QuerySet, "select_for_update", new=record_lock):
            monitoring.update_status("ok")
        self.assertEqual(locked_models, [DeviceMonitoring])


class TestTransactionDeviceMonitoring(
    CreateConnectionsMixin, MonitoringTestMixin, DeviceMonitoringTransactionTestcase
):
    def test_disabled_organization_statuses(self):
        with self.subTest("Problem status is reset to unknown"):
            device_monitoring, _, _, _ = self._create_env(
                organization=self._create_org(name="status-problem")
            )
            device_monitoring.update_status("problem")
            DeviceMonitoring.handle_disabled_organization(
                device_monitoring.device.organization_id
            )
            device_monitoring.refresh_from_db()
            self.assertEqual(device_monitoring.status, "unknown")

        with self.subTest("Critical status is reset to unknown"):
            device_monitoring, _, _, _ = self._create_env(
                organization=self._create_org(name="status-critical")
            )
            device_monitoring.update_status("critical")
            DeviceMonitoring.handle_disabled_organization(
                device_monitoring.device.organization_id
            )
            device_monitoring.refresh_from_db()
            self.assertEqual(device_monitoring.status, "unknown")

        with self.subTest(
            "Organization handling after deactivation clears management IP"
        ):
            device_monitoring, _, _, _ = self._create_env(
                organization=self._create_org(name="deactivated-device")
            )
            device = device_monitoring.device
            config = self._create_config(
                device=device, config={"general": {"description": "nonempty"}}
            )
            device.management_ip = "10.10.0.5"
            device.save()
            device.deactivate()
            config.refresh_from_db()
            device.refresh_from_db()
            self.assertEqual(config.status, "deactivating")
            self.assertEqual(device.management_ip, "10.10.0.5")
            DeviceMonitoring.handle_disabled_organization(device.organization_id)
            device_monitoring.refresh_from_db()
            device.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")
            self.assertEqual(device.management_ip, None)

        with self.subTest("Deactivation after organization handling keeps IP cleared"):
            device_monitoring, _, _, _ = self._create_env(
                organization=self._create_org(name="deactivated-after-handling")
            )
            device = device_monitoring.device
            config = self._create_config(
                device=device, config={"general": {"description": "nonempty"}}
            )
            device.management_ip = "10.10.0.5"
            device.save()
            DeviceMonitoring.handle_disabled_organization(device.organization_id)
            device.refresh_from_db()
            self.assertEqual(device.management_ip, None)
            device.deactivate()
            config.refresh_from_db()
            device_monitoring.refresh_from_db()
            device.refresh_from_db()
            self.assertEqual(config.status, "deactivating")
            self.assertEqual(device_monitoring.status, "deactivated")
            self.assertEqual(device.management_ip, None)

        with self.subTest(
            "Explicit cleanup of deactivated row preserves metric health"
        ):
            device_monitoring, ping, _, _ = self._create_env(
                organization=self._create_org(name="deactivated-explicit-cleanup")
            )
            device = device_monitoring.device
            self._create_config(
                device=device, config={"general": {"description": "nonempty"}}
            )
            device.management_ip = "10.10.0.5"
            device.save()
            device.deactivate()
            ping.is_healthy = True
            ping.save(update_fields=["is_healthy"])
            device_monitoring.update_status("unknown", clear_management_ip=True)
            device_monitoring.refresh_from_db()
            device.refresh_from_db()
            ping.refresh_from_db()
            self.assertEqual(device_monitoring.status, "deactivated")
            self.assertEqual(device.management_ip, None)
            self.assertEqual(ping.is_healthy, True)

    def test_unknown_status_rollback(self):
        dm, ping, load, process_count = self._create_env()
        with transaction.atomic():
            dm.update_status("unknown")
            transaction.set_rollback(True)
        dm.refresh_from_db()
        ping.refresh_from_db()
        self.assertEqual(dm.status, "ok")
        self.assertTrue(ping.is_healthy)
        self.assertTrue(ping.is_healthy_tolerant)

    def test_disabled_organization_rollback(self):
        dm, ping, load, process_count = self._create_env()
        dm.device.management_ip = "10.10.0.5"
        dm.device.save()
        with transaction.atomic():
            DeviceMonitoring.handle_disabled_organization(dm.device.organization_id)
            transaction.set_rollback(True)
        dm.refresh_from_db()
        dm.device.refresh_from_db()
        ping.refresh_from_db()
        self.assertEqual(dm.status, "ok")
        self.assertEqual(dm.device.management_ip, "10.10.0.5")
        self.assertTrue(ping.is_healthy)
        self.assertTrue(ping.is_healthy_tolerant)

    @patch(
        "openwisp_monitoring.device.api.views.DeviceMetricView.invalidate_get_device_cache"
    )
    @patch("openwisp_monitoring.device.base.models.AbstractDeviceData.invalidate_cache")
    def test_handle_disabled_organization(self, mocked_dd_cache, mocked_view_cache):
        device_monitoring, _, _, _ = self._create_env()
        device = device_monitoring.device
        device.management_ip = "10.10.0.5"
        device.save()
        self.assertEqual(device_monitoring.status, "ok")
        wifi_client = WifiClient(mac_address="22:33:44:55:66:77")
        wifi_client.full_clean()
        wifi_client.save()
        wifi_session = WifiSession(
            device=device,
            wifi_client=wifi_client,
            ssid="Free Public WiFi",
            interface_name="wlan0",
        )
        wifi_session.full_clean()
        wifi_session.save()
        org = device.organization
        org.is_active = False
        org.save(update_fields=["is_active"])
        device_monitoring.refresh_from_db()
        device.refresh_from_db()
        wifi_session.refresh_from_db()
        self.assertEqual(device_monitoring.status, "deactivated")
        self.assertEqual(device.management_ip, None)
        self.assertIsNotNone(wifi_session.stop_time)
        mocked_dd_cache.assert_called_once()
        self.assertEqual(mocked_dd_cache.call_args.args[0].pk, device.pk)
        mocked_view_cache.assert_called_once()
        self.assertEqual(mocked_view_cache.call_args.args[0].pk, device.pk)

    @patch(
        "openwisp_monitoring.device.api.views.DeviceMetricView.invalidate_get_device_cache"
    )
    @patch("openwisp_monitoring.device.base.models.AbstractDeviceData.invalidate_cache")
    def test_handle_disabled_organization_after_reenable(
        self, mocked_dd_cache, mocked_view_cache
    ):
        device_monitoring, ping, _, _ = self._create_env()
        device = device_monitoring.device
        device.management_ip = "10.10.0.5"
        device.save()
        wifi_client = WifiClient(mac_address="22:33:44:55:66:77")
        wifi_client.full_clean()
        wifi_client.save()
        wifi_session = WifiSession(
            device=device,
            wifi_client=wifi_client,
            ssid="Free Public WiFi",
            interface_name="wlan0",
        )
        wifi_session.full_clean()
        wifi_session.save()
        org = device.organization
        with (
            patch(
                "openwisp_monitoring.device.tasks.handle_disabled_organization.delay"
            ) as mocked_delay,
            # Keep the device active to exercise the queued cleanup race.
            patch.object(device.__class__, "deactivate") as mocked_deactivate,
        ):
            org.is_active = False
            org.save(update_fields=["is_active"])
            mocked_deactivate.assert_called_once()
            mocked_deactivate.reset_mock()
            org.is_active = True
            org.save(update_fields=["is_active"])
        mocked_delay.assert_called_once_with(str(org.pk))
        mocked_deactivate.assert_not_called()
        handle_disabled_organization(str(org.pk))
        device_monitoring.refresh_from_db()
        device.refresh_from_db()
        ping.refresh_from_db()
        wifi_session.refresh_from_db()
        self.assertEqual(device.is_deactivated(), False)
        self.assertEqual(device_monitoring.status, "ok")
        self.assertEqual(device.management_ip, "10.10.0.5")
        self.assertEqual(ping.is_healthy, True)
        self.assertEqual(wifi_session.stop_time, None)
        self.assertEqual(mocked_dd_cache.call_count, 2)
        self.assertEqual(mocked_dd_cache.call_args.args[0].pk, device.pk)
        self.assertEqual(mocked_view_cache.call_count, 2)
        self.assertEqual(mocked_view_cache.call_args.args[0].pk, device.pk)

    @patch("openwisp_monitoring.device.tasks.perform_check.delay")
    def test_stuck_problem_regression(self, mocked):
        """Regression test for https://github.com/openwisp/openwisp-monitoring/issues/830."""
        dm, ping, load, process_count = self._create_env()
        data_collected = self._create_object_metric(
            configuration="data_collected", content_object=dm.device
        )
        self._create_alert_settings(
            metric=data_collected,
            custom_operator="<",
            custom_threshold=1,
            custom_tolerance=0,
        )
        ping.write(0)
        data_collected.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")
        trigger_device_critical_checks.delay(dm.device.pk)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")
        self.assertEqual(mocked.call_count, len(dm.get_critical_checks()))

    def test_critical_status_recovered_by_monitoring_metrics(self):
        dm, ping, load, process_count = self._create_env()
        config_applied = self._create_object_metric(
            configuration="config_applied", content_object=dm.device
        )
        self._create_alert_settings(
            metric=config_applied,
            custom_operator="<",
            custom_threshold=1,
            custom_tolerance=0,
        )
        data_collected = self._create_object_metric(
            configuration="data_collected", content_object=dm.device
        )
        self._create_alert_settings(
            metric=data_collected,
            custom_operator="<",
            custom_threshold=1,
            custom_tolerance=0,
        )
        self.assertEqual(dm.status, "ok")

        # Device status changes to 'critical' due to critical metrics
        ping.write(0)
        data_collected.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")

        # Active metrics cannot change status to 'problem'
        config_applied.write(0)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")

        # Status will only change to 'problem' when the device
        # receives monitoring data
        response = self._post_data(dm.device.id, dm.device.key, self._data())
        self.assertEqual(response.status_code, 200)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "problem")

        # Status will change to 'ok' when the critical metric
        # is recovered
        ping.write(1)
        data_collected.write(1)
        config_applied.write(1)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")

    def test_disabled_organization_cleanup_preserves_other_organization(self):
        monitoring, ping, _, _ = self._create_env()
        device = monitoring.device
        device.management_ip = "10.10.0.5"
        device.save()
        other_org = self._create_org(name="other organization")
        other_device = self._create_device(
            name="other-device",
            mac_address="00:11:22:33:44:66",
            organization=other_org,
        )
        other_device.management_ip = "10.10.0.6"
        other_device.save()
        other_monitoring = other_device.monitoring
        other_monitoring.update_status("ok")
        other_metric = self._create_object_metric(
            name="other metric", content_object=other_device, is_healthy=True
        )
        device.organization.__class__.objects.filter(pk=device.organization_id).update(
            is_active=False
        )
        # The device lock precedes the monitoring lock to avoid deadlocks.
        with self.assertNumQueries(11):
            handle_disabled_organization(str(device.organization_id))

        monitoring.refresh_from_db()
        device.refresh_from_db()
        ping.refresh_from_db()
        other_monitoring.refresh_from_db()
        other_device.refresh_from_db()
        other_metric.refresh_from_db()
        self.assertEqual(monitoring.status, "unknown")
        self.assertEqual(device.management_ip, None)
        self.assertEqual(ping.is_healthy, None)
        self.assertEqual(other_monitoring.status, "ok")
        self.assertEqual(other_device.management_ip, "10.10.0.6")
        self.assertEqual(other_metric.is_healthy, True)

    def test_disabled_organization_cleanup_preserves_new_session_after_reenable(self):
        organization = self._create_org()
        device = self._create_device(organization=organization)
        wifi_client = WifiClient(mac_address="22:33:44:55:66:77")
        wifi_client.full_clean()
        wifi_client.save()
        wifi_session = WifiSession(
            device=device,
            wifi_client=wifi_client,
            ssid="Free Public WiFi",
            interface_name="wlan0",
        )
        organization.__class__.objects.filter(pk=organization.pk).update(
            is_active=False
        )

        def reenable_and_create_session(organization_id):
            organization.__class__.objects.filter(pk=organization_id).update(
                is_active=True
            )
            wifi_session.full_clean()
            wifi_session.save()

        with patch.object(
            DeviceMonitoring,
            "handle_disabled_organization",
            side_effect=reenable_and_create_session,
        ):
            handle_disabled_organization(str(organization.pk))

        wifi_session.refresh_from_db()
        self.assertEqual(wifi_session.stop_time, None)


class TestWifiClientSession(TestWifiClientSessionMixin, TestCase):
    wifi_client_model = WifiClient
    wifi_session_model = WifiSession
    device_data_model = DeviceData

    def tearDown(self):
        super().tearDown()
        cache.clear()

    def test_no_wifi_session_created_for_disabled_organization(self):
        org = self._create_org(is_active=False)
        device = self._create_device(organization=org)
        write_device_metrics(str(device.pk), self._sample_data)
        self.assertEqual(WifiSession.objects.count(), 0)
        self.assertEqual(WifiClient.objects.count(), 0)

    def test_no_wifi_session_created_for_deactivated_device(self):
        device = self._create_device(organization=self._create_org())
        device.deactivate()
        write_device_metrics(str(device.pk), self._sample_data)
        self.assertEqual(WifiSession.objects.count(), 0)
        self.assertEqual(WifiClient.objects.count(), 0)

    def test_wifi_client_session_created(self):
        data = self._sample_data
        data["interfaces"].append(self.mesh_interface)
        device_data = self._save_device_data(data=data)
        self.assertEqual(WifiClient.objects.count(), 3)
        self.assertEqual(WifiSession.objects.count(), 3)
        wifi_client1 = WifiClient.objects.get(mac_address="00:ee:ad:34:f5:3b")
        self.assertEqual(wifi_client1.vendor, None)
        self.assertEqual(wifi_client1.he, None)
        self.assertEqual(wifi_client1.vht, None)
        self.assertEqual(wifi_client1.ht, True)
        self.assertEqual(wifi_client1.wmm, True)
        self.assertEqual(wifi_client1.wds, False)
        self.assertEqual(wifi_client1.wps, False)

        wifi_client2 = WifiClient.objects.get(mac_address="b0:e1:7e:30:16:44")
        self.assertEqual(wifi_client2.vendor, None)
        self.assertEqual(wifi_client2.he, None)
        self.assertEqual(wifi_client2.vht, False)
        self.assertEqual(wifi_client2.ht, True)
        self.assertEqual(wifi_client2.wmm, True)
        self.assertEqual(wifi_client2.wds, False)
        self.assertEqual(wifi_client2.wps, False)

        wifi_client3 = WifiClient.objects.get(mac_address="c0:ee:fb:34:f5:4b")
        self.assertEqual(wifi_client3.vendor, None)
        self.assertEqual(wifi_client3.he, None)
        self.assertEqual(wifi_client3.vht, False)
        self.assertEqual(wifi_client3.ht, True)
        self.assertEqual(wifi_client3.wmm, True)
        self.assertEqual(wifi_client3.wds, False)
        self.assertEqual(wifi_client3.wps, False)

        wifi_client1_session = WifiSession.objects.get(wifi_client=wifi_client1)
        self.assertEqual(wifi_client1_session.device, device_data)
        self.assertEqual(wifi_client1_session.ssid, "testnet")
        self.assertEqual(wifi_client1_session.interface_name, "wlan0")
        self.assertNotEqual(wifi_client1_session.start_time, None)
        self.assertEqual(wifi_client1_session.stop_time, None)

        wifi_client2_session = WifiSession.objects.get(wifi_client=wifi_client2)
        self.assertEqual(wifi_client2_session.device, device_data)
        self.assertEqual(wifi_client2_session.ssid, "testnet")
        self.assertEqual(wifi_client2_session.interface_name, "wlan1")
        self.assertNotEqual(wifi_client2_session.start_time, None)
        self.assertEqual(wifi_client2_session.stop_time, None)

        wifi_client3_session = WifiSession.objects.get(wifi_client=wifi_client3)
        self.assertEqual(wifi_client3_session.device, device_data)
        self.assertEqual(wifi_client3_session.ssid, "testnet")
        self.assertEqual(wifi_client3_session.interface_name, "wlan1")
        self.assertNotEqual(wifi_client3_session.start_time, None)
        self.assertEqual(wifi_client3_session.stop_time, None)

    def test_updating_existing_wifi_sessions(self):
        device_data = self._create_device_data()
        self._save_device_data(device_data=device_data)
        self.assertEqual(WifiClient.objects.count(), 3)
        self.assertEqual(WifiSession.objects.count(), 3)

        self._save_device_data(device_data=device_data)
        self.assertEqual(WifiClient.objects.count(), 3)
        self.assertEqual(WifiSession.objects.count(), 3)

    def test_opening_closing_existing_sessions(self):
        data = deepcopy(self._sample_data)
        device_data = self._create_device_data()
        self._save_device_data(device_data, data)
        self.assertEqual(WifiSession.objects.filter(stop_time=None).count(), 3)
        self.assertEqual(WifiSession.objects.count(), 3)
        self.assertEqual(WifiClient.objects.count(), 3)

        with self.subTest("Test closing session"):
            self._save_device_data(
                device_data, data={"type": "DeviceMonitoring", "interfaces": []}
            )
            self.assertEqual(WifiSession.objects.filter(stop_time=None).count(), 0)
            self.assertEqual(WifiSession.objects.count(), 3)
            self.assertEqual(WifiClient.objects.count(), 3)

        with self.subTest("Test re-opening session for exising clients"):
            data = deepcopy(self._sample_data)
            self._save_device_data(device_data, data)
            self.assertEqual(WifiSession.objects.filter(stop_time=None).count(), 3)
            self.assertEqual(WifiSession.objects.count(), 6)
            self.assertEqual(WifiClient.objects.count(), 3)

    def test_delete_old_wifi_sessions(self):
        with freeze_time(now() - timedelta(days=6 * 31)):
            self._create_wifi_session()
        self.assertEqual(WifiSession.objects.count(), 1)
        delete_wifi_clients_and_sessions.delay()
        self.assertEqual(WifiSession.objects.count(), 0)

    def test_database_queries(self):
        device_data = self._create_device_data()

        with self.subTest("Test creating new clients and sessions"):
            data = deepcopy(self._sample_data)
            with self.assertNumQueries(28):
                self._save_device_data(device_data, data)

        with self.subTest("Test updating existing clients and sessions"):
            data = deepcopy(self._sample_data)
            with self.assertNumQueries(7):
                self._save_device_data(device_data, data)

        with self.subTest("Test closing existing sessions"):
            data = deepcopy(self._sample_data)
            with self.assertNumQueries(1):
                self._save_device_data(
                    device_data, data={"type": "DeviceMonitoring", "interface": []}
                )

        with self.subTest("Test new sessions for existing clients"):
            data = deepcopy(self._sample_data)
            with self.assertNumQueries(13):
                self._save_device_data(device_data, data)

    @patch.object(app_settings, "WIFI_SESSIONS_ENABLED", False)
    def test_disabling_wifi_sessions(self):
        device_data = self._create_device_data()
        with self.assertNumQueries(0):
            self._save_device_data(device_data)
        self.assertEqual(WifiClient.objects.count(), 0)
        self.assertEqual(WifiSession.objects.count(), 0)

    @patch.object(monitoring_settings, "TOLERANCE_INTERVAL", 60)
    # Closing the session runs the wifi clients check, which reads the new
    # points immediately. That is unreliable with UDP writes.
    @tag("flaky_with_udp_writes")
    def test_device_offline_close_session(self):
        start_time = now()
        device_monitoring = self._create_device_monitoring()
        ping = self._create_object_metric(
            name="ping",
            key="ping",
            field_name="reachable",
            content_object=device_monitoring.device,
        )
        ping_alerts = self._create_alert_settings(
            metric=ping, custom_operator="<", custom_threshold=1, custom_tolerance=1
        )
        load = self._create_object_metric(
            name="load", content_object=device_monitoring.device
        )
        self._create_alert_settings(
            metric=load, custom_operator=">", custom_threshold=90, custom_tolerance=0
        )
        ping.write(1)
        load.write(50)
        wifi_client = self._create_wifi_client()
        self._create_wifi_session(
            wifi_client=wifi_client, device=device_monitoring.device
        )

        def _assert_open_wifi_session(count):
            self.assertEqual(
                WifiSession.objects.filter(stop_time__isnull=True).count(), count
            )
            self.assertEqual(WifiSession.objects.count(), 1)

        # Sanity check
        _assert_open_wifi_session(1)

        # WiFi session is not closed when a non-critical metric trepasses the threshold
        load.write(95)
        _assert_open_wifi_session(1)

        # WiFi session is not closed when a critical metric trepasses the threshold
        # within the tolerance limit
        with freeze_time(start_time + timedelta(minutes=1)):
            ping.write(0)
        _assert_open_wifi_session(1)

        # WiFi session is closed when a critical metric trepasses the threshold
        # beyond the tolerance limit
        with freeze_time(start_time + timedelta(minutes=2)):
            ping.write(0)
        _assert_open_wifi_session(0)

        WifiSession.objects.update(stop_time=None)
        # Reset ping.is_healthy and ping.is_healthy_tolerant
        # Sets ping.is_healthy to True
        with freeze_time(start_time + timedelta(minutes=2)):
            ping.write(1)
        # Sets ping.is_healthy_tolerant to True
        with freeze_time(start_time + timedelta(minutes=3)):
            ping.write(1)
            ping.refresh_from_db()
            self.assertEqual(ping.is_healthy, True)
            self.assertEqual(ping.is_healthy_tolerant, True)
        _assert_open_wifi_session(1)

        # WiFi session is closed when when a critical metric trepasses the threshold
        # beyond the tolerance limit when alerts are turned off
        ping_alerts.is_active = False
        ping_alerts.save()
        # Sets ping.is_healthy to False, doesn't closes WiFi Session
        with freeze_time(start_time + timedelta(minutes=4)):
            ping.write(0)
            ping.refresh_from_db()
            self.assertEqual(ping.is_healthy, False)
            self.assertEqual(ping.is_healthy_tolerant, True)
        _assert_open_wifi_session(1)
        # Sets ping.is_healthy_tolerant to False, closes WiFi Session
        with freeze_time(start_time + timedelta(minutes=5)):
            ping.write(0)
        _assert_open_wifi_session(0)
