import logging
import socket
import threading
import time
from json import loads
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import paramiko
from celery.exceptions import SoftTimeLimitExceeded
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TransactionTestCase, tag
from swapper import load_model

from openwisp_controller.connection.connectors.exceptions import CommandTimeoutException
from openwisp_controller.connection.connectors.ssh import Ssh
from openwisp_controller.connection.settings import CONNECTORS, UPDATE_STRATEGIES
from openwisp_controller.connection.tests.utils import CreateConnectionsMixin, SshServer
from openwisp_monitoring.check.classes.iperf3 import get_iperf3_schema
from openwisp_monitoring.check.classes.iperf3 import logger as iperf3_logger

from ...device.tests import TestDeviceMonitoringMixin
from .. import settings as app_settings
from ..classes import Iperf3
from .iperf3_test_utils import (
    INVALID_PARAMS,
    PARAM_ERROR,
    RESULT_AUTH_FAIL,
    RESULT_FAIL,
    RESULT_TCP,
    RESULT_UDP,
    TEST_RSA_KEY,
)

DeviceConnection = load_model("connection", "DeviceConnection")
Check = load_model("check", "Check")
Chart = load_model("monitoring", "Chart")
Metric = load_model("monitoring", "Metric")
AlertSettings = load_model("monitoring", "AlertSettings")


# These checks read data immediately after writing it, which is unreliable with
# UDP writes. Keep them in the TCP runs only.
@tag("flaky_with_udp_writes")
class TestIperf3(
    CreateConnectionsMixin, TestDeviceMonitoringMixin, TransactionTestCase
):
    _IPERF3 = app_settings.CHECK_CLASSES[2][0]
    _RESULT_KEYS = [
        "iperf3_result",
        "sent_bps_tcp",
        "received_bps_tcp",
        "sent_bytes_tcp",
        "received_bytes_tcp",
        "retransmits",
        "sent_bps_udp",
        "sent_bytes_udp",
        "jitter",
        "total_packets",
        "lost_packets",
        "lost_percent",
    ]
    _IPERF3_TEST_SERVER = ["iperf3.openwisptestserver.com"]
    _IPERF3_TEST_MULTIPLE_SERVERS = [
        "iperf3.openwisptestserver1.com",
        "iperf3.openwisptestserver2.com",
    ]
    charts_qs = Chart.objects.exclude(
        configuration__in=["gen_wifi_clients", "general_traffic"]
    )
    metrics_qs = Metric.objects.exclude(
        configuration__in=["general_clients", "general_traffic"]
    )

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.mock_ssh_server = SshServer(
            {"root": cls._TEST_RSA_PRIVATE_KEY_PATH}
        ).__enter__()
        cls.ssh_server.port = cls.mock_ssh_server.port

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.mock_ssh_server.__exit__()
        app_settings.IPERF3_CHECK_CONFIG = {}

    def setUp(self):
        ckey = self._create_credentials_with_key(port=self.ssh_server.port)
        self.dc = self._create_device_connection(credentials=ckey)
        self.device = self.dc.device
        self.org_id = str(self.device.organization.id)
        self.dc.connect()
        app_settings.IPERF3_CHECK_CONFIG = {
            self.org_id: {"host": self._IPERF3_TEST_SERVER}
        }
        self._EXPECTED_COMMAND_CALLS = [
            call(
                (
                    "iperf3 -c iperf3.openwisptestserver.com -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 0 -l 128K -w 0 -P 1  -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    "iperf3 -c iperf3.openwisptestserver.com -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 30M -l 0 -w 0 -P 1  -u -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
        ]
        self._EXPECTED_WARN_CALLS = [
            call(
                (
                    f'Iperf3 check failed for "{self.device}", '
                    "error - unable to connect to server: Connection refused"
                )
            ),
            call(
                (
                    f'Iperf3 check failed for "{self.device}", '
                    "error - unable to connect to server: Connection refused"
                )
            ),
        ]

    def _perform_iperf3_check(self, object_id=None):
        if not object_id:
            object_id = self.device.id
        check = Check.objects.get(check_type=self._IPERF3, object_id=object_id)
        return check.perform_check(store=False)

    def _set_auth_expected_calls(self, config):
        password = config[self.org_id]["password"]
        username = config[self.org_id]["username"]
        server = "iperf3.openwisptestserver.com"
        test_prefix = "-----BEGIN PUBLIC KEY-----\n"
        test_suffix = "\n-----END PUBLIC KEY-----"
        key = config[self.org_id]["rsa_public_key"]
        rsa_key_path = "/tmp/iperf3-public-key.pem"

        self._EXPECTED_COMMAND_CALLS = [
            call(
                (
                    f'echo "{test_prefix}{key}{test_suffix}" > {rsa_key_path} && '
                    f'IPERF3_PASSWORD="{password}" iperf3 -c {server} -p 5201 -t 10 '
                    f'--username "{username}" --rsa-public-key-path {rsa_key_path} --connect-timeout 1000 '
                    f"-b 0 -l 128K -w 0 -P 1  -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    f'IPERF3_PASSWORD="{password}" iperf3 -c {server} -p 5201 -t 10 '
                    f'--username "{username}" --rsa-public-key-path {rsa_key_path} --connect-timeout 1000 '
                    f"-b 30M -l 0 -w 0 -P 1  -u -J "
                    f"&& rm -f {rsa_key_path}"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
        ]

    def _assert_iperf3_fail_result(self, result):
        for key in self._RESULT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["iperf3_result"], 0)
        self.assertEqual(result["sent_bps_tcp"], 0.0)
        self.assertEqual(result["received_bps_tcp"], 0.0)
        self.assertEqual(result["sent_bytes_tcp"], 0)
        self.assertEqual(result["received_bytes_tcp"], 0)
        self.assertEqual(result["retransmits"], 0)
        self.assertEqual(result["sent_bps_udp"], 0.0)
        self.assertEqual(result["sent_bytes_udp"], 0)
        self.assertEqual(result["jitter"], 0.0)
        self.assertEqual(result["total_packets"], 0)
        self.assertEqual(result["lost_percent"], 0.0)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_no_params(self, mock_warn, mock_exec_command):
        mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
        # By default check params {}
        tcp_result = loads(RESULT_TCP)["end"]
        udp_result = loads(RESULT_UDP)["end"]["sum"]
        result = self._perform_iperf3_check()
        for key in self._RESULT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["iperf3_result"], 1)
        self.assertEqual(
            result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
        )
        self.assertEqual(
            result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
        )
        self.assertEqual(result["jitter"], udp_result["jitter_ms"])
        self.assertEqual(result["total_packets"], udp_result["packets"])
        self.assertEqual(mock_warn.call_count, 0)
        self.assertEqual(mock_exec_command.call_count, 2)
        mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_params(self, mock_warn, mock_exec_command):
        mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
        check = Check.objects.get(check_type=self._IPERF3)
        tcp_result = loads(RESULT_TCP)["end"]
        udp_result = loads(RESULT_UDP)["end"]["sum"]
        server = self._IPERF3_TEST_SERVER[0]
        test_prefix = "-----BEGIN PUBLIC KEY-----\n"
        test_suffix = "\n-----END PUBLIC KEY-----"
        rsa_key_path = "/tmp/test-rsa.pem"
        test_params = {
            "username": "openwisp-test-user",
            "password": "openwisp_pass",
            "rsa_public_key": TEST_RSA_KEY,
            "client_options": {
                "port": 6201,
                "time": 20,
                "window": "300K",
                "parallel": 5,
                "reverse": True,
                "connect_timeout": 1000,
                "tcp": {"bitrate": "10M", "length": "128K"},
                "udp": {"bitrate": "50M", "length": "400K"},
            },
        }
        time = test_params["client_options"]["time"]
        port = test_params["client_options"]["port"]
        window = test_params["client_options"]["window"]
        parallel = test_params["client_options"]["parallel"]
        tcp_bitrate = test_params["client_options"]["tcp"]["bitrate"]
        tcp_len = test_params["client_options"]["tcp"]["length"]
        udp_bitrate = test_params["client_options"]["udp"]["bitrate"]
        udp_len = test_params["client_options"]["udp"]["length"]
        username = test_params["username"]
        password = test_params["password"]
        key = test_params["rsa_public_key"]
        rsa_key_path = "/tmp/iperf3-public-key.pem"
        check.params = test_params
        check.save()
        self._EXPECTED_COMMAND_CALLS = [
            call(
                (
                    f'echo "{test_prefix}{key}{test_suffix}" > {rsa_key_path} && '
                    f'IPERF3_PASSWORD="{password}" iperf3 -c {server} -p {port} -t {time} '
                    f'--username "{username}" --rsa-public-key-path {rsa_key_path} --connect-timeout 1000 '
                    f"-b {tcp_bitrate} -l {tcp_len} -w {window} -P {parallel} --reverse -J"
                ),
                timeout=36,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    f'IPERF3_PASSWORD="{password}" iperf3 -c {server} -p {port} -t {time} '
                    f'--username "{username}" --rsa-public-key-path {rsa_key_path} --connect-timeout 1000 '
                    f"-b {udp_bitrate} -l {udp_len} -w {window} -P {parallel} --reverse -u -J "
                    f"&& rm -f {rsa_key_path}"
                ),
                timeout=36,
                raise_unexpected_exit=False,
            ),
        ]
        result = self._perform_iperf3_check()
        for key in self._RESULT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["iperf3_result"], 1)
        self.assertEqual(
            result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
        )
        self.assertEqual(
            result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
        )
        self.assertEqual(result["jitter"], udp_result["jitter_ms"])
        self.assertEqual(result["total_packets"], udp_result["packets"])
        self.assertEqual(mock_warn.call_count, 0)
        self.assertEqual(mock_exec_command.call_count, 2)
        mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_config(self, mock_warn, mock_exec_command):
        mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
        tcp_result = loads(RESULT_TCP)["end"]
        udp_result = loads(RESULT_UDP)["end"]["sum"]
        self._EXPECTED_COMMAND_CALLS = [
            call(
                (
                    "iperf3 -c iperf3.openwisptestserver.com -p 9201 -k 1M --connect-timeout 2000 "
                    "-b 10M -l 512K -w 0 -P 1 --bidir -J"
                ),
                timeout=240,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    "iperf3 -c iperf3.openwisptestserver.com -p 9201 -k 1M --connect-timeout 2000 "
                    "-b 50M -l 256K -w 0 -P 1 --bidir -u -J"
                ),
                timeout=240,
                raise_unexpected_exit=False,
            ),
        ]
        iperf3_config = {
            self.org_id: {
                "host": ["iperf3.openwisptestserver.com"],
                "client_options": {
                    "port": 9201,
                    "time": 120,
                    "connect_timeout": 2000,
                    "bytes": "20M",
                    "blockcount": "1M",
                    "bidirectional": True,
                    "tcp": {"bitrate": "10M", "length": "512K"},
                    "udp": {"bitrate": "50M", "length": "256K"},
                },
            }
        }
        with patch.object(app_settings, "IPERF3_CHECK_CONFIG", iperf3_config):
            with patch.object(Iperf3, "schema", get_iperf3_schema()):
                result = self._perform_iperf3_check()
                for key in self._RESULT_KEYS:
                    self.assertIn(key, result)
                self.assertEqual(result["iperf3_result"], 1)
                self.assertEqual(
                    result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
                )
                self.assertEqual(
                    result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
                )
                self.assertEqual(result["jitter"], udp_result["jitter_ms"])
                self.assertEqual(result["total_packets"], udp_result["packets"])
                self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)

    @patch.object(iperf3_logger, "warning")
    def test_iperf3_device_connection(self, mock_warn):
        dc = self.dc

        with self.subTest(
            "Test iperf3 check active device connection when the management tunnel is down"
        ):
            with patch.object(
                DeviceConnection, "connect", return_value=False
            ) as mocked_connect:
                self._perform_iperf3_check()
                mock_warn.assert_called_once_with(
                    f'Failed to get a working DeviceConnection for "{self.device}", iperf3 check skipped!'
                )
            self.assertEqual(mocked_connect.call_count, 1)
        mock_warn.reset_mock()

        with self.subTest("Test iperf3 check when device connection is not enabled"):
            dc.enabled = False
            dc.save()
            self._perform_iperf3_check()
            mock_warn.assert_called_once_with(
                f'Failed to get a working DeviceConnection for "{self.device}", iperf3 check skipped!'
            )
        mock_warn.reset_mock()

        with self.subTest(
            "Test iperf3 check with different credential connector type ie. snmp"
        ):
            device2 = self._create_device(
                name="test-device-2", mac_address="00:11:22:33:44:66"
            )
            params = {"community": "public", "agent": "snmp-agent", "port": 161}
            snmp_credentials = self._create_credentials(
                params=params, connector=CONNECTORS[1][0], auto_add=True
            )
            dc2 = self._create_device_connection(
                device=device2,
                credentials=snmp_credentials,
                update_strategy=UPDATE_STRATEGIES[0][0],
            )
            dc2.is_working = True
            dc2.enabled = True
            dc2.save()
            self._perform_iperf3_check(object_id=device2.id)
            mock_warn.assert_called_once_with(
                f'Failed to get a working DeviceConnection for "{device2}", iperf3 check skipped!'
            )

    @patch.object(iperf3_logger, "info")
    def test_iperf3_check_device_monitoring_critical(self, mock_info):
        self.device.monitoring.update_status("critical")
        self._perform_iperf3_check()
        mock_info.assert_called_once_with(
            (
                f'"{self.device}" DeviceMonitoring '
                'health status is "critical", iperf3 check skipped!'
            )
        )

    def test_iperf3_check_content_object_none(self):
        check = Check(name="Iperf3 check", check_type=self._IPERF3, params={})
        try:
            check.check_instance.validate()
        except ValidationError as e:
            self.assertIn("device", str(e))
        else:
            self.fail("ValidationError not raised")

    def test_iperf3_check_content_object_not_device(self):
        check = Check(
            name="Iperf3 check",
            check_type=self._IPERF3,
            content_object=self._create_user(),
            params={},
        )
        try:
            check.check_instance.validate()
        except ValidationError as e:
            self.assertIn("device", str(e))
        else:
            self.fail("ValidationError not raised")

    def test_iperf3_check_schema_violation(self):
        for invalid_param in INVALID_PARAMS:
            check = Check(
                name="Iperf3 check",
                check_type=self._IPERF3,
                content_object=self.device,
                params=invalid_param,
            )
            try:
                check.check_instance.validate()
            except ValidationError as e:
                self.assertIn("Invalid param", str(e))
            else:
                self.fail("ValidationError not raised")

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check(self, mock_warn, mock_exec_command):
        error = "ash: iperf3: not found"
        tcp_result = loads(RESULT_TCP)["end"]
        udp_result = loads(RESULT_UDP)["end"]["sum"]
        iperf3_json_error_config = {
            self.org_id: {
                "host": ["iperf3.openwisptestserver.com"],
                "username": "test",
                "password": "testpass",
                "rsa_public_key": "INVALID_RSA_KEY",
            }
        }
        with patch.object(
            app_settings, "IPERF3_CHECK_CONFIG", iperf3_json_error_config
        ):
            with self.subTest("Test iperf3 errors not in json format"):
                mock_exec_command.side_effect = [(PARAM_ERROR, 1), (PARAM_ERROR, 1)]
                EXPECTED_WARN_CALLS = [
                    call(
                        f'Iperf3 check failed for "{self.device}", error - {PARAM_ERROR}'
                    ),
                    call(
                        f'Iperf3 check failed for "{self.device}", error - {PARAM_ERROR}'
                    ),
                ]
                self._perform_iperf3_check()
                self.assertEqual(mock_warn.call_count, 2)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_warn.assert_has_calls(EXPECTED_WARN_CALLS)
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 is not installed on the device"):
            mock_exec_command.side_effect = [(error, 127)]
            self._perform_iperf3_check()
            mock_warn.assert_called_with(
                f'Iperf3 is not installed on the "{self.device}", error - {error}'
            )
            self.assertEqual(mock_warn.call_count, 1)
            self.assertEqual(mock_exec_command.call_count, 1)
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check passes in both TCP & UDP"):
            mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
            self.assertEqual(self.charts_qs.count(), 0)
            self.assertEqual(self.metrics_qs.count(), 0)
            result = self._perform_iperf3_check()
            for key in self._RESULT_KEYS:
                self.assertIn(key, result)
            self.assertEqual(result["iperf3_result"], 1)
            self.assertEqual(
                result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
            )
            self.assertEqual(
                result["received_bps_tcp"],
                tcp_result["sum_received"]["bits_per_second"],
            )
            self.assertEqual(result["sent_bytes_tcp"], tcp_result["sum_sent"]["bytes"])
            self.assertEqual(
                result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
            )
            self.assertEqual(
                result["retransmits"], tcp_result["sum_sent"]["retransmits"]
            )
            self.assertEqual(result["sent_bps_udp"], udp_result["bits_per_second"])
            self.assertEqual(result["sent_bytes_udp"], udp_result["bytes"])
            self.assertEqual(result["jitter"], udp_result["jitter_ms"])
            self.assertEqual(result["total_packets"], udp_result["packets"])
            self.assertEqual(result["lost_percent"], udp_result["lost_percent"])
            self.assertEqual(self.charts_qs.count(), 6)
            self.assertEqual(Check.objects.count(), 4)
            iperf3_metric = Metric.objects.get(key="iperf3")
            self.assertEqual(self.metrics_qs.count(), 1)
            self.assertEqual(iperf3_metric.content_object, self.device)
            points = self._read_metric(
                iperf3_metric, limit=None, extra_fields=list(result.keys())
            )
            self.assertEqual(len(points), 1)
            self.assertEqual(points[0]["iperf3_result"], result["iperf3_result"])
            self.assertEqual(points[0]["sent_bps_tcp"], result["sent_bps_tcp"])
            self.assertEqual(
                points[0]["received_bytes_tcp"], result["received_bytes_tcp"]
            )
            self.assertEqual(points[0]["retransmits"], result["retransmits"])
            self.assertEqual(points[0]["sent_bps_udp"], result["sent_bps_udp"])
            self.assertEqual(points[0]["sent_bytes_udp"], result["sent_bytes_udp"])
            self.assertEqual(points[0]["jitter"], result["jitter"])
            self.assertEqual(points[0]["total_packets"], result["total_packets"])
            self.assertEqual(points[0]["lost_packets"], result["lost_packets"])
            self.assertEqual(points[0]["lost_percent"], result["lost_percent"])
            self.assertEqual(mock_warn.call_count, 0)
            self.assertEqual(mock_exec_command.call_count, 2)
            mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check fails in both TCP & UDP"):
            mock_exec_command.side_effect = [(RESULT_FAIL, 1), (RESULT_FAIL, 1)]
            result = self._perform_iperf3_check()
            self._assert_iperf3_fail_result(result)
            self.assertEqual(self.charts_qs.count(), 6)
            self.assertEqual(self.metrics_qs.count(), 1)
            self.assertEqual(mock_warn.call_count, 2)
            self.assertEqual(mock_exec_command.call_count, 2)
            mock_warn.assert_has_calls(self._EXPECTED_WARN_CALLS)
            mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check TCP pass UDP fail"):
            mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_FAIL, 1)]
            result = self._perform_iperf3_check()
            for key in self._RESULT_KEYS:
                self.assertIn(key, result)
            self.assertEqual(result["iperf3_result"], 1)
            self.assertEqual(
                result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
            )
            self.assertEqual(
                result["received_bps_tcp"],
                tcp_result["sum_received"]["bits_per_second"],
            )
            self.assertEqual(result["sent_bytes_tcp"], tcp_result["sum_sent"]["bytes"])
            self.assertEqual(
                result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
            )
            self.assertEqual(
                result["retransmits"], tcp_result["sum_sent"]["retransmits"]
            )
            self.assertEqual(result["sent_bps_udp"], 0.0)
            self.assertEqual(result["sent_bytes_udp"], 0)
            self.assertEqual(result["jitter"], 0.0)
            self.assertEqual(result["total_packets"], 0)
            self.assertEqual(result["lost_percent"], 0.0)
            self.assertEqual(self.charts_qs.count(), 6)
            self.assertEqual(self.metrics_qs.count(), 1)
            self.assertEqual(mock_warn.call_count, 1)
            self.assertEqual(mock_exec_command.call_count, 2)
            mock_warn.assert_has_calls(self._EXPECTED_WARN_CALLS[1:])
            mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check TCP fail UDP pass"):
            mock_exec_command.side_effect = [(RESULT_FAIL, 1), (RESULT_UDP, 0)]
            result = self._perform_iperf3_check()
            for key in self._RESULT_KEYS:
                self.assertIn(key, result)
            self.assertEqual(result["iperf3_result"], 1)
            self.assertEqual(result["sent_bps_tcp"], 0.0)
            self.assertEqual(result["received_bps_tcp"], 0.0)
            self.assertEqual(result["sent_bytes_tcp"], 0)
            self.assertEqual(result["received_bytes_tcp"], 0)
            self.assertEqual(result["retransmits"], 0)
            self.assertEqual(result["sent_bps_udp"], udp_result["bits_per_second"])
            self.assertEqual(result["sent_bytes_udp"], udp_result["bytes"])
            self.assertEqual(result["jitter"], udp_result["jitter_ms"])
            self.assertEqual(result["total_packets"], udp_result["packets"])
            self.assertEqual(result["lost_percent"], udp_result["lost_percent"])
            self.assertEqual(self.charts_qs.count(), 6)
            self.assertEqual(self.metrics_qs.count(), 1)
            self.assertEqual(mock_warn.call_count, 1)
            self.assertEqual(mock_exec_command.call_count, 2)
            mock_warn.assert_has_calls(self._EXPECTED_WARN_CALLS[1:])
            mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_auth_config(self, mock_warn, mock_exec_command):
        iperf3_config = {
            self.org_id: {
                "host": self._IPERF3_TEST_SERVER,
                "username": "test",
                "password": "testpass",
                "rsa_public_key": TEST_RSA_KEY,
            }
        }
        iperf3_conf_wrong_pass = {
            self.org_id: {
                "host": self._IPERF3_TEST_SERVER,
                "username": "test",
                "password": "wrongpass",
                "rsa_public_key": TEST_RSA_KEY,
            }
        }
        iperf3_conf_wrong_user = {
            self.org_id: {
                "host": self._IPERF3_TEST_SERVER,
                "username": "wronguser",
                "password": "testpass",
                "rsa_public_key": TEST_RSA_KEY,
            }
        }
        auth_error = "test authorization failed"
        tcp_result = loads(RESULT_TCP)["end"]
        udp_result = loads(RESULT_UDP)["end"]["sum"]

        self._EXPECTED_WARN_CALLS = [
            call(f'Iperf3 check failed for "{self.device}", error - {auth_error}'),
            call(f'Iperf3 check failed for "{self.device}", error - {auth_error}'),
        ]
        with self.subTest("Test iperf3 check with right config"):
            with patch.object(
                app_settings,
                "IPERF3_CHECK_CONFIG",
                iperf3_config,
                # It is required to mock "Iperf3.schema" here so that it
                # uses the updated configuration from "IPERF3_CHECK_CONFIG" setting.
            ), patch.object(Iperf3, "schema", get_iperf3_schema()):
                self._set_auth_expected_calls(iperf3_config)
                mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
                result = self._perform_iperf3_check()
                for key in self._RESULT_KEYS:
                    self.assertIn(key, result)
                self.assertEqual(result["iperf3_result"], 1)
                self.assertEqual(
                    result["sent_bps_tcp"], tcp_result["sum_sent"]["bits_per_second"]
                )
                self.assertEqual(
                    result["received_bytes_tcp"], tcp_result["sum_received"]["bytes"]
                )
                self.assertEqual(result["jitter"], udp_result["jitter_ms"])
                self.assertEqual(result["total_packets"], udp_result["packets"])
                self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check with wrong password"):
            with patch.object(
                app_settings, "IPERF3_CHECK_CONFIG", iperf3_conf_wrong_pass
            ), patch.object(Iperf3, "schema", get_iperf3_schema()):
                self._set_auth_expected_calls(iperf3_conf_wrong_pass)
                mock_exec_command.side_effect = [
                    (RESULT_AUTH_FAIL, 1),
                    (RESULT_AUTH_FAIL, 1),
                ]

                result = self._perform_iperf3_check()
                self._assert_iperf3_fail_result(result)
                self.assertEqual(mock_warn.call_count, 2)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_warn.assert_has_calls(self._EXPECTED_WARN_CALLS)
                mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

        with self.subTest("Test iperf3 check with wrong username"):
            with patch.object(
                app_settings, "IPERF3_CHECK_CONFIG", iperf3_conf_wrong_user
            ), patch.object(Iperf3, "schema", get_iperf3_schema()):
                self._set_auth_expected_calls(iperf3_conf_wrong_user)
                mock_exec_command.side_effect = [
                    (RESULT_AUTH_FAIL, 1),
                    (RESULT_AUTH_FAIL, 1),
                ]

                result = self._perform_iperf3_check()
                self._assert_iperf3_fail_result(result)
                self.assertEqual(mock_warn.call_count, 2)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_warn.assert_has_calls(self._EXPECTED_WARN_CALLS)
                mock_exec_command.assert_has_calls(self._EXPECTED_COMMAND_CALLS)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    @patch.object(iperf3_logger, "info")
    @patch.object(cache, "add")
    def test_iperf3_check_task_with_multiple_server_config(self, *args):
        mock_add = args[0]
        mock_info = args[1]
        mock_warn = args[2]
        mock_exec_command = args[3]
        org = self.device.organization
        iperf3_multiple_server_config = {
            self.org_id: {"host": self._IPERF3_TEST_MULTIPLE_SERVERS}
        }
        check = Check.objects.get(check_type=self._IPERF3)

        self._EXPECTED_COMMAND_CALLS_SERVER_1 = [
            call(
                (
                    f"iperf3 -c {self._IPERF3_TEST_MULTIPLE_SERVERS[0]} -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 0 -l 128K -w 0 -P 1  -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    f"iperf3 -c {self._IPERF3_TEST_MULTIPLE_SERVERS[0]} -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 30M -l 0 -w 0 -P 1  -u -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
        ]
        self._EXPECTED_COMMAND_CALLS_SERVER_2 = [
            call(
                (
                    f"iperf3 -c {self._IPERF3_TEST_MULTIPLE_SERVERS[1]} -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 0 -l 128K -w 0 -P 1  -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
            call(
                (
                    f"iperf3 -c {self._IPERF3_TEST_MULTIPLE_SERVERS[1]} -p 5201 -t 10 --connect-timeout 1000 "
                    "-b 30M -l 0 -w 0 -P 1  -u -J"
                ),
                timeout=30,
                raise_unexpected_exit=False,
            ),
        ]

        with patch.object(app_settings, "IPERF3_CHECK_CONFIG", {}):
            with self.subTest("Test iperf3 check without config"):
                self._perform_iperf3_check()
                mock_warn.assert_called_with(
                    (
                        f'Iperf3 servers for organization "{org}" '
                        f"is not configured properly, iperf3 check skipped!"
                    )
                )
                self.assertEqual(mock_warn.call_count, 1)
            mock_warn.reset_mock()

        with patch.object(
            app_settings,
            "IPERF3_CHECK_CONFIG",
            {"invalid_org_uuid": {"host": self._IPERF3_TEST_SERVER, "time": 10}},
        ):
            with self.subTest("Test iperf3 check with invalid config"):
                self._perform_iperf3_check()
                mock_warn.assert_called_with(
                    (
                        f'Iperf3 servers for organization "{org}" '
                        f"is not configured properly, iperf3 check skipped!"
                    )
                )
                self.assertEqual(mock_warn.call_count, 1)
            mock_warn.reset_mock()

        with patch.object(
            app_settings, "IPERF3_CHECK_CONFIG", iperf3_multiple_server_config
        ):
            with self.subTest(
                "Test iperf3 check when all iperf3 servers are available"
            ):
                mock_add.return_value = True
                mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
                self._perform_iperf3_check()
                self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(mock_add.call_count, 1)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_exec_command.assert_has_calls(
                    self._EXPECTED_COMMAND_CALLS_SERVER_1
                )
            mock_add.reset_mock()
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

            with self.subTest(
                "Test iperf3 check when single iperf3 server are available"
            ):
                mock_add.side_effect = [False, True]
                mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
                self._perform_iperf3_check()
                self.assertEqual(mock_warn.call_count, 0)
                self.assertEqual(mock_add.call_count, 2)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_exec_command.assert_has_calls(
                    self._EXPECTED_COMMAND_CALLS_SERVER_2
                )
            mock_add.reset_mock()
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

            with self.subTest(
                "Test iperf3 check when all iperf3 servers are occupied initially"
            ):
                # If all available iperf3 servers are occupied initially,
                # then push the task back in the queue and acquire the iperf3
                # server only after completion of previous running checks
                mock_add.side_effect = [False, False, True]
                mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
                self._perform_iperf3_check()
                mock_info.has_called_with(
                    (
                        f'At the moment, all available iperf3 servers of organization "{org}" '
                        f'are busy running checks, putting "{check}" back in the queue..'
                    )
                )
                self.assertEqual(mock_info.call_count, 4)
                self.assertEqual(mock_add.call_count, 3)
                self.assertEqual(mock_exec_command.call_count, 2)
                mock_exec_command.assert_has_calls(
                    self._EXPECTED_COMMAND_CALLS_SERVER_1
                )

    def test_iperf3_command_timeout_calculation(self):
        check = Check.objects.get(check_type=self._IPERF3, object_id=self.device.id)

        with self.subTest("default time uses minimum 30s timeout"):
            check.params = {}
            check.save()
            check = Check.objects.get(pk=check.pk)
            self.assertEqual(check.check_instance._get_command_timeout(10), 30)

        with self.subTest("custom time scales beyond minimum timeout"):
            check.params = {}
            check.save()
            check = Check.objects.get(pk=check.pk)
            self.assertEqual(check.check_instance._get_command_timeout(20), 36)

        with self.subTest("connect_timeout scales command timeout and rounds up"):
            check.params = {"client_options": {"connect_timeout": 10500}}
            check.save()
            check = Check.objects.get(pk=check.pk)
            self.assertEqual(check.check_instance._get_command_timeout(10), 36)

        with self.subTest("bytes option uses 40% of lock expire with headroom"):
            check.params = {"client_options": {"bytes": "50M"}}
            check.save()
            check = Check.objects.get(pk=check.pk)
            self.assertEqual(check.check_instance._get_command_timeout(10), 240)

        with self.subTest("blockcount option uses 40% of lock expire with headroom"):
            check.params = {"client_options": {"blockcount": "100K"}}
            check.save()
            check = Check.objects.get(pk=check.pk)
            self.assertEqual(check.check_instance._get_command_timeout(10), 240)

        with self.subTest("bytes and blockcount ignore large time option"):
            for client_options in (
                {"bytes": "50M", "time": 1800},
                {"blockcount": "100K", "time": 1800},
            ):
                check.params = {"client_options": client_options}
                check.save()
                check = Check.objects.get(pk=check.pk)
                self.assertEqual(check.check_instance._get_command_timeout(1800), 240)

        with self.subTest("custom lock expire scales timeout with headroom"):
            check.params = {"client_options": {"bytes": "50M"}}
            check.save()
            check = Check.objects.get(pk=check.pk)
            with patch.object(app_settings, "IPERF3_CHECK_LOCK_EXPIRE", 120):
                self.assertEqual(check.check_instance._get_command_timeout(10), 48)
            with patch.object(app_settings, "IPERF3_CHECK_LOCK_EXPIRE", 30):
                self.assertEqual(check.check_instance._get_command_timeout(10), 12)
            with patch.object(app_settings, "IPERF3_CHECK_LOCK_EXPIRE", 1):
                self.assertEqual(check.check_instance._get_command_timeout(10), 1)
            check.params = {}
            check.save()
            check = Check.objects.get(pk=check.pk)
            with patch.object(app_settings, "IPERF3_CHECK_LOCK_EXPIRE", 60):
                self.assertEqual(check.check_instance._get_command_timeout(10), 26)
                check.full_clean()

        with self.subTest(
            "time 250 with default lock expire returns 266 without warning"
        ):
            check.params = {}
            check.save()
            check = Check.objects.get(pk=check.pk)
            with patch.object(iperf3_logger, "warning") as mock_warn:
                self.assertEqual(check.check_instance._get_command_timeout(250), 266)
            mock_warn.assert_not_called()

        with self.subTest("combined timeout meeting or exceeding lock expire warns"):
            for client_options, time_value, expected in (
                ({}, 300, 316),
                ({"connect_timeout": 300000}, 10, 325),
            ):
                check.params = {"client_options": client_options}
                check.save()
                check = Check.objects.get(pk=check.pk)
                with patch.object(iperf3_logger, "warning") as mock_warn:
                    self.assertEqual(
                        check.check_instance._get_command_timeout(time_value),
                        expected,
                    )
                mock_warn.assert_called_once()
                message = mock_warn.call_args[0][0]
                self.assertIn("client_options.time", message)
                self.assertIn("client_options.connect_timeout", message)
                self.assertIn("OPENWISP_MONITORING_IPERF3_CHECK_LOCK_EXPIRE", message)

        with self.subTest("org bytes config overrides check time option"):
            check.params = {"client_options": {"time": 1800}}
            check.save()
            check = Check.objects.get(pk=check.pk)
            bytes_config = {
                self.org_id: {
                    "host": self._IPERF3_TEST_SERVER,
                    "client_options": {"bytes": "50M"},
                }
            }
            with patch.object(app_settings, "IPERF3_CHECK_CONFIG", bytes_config):
                self.assertEqual(check.check_instance._get_command_timeout(1800), 240)

    @patch.object(Ssh, "exec_command")
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_exec_command_errors(self, mock_warn, mock_exec_command):
        org = self.device.organization
        lock_key = f"ow_monitoring_{org}_iperf3_check_{self._IPERF3_TEST_SERVER[0]}"
        self.addCleanup(cache.delete, lock_key)
        check = Check.objects.get(check_type=self._IPERF3, object_id=self.device.id)

        with self.subTest(
            "TCP command timeout skips UDP, disconnects, and releases lock"
        ):
            mock_exec_command.side_effect = CommandTimeoutException(
                "Command timed out after 30.0 seconds."
            )
            with patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=DeviceConnection.disconnect,
            ) as mock_disconnect:
                result = check.perform_check(store=True)
            self.assertIsNone(result)
            self.assertEqual(mock_exec_command.call_count, 1)
            self.assertEqual(mock_disconnect.call_count, 1)
            self.assertIsNone(cache.get(lock_key))
            self.assertEqual(self.metrics_qs.count(), 0)
            mock_warn.assert_called_once_with(
                f'Iperf3 check failed for "{self.device}", error - Command timed out after 30.0 seconds.'
            )
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest(
            "UDP command timeout disconnects, skips storing, and releases lock"
        ):
            mock_exec_command.side_effect = [
                (RESULT_TCP, 0),
                CommandTimeoutException("Command timed out after 30.0 seconds."),
            ]
            with patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=DeviceConnection.disconnect,
            ) as mock_disconnect:
                result = check.perform_check(store=True)
            self.assertIsNone(result)
            self.assertEqual(mock_exec_command.call_count, 2)
            self.assertEqual(mock_disconnect.call_count, 1)
            self.assertIsNone(cache.get(lock_key))
            self.assertEqual(self.metrics_qs.count(), 0)
            mock_warn.assert_called_once_with(
                f'Iperf3 check failed for "{self.device}", error - Command timed out after 30.0 seconds.'
            )
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        for error in (
            TimeoutError("timed out"),
            socket.timeout(),
            EOFError("EOF"),
            RuntimeError("Channel closed."),
        ):
            with self.subTest(f"exec_command {type(error).__name__} handled cleanly"):
                mock_exec_command.side_effect = error
                with patch.object(
                    DeviceConnection,
                    "disconnect",
                    autospec=True,
                    side_effect=DeviceConnection.disconnect,
                ) as mock_disconnect:
                    result = check.perform_check(store=True)
                self.assertIsNone(result)
                self.assertEqual(mock_exec_command.call_count, 1)
                self.assertEqual(mock_disconnect.call_count, 1)
                self.assertIsNone(cache.get(lock_key))
                expected_error = str(error) or type(error).__name__
                mock_warn.assert_called_once_with(
                    f'Iperf3 check failed for "{self.device}", error - {expected_error}'
                )
            mock_warn.reset_mock()
            mock_exec_command.reset_mock()

        with self.subTest("exit code 127 disconnects and releases lock"):
            mock_exec_command.side_effect = [("ash: iperf3: not found", 127)]
            with patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=DeviceConnection.disconnect,
            ) as mock_disconnect:
                result = check.perform_check(store=True)
            self.assertIsNone(result)
            self.assertEqual(mock_exec_command.call_count, 1)
            self.assertEqual(mock_disconnect.call_count, 1)
            self.assertIsNone(cache.get(lock_key))
            mock_warn.assert_called_once_with(
                f'Iperf3 is not installed on the "{self.device}", error - ash: iperf3: not found'
            )
        mock_warn.reset_mock()
        mock_exec_command.reset_mock()

        with self.subTest(
            "disconnect failure in finally logs warning without crashing"
        ):
            mock_exec_command.side_effect = CommandTimeoutException("timed out")
            with patch.object(
                DeviceConnection,
                "disconnect",
                side_effect=OSError("broken pipe"),
            ) as mock_disconnect:
                result = check.perform_check(store=True)
            self.assertIsNone(result)
            self.assertEqual(mock_disconnect.call_count, 1)
            self.assertIsNone(cache.get(lock_key))
            self.assertEqual(mock_warn.call_count, 2)
            mock_warn.assert_has_calls(
                [
                    call(f'Iperf3 check failed for "{self.device}", error - timed out'),
                    call(
                        f'Failed to close DeviceConnection for "{self.device}", error - broken pipe'
                    ),
                ]
            )

    @patch.object(Ssh, "exec_command")
    def test_iperf3_check_soft_time_limit_and_lock_ownership(self, mock_exec_command):
        org = self.device.organization
        lock_key = f"ow_monitoring_{org}_iperf3_check_{self._IPERF3_TEST_SERVER[0]}"
        self.addCleanup(cache.delete, lock_key)
        check = Check.objects.get(check_type=self._IPERF3, object_id=self.device.id)
        original_disconnect = DeviceConnection.disconnect

        with self.subTest(
            "SoftTimeLimitExceeded propagates after disconnect and unlock"
        ):
            cache.delete(lock_key)
            mock_exec_command.side_effect = SoftTimeLimitExceeded()
            with patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=original_disconnect,
            ) as mock_disconnect:
                with self.assertRaises(SoftTimeLimitExceeded):
                    check.perform_check(store=True)
            self.assertEqual(mock_exec_command.call_count, 1)
            self.assertEqual(mock_disconnect.call_count, 1)
            self.assertIsNone(cache.get(lock_key))
        mock_exec_command.reset_mock(side_effect=True)

        with self.subTest(
            "SoftTimeLimitExceeded during disconnect skips storing and releases lock"
        ):
            cache.delete(lock_key)
            mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]

            def _disconnect_timeout(conn):
                original_disconnect(conn)
                raise SoftTimeLimitExceeded()

            with patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=_disconnect_timeout,
            ) as mock_disconnect:
                with patch.object(
                    Iperf3, "timed_store", autospec=True
                ) as mock_timed_store:
                    with self.assertRaises(SoftTimeLimitExceeded):
                        check.perform_check()
            self.assertEqual(mock_exec_command.call_count, 2)
            self.assertEqual(mock_disconnect.call_count, 1)
            mock_timed_store.assert_not_called()
            self.assertEqual(self.metrics_qs.count(), 0)
            self.assertIsNone(cache.get(lock_key))
        mock_exec_command.reset_mock(side_effect=True)

        with self.subTest("expired lock overwritten by another check is not deleted"):
            cache.delete(lock_key)
            responses = iter([(RESULT_TCP, 0), (RESULT_UDP, 0)])

            def _overwrite_lock(*args, **kwargs):
                cache.set(lock_key, "other-device:token")
                return next(responses)

            mock_exec_command.side_effect = _overwrite_lock
            result = check.perform_check()
            self.assertEqual(result["iperf3_result"], 1)
            self.assertEqual(cache.get(lock_key), "other-device:token")
            cache.delete(lock_key)

        with self.subTest("atomic lock release deletes only matching owner"):
            cache.delete(lock_key)
            acquired, encoded_value = Iperf3._acquire_server_lock(
                lock_key, "device-a:token-1", timeout=60
            )
            self.assertTrue(acquired)
            wrong_encoded_value = (
                cache.client.encode("device-b:token-2")
                if encoded_value is not None
                else None
            )
            Iperf3._release_server_lock(
                lock_key, "device-b:token-2", wrong_encoded_value
            )
            self.assertEqual(cache.get(lock_key), "device-a:token-1")
            Iperf3._release_server_lock(lock_key, "device-a:token-1", encoded_value)
            self.assertIsNone(cache.get(lock_key))

        with self.subTest("non-deterministic encode still releases matching lock"):
            cache.delete(lock_key)
            if hasattr(cache, "client") and hasattr(cache.client, "encode"):
                original_encode = cache.client.encode
                with patch.object(
                    cache.client,
                    "encode",
                    side_effect=[original_encode("v1"), original_encode("v2")],
                ) as mock_encode:
                    acquired, encoded_value = Iperf3._acquire_server_lock(
                        lock_key, "device-a:token-1", timeout=60
                    )
                    self.assertTrue(acquired)
                    self.assertIsNotNone(encoded_value)
                    Iperf3._release_server_lock(
                        lock_key, "device-a:token-1", encoded_value
                    )
                self.assertEqual(mock_encode.call_count, 1)
                self.assertIsNone(cache.get(lock_key))

        with self.subTest("ShardClient NotImplementedError falls back to cache API"):
            cache.delete(lock_key)
            shard_client = SimpleNamespace(
                get_client=Mock(side_effect=NotImplementedError),
                make_key=lambda key: key,
                encode=lambda value: value.encode(),
            )
            with patch.object(
                Iperf3, "_get_django_redis_client", return_value=shard_client
            ):
                acquired, encoded_value = Iperf3._acquire_server_lock(
                    lock_key, "device-a:token-1", timeout=60
                )
                self.assertTrue(acquired)
                self.assertIsNone(encoded_value)
                Iperf3._release_server_lock(lock_key, "device-a:token-1", encoded_value)
                self.assertIsNone(cache.get(lock_key))
                cache.set(lock_key, "device-a:token-1")
                Iperf3._release_server_lock(
                    lock_key, "device-a:token-1", b"stale-bytes"
                )
            self.assertIsNone(cache.get(lock_key))

        with self.subTest("SoftTimeLimitExceeded during redis eval propagates"):
            cache.delete(lock_key)
            mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
            if hasattr(cache, "client") and hasattr(cache.client, "get_client"):
                redis_client = cache.client.get_client(write=True)
                with patch.object(
                    redis_client, "eval", side_effect=SoftTimeLimitExceeded()
                ):
                    with self.assertRaises(SoftTimeLimitExceeded):
                        check.perform_check()
            else:
                fake_redis = Mock()
                fake_redis.eval.side_effect = SoftTimeLimitExceeded()
                fake_client = SimpleNamespace(
                    get_client=Mock(return_value=fake_redis),
                    make_key=lambda key: key,
                    encode=lambda value: value.encode(),
                )
                with patch.object(
                    Iperf3, "_get_django_redis_client", return_value=fake_client
                ):
                    with self.assertRaises(SoftTimeLimitExceeded):
                        Iperf3._release_server_lock(
                            lock_key, "device-a:token-1", b"tok"
                        )
            cache.delete(lock_key)

        with self.subTest("redis eval error during lock release logs warning"):
            cache.delete(lock_key)
            mock_exec_command.side_effect = [(RESULT_TCP, 0), (RESULT_UDP, 0)]
            if hasattr(cache, "client") and hasattr(cache.client, "get_client"):
                redis_client = cache.client.get_client(write=True)
                with patch.object(iperf3_logger, "warning") as mock_warn:
                    with patch.object(
                        redis_client, "eval", side_effect=RuntimeError("ACL denied")
                    ):
                        result = check.perform_check()
            else:
                fake_redis = Mock()
                fake_redis.eval.side_effect = RuntimeError("ACL denied")
                fake_client = SimpleNamespace(
                    get_client=Mock(return_value=fake_redis),
                    make_key=lambda key: key,
                    encode=lambda value: value.encode(),
                )
                with patch.object(iperf3_logger, "warning") as mock_warn:
                    with patch.object(
                        Iperf3, "_get_django_redis_client", return_value=fake_client
                    ):
                        cache.set(lock_key, "device-a:token-1")
                        Iperf3._release_server_lock(
                            lock_key, "device-a:token-1", b"tok"
                        )
                result = {"iperf3_result": 1}
            self.assertEqual(result["iperf3_result"], 1)
            mock_warn.assert_called_once_with(
                f'Failed to release iperf3 server lock "{lock_key}", error - ACL denied'
            )
            cache.delete(lock_key)

        with self.subTest("redis set error respects cache IGNORE_EXCEPTIONS"):
            fake_redis = Mock()
            fake_redis.set.side_effect = RuntimeError("redis down")
            fake_client = SimpleNamespace(
                get_client=Mock(return_value=fake_redis),
                make_key=lambda key: key,
                encode=lambda value: value.encode(),
            )
            cache_backend = cache._connections[cache._alias]
            with patch.object(
                Iperf3, "_get_django_redis_client", return_value=fake_client
            ):
                with patch.object(iperf3_logger, "warning") as mock_warn:
                    with patch.object(
                        cache_backend, "_ignore_exceptions", True, create=True
                    ):
                        result = Iperf3._acquire_server_lock(
                            lock_key, "device-a:token-1", timeout=60
                        )
                self.assertEqual(result, (False, None))
                mock_warn.assert_called_once_with(
                    f'Failed to acquire iperf3 server lock "{lock_key}", error - redis down'
                )
                with patch.object(
                    cache_backend, "_ignore_exceptions", False, create=True
                ):
                    with self.assertRaisesRegex(RuntimeError, "redis down"):
                        Iperf3._acquire_server_lock(
                            lock_key, "device-a:token-1", timeout=60
                        )

    @patch.object(Iperf3, "_get_command_timeout", return_value=0.1)
    @patch.object(iperf3_logger, "warning")
    def test_iperf3_check_stalled_ssh_transport_aborts_within_timeout(
        self, mock_warn, mock_get_timeout
    ):
        class _UnresponsiveTransport:
            def __init__(self):
                self.channel = None
                self.closed = False
                self.active = True
                self.logger = logging.getLogger("paramiko.transport")

            def get_log_channel(self):
                return self.logger.name

            def get_exception(self):
                return None

            def open_session(
                self, window_size=None, max_packet_size=None, timeout=None
            ):
                self.channel = paramiko.Channel(0)
                self.channel._set_transport(self)
                self.channel.remote_chanid = 0
                self.channel.active = True
                return self.channel

            def _send_user_message(self, message):
                pass

            def _unlink_channel(self, chanid):
                pass

            def is_active(self):
                return self.active and not self.closed

            def close(self):
                if self.closed:
                    return
                self.closed = True
                self.active = False
                if self.channel is not None:
                    self.channel._unlink()

        org = self.device.organization
        lock_key = f"ow_monitoring_{org}_iperf3_check_{self._IPERF3_TEST_SERVER[0]}"
        self.addCleanup(cache.delete, lock_key)
        check = Check.objects.get(check_type=self._IPERF3, object_id=self.device.id)
        transport = _UnresponsiveTransport()

        def _fake_connect(ssh_self):
            ssh_self.shell = paramiko.SSHClient()
            ssh_self.shell._transport = transport

        safety_fired = False

        def _trigger_safety():
            nonlocal safety_fired
            safety_fired = True
            transport.close()

        safety_timer = threading.Timer(2.0, _trigger_safety)
        safety_timer.daemon = True
        original_exec_command = Ssh.exec_command
        ssh_elapsed = None

        def _timed_exec_command(ssh_self, *args, **kwargs):
            nonlocal ssh_elapsed
            safety_timer.start()
            start = time.monotonic()
            try:
                return original_exec_command(ssh_self, *args, **kwargs)
            finally:
                ssh_elapsed = time.monotonic() - start
                safety_timer.cancel()

        try:
            with patch.object(
                Ssh, "connect", autospec=True, side_effect=_fake_connect
            ), patch.object(
                Ssh, "exec_command", autospec=True, side_effect=_timed_exec_command
            ), patch.object(
                DeviceConnection,
                "disconnect",
                autospec=True,
                side_effect=DeviceConnection.disconnect,
            ) as mock_disconnect:
                result = check.perform_check(store=True)
        finally:
            safety_timer.cancel()
            if safety_timer.is_alive():
                safety_timer.join(timeout=1)
        self.assertIsNone(result)
        self.assertTrue(transport.closed)
        self.assertEqual(mock_disconnect.call_count, 1)
        self.assertIsNotNone(ssh_elapsed)
        self.assertFalse(safety_fired)
        self.assertLess(ssh_elapsed, 1.0)
        self.assertIsNone(cache.get(lock_key))
        self.assertEqual(self.metrics_qs.count(), 0)
        mock_warn.assert_called_once_with(
            f'Iperf3 check failed for "{self.device}", '
            "error - Command timed out after 0.1 seconds."
        )

    @patch.object(iperf3_logger, "warning")
    def test_iperf3_exec_command_watchdog_edge_cases(self, mock_warn):
        check = Check.objects.get(check_type=self._IPERF3, object_id=self.device.id)
        iperf3_check = check.check_instance

        with self.subTest("disconnect failure inside watchdog still times out cleanly"):
            abort_called = threading.Event()

            def _failing_disconnect():
                abort_called.set()
                raise OSError("close failed")

            def _wait_for_abort(*args, **kwargs):
                abort_called.wait(timeout=1)
                raise RuntimeError("Channel closed.")

            device_connection = SimpleNamespace(
                connector_instance=SimpleNamespace(exec_command=_wait_for_abort),
                disconnect=_failing_disconnect,
            )
            result = iperf3_check._exec_command(
                device_connection, "iperf3", timeout=0.05
            )
            self.assertTrue(abort_called.is_set())
            self.assertIsNone(result)
            mock_warn.assert_has_calls(
                [
                    call(
                        "Failed to abort timed-out iperf3 command for "
                        f'"{self.device}", error - close failed'
                    ),
                    call(
                        f'Iperf3 check failed for "{self.device}", '
                        "error - Command timed out after 0.05 seconds."
                    ),
                ],
                any_order=True,
            )
            self.assertEqual(mock_warn.call_count, 2)
        mock_warn.reset_mock()

        with self.subTest(
            "exec_command returning after watchdog abort still times out"
        ):
            abort_called = threading.Event()

            def _disconnect():
                abort_called.set()

            def _return_after_abort(*args, **kwargs):
                abort_called.wait(timeout=1)
                return ("", -1)

            device_connection = SimpleNamespace(
                connector_instance=SimpleNamespace(exec_command=_return_after_abort),
                disconnect=_disconnect,
            )
            result = iperf3_check._exec_command(
                device_connection, "iperf3", timeout=0.05
            )
            self.assertTrue(abort_called.is_set())
            self.assertIsNone(result)
            mock_warn.assert_called_once_with(
                f'Iperf3 check failed for "{self.device}", '
                "error - Command timed out after 0.05 seconds."
            )
