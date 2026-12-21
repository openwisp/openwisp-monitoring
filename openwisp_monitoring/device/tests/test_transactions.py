from unittest.mock import patch

from django.db import transaction
from django.urls import reverse
from openwisp_notifications.signals import notify
from swapper import load_model

from openwisp_controller.config.signals import config_status_changed
from openwisp_controller.connection.tests.base import CreateConnectionsMixin
from openwisp_utils.tests import catch_signal

from ...check.classes import Ping
from ...check.classes.config_applied import ConfigApplied
from ...check.tasks import perform_check as perform_check_task
from ...check.tests import _FPING_REACHABLE, _FPING_UNREACHABLE
from ..tasks import trigger_device_critical_checks
from . import DeviceMonitoringTransactionTestcase

Check = load_model("check", "Check")
DeviceMonitoring = load_model("device_monitoring", "DeviceMonitoring")
DeviceConnection = load_model("connection", "DeviceConnection")
Credentials = load_model("connection", "Credentials")
Check = load_model("check", "Check")


class TestTransactions(CreateConnectionsMixin, DeviceMonitoringTransactionTestcase):
    def _delete_non_ping_checks(self):
        Check.objects.exclude(name="Ping").delete()
        self.assertEqual(Check.objects.count(), 1)

    @patch("openwisp_monitoring.check.tasks.perform_check.delay")
    def test_config_status_changed_receiver(self, mock_method):
        c = self._create_config(status="applied", organization=self._create_org())
        c.config = {"general": {"description": "test"}}
        c.full_clean()
        with catch_signal(config_status_changed) as handler:
            c.save()
            handler.assert_called_once()
        self.assertEqual(c.status, "modified")
        self.assertEqual(mock_method.call_count, 1)

    @patch("openwisp_monitoring.device.tasks.handle_disabled_organization.delay")
    def test_organization_disabled_signal_dispatch(self, mocked_task):
        with self.subTest("creating a disabled organization sends no signal"):
            org = self._create_org(is_active=False)
            mocked_task.assert_not_called()
        with self.subTest("disabling an active organization dispatches once"):
            org.is_active = True
            org.save()
            org.is_active = False
            org.save()
            mocked_task.assert_called_once_with(str(org.pk))
        with self.subTest("re-saving an already disabled organization is a no-op"):
            mocked_task.reset_mock()
            org.save()
            mocked_task.assert_not_called()
        with self.subTest("re-enabling an organization does not dispatch"):
            org.is_active = True
            org.save()
            mocked_task.assert_not_called()

    @patch("openwisp_monitoring.check.tasks.perform_check.delay")
    def test_config_status_changed_receiver_disabled_organization(self, mock_method):
        org = self._create_org()
        config = self._create_config(status="applied", organization=org)
        org.__class__.objects.filter(pk=org.pk).update(is_active=False)
        config.config = {"general": {"description": "test"}}
        config.full_clean()
        mock_method.reset_mock()
        with catch_signal(config_status_changed) as handler:
            config.save()
            handler.assert_called_once()
        self.assertEqual(config.status, "modified")
        mock_method.assert_called_once()
        with patch.object(ConfigApplied, "timed_check") as timed_check:
            perform_check_task(mock_method.call_args.args[0])
        timed_check.assert_not_called()

    @patch("openwisp_monitoring.check.tasks.perform_check.delay")
    def test_config_status_changed_receiver_deactivated_device(self, mock_method):
        config = self._create_config(status="applied", organization=self._create_org())
        config.device.deactivate()
        config.config = {"general": {"description": "test"}}
        config.full_clean()
        mock_method.reset_mock()
        with catch_signal(config_status_changed) as handler:
            config.save()
            handler.assert_called_once()
        self.assertEqual(config.status, "modified")
        mock_method.assert_called_once()
        with patch.object(ConfigApplied, "timed_check") as timed_check:
            perform_check_task(mock_method.call_args.args[0])
        timed_check.assert_not_called()

    @patch.object(Check, "perform_check")
    def test_is_working_changed_disabled_organization(self, perform_check):
        org = self._create_org()
        device = self._create_device(organization=org)
        monitoring = device.monitoring
        monitoring.status = "ok"
        monitoring.save()
        self._delete_non_ping_checks()
        org.is_active = False
        org.save()
        credentials = Credentials.objects.create()
        connection = DeviceConnection.objects.create(
            credentials=credentials, device=device
        )
        connection.is_working = False
        connection.save()
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    def test_is_working_changed_deactivated_device(self, perform_check):
        device = self._create_device(organization=self._create_org())
        monitoring = device.monitoring
        monitoring.status = "ok"
        monitoring.save()
        self._delete_non_ping_checks()
        device.deactivate()
        credentials = Credentials.objects.create()
        connection = DeviceConnection.objects.create(
            credentials=credentials, device=device
        )
        connection.is_working = False
        connection.save()
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    def test_trigger_device_critical_checks_disabled_organization(self, perform_check):
        monitoring = self._create_device_monitoring()
        org = monitoring.device.organization
        org.is_active = False
        org.save()
        trigger_device_critical_checks.delay(monitoring.device.pk)
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    def test_trigger_device_critical_checks_deactivated_device(self, perform_check):
        monitoring = self._create_device_monitoring()
        monitoring.device.deactivate()
        trigger_device_critical_checks.delay(monitoring.device.pk)
        perform_check.assert_not_called()

    @patch.object(Ping, "_command", return_value=_FPING_REACHABLE)
    def test_trigger_device_recovery_task(self, mocked_method):
        d = self._create_device(organization=self._create_org())
        d.management_ip = "10.40.0.5"
        d.save()
        data = self._data()
        # Creation of resources, clients and traffic metrics can be avoided here
        # as they are not involved. This speeds up the test by reducing requests made.
        del data["resources"]
        del data["interfaces"]
        self._delete_non_ping_checks()
        d.monitoring.update_status("critical")
        url = reverse("monitoring:api_device_metric", args=[d.pk])
        url = "{0}?key={1}".format(url, d.key)
        with patch.object(Check, "perform_check") as mock:
            self._post_data(d.id, d.key, data)
            mock.assert_called_once()

    @patch.object(Ping, "_command", return_value=_FPING_UNREACHABLE)
    def test_trigger_device_recovery_task_regression(self, mocked_ping):
        dm = self._create_device_monitoring()
        dm.device.management_ip = None
        dm.device.save()
        with patch.object(DeviceMonitoring, "update_status") as mocked_update_status:
            trigger_device_critical_checks.delay(dm.device.pk)
        self.assertTrue(Check.objects.exists())
        # we expect update_status() to be called twice (by the check)
        # and not a third time directly by our code
        self.assertEqual(mocked_update_status.call_count, 2)

    @patch.object(Check, "perform_check")
    def test_is_working_false_true(self, perform_check):
        d = self._create_device()
        dm = d.monitoring
        dm.update_status("unknown")
        self._delete_non_ping_checks()
        c = Credentials.objects.create()
        dc = DeviceConnection.objects.create(credentials=c, device=d, is_working=False)
        self.assertFalse(dc.is_working)
        dc.is_working = True
        dc.save()
        perform_check.assert_called_once()

    @patch.object(Check, "perform_check")
    def test_is_working_changed_to_false(self, perform_check):
        d = self._create_device()
        dm = d.monitoring
        dm.update_status("ok")
        self._delete_non_ping_checks()
        c = Credentials.objects.create()
        dc = DeviceConnection.objects.create(credentials=c, device=d)
        dc.is_working = False
        dc.save()
        perform_check.assert_called_once()

    @patch.object(Check, "perform_check")
    @patch.object(notify, "send")
    def test_is_working_none_true(self, notify_send, perform_check):
        d = self._create_device()
        dm = d.monitoring
        dm.update_status("unknown")
        self._delete_non_ping_checks()
        c = Credentials.objects.create()
        dc = DeviceConnection.objects.create(credentials=c, device=d)
        self.assertIsNone(dc.is_working)
        dc.is_working = True
        dc.save()
        notify_send.assert_not_called()
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    @patch.object(notify, "send")
    def test_is_working_changed_unable_to_connect(self, notify_send, perform_check):
        ckey = self._create_credentials_with_key(port=self.ssh_server.port)
        dc = self._create_device_connection(credentials=ckey)
        dc.is_working = True
        dc.save()
        notify_send.assert_not_called()
        perform_check.assert_not_called()

        d = self.device_model.objects.first()
        d.monitoring.update_status("ok")
        self._delete_non_ping_checks()
        dc.is_working = False
        dc.failure_reason = "[Errno None] Unable to connect to port 5555 on 127.0.0.1"
        dc.full_clean()
        dc.save()
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    @patch.object(notify, "send")
    def test_is_working_changed_timed_out(self, notify_send, perform_check):
        ckey = self._create_credentials_with_key(port=self.ssh_server.port)
        dc = self._create_device_connection(credentials=ckey, is_working=None)
        self.assertIsNone(dc.is_working)
        dc.is_working = True
        dc.save()
        perform_check.assert_not_called()

        d = self.device_model.objects.first()
        d.monitoring.update_status("ok")
        self._delete_non_ping_checks()
        dc.is_working = False
        dc.failure_reason = "timed out"
        dc.full_clean()
        dc.save()
        perform_check.assert_not_called()

    @patch.object(Check, "perform_check")
    @patch.object(notify, "send")
    def test_is_working_no_recovery_notification(self, notify_send, perform_check):
        ckey = self._create_credentials_with_key(port=self.ssh_server.port)
        dc = self._create_device_connection(credentials=ckey, is_working=True)
        d = self.device_model.objects.first()
        d.monitoring.update_status("ok")
        dc.refresh_from_db()
        self._delete_non_ping_checks()
        failure_reason = "[Errno None] Unable to connect to port 5555 on 127.0.0.1"
        self.assertTrue(dc.is_working)
        dc.failure_reason = failure_reason
        dc.is_working = False
        dc.save()
        # Recovery is made
        dc.failure_reason = ""
        dc.is_working = True
        dc.save()
        perform_check.assert_not_called()

    @patch("openwisp_monitoring.device.tasks.handle_disabled_organization.delay")
    def test_organization_cleanup_is_dispatched_after_commit(self, mocked_task):
        organization = self._create_org()
        with transaction.atomic():
            organization.is_active = False
            organization.save(update_fields=["is_active"])
            mocked_task.assert_not_called()
        mocked_task.assert_called_once_with(str(organization.pk))

    @patch("openwisp_monitoring.device.tasks.handle_disabled_organization.delay")
    def test_organization_cleanup_is_not_dispatched_after_rollback(self, mocked_task):
        organization = self._create_org()
        with transaction.atomic():
            organization.is_active = False
            organization.save(update_fields=["is_active"])
            transaction.set_rollback(True)
        organization.refresh_from_db()
        self.assertEqual(organization.is_active, True)
        mocked_task.assert_not_called()
