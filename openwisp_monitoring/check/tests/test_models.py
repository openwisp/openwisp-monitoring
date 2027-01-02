from datetime import date, timedelta
from unittest.mock import patch
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from django.core import serializers
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import TransactionTestCase, tag
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now
from freezegun import freeze_time
from swapper import load_model

from openwisp_controller.config.tests.utils import CreateDeviceMixin

from ...device.tests import TestDeviceMonitoringMixin
from .. import settings as app_settings
from ..classes import ConfigApplied, Iperf3, Ping, WifiClients
from ..tasks import auto_create_check, run_checks
from . import AutoWifiClientCheck

Check = load_model("check", "Check")
Metric = load_model("monitoring", "Metric")
AlertSettings = load_model("monitoring", "AlertSettings")
Device = load_model("config", "device")
DeviceGroup = load_model("config", "DeviceGroup")
Notification = load_model("openwisp_notifications", "Notification")


# These tests trigger threshold checks inside Metric.write(), which read the new
# point immediately. That is unreliable with UDP writes, so keep them in the TCP
# runs only.
@tag("flaky_with_udp_writes")
class TestModels(AutoWifiClientCheck, TestDeviceMonitoringMixin, TransactionTestCase):
    _PING = app_settings.CHECK_CLASSES[0][0]
    _CONFIG_APPLIED = app_settings.CHECK_CLASSES[1][0]
    _IPERF3 = app_settings.CHECK_CLASSES[2][0]
    _WIFI_CLIENTS = app_settings.CHECK_CLASSES[3][0]
    _DATA_COLLECTED = app_settings.CHECK_CLASSES[4][0]

    def test_check_str(self):
        c = Check(name="Test check")
        self.assertEqual(str(c), c.name)

    def test_params_support_django_json_encoder_values(self):
        # date requires DjangoJSONEncoder, default JSONEncoder cannot serialize it.
        check = Check.objects.create(
            name="Test check",
            check_type=self._PING,
            params={"date": date(2026, 5, 14)},
        )
        check.refresh_from_db()
        self.assertEqual(check.params["date"], "2026-05-14")

    def test_check_no_content_type(self):
        c = Check(name="Ping class check", check_type=self._PING)
        m = c.check_instance._get_metric()
        self.assertEqual(m, Metric.objects.first())

    def test_check_str_with_relation(self):
        obj = self._create_user()
        c = Check(name="Check", content_object=obj)
        expected = "{0} (User: {1})".format(c.name, obj)
        self.assertEqual(str(c), expected)

    def test_check_class(self):
        with self.subTest("Test Ping check Class"):
            c = Check(name="Ping class check", check_type=self._PING)
            self.assertEqual(c.check_class, Ping)
        with self.subTest("Test Configuration Applied check Class"):
            c = Check(
                name="Configuration Applied class check",
                check_type=self._CONFIG_APPLIED,
            )
            self.assertEqual(c.check_class, ConfigApplied)
        with self.subTest("Test Iperf3 check Class"):
            c = Check(
                name="Iperf3 class check",
                check_type=self._IPERF3,
            )
            self.assertEqual(c.check_class, Iperf3)
        with self.subTest("Test WiFi Client check Class"):
            c = Check(
                name="WiFi Clients class check",
                check_type=self._WIFI_CLIENTS,
            )
            self.assertEqual(c.check_class, WifiClients)

    def test_base_check_class(self):
        path = "openwisp_monitoring.check.classes.base.BaseCheck"
        c = Check(name="Base check", check_type=path)
        i = c.check_instance
        i.validate_params()
        with self.assertRaises(NotImplementedError):
            i.check()

    def test_check_instance(self):
        obj = self._create_device(organization=self._create_org())
        with self.subTest("Test Ping check instance"):
            c = Check(
                name="Ping class check",
                check_type=self._PING,
                content_object=obj,
                params={},
            )
            i = c.check_instance
            self.assertIsInstance(i, Ping)
            self.assertEqual(i.related_object, obj)
            self.assertEqual(i.params, c.params)
        with self.subTest("Test Configuration Applied check instance"):
            c = Check(
                name="Configuration Applied class check",
                check_type=self._CONFIG_APPLIED,
                content_object=obj,
                params={},
            )
            i = c.check_instance
            self.assertIsInstance(i, ConfigApplied)
            self.assertEqual(i.related_object, obj)
            self.assertEqual(i.params, c.params)

        with self.subTest("Test Iperf3 check instance"):
            c = Check(
                name="Iperf3 class check",
                check_type=self._IPERF3,
                content_object=obj,
                params={},
            )
            i = c.check_instance
            self.assertIsInstance(i, Iperf3)
            self.assertEqual(i.related_object, obj)
            self.assertEqual(i.params, c.params)

        with self.subTest("Test WiFi Client check instance"):
            c = Check(
                name="WiFi Clients class check",
                check_type=self._WIFI_CLIENTS,
                content_object=obj,
                params={},
            )
            i = c.check_instance
            self.assertIsInstance(i, WifiClients)
            self.assertEqual(i.related_object, obj)
            self.assertEqual(i.params, c.params)

    def test_validation(self):
        with self.subTest("Test Ping check validation"):
            check = Check(name="Ping check", check_type=self._PING, params={})
            try:
                check.full_clean()
            except ValidationError as e:
                self.assertIn("device", str(e))
            else:
                self.fail("ValidationError not raised")
        with self.subTest("Test Configuration Applied check validation"):
            check = Check(
                name="Config check", check_type=self._CONFIG_APPLIED, params={}
            )
            try:
                check.full_clean()
            except ValidationError as e:
                self.assertIn("device", str(e))
            else:
                self.fail("ValidationError not raised")

    def test_auto_check_creation(self):
        self.assertEqual(Check.objects.count(), 0)
        d = self._create_device(organization=self._create_org())
        self.assertEqual(Check.objects.count(), 5)
        with self.subTest("Test AUTO_PING"):
            c1 = Check.objects.filter(check_type=self._PING).first()
            self.assertEqual(c1.content_object, d)
            self.assertEqual(self._PING, c1.check_type)
        with self.subTest("Test AUTO_CONFIG_CHECK"):
            c2 = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
            self.assertEqual(c2.content_object, d)
            self.assertEqual(self._CONFIG_APPLIED, c2.check_type)
        with self.subTest("Test AUTO_IPERF3"):
            c3 = Check.objects.filter(check_type=self._IPERF3).first()
            self.assertEqual(c3.content_object, d)
            self.assertEqual(self._IPERF3, c3.check_type)
        with self.subTest("Test AUTO_WIFI_CLIENTS_CHECK"):
            c1 = Check.objects.filter(check_type=self._WIFI_CLIENTS).first()
            self.assertEqual(c1.content_object, d)
            self.assertEqual(self._WIFI_CLIENTS, c1.check_type)
        with self.subTest("Test AUTO_DATA_COLLECTED_CHECK"):
            c1 = Check.objects.filter(check_type=self._DATA_COLLECTED).first()
            self.assertEqual(c1.content_object, d)
            self.assertEqual(self._DATA_COLLECTED, c1.check_type)

    def test_device_deleted(self):
        self.assertEqual(Check.objects.count(), 0)
        d = self._create_device(organization=self._create_org())
        self.assertEqual(Check.objects.count(), 5)
        d.delete(check_deactivated=False)
        self.assertEqual(Check.objects.count(), 0)

    def test_config_modified_device_problem(self):
        self._create_admin()
        self.assertEqual(Check.objects.count(), 0)
        with freeze_time(
            now() - timedelta(minutes=app_settings.CONFIG_CHECK_INTERVAL + 10)
        ):
            self._create_config(status="modified", organization=self._create_org())
        d = Device.objects.first()
        d.monitoring.update_status("ok")
        self.assertEqual(Check.objects.count(), 5)
        self.assertEqual(Metric.objects.filter(object_id=d.id).count(), 0)
        self.assertEqual(AlertSettings.objects.count(), 0)
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        with freeze_time(now() - timedelta(minutes=10)):
            check.perform_check()
        self.assertEqual(Metric.objects.filter(object_id=d.id).count(), 1)
        self.assertEqual(AlertSettings.objects.count(), 1)
        # Check needs to be run again without mocking time for threshold crossed
        check.perform_check()
        m = Metric.objects.filter(configuration="config_applied").first()
        self.assertEqual(m.content_object, d)
        self.assertEqual(m.key, "config_applied")
        dm = d.monitoring
        dm.refresh_from_db()
        m.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(m.is_healthy, False)
        self.assertEqual(m.is_healthy_tolerant, False)
        self.assertEqual(dm.status, "problem")
        self.assertEqual(Notification.objects.count(), 1)

    def test_config_error(self):
        """Test that ConfigApplied checks are skipped when device config status is errored."""
        self._create_admin()
        self.assertEqual(Check.objects.count(), 0)
        start_time = now()
        with freeze_time(
            start_time - timedelta(minutes=app_settings.CONFIG_CHECK_INTERVAL + 10)
        ):
            self._create_config(status="error", organization=self._create_org())
        dm = Device.objects.first().monitoring
        dm.update_status("ok")
        self.assertEqual(Check.objects.count(), 5)
        self.assertEqual(Metric.objects.filter(object_id=dm.id).count(), 0)
        self.assertEqual(AlertSettings.objects.count(), 0)
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        with freeze_time(start_time):
            self.assertEqual(check.perform_check(), 0)
        # Check needs to be run again without mocking time for threshold crossed
        with freeze_time(start_time + timedelta(minutes=10)):
            self.assertEqual(check.perform_check(), 0)
        self.assertEqual(Metric.objects.filter(object_id=dm.device_id).count(), 1)
        m = Metric.objects.filter(object_id=dm.device_id).first()
        self.assertEqual(m.is_healthy, False)
        self.assertEqual(m.is_healthy_tolerant, False)
        self.assertEqual(AlertSettings.objects.count(), 1)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "problem")
        self.assertEqual(Notification.objects.filter(actor_object_id=m.id).count(), 0)
        # Check config recovery
        with freeze_time(start_time + timedelta(minutes=11)):
            dm.device.config.set_status_applied()
        # We are once again querying for the check to override the cached property check_instance
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        # must be performed multiple times to trepass tolerance
        with freeze_time(start_time + timedelta(minutes=15)):
            self.assertEqual(check.perform_check(), 1)
        with freeze_time(start_time + timedelta(minutes=25)):
            self.assertEqual(check.perform_check(), 1)
        dm.refresh_from_db()
        self.assertEqual(dm.status, "ok")
        self.assertEqual(Notification.objects.filter(actor_object_id=m.id).count(), 1)

    @patch(
        "openwisp_monitoring.device.base.models.app_settings.CRITICAL_DEVICE_METRICS",
        [{"key": "config_applied", "field_name": "config_applied"}],
    )
    def test_config_check_critical_metric(self):
        with freeze_time(
            now() - timedelta(minutes=app_settings.CONFIG_CHECK_INTERVAL + 6)
        ):
            self._create_config(status="modified", organization=self._create_org())
        self.assertEqual(Check.objects.count(), 5)
        d = Device.objects.first()
        dm = d.monitoring
        dm.update_status("ok")
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        check.perform_check()
        self.assertEqual(
            Metric.objects.filter(configuration="config_applied").count(), 1
        )
        self.assertEqual(AlertSettings.objects.count(), 1)
        m = Metric.objects.filter(configuration="config_applied").first()
        self.assertTrue(dm.is_metric_critical(m))
        # must be executed twice to trepass the tolerance
        with freeze_time(now() - timedelta(minutes=6)):
            check.perform_check()
        check.perform_check()
        dm.refresh_from_db()
        self.assertEqual(dm.status, "critical")

    def test_no_duplicate_check_created(self):
        self._create_config(organization=self._create_org())
        self.assertEqual(Check.objects.count(), 5)
        d = Device.objects.first()
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._PING,
            check_name="Ping",
        )
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._CONFIG_APPLIED,
            check_name="Configuration Applied",
        )
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._IPERF3,
            check_name="Iperf3",
        )
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._WIFI_CLIENTS,
            check_name="Wifi Clients",
        )
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._WIFI_CLIENTS,
            check_name="Wifi Clients",
        )
        auto_create_check.delay(
            model=Device.__name__.lower(),
            app_label=Device._meta.app_label,
            object_id=str(d.pk),
            check_type=self._DATA_COLLECTED,
            check_name="Monitoring Data Collected",
        )
        self.assertEqual(Check.objects.count(), 5)

    def test_device_unreachable_no_config_check(self):
        self._create_config(status="modified", organization=self._create_org())
        d = self.device_model.objects.first()
        d.monitoring.update_status("critical")
        self.assertEqual(Check.objects.count(), 5)
        c2 = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        c2.perform_check()
        self.assertEqual(Metric.objects.filter(object_id=d.id).count(), 0)
        self.assertIsNone(c2.perform_check())

    def test_device_unknown_no_config_check(self):
        self._create_admin()
        self._create_config(status="modified", organization=self._create_org())
        d = self.device_model.objects.first()
        d.monitoring.update_status("unknown")
        self.assertEqual(Check.objects.count(), 5)
        c2 = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        c2.perform_check()
        self.assertEqual(Metric.objects.filter(object_id=d.id).count(), 0)
        self.assertEqual(Notification.objects.count(), 0)
        self.assertIsNone(c2.perform_check())

    def test_device_organization_disabled_check_not_performed(self):
        self._create_config(
            status="modified", organization=self._create_org(is_active=False)
        )
        self.assertEqual(Check.objects.count(), 5)
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        with patch(f"{self._CONFIG_APPLIED}.check") as mocked_check:
            check.perform_check()
        mocked_check.assert_not_called()

    def test_deactivated_device_check_not_performed(self):
        config = self._create_config(status="modified", organization=self._create_org())
        self.assertEqual(Check.objects.filter(is_active=True).count(), 5)
        config.device.deactivate()
        config.set_status_deactivated()
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        with patch(f"{self._CONFIG_APPLIED}.check") as mocked_check:
            check.perform_check()
        mocked_check.assert_not_called()

    def test_config_check_problem_with_interval(self):
        self._create_admin()
        d = self._create_device(organization=self._create_org())
        self._create_config(device=d)
        check = Check.objects.filter(check_type=self._CONFIG_APPLIED).first()
        self.assertEqual(Check.objects.count(), 5)
        self.assertEqual(AlertSettings.objects.count(), 0)
        self.assertFalse(Metric.objects.filter(configuration="config_applied").exists())
        d.monitoring.update_status("ok")
        # Running check just after config modified
        check.perform_check()
        d.monitoring.refresh_from_db()
        self.assertTrue(Metric.objects.filter(configuration="config_applied").exists())
        metric = Metric.objects.get(configuration="config_applied", object_id=str(d.pk))
        # metric health should not change because the config
        # hasn't been changed for more than the interval
        self.assertTrue(metric.is_healthy)
        # Device monitoring status should be remain unchanged
        self.assertEqual(d.monitoring.status, "ok")
        self.assertEqual(AlertSettings.objects.count(), 1)
        # Running check just when config was modified more than CONFIG_CHECK_INTERVAL ago
        with freeze_time(
            now() + timedelta(minutes=app_settings.CONFIG_CHECK_INTERVAL + 1)
        ):
            result = check.perform_check()
        d.monitoring.refresh_from_db()
        metric.refresh_from_db()
        self.assertEqual(result, 0)
        self.assertFalse(metric.is_healthy)
        self.assertEqual(d.monitoring.status, "problem")

    def test_device_group_check_params_and_is_active(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping",
            check_type=self._PING,
            content_object=group,
            params={"count": 2},
        )
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertEqual(device_checks.count(), 1)
        device_ping = device_checks.get()
        self.assertEqual(device_ping.params, {})
        self.assertEqual(device_ping.effective_params, {"count": 2})
        self.assertEqual(device_ping.check_instance.params, {"count": 2})
        self.assertTrue(device_ping.is_active)
        self.assertTrue(device_ping.effective_is_active)

        with self.subTest("Device params override group params"):
            device_ping.params = {"count": 5}
            device_ping.save()
            device_ping = Check.objects.get(pk=device_ping.pk)
            self.assertEqual(device_ping.effective_params, {"count": 5})
            self.assertEqual(device_ping.check_instance.params, {"count": 5})

        with self.subTest("Group params apply when device params are default"):
            device_ping.params = {}
            device_ping.save()
            group_ping.params = {"count": 7}
            group_ping.save()
            device_ping = Check.objects.get(pk=device_ping.pk)
            self.assertEqual(device_ping.effective_params, {"count": 7})
            self.assertEqual(device_ping.check_instance.params, {"count": 7})

        with self.subTest("Group is_active is applied to device checks"):
            group_ping.is_active = False
            group_ping.save()
            device_ping.refresh_from_db()
            self.assertFalse(device_ping.is_active)
            self.assertFalse(device_ping.effective_is_active)
            group_ping.is_active = True
            group_ping.save()
            device_ping.refresh_from_db()
            self.assertTrue(device_ping.is_active)
            self.assertTrue(device_ping.effective_is_active)

    def test_device_group_effective_params_cached(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping",
            check_type=self._PING,
            content_object=group,
            params={"count": 2},
        )
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertEqual(device_ping.effective_params, {"count": 2})
        fresh = Check.objects.get(pk=device_ping.pk)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(fresh.effective_params, {"count": 2})
        group_queries = [
            query["sql"]
            for query in queries.captured_queries
            if Check._meta.db_table in query["sql"]
        ]
        self.assertEqual(
            group_queries,
            [],
            "Effective params must not query the group Check table after warming",
        )
        group_ping.params = {"count": 9}
        group_ping.save()
        fresh = Check.objects.get(pk=device_ping.pk)
        self.assertEqual(fresh.effective_params, {"count": 9})

    def test_device_group_check_sync_and_group_change(self):
        org = self._create_org()
        group1 = DeviceGroup.objects.create(name="Group 1", organization=org)
        group2 = DeviceGroup.objects.create(name="Group 2", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group1
        )
        device = self._create_device(organization=org, group=group1)
        device_ct = ContentType.objects.get_for_model(Device)
        extra_check = Check.objects.create(
            name="WiFi Clients",
            check_type=self._WIFI_CLIENTS,
            content_object=device,
        )
        self.assertTrue(extra_check.is_active)
        group_ping.save()
        extra_check.refresh_from_db()
        self.assertFalse(
            extra_check.is_active,
            "Checks missing from the group configuration must be disabled",
        )

        Check.objects.create(
            name="Configuration Applied",
            check_type=self._CONFIG_APPLIED,
            content_object=group2,
        )
        device.group = group2
        device.save()
        device_checks = {
            check.check_type: check
            for check in Check.objects.filter(
                content_type=device_ct, object_id=str(device.pk)
            )
        }
        self.assertEqual(
            set(device_checks),
            {self._PING, self._CONFIG_APPLIED, self._WIFI_CLIENTS},
        )
        self.assertFalse(device_checks[self._PING].is_active)
        self.assertTrue(device_checks[self._CONFIG_APPLIED].is_active)

    def test_device_group_check_cache_follows_commit_and_rollback(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping",
            check_type=self._PING,
            content_object=group,
            params={"count": 2},
        )
        device = self._create_device(organization=org, group=group)
        device_ping = Check.objects.get(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertEqual(device_ping.effective_params, {"count": 2})
        with transaction.atomic():
            group_ping.params = {"count": 3}
            group_ping.save()
            self.assertEqual(device_ping.effective_params, {"count": 3})
            transaction.set_rollback(True)
        self.assertEqual(device_ping.effective_params, {"count": 2})
        with transaction.atomic():
            group_ping.params = {"count": 4}
            group_ping.save()
            self.assertEqual(device_ping.effective_params, {"count": 4})
        self.assertEqual(device_ping.effective_params, {"count": 4})

    def test_duplicate_group_checks_sync_using_the_effective_check(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        primary = Check.objects.create(
            id=UUID(int=1),
            name="Ping",
            check_type=self._PING,
            content_object=group,
            is_active=False,
            params={"count": 2},
        )
        Check.objects.create(
            id=UUID(int=2),
            name="Secondary Ping",
            check_type=self._PING,
            content_object=group,
            params={"count": 3},
        )
        device = self._create_device(organization=org, group=group)
        device_ping = Check.objects.get(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertFalse(device_ping.is_active)
        self.assertFalse(device_ping.effective_is_active)
        self.assertEqual(device_ping.effective_params, {"count": 2})
        primary.delete()
        device_ping.refresh_from_db()
        self.assertTrue(device_ping.is_active)
        self.assertTrue(device_ping.effective_is_active)
        self.assertEqual(device_ping.effective_params, {"count": 3})

    def test_group_check_not_executed_and_removed_with_group(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        group_config = Check.objects.create(
            name="Configuration Applied",
            check_type=self._CONFIG_APPLIED,
            content_object=group,
        )
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        with patch("openwisp_monitoring.check.tasks.perform_check.delay") as mocked:
            run_checks()
        checked_ids = [call.args[0] for call in mocked.call_args_list]
        self.assertIn(device_ping.pk, checked_ids)
        self.assertNotIn(group_ping.pk, checked_ids)
        with patch(f"{self._PING}.check") as mocked_check:
            self.assertIsNone(group_ping.perform_check())
        mocked_check.assert_not_called()

        group_ping.delete()
        device_ping.refresh_from_db()
        self.assertFalse(
            device_ping.is_active,
            "Deleting a group check must disable its device checks",
        )
        group.delete()
        self.assertFalse(Check.objects.filter(pk=group_ping.pk).exists())
        self.assertFalse(Check.objects.filter(pk=group_config.pk).exists())
        self.assertTrue(Check.objects.filter(pk=device_ping.pk).exists())

    @patch("openwisp_monitoring.check.classes.Ping.timed_check", return_value=None)
    def test_run_checks_skips_effectively_disabled_check(self, timed_check):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group, is_active=False
        )
        device = self._create_device(organization=org, group=group)
        device_checks = Check.objects.filter(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertEqual(device_checks.update(is_active=True), 1)
        run_checks([self._PING])
        timed_check.assert_not_called()
        group_ping.is_active = True
        group_ping.save()
        run_checks([self._PING])
        timed_check.assert_called_once_with(store=True)

    def test_group_sync_updates_all_device_checks_of_the_same_type(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        Check.objects.create(
            name="Backup Ping", check_type=self._PING, content_object=device
        )
        pings = Check.objects.filter(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertEqual(pings.count(), 2)
        group_ping.is_active = False
        group_ping.save()
        self.assertEqual(pings.filter(is_active=True).count(), 0)
        group_ping.is_active = True
        group_ping.save()
        self.assertEqual(pings.filter(is_active=True).count(), 2)
        Check.objects.create(
            name="Configuration Applied",
            check_type=self._CONFIG_APPLIED,
            content_object=group,
        )
        group_ping.delete()
        self.assertEqual(pings.filter(is_active=True).count(), 0)
        device.group = None
        device.save()
        self.assertEqual(pings.filter(is_active=True).count(), 2)

    def test_group_sync_uses_available_check_name_within_limit(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        device = self._create_device(organization=org, group=group)
        pings = Check.objects.filter(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        pings.delete()
        for name in ("P" * 64, f"{'P' * 57} (Ping)", f"{'P' * 55} (Ping 2)"):
            Check.objects.create(
                name=name, check_type=self._WIFI_CLIENTS, content_object=device
            )
        Check.objects.create(name="P" * 64, check_type=self._PING, content_object=group)
        self.assertEqual(pings.get().name, f"{'P' * 55} (Ping 3)")

    def test_group_sync_preserves_deactivated_device_status(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        device.deactivate()
        self.assertEqual(device.monitoring.status, "deactivated")
        group_ping.is_active = False
        group_ping.save()
        device.monitoring.refresh_from_db()
        self.assertEqual(device.monitoring.status, "deactivated")

    def test_check_without_type_validation(self):
        check = Check(name="Ping", check_type="")
        with self.assertRaises(ValidationError) as error:
            check.full_clean()
        self.assertIn("check_type", error.exception.message_dict)

    def test_group_check_deletion_updates_monitoring_status(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        Check.objects.create(
            name="Configuration Applied",
            check_type=self._CONFIG_APPLIED,
            content_object=group,
        )
        device = self._create_device(organization=org, group=group)
        device.monitoring.update_status("ok")
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertTrue(device_ping.is_active)
        group_ping.delete()
        device_ping.refresh_from_db()
        device.monitoring.refresh_from_db()
        self.assertFalse(device_ping.is_active)
        self.assertEqual(
            device.monitoring.status,
            "unknown",
            "Disabling a critical device check must update monitoring status",
        )
        self.assertTrue(
            Check.objects.get(
                content_type=device_ct,
                object_id=str(device.pk),
                check_type=self._CONFIG_APPLIED,
            ).is_active
        )

    def test_group_check_type_change_does_not_crash(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        group_ping.check_type = self._CONFIG_APPLIED
        group_ping.full_clean()
        group_ping.save()
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertTrue(
            device_checks.filter(
                check_type=self._CONFIG_APPLIED, is_active=True
            ).exists()
        )
        self.assertFalse(
            device_checks.filter(check_type=self._PING, is_active=True).exists()
        )

    def test_group_deletion_disables_device_checks(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        Check.objects.create(name="Ping", check_type=self._PING, content_object=group)
        device = self._create_device(organization=org, group=group)
        device.monitoring.update_status("ok")
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        group.delete()
        device.refresh_from_db()
        device_ping.refresh_from_db()
        device.monitoring.refresh_from_db()
        self.assertIsNone(device.group_id)
        self.assertTrue(
            device_ping.is_active,
            "Deleting a group must restore automatic device checks",
        )
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertEqual(
            {check.check_type for check in device_checks},
            {check_class[0] for check_class in app_settings.CHECK_CLASSES},
            "Deleting a group must restore the automatic check set",
        )
        self.assertTrue(all(device_checks.values_list("is_active", flat=True)))

    def test_group_deletion_restores_auto_checks_when_names_collide(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        config_name = str(dict(app_settings.CHECK_CHOICES)[self._CONFIG_APPLIED])
        Check.objects.create(
            name=config_name, check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        checks = Check.objects.filter(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
        )
        Check.objects.create(
            name=f"{config_name} (ConfigApplied)",
            check_type=self._PING,
            content_object=device,
        )
        group.delete()
        device.refresh_from_db()
        self.assertIsNone(device.group_id)
        self.assertEqual(
            checks.get(check_type=self._CONFIG_APPLIED).name,
            f"{config_name} (ConfigApplied 2)",
        )
        self.assertEqual(checks.filter(check_type=self._PING).count(), 2)

    def test_empty_group_deletion_does_not_reset_device_checks(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Empty", organization=org)
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        device_ping.is_active = False
        device_ping.save()
        group.delete()
        device_ping.refresh_from_db()
        self.assertFalse(
            device_ping.is_active,
            "Deleting a group without checks must not re-enable device checks",
        )

    def test_device_group_reset_restores_auto_checks(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        Check.objects.create(name="Ping", check_type=self._PING, content_object=group)
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertEqual(device_checks.count(), 1)
        device.group = None
        device.save()
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertEqual(
            {check.check_type for check in device_checks},
            {check_class[0] for check_class in app_settings.CHECK_CLASSES},
            "Leaving a group must restore the automatic check set",
        )
        self.assertTrue(all(device_checks.values_list("is_active", flat=True)))

    def test_removing_last_group_check_restores_auto_checks(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        device_ct = ContentType.objects.get_for_model(Device)
        device_ping = Check.objects.get(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=self._PING,
        )
        group_ping.is_active = False
        group_ping.save()
        device_ping.refresh_from_db()
        self.assertFalse(device_ping.is_active)
        group_ping.delete()
        device_checks = Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
        self.assertEqual(
            {check.check_type for check in device_checks},
            {check_class[0] for check_class in app_settings.CHECK_CLASSES},
            "Removing the last group check must restore automatic checks",
        )
        self.assertTrue(all(device_checks.values_list("is_active", flat=True)))


class TestGroupChecks(CreateDeviceMixin, TransactionTestCase):
    _PING = app_settings.CHECK_CLASSES[0][0]
    _CONFIG_APPLIED = app_settings.CHECK_CLASSES[1][0]

    def setUp(self):
        self.addCleanup(cache.clear)
        self.enterContext(
            patch(
                "openwisp_monitoring.db.timeseries_db.get_list_query", return_value=[]
            )
        )

    @patch(
        "openwisp_monitoring.check.classes.ConfigApplied.timed_check", return_value=None
    )
    def test_run_checks_skips_check_omitted_by_group(self, timed_check):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        device = self._create_device(organization=org, group=group)
        Check.objects.create(
            name="Configuration Applied",
            check_type=self._CONFIG_APPLIED,
            content_object=device,
        )
        run_checks([self._CONFIG_APPLIED])
        timed_check.assert_not_called()

        group_ping.delete()
        run_checks([self._CONFIG_APPLIED])
        timed_check.assert_called_once_with(store=True)

    def test_group_check_fixture_preserves_device_checks(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        device = self._create_device(organization=org, group=group)
        device_checks = Check.objects.filter(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
        )
        device_checks.delete()
        group_ping = Check(name="Ping", check_type=self._PING, content_object=group)
        device_ping = Check(
            name="Ping",
            check_type=self._PING,
            content_object=device,
            params={"count": 4},
            is_active=False,
        )
        fixture = serializers.serialize("json", [group_ping, device_ping])
        with transaction.atomic():
            for item in serializers.deserialize("json", fixture):
                item.save()

        restored = device_checks.get()
        self.assertEqual(restored.pk, device_ping.pk)
        self.assertEqual(restored.params, {"count": 4})
        self.assertFalse(restored.is_active)

    def test_fixture_update_invalidates_previous_group_check_type(self):
        group = DeviceGroup.objects.create(
            name="Routers", organization=self._create_org()
        )
        group_check = Check.objects.create(
            name="Probe",
            check_type=self._PING,
            content_object=group,
            params={"count": 4},
        )
        device = self._create_device(organization=group.organization, group=group)
        device_ping = Check.objects.get(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._PING,
        )
        self.assertEqual(device_ping.effective_params, {"count": 4})
        group_check.check_type = self._CONFIG_APPLIED
        group_check.params = {}
        fixture = serializers.serialize("json", [group_check])
        with transaction.atomic():
            next(serializers.deserialize("json", fixture)).save()

        self.assertEqual(device_ping.effective_params, {})
        self.assertFalse(device_ping.effective_is_active)

    def test_group_check_existence_cache_follows_commit_and_rollback(self):
        org = self._create_org()
        group = DeviceGroup.objects.create(name="Routers", organization=org)
        device = self._create_device(organization=org, group=group)
        device_check = Check.objects.get(
            content_type=ContentType.objects.get_for_model(Device),
            object_id=str(device.pk),
            check_type=self._CONFIG_APPLIED,
        )
        self.assertTrue(device_check.effective_is_active)
        with self.assertNumQueries(0):
            self.assertTrue(device_check.effective_is_active)
        with transaction.atomic():
            Check.objects.create(
                name="Ping", check_type=self._PING, content_object=group
            )
            self.assertFalse(device_check.effective_is_active)
            transaction.set_rollback(True)
        self.assertTrue(device_check.effective_is_active)

        group_ping = Check.objects.create(
            name="Ping", check_type=self._PING, content_object=group
        )
        self.assertFalse(device_check.effective_is_active)
        group_ping.delete()
        self.assertTrue(device_check.effective_is_active)
