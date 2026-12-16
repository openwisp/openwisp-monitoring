from unittest.mock import patch

from django.contrib import admin
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.admin.utils import quote, unquote
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from django.test import Client, RequestFactory, TestCase
from django.urls import resolve, reverse
from reversion.models import Version
from swapper import load_model

from ...device.tests import TestDeviceMonitoringMixin
from ..admin import AlertSettingsInline, ChartInline

Metric = load_model("monitoring", "Metric")
Chart = load_model("monitoring", "Chart")
AlertSettings = load_model("monitoring", "AlertSettings")


class TestAdmin(TestDeviceMonitoringMixin, TestCase):
    app_label = "monitoring"
    check_app_label = "check"

    def _login_admin(self):
        User = get_user_model()
        u = User.objects.create_superuser("admin", "admin", "test@test.com")
        self.client.force_login(u)

    def _metric_data(self, device, metric=None):
        data = {
            "name": metric.name if metric else "Test metric",
            "key": "",
            "field_name": "",
            "configuration": metric.configuration if metric else "test_metric",
            "content_type": ContentType.objects.get_for_model(device).pk,
            "object_id": str(device.pk),
            "main_tags": "{}",
            "extra_tags": "{}",
        }
        for prefix in ("chart_set", "alertsettings"):
            data.update(
                {
                    f"{prefix}-TOTAL_FORMS": "0",
                    f"{prefix}-INITIAL_FORMS": "0",
                    f"{prefix}-MIN_NUM_FORMS": "0",
                    f"{prefix}-MAX_NUM_FORMS": "1000",
                }
            )
        return data

    def _post_metric(self, device, metric=None):
        if metric:
            url = reverse(
                f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_change",
                args=[metric.pk],
            )
        else:
            url = reverse(
                f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_add"
            )
        return self.client.post(url, self._metric_data(device, metric))

    def _inline_delete_url(self, metric, related, kind):
        return reverse(
            f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_delete_related",
            args=[
                metric.content_type_id,
                quote(metric.object_id),
                quote(str(metric.pk)),
                kind,
                quote(str(related.pk)),
            ],
        )

    def test_metric_admin_form_blocks_deactivated_device(self):
        source_device = self._create_device(
            organization=self._create_org(name="source org", slug="source-org")
        )
        metric = self._create_object_metric(content_object=source_device)
        device = self._create_device(
            name="blocked-device",
            mac_address="00:11:22:33:44:66",
            organization=self._get_org(),
        )
        device.deactivate()
        self._login_admin()

        with self.subTest("Add form"):
            response = self._post_metric(device)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Monitoring is blocked")

        with self.subTest("Change form"):
            response = self._post_metric(device, metric=metric)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Monitoring is blocked")

    def test_metric_admin_form_blocks_disabled_organization(self):
        source_device = self._create_device(
            organization=self._create_org(name="source org", slug="source-org")
        )
        metric = self._create_object_metric(content_object=source_device)
        organization = self._get_org()
        device = self._create_device(
            name="disabled-device",
            mac_address="00:11:22:33:44:66",
            organization=self._get_org(),
        )
        organization.is_active = False
        organization.save()
        self._login_admin()

        with self.subTest("Add form"):
            response = self._post_metric(device)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Monitoring is blocked")

        with self.subTest("Change form"):
            response = self._post_metric(device, metric=metric)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Monitoring is blocked")

    def test_metric_admin_form_allows_active_device(self):
        device = self._create_device(organization=self._create_org())
        self._login_admin()

        with self.subTest("Add form"):
            device_metrics = Metric.objects.filter(
                object_id=device.pk, configuration="test_metric"
            )
            metric_count = device_metrics.count()
            response = self._post_metric(device)
            self.assertEqual(response.status_code, 302, response.content.decode())
            self.assertEqual(device_metrics.count(), metric_count + 1)

        with self.subTest("Change form"):
            metric = self._create_object_metric(
                name="existing metric", content_object=device
            )
            response = self._post_metric(device, metric)
            self.assertEqual(response.status_code, 302, response.content.decode())

    def test_metric_admin(self):
        m = self._create_general_metric()
        url = reverse(f"admin:{self.app_label}_metric_change", args=[m.pk])
        self._login_admin()
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)

    def test_alert_settings_inline(self):
        m = self._create_general_metric(configuration="ping")
        alert_s = self._create_alert_settings(metric=m)
        self.assertIsNone(alert_s.custom_operator)
        self.assertIsNone(alert_s.custom_threshold)
        self.assertIsNone(alert_s.custom_tolerance)
        url = reverse(f"admin:{self.app_label}_metric_change", args=[m.pk])
        self._login_admin()
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, '<option value="&lt;" selected>less than</option>')
        self.assertContains(r, 'name="alertsettings-0-custom_threshold" value="1"')
        self.assertContains(r, 'name="alertsettings-0-custom_tolerance" value="30"')

    def test_metric_admin_disabled_organization_read_only(self):
        device = self._create_device(organization=self._create_org(is_active=False))
        metric = self._create_object_metric(content_object=device)
        self._create_alert_settings(metric=metric)
        request = RequestFactory().get("/")
        request.user = self._get_admin()
        metric_admin = admin.site._registry[Metric]
        self.assertEqual(metric_admin.has_change_permission(request, metric), False)
        self.assertEqual(metric_admin.has_delete_permission(request, metric), True)
        with self.subTest("Chart inline is read-only and deletable"):
            inline = ChartInline(Metric, admin.site)
            self.assertEqual(inline.has_add_permission(request, metric), False)
            self.assertEqual(inline.has_change_permission(request, metric), False)
            self.assertEqual(inline.has_delete_permission(request, metric), True)

        with self.subTest("Alert settings inline is read-only and deletable"):
            inline = AlertSettingsInline(Metric, admin.site)
            self.assertEqual(inline.has_add_permission(request, metric), False)
            self.assertEqual(inline.has_change_permission(request, metric), False)
            self.assertEqual(inline.has_delete_permission(request, metric), True)

    def test_metric_admin_deactivated_device_read_only(self):
        device = self._create_device(organization=self._create_org())
        device.deactivate()
        metric = self._create_object_metric(content_object=device)
        self._create_alert_settings(metric=metric)
        request = RequestFactory().get("/")
        request.user = self._get_admin()
        metric_admin = admin.site._registry[Metric]
        self.assertEqual(metric_admin.has_change_permission(request, metric), False)
        self.assertEqual(metric_admin.has_delete_permission(request, metric), True)
        with self.subTest("Chart inline is read-only and deletable"):
            inline = ChartInline(Metric, admin.site)
            self.assertEqual(inline.has_add_permission(request, metric), False)
            self.assertEqual(inline.has_change_permission(request, metric), False)
            self.assertEqual(inline.has_delete_permission(request, metric), True)

        with self.subTest("Alert settings inline is read-only and deletable"):
            inline = AlertSettingsInline(Metric, admin.site)
            self.assertEqual(inline.has_add_permission(request, metric), False)
            self.assertEqual(inline.has_change_permission(request, metric), False)
            self.assertEqual(inline.has_delete_permission(request, metric), True)

    def test_admin_menu_groups(self):
        # Test menu group (openwisp-utils menu group) for Metric and Check models
        self._login_admin()
        response = self.client.get(reverse("admin:index"))
        with self.subTest("test menu group link for check model"):
            url = reverse(f"admin:{self.check_app_label}_check_changelist")
            self.assertContains(response, f'class="mg-link" href="{url}"')
        with self.subTest("test menu group link for metric model"):
            url = reverse(f"admin:{self.app_label}_metric_changelist")
            self.assertContains(response, f'class="mg-link" href="{url}"')
        with self.subTest('test "monitoring" group is registered'):
            self.assertContains(
                response,
                '<div class="mg-dropdown-label">Monitoring </div>',
                html=True,
            )

    def test_blocked_metric_allows_deleting_inline_objects(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        alert = self._create_alert_settings(metric=metric)
        device.deactivate()
        self._login_admin()
        metric_url = reverse(
            f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_change",
            args=[metric.pk],
        )
        chart_url = self._inline_delete_url(metric, chart, "chart")
        alert_url = self._inline_delete_url(metric, alert, "alertsettings")
        response = self.client.get(metric_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(chart_url in response.content.decode(), True)
        self.assertEqual(alert_url in response.content.decode(), True)
        original_name = metric.name
        initial_versions = Version.objects.get_for_object(metric).count()

        with self.subTest("delete chart"):
            self.assertEqual(self.client.get(chart_url).status_code, 200)
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)
            self.assertEqual(
                self.client.post(chart_url, {"name": "changed"}).status_code, 302
            )
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), False)
            self.assertEqual(AlertSettings.objects.filter(pk=alert.pk).exists(), True)
            self.assertEqual(
                LogEntry.objects.filter(
                    content_type=ContentType.objects.get_for_model(Chart),
                    object_id=str(chart.pk),
                    action_flag=DELETION,
                ).exists(),
                True,
            )
            metric_versions = Version.objects.get_for_object(metric)
            self.assertEqual(metric_versions.count(), initial_versions + 1)
            revision = metric_versions.order_by("-pk").first().revision
            self.assertEqual(
                revision.version_set.filter(
                    content_type=ContentType.objects.get_for_model(Chart),
                    object_id=str(chart.pk),
                ).exists(),
                True,
            )

        with self.subTest("delete alert settings"):
            self.assertEqual(self.client.get(alert_url).status_code, 200)
            self.assertEqual(self.client.post(alert_url).status_code, 302)
            self.assertEqual(AlertSettings.objects.filter(pk=alert.pk).exists(), False)
        metric.refresh_from_db()
        self.assertEqual(metric.object_id, str(device.pk))
        self.assertEqual(metric.name, original_name)

    def test_inline_delete_rejects_unmanaged_device(self):
        managed_org = self._create_org(name="managed")
        unmanaged_org = self._create_org(name="unmanaged")
        device = self._create_device(organization=unmanaged_org)
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        device.deactivate()
        administrator = self._create_administrator(organizations=[managed_org])
        # Default groups do not grant these standalone admin permissions.
        administrator.user_permissions.add(
            *Permission.objects.filter(
                content_type__in=[
                    ContentType.objects.get_for_model(Metric),
                    ContentType.objects.get_for_model(Chart),
                ],
                codename__in=["view_metric", "delete_chart"],
            )
        )
        self.client.force_login(administrator)
        url = self._inline_delete_url(metric, chart, "chart")

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

    def test_inline_delete_requires_permission_and_managed_device(self):
        organization = self._create_org()
        device = self._create_device(organization=organization)
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        device.deactivate()
        url = self._inline_delete_url(metric, chart, "chart")

        with self.subTest("operator without chart deletion permission"):
            operator = self._create_operator(organizations=[organization])
            self.client.force_login(operator)
            self.assertEqual(self.client.post(url).status_code, 403)
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

        with self.subTest("administrator with permissions for a managed device"):
            administrator = self._create_administrator(organizations=[organization])
            # Default groups do not grant these standalone admin permissions.
            administrator.user_permissions.add(
                *Permission.objects.filter(
                    content_type__in=[
                        ContentType.objects.get_for_model(Metric),
                        ContentType.objects.get_for_model(Chart),
                    ],
                    codename__in=["view_metric", "view_chart", "delete_chart"],
                )
            )
            self.client.force_login(administrator)
            metric_url = reverse(
                f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_change",
                args=[metric.pk],
            )
            response = self.client.get(metric_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(url in response.content.decode(), True)
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.post(url).status_code, 302)
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), False)

    def test_inline_delete_requires_csrf_and_matching_parent(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        other_metric = self._create_object_metric(
            name="other metric", content_object=device
        )
        chart = self._create_chart(metric=metric, test_data=False)
        other_chart = self._create_chart(metric=other_metric, test_data=False)
        device.deactivate()
        self._login_admin()
        wrong_parent_url = self._inline_delete_url(metric, other_chart, "chart")
        self.assertEqual(self.client.post(wrong_parent_url).status_code, 404)
        self.assertEqual(Chart.objects.filter(pk=other_chart.pk).exists(), True)

        url = self._inline_delete_url(metric, chart, "chart")
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(get_user_model().objects.get(username="admin"))
        self.assertEqual(csrf_client.post(url).status_code, 403)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

    def test_inline_delete_for_disabled_organization(self):
        organization = self._create_org()
        device = self._create_device(organization=organization)
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        alert = self._create_alert_settings(metric=metric)
        organization.__class__.objects.filter(pk=organization.pk).update(
            is_active=False
        )
        self._login_admin()
        chart_url = self._inline_delete_url(metric, chart, "chart")
        alert_url = self._inline_delete_url(metric, alert, "alertsettings")

        self.assertEqual(self.client.get(chart_url).status_code, 200)
        self.assertEqual(self.client.post(chart_url).status_code, 302)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), False)
        self.assertEqual(self.client.get(alert_url).status_code, 200)
        self.assertEqual(self.client.post(alert_url).status_code, 302)
        self.assertEqual(AlertSettings.objects.filter(pk=alert.pk).exists(), False)

    def test_metric_admin_form_blocks_disabled_organization_target(self):
        organization = self._create_org()
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        self._login_admin()

        response = self._post_metric(organization)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Monitoring is blocked")
        self.assertEqual(
            Metric.objects.filter(
                object_id=organization.pk, name="Test metric"
            ).exists(),
            False,
        )

    def test_inline_delete_rejects_protected_or_unpermitted_dependents(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        device.deactivate()
        self._login_admin()
        url = self._inline_delete_url(metric, chart, "chart")
        metric_admin = admin.site._registry[Metric]

        with self.subTest("protected dependent"):
            with patch.object(
                metric_admin,
                "get_deleted_objects",
                return_value=([], {}, set(), ["protected"]),
            ):
                response = self.client.get(url)
                self.assertEqual(
                    "related objects are protected" in response.content.decode(), True
                )
                self.assertEqual(self.client.post(url).status_code, 403)
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

        with self.subTest("missing dependent deletion permission"):
            with patch.object(
                metric_admin,
                "get_deleted_objects",
                return_value=([], {}, {"dependent"}, []),
            ):
                response = self.client.get(url)
                self.assertEqual(
                    "permission to delete all related objects"
                    in response.content.decode(),
                    True,
                )
                self.assertEqual(self.client.post(url).status_code, 403)
            self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

    def test_inline_delete_for_direct_disabled_organization_target(self):
        organization = self._create_org()
        metric = self._create_object_metric(content_object=organization)
        chart = self._create_chart(metric=metric, test_data=False)
        organization.is_active = False
        organization.save(update_fields=["is_active"])
        self._login_admin()
        url = self._inline_delete_url(metric, chart, "chart")

        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), False)

    def test_inline_delete_respects_custom_inline_permissions(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        device.deactivate()
        self._login_admin()
        url = self._inline_delete_url(metric, chart, "chart")

        with self.subTest("inline denies deletion"):
            with patch.object(ChartInline, "has_delete_permission", return_value=False):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url).status_code, 403)

        with self.subTest("inline disables deletion"):
            with patch.object(ChartInline, "can_delete", False):
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)

    def test_inline_delete_rechecks_object_after_locking(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        device.deactivate()
        self._login_admin()
        url = self._inline_delete_url(metric, chart, "chart")
        original_select_for_update = QuerySet.select_for_update

        def deleted_before_lock(queryset, *args, **kwargs):
            if queryset.model == Chart:
                queryset = queryset.none()
            return original_select_for_update(queryset, *args, **kwargs)

        # SQLite has no row locks, so simulate a deletion before the lock is acquired.
        with patch.object(QuerySet, "select_for_update", new=deleted_before_lock):
            self.assertEqual(self.client.post(url).status_code, 404)
        self.assertEqual(Chart.objects.filter(pk=chart.pk).exists(), True)
        self.assertEqual(
            LogEntry.objects.filter(
                content_type=ContentType.objects.get_for_model(Chart),
                object_id=str(chart.pk),
                action_flag=DELETION,
            ).exists(),
            False,
        )

    def test_inline_delete_link_quotes_generic_target_id(self):
        device = self._create_device(organization=self._create_org())
        metric = self._create_object_metric(content_object=device)
        chart = self._create_chart(metric=metric, test_data=False)
        metric.object_id = "unit/section_12"
        chart.metric = metric
        inline = ChartInline(Metric, admin.site)

        link = inline.delete_related(chart)

        self.assertEqual(quote(metric.object_id) in link, True)
        url = self._inline_delete_url(metric, chart, "chart")
        self.assertEqual(unquote(resolve(url).kwargs["target_id"]), metric.object_id)
