from time import sleep
from unittest.mock import patch
from urllib.parse import quote_plus

from channels.testing import ChannelsLiveServerTestCase
from django.conf import settings
from django.contrib.auth import get_permission_codename
from django.contrib.auth.models import Permission
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings, tag
from django.urls import reverse
from reversion.models import Version
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from swapper import load_model

from openwisp_controller.connection.tests.utils import CreateConnectionsMixin
from openwisp_controller.geo.api.views import GeoJsonLocationListPagination
from openwisp_controller.geo.tests.utils import TestGeoMixin
from openwisp_monitoring.device.tests import (
    TestDeviceMonitoringMixin,
    TestWifiClientSessionMixin,
)
from openwisp_monitoring.monitoring.configuration import DEFAULT_DASHBOARD_TRAFFIC_CHART
from openwisp_monitoring.monitoring.migrations import create_general_metrics
from openwisp_utils.admin_theme.dashboard import DASHBOARD_TEMPLATES
from openwisp_utils.tests import SeleniumTestMixin as BaseSeleniumTestMixin

from ..device import settings as device_app_settings
from .live_server import DashboardServerProcess

Device = load_model("config", "Device")
DeviceConnection = load_model("connection", "DeviceConnection")
DeviceData = load_model("device_monitoring", "DeviceData")
AlertSettings = load_model("monitoring", "AlertSettings")
Metric = load_model("monitoring", "Metric")
Chart = load_model("monitoring", "Chart")
Check = load_model("check", "Check")
Location = load_model("geo", "Location")
DeviceLocation = load_model("geo", "DeviceLocation")
Floorplan = load_model("geo", "Floorplan")
Group = load_model("openwisp_users", "Group")


class SeleniumTestMixin(BaseSeleniumTestMixin):
    @classmethod
    def setUpClass(cls):
        """
        Sets up the necessary configurations for the test environment, ensuring
        that the dashboard templates render correctly during Selenium tests.

        During testing, the `OPENWISP_MONITORING_API_BASEURL` is set to
        `http://testserver`, a dummy value for the test environment. The dashboard
        templates are registered in the `AppConfig.ready` method, and these
        templates depend on specific URLs being correctly configured.

        Since mocking the `OPENWISP_MONITORING_API_BASEURL` does not update the
        URLs in the already registered dashboard templates, this method manually
        adjusts the template contexts to ensure they contain the correct URLs.
        """
        cls._dashboard_map_context = DASHBOARD_TEMPLATES[0][1].copy()
        cls._dashboard_timeseries_context = DASHBOARD_TEMPLATES[55][1].copy()
        DASHBOARD_TEMPLATES[0][1] = {
            "monitoring_labels": {
                "ok": device_app_settings.HEALTH_STATUS_LABELS["ok"],
                "problem": device_app_settings.HEALTH_STATUS_LABELS["problem"],
                "critical": device_app_settings.HEALTH_STATUS_LABELS["critical"],
                "unknown": device_app_settings.HEALTH_STATUS_LABELS["unknown"],
                "deactivated": device_app_settings.HEALTH_STATUS_LABELS["deactivated"],
            }
        }
        DASHBOARD_TEMPLATES[55][1]["api_url"] = reverse(
            "monitoring_general:api_dashboard_timeseries"
        )
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        DASHBOARD_TEMPLATES[0][1] = cls._dashboard_map_context
        DASHBOARD_TEMPLATES[55][1] = cls._dashboard_timeseries_context

    def login(self, username=None, password=None, driver=None):
        super().login(username, password, driver)
        # Workaround for JS logic in chart-utils.js
        # which fails to perform a XHR request
        # during automated tests, it seems that the
        # lack of pause causes the request to fail randomly
        sleep(0.5)


@tag("selenium_tests")
class TestDeviceConnectionInlineAdmin(
    SeleniumTestMixin,
    TestDeviceMonitoringMixin,
    CreateConnectionsMixin,
    StaticLiveServerTestCase,
):
    config_app_label = "config"

    def test_restoring_deleted_device(self):
        org = self._get_org()
        self._create_credentials(auto_add=True, organization=org)
        device = self._create_config(organization=org).device
        device_data = DeviceData.objects.get(id=device.id)
        device_checks = device_data.checks.all()
        for check in device_checks:
            check.perform_check()
        device_metric_ids = device_data.metrics.values_list("id", flat=True)
        device_chart_ids = Chart.objects.filter(
            metric_id__in=device_metric_ids
        ).values_list("id", flat=True)
        device_alert_setting_ids = AlertSettings.objects.filter(
            metric_id__in=device_metric_ids
        ).values_list("id", flat=True)
        self.assertEqual(len(device_alert_setting_ids), 3)
        self.assertEqual(len(device_metric_ids), 3)
        self.assertEqual(len(device_checks), 4)
        self.assertEqual(len(device_chart_ids), 3)

        self.login()

        # Save device to create revision.
        self.open(
            reverse(f"admin:{self.config_app_label}_device_change", args=[device.id])
        )
        self.hide_loading_overlay()
        self.wait_for(
            "element_to_be_clickable",
            By.XPATH,
            '//*[@id="device_form"]/div/div[1]/input[1]',
        ).click()
        try:
            self.wait_until(
                EC.url_to_be(
                    f"{self.live_server_url}"
                    f"{reverse(f'admin:{self.config_app_label}_device_changelist')}"
                ),
            )
        except TimeoutException:
            self.fail("Failed saving device")
        # Delete the device
        device.deactivate()
        device.config.set_status_deactivated()
        self.open(
            reverse(f"admin:{self.config_app_label}_device_delete", args=[device.id])
        )
        self.find_element(By.CSS_SELECTOR, '#content form input[type="submit"]').click()
        self.assertEqual(Device.objects.count(), 0)
        self.assertEqual(DeviceConnection.objects.count(), 0)
        self.assertEqual(Check.objects.count(), 0)
        self.assertEqual(Metric.objects.exclude(object_id=None).count(), 0)

        version_obj = Version.objects.get_deleted(model=Device).first()

        # Restore deleted device
        self.open(
            reverse(
                f"admin:{self.config_app_label}_device_recover", args=[version_obj.id]
            )
        )
        self.find_element(
            By.XPATH, '//*[@id="device_form"]/div/div[1]/input[1]'
        ).click()
        try:
            self.wait_until(
                EC.url_to_be(
                    f"{self.live_server_url}"
                    f"{reverse(f'admin:{self.config_app_label}_device_changelist')}"
                ),
            )
        except TimeoutException:
            self.fail("Deleted device was not restored")

        self.assertEqual(Device.objects.count(), 1)
        self.assertEqual(DeviceConnection.objects.count(), 1)
        # Ensure that existing Metric, AlertSetting and Chart objects
        # was restored
        self.assertEqual(Metric.objects.filter(id__in=device_metric_ids).count(), 3)
        self.assertEqual(
            AlertSettings.objects.filter(id__in=device_alert_setting_ids).count(), 3
        )
        self.assertEqual(Chart.objects.filter(id__in=device_chart_ids).count(), 3)


@tag("selenium_tests")
class TestDashboardCharts(
    SeleniumTestMixin, TestDeviceMonitoringMixin, StaticLiveServerTestCase
):
    def setUp(self):
        super().setUp()
        # TransactionTestCase flushes the data, hence the metrics created
        # with migrations are lost. Only create general metrics if required.
        if Metric.objects.filter(object_id=None).count() != 2:
            create_general_metrics(None, None)
        self.assertEqual(Metric.objects.filter(object_id=None).count(), 2)

    @patch.dict(DEFAULT_DASHBOARD_TRAFFIC_CHART, {"__all__": ["wlan0", "wlan1"]})
    def test_dashboard_timeseries_charts(self):
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, "#ow-chart-inner-container")
        self.wait_for_visibility(By.CSS_SELECTOR, "#ow-chart-utils")
        self.wait_for_visibility(By.CSS_SELECTOR, "#ow-chart-fallback")
        self.assertIn(
            "Insufficient data for selected time period.",
            self.find_element(By.CSS_SELECTOR, "#ow-chart-fallback").get_attribute(
                "innerHTML"
            ),
        )
        self.create_test_data()
        self.web_driver.refresh()
        self.wait_for_visibility(By.CSS_SELECTOR, "#ow-chart-contents", timeout=5)
        self.wait_for_visibility(By.CSS_SELECTOR, "#chart-0", timeout=5)
        self.wait_for_visibility(By.CSS_SELECTOR, "#chart-1", timeout=5)
        self.assertIn(
            "General WiFi Clients",
            self.find_element(By.CSS_SELECTOR, "#chart-0 > h3").get_attribute(
                "innerHTML"
            ),
        )
        self.assertIn(
            "General Traffic",
            self.find_element(By.CSS_SELECTOR, "#chart-1 > h3").get_attribute(
                "innerHTML"
            ),
        )
        self.assertIn(
            "Open WiFi session list",
            self.find_element(
                By.CSS_SELECTOR, "#chart-0-quick-link-container"
            ).get_attribute("innerHTML"),
        )
        with self.subTest("Plotly chart rendering"):
            self.wait_for_visibility(By.CSS_SELECTOR, "#chart-1 .main-svg")

        with self.subTest("Date range picker initialization"):
            self.assertTrue(
                self.web_driver.execute_script("""
                    return django.jQuery("#daterangepicker-widget")
                      .data("daterangepicker") !== undefined;
                    """),
                "The date range picker was not initialized",
            )

        with self.subTest("Percircle summary rendering"):
            self.assertGreater(
                len(
                    self.web_driver.find_elements(
                        By.CSS_SELECTOR, "#chart-1 .percircle"
                    )
                ),
                0,
                "The chart summary circles were not rendered",
            )

        with self.subTest("Date range selection"):
            self.web_driver.execute_script("""
                document.querySelector("#chart-1 .main-svg").dataset.testMarker =
                  "before-date-range-selection";
                """)
            self.find_element(By.CSS_SELECTOR, "#daterangepicker-widget").click()
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                ".daterangepicker .ranges li[data-time='7d']",
            ).click()
            self.wait_for_script("""
                const chart = document.querySelector("#chart-1 .main-svg");
                return localStorage.getItem("ow2-chart-time-range") === "7d" &&
                  chart !== null &&
                  chart.dataset.testMarker !== "before-date-range-selection";
                """)

    def test_chart_resize_does_not_reload_dashboard(self):
        self.create_test_data()
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, "#chart-0 .js-plotly-plot", timeout=5)
        self.web_driver.execute_script("""
            window.dashboardChartRequests = 0;
            const originalAjax = django.jQuery.ajax;
            django.jQuery.ajax = function () {
              window.dashboardChartRequests += 1;
              return originalAjax.apply(this, arguments);
            };
            document.querySelector('#chart-0 .js-plotly-plot').emit(
              'plotly_relayout',
              { autosize: true },
            );
        """)
        self.assertEqual(
            self.web_driver.execute_script("return window.dashboardChartRequests;"), 0
        )


@tag("selenium_tests")
class TestWifiSessionInlineAdmin(
    SeleniumTestMixin,
    TestWifiClientSessionMixin,
    StaticLiveServerTestCase,
):
    config_app_label = "config"

    def test_device_wifi_session_inline_change(self):
        dm = self._create_device_monitoring()
        device = dm.device
        self.login()
        path = f"admin:{self.config_app_label}_device_change"
        self.open(reverse(path, args=[device.pk]))
        self.hide_loading_overlay()
        # Make sure the wifi session inline doesn't exist
        self.wait_for_invisibility(By.CSS_SELECTOR, "#wifisession_set-group")
        # We are still on the device change page,
        # and now we will create new wifi sessions
        ws1 = self._create_wifi_session(device=device)
        wc2 = self._create_wifi_client(mac_address="22:33:44:55:66:88")
        ws2 = self._create_wifi_session(
            device=device, wifi_client=wc2, ssid="Test Wifi Session"
        )
        # Now press the 'Save' button on the device change page
        self.find_element(
            By.XPATH, '//*[@id="device_form"]/div/div[1]/input[3]'
        ).click()
        # Make sure the wifi session tab now
        # exists with the correct wifi sessions
        self.hide_loading_overlay()
        self.wait_for(
            "element_to_be_clickable", By.XPATH, '//*[@id="tabs-container"]/ul/li[7]/a'
        ).click()
        wifi_session_inline_form_error = (
            "ManagementForm data is missing "
            "or has been tampered with. Missing fields: "
            "wifisession_set-TOTAL_FORMS, wifisession_set-INITIAL_FORMS."
        )
        # Make sure no inline formset errors
        # were encountered after saving
        self.assertNotIn(
            wifi_session_inline_form_error,
            self.find_element(By.CSS_SELECTOR, "#wifisession_set-group").get_attribute(
                "innerHTML"
            ),
        )
        # Make sure all wifi sessions are present
        self.assertIn(
            f"{ws1.ssid}",
            self.find_element(By.CSS_SELECTOR, "#wifisession_set-group").get_attribute(
                "innerHTML"
            ),
        )
        self.assertIn(
            f"{ws2.ssid}",
            self.find_element(By.CSS_SELECTOR, "#wifisession_set-group").get_attribute(
                "innerHTML"
            ),
        )
        self.assertIn(
            "View Full History of WiFi Sessions",
            self.find_element(By.CSS_SELECTOR, "#wifisession_set-group").get_attribute(
                "innerHTML"
            ),
        )


@tag("selenium_tests")
@override_settings(
    CHANNEL_LAYERS={
        "default": {
            "BACKEND": "channels_redis.core.RedisChannelLayer",
            "CONFIG": {
                "hosts": [f"redis://{getattr(settings, 'REDIS_HOST', 'localhost')}/7"]
            },
        }
    },
)
class TestDashboardMap(
    SeleniumTestMixin,
    TestDeviceMonitoringMixin,
    TestGeoMixin,
    ChannelsLiveServerTestCase,
):
    ProtocolServerProcess = DashboardServerProcess
    object_model = Device
    location_model = Location
    floorplan_model = Floorplan
    object_location_model = DeviceLocation
    config_app_label = "config"

    @classmethod
    def setUpClass(cls):
        # The live server runs in a process started by setUpClass, hence
        # patching a test method would not reach it. One location per page
        # makes the map load the locations from multiple pages.
        page_size = patch.object(GeoJsonLocationListPagination, "page_size", 1)
        page_size.start()
        cls.addClassCleanup(page_size.stop)
        super().setUpClass()

    def _open_popup(self, mapType, id):
        self.web_driver.execute_script(
            "return window[arguments[0]].utils.openPopup(arguments[1]);",
            mapType,
            str(id),
        )

    def _wait_for_popup_table_ready(self, timeout=5):
        # The popup keeps the table mounted during replace/append fetches, so
        # these loading-state classes are the most reliable signal that row
        # updates have finished.
        try:
            self.wait_until(
                lambda d: all(
                    cls
                    not in (
                        d.find_element(
                            By.CSS_SELECTOR, ".map-detail .table-container"
                        ).get_attribute("class")
                        or ""
                    )
                    for cls in ("is-loading", "is-loading-append")
                ),
                timeout=timeout,
            )
        except TimeoutException as e:
            print(self.get_browser_logs())
            self.fail(f"Popup table did not finish loading within {timeout}s: {e}")

    def test_dashboard_map_location_health_status(self):
        """Ensures markers use active status counts and the defined tie rules."""
        org = self._get_org()
        cases = {
            "Predominantly healthy": ({"ok": 6, "unknown": 5, "critical": 2}, "ok"),
            "Tied healthy and critical": ({"ok": 1, "critical": 1}, "problem"),
            "Tied problem and critical": ({"problem": 1, "critical": 1}, "problem"),
            "Tied critical and unknown": ({"critical": 1, "unknown": 1}, "critical"),
            "Only deactivated": ({"deactivated": 2}, "deactivated"),
            "Deactivated devices ignored": (
                {"ok": 2, "critical": 1, "deactivated": 10},
                "ok",
            ),
        }
        for location_index, (name, (counts, _)) in enumerate(cases.items()):
            location = self._create_location(
                type="outdoor",
                name=name,
                organization=org,
                geometry=Point(12.5 + location_index / 100, 41.9),
            )
            device_index = 0
            for status, count in counts.items():
                for _ in range(count):
                    device = self._create_device(
                        name=f"device-{location_index}-{device_index}",
                        mac_address=(
                            f"00:00:00:{location_index:02x}:{device_index:02x}:00"
                        ),
                        organization=org,
                    )
                    device.monitoring.update_status(status)
                    self._create_object_location(
                        content_object=device,
                        location=location,
                        organization=org,
                    )
                    device_index += 1
        self.login()
        try:
            statuses = self.wait_for_script(
                """
                    const nodes = window._owGeoMap?.data?.nodes;
                if (!nodes || nodes.length !== 6) return false;
                return Object.fromEntries(nodes.map(node => [node.label, node.category]));
                """,
            )
        except TimeoutException:
            self.fail("Failed to retrieve dashboard map location statuses")
        self.assertDictEqual(
            statuses,
            {name: status for name, (_, status) in cases.items()},
        )

    def test_features_on_device_popup(self):
        org = self._get_org()
        d1 = self._create_device(
            name="Test-Device1", mac_address="00:00:00:00:00:01", organization=org
        )
        d2 = self._create_device(
            name="Test-Device2", mac_address="00:00:00:00:00:02", organization=org
        )
        d2.monitoring.update_status("ok")
        location = self._create_location(
            type="outdoor", name="Test-Location", organization=org
        )
        self._create_object_location(
            content_object=d1,
            location=location,
            organization=org,
        )
        self._create_object_location(
            content_object=d2,
            location=location,
            organization=org,
        )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self._open_popup("_owGeoMap", location.id)
        self.wait_for_visibility(By.CSS_SELECTOR, ".map-detail")
        table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
        self.assertEqual(len(table_entries), 2)

        with self.subTest("Test filtering by status for status ok"):
            status_ok = self.find_element(By.CSS_SELECTOR, ".map-detail .health-ok")
            status_ok_close_btn = self.find_element(
                By.CSS_SELECTOR, ".health-ok .remove-icon", wait_for="presence"
            )
            self.assertFalse(status_ok_close_btn.is_displayed())
            status_ok.click()
            self.assertTrue(status_ok_close_btn.is_displayed())
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 1)
            self.assertIn(d2.name, table_entries[0].text)

        with self.subTest("Test filtering by status for status ok and unknown"):
            status_unknown = self.find_element(
                By.CSS_SELECTOR, ".map-detail .health-unknown"
            )
            status_unknown_close_btn = self.find_element(
                By.CSS_SELECTOR, ".health-unknown .remove-icon", wait_for="presence"
            )
            self.assertFalse(status_unknown_close_btn.is_displayed())
            status_unknown.click()
            self.assertTrue(status_unknown_close_btn.is_displayed())
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 2)

        with self.subTest("Test removing filters by clicking close button"):
            status_ok_close_btn.click()
            self.assertFalse(status_ok_close_btn.is_displayed())
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 1)
            self.assertIn(d1.name, table_entries[0].text)
            status_unknown.click()
            self.assertFalse(status_unknown_close_btn.is_displayed())
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 2)

        with self.subTest("Test search field"):
            input_field = self.find_element(By.CSS_SELECTOR, "#device-search")
            input_field.send_keys("device1")
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 1)
            self.assertIn(d1.name, table_entries[0].text)

        with self.subTest("Test clearing input field"):
            input_field.clear()
            # Just clearing the input field does not trigger the event listeners
            input_field.send_keys(" ")
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 2)

        with self.subTest("Test filtering to get no results"):
            input_field.send_keys("Non-Existent-Device")
            self._wait_for_popup_table_ready()
            table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            self.assertEqual(len(table_entries), 1)
            self.assertIn("No devices found", table_entries[0].text)

        with self.subTest("Verify show floor button is not present"):
            button_displayed = self.wait_for_invisibility(
                By.CSS_SELECTOR, ".map-detail .floorplan-btn"
            )
            self.assertTrue(button_displayed)

    def test_clicking_location_shape_opens_device_popup(self):
        org = self._get_org()

        def box(west, south, east, north):
            return Polygon(
                (
                    (west, south),
                    (east, south),
                    (east, north),
                    (west, north),
                    (west, south),
                )
            )

        # The two parts of the MultiPolygon are separated by a gap,
        # hence the center of its bounding box is not part of the shape.
        locations = {
            "Polygon": (box(12.40, 41.86, 12.48, 41.92), ("ok", "critical")),
            "MultiPolygon": (
                MultiPolygon(
                    box(12.56, 41.86, 12.60, 41.92), box(12.66, 41.86, 12.70, 41.92)
                ),
                ("problem", "unknown"),
            ),
            "Point": (Point(12.52, 41.96), ("ok", "unknown")),
        }
        for index, (name, (geometry, statuses)) in enumerate(locations.items()):
            location = self._create_location(
                type="outdoor",
                name=f"{name}-Location",
                organization=org,
                geometry=geometry,
            )
            for status_index, status in enumerate(statuses):
                device = self._create_device(
                    name=f"{name}-{status}-device",
                    mac_address=f"00:00:00:00:{index:02x}:{status_index:02x}",
                    organization=org,
                )
                device.monitoring.update_status(status)
                self._create_object_location(
                    content_object=device, location=location, organization=org
                )
        polygon = locations["Polygon"][0]
        multipolygon = locations["MultiPolygon"][0]
        point = locations["Point"][0]
        # The point checks that shapes behave the same way as points.
        cases = (
            ("Polygon", "Polygon", polygon.centroid),
            ("MultiPolygon, first part", "MultiPolygon", multipolygon[0].centroid),
            ("MultiPolygon, second part", "MultiPolygon", multipolygon[1].centroid),
            ("Point", "Point", point),
        )

        def get_rows():
            self._wait_for_popup_table_ready()
            return [
                row.text
                for row in self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
            ]

        def click_location(name, target):
            positions = []

            def get_stable_position(driver):
                """Returns the offset of the target once the map stops moving."""
                position = driver.execute_script(
                    """
                    const map = window._owGeoMap?.leaflet;
                    if (!map) return null;
                    const container = map.getContainer();
                    container.scrollIntoView({ block: "center" });
                    const rect = container.getBoundingClientRect();
                    const point = map.latLngToContainerPoint(
                      [arguments[1], arguments[0]],
                    );
                    const element = document.elementFromPoint(
                      rect.left + point.x,
                      rect.top + point.y,
                    );
                    return {
                      x: Math.round(point.x - rect.width / 2),
                      y: Math.round(point.y - rect.height / 2),
                      onShape: Boolean(
                        element?.matches("path.leaflet-interactive"),
                      ),
                      onMap: Boolean(element && container.contains(element)),
                    };
                    """,
                    target.x,
                    target.y,
                )
                positions.append(position)
                return (
                    position
                    and position["onMap"]
                    and positions[-2:] == [position, position]
                    and position
                )

            try:
                position = self.wait_until(get_stable_position, timeout=10)
            except TimeoutException:
                self.fail(f"The map did not settle, positions: {positions[-2:]}")
            if name != "Point":
                self.assertTrue(
                    position["onShape"],
                    f"The {name} shape is not drawn at the position to click",
                )
            ActionChains(self.web_driver).move_to_element_with_offset(
                self.find_element(
                    By.CSS_SELECTOR, "#device-map-container .leaflet-container"
                ),
                position["x"],
                position["y"],
            ).click().perform()

        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        # Locations are listed newest first, hence the shapes are only
        # loaded with the pages following the first one.
        next_page = self.web_driver.execute_async_script("""
            const done = arguments[arguments.length - 1];
            fetch(window._owGeoMapConfig.geoJsonUrl, { credentials: "include" })
              .then((response) => response.json())
              .then((data) => done(data.next));
            """)
        self.assertTrue(next_page, "The locations were not split into pages")
        for label, name, target in cases:
            geometry, statuses = locations[name]
            devices = [f"{name}-{status}-device" for status in statuses]
            with self.subTest(label):
                # Reloading closes any open popup and resets the map view,
                # so that popups and auto-panning of previous cases
                # can not interfere with the position of the click.
                self.open(reverse("admin:index"))
                self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
                click_location(name, target)
                try:
                    self.wait_until(
                        EC.visibility_of_element_located(
                            (By.CSS_SELECTOR, ".map-detail")
                        ),
                        timeout=5,
                    )
                except TimeoutException:
                    self.fail(
                        f"Clicking the {label} location on the map did not "
                        "open the location details overlay"
                    )
                self.assertEqual(
                    self.find_element(By.CSS_SELECTOR, ".map-detail h2").text,
                    f"{name}-Location (2)",
                )
                self.assertCountEqual(
                    [row.split()[0] for row in get_rows()],
                    devices,
                    "The overlay must list only the devices of the clicked location",
                )
                anchor = self.web_driver.execute_script(
                    """
                    const map = window._owGeoMap.leaflet;
                    const popup = document
                      .querySelector(".map-detail")
                      .closest(".leaflet-popup");
                    if (!popup) return null;
                    const rect = popup.getBoundingClientRect();
                    const container = map.getContainer().getBoundingClientRect();
                    const [west, south, east, north] = arguments[0];
                    const topLeft = map.latLngToContainerPoint([north, west]);
                    const bottomRight = map.latLngToContainerPoint([south, east]);
                    return {
                      x: rect.left + rect.width / 2,
                      y: rect.bottom,
                      left: container.left + topLeft.x,
                      top: container.top + topLeft.y,
                      right: container.left + bottomRight.x,
                      bottom: container.top + bottomRight.y,
                    };
                    """,
                    geometry.extent,
                )
                self.assertIsNotNone(anchor, "The overlay is not a map popup")
                # Tolerates the offset between the tip of a popup and its anchor
                tolerance = 20
                self.assertTrue(
                    anchor["left"] - tolerance
                    <= anchor["x"]
                    <= anchor["right"] + tolerance
                    and anchor["top"] - tolerance
                    <= anchor["y"]
                    <= anchor["bottom"] + tolerance,
                    f"The overlay is not anchored within the {name} location: {anchor}",
                )

        with self.subTest("Polygon click bookmarks the polygon in the URL"):
            # netjsongraph prefixes the ids of polygons, which could
            # otherwise clash with the ids of points.
            polygon_id = f"polygon_{Location.objects.get(name='Polygon-Location').pk}"
            self.open(reverse("admin:index"))
            self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
            click_location("Point", point)
            try:
                self.wait_until(lambda driver: "nodeId=" in driver.current_url)
            except TimeoutException:
                self.fail("Clicking the point did not add its id to the URL")
            # The map pans to fit the overlay of the point, which leaves
            # only the northern part of the polygon in sight.
            click_location(
                "Polygon", Point(polygon.centroid.x, polygon.extent[3] - 0.01)
            )
            try:
                self.wait_until(
                    lambda driver: f"nodeId={polygon_id}" in driver.current_url,
                    timeout=5,
                )
            except TimeoutException:
                self.fail(
                    "Clicking the polygon did not set its id in the URL: "
                    f"{self.web_driver.current_url}"
                )
            bookmark = self.web_driver.current_url
            self.web_driver.get("about:blank")
            self.web_driver.get(bookmark)
            try:
                self.wait_until(
                    EC.text_to_be_present_in_element(
                        (By.CSS_SELECTOR, ".map-detail h2"), "Polygon-Location"
                    ),
                    timeout=10,
                )
            except TimeoutException:
                self.fail("Opening the bookmarked URL did not reopen the polygon")

        with self.subTest("Polygon overlay stays open when its location is updated"):
            self.open(reverse("admin:index"))
            self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
            click_location("Polygon", polygon.centroid)
            self.wait_for_visibility(By.CSS_SELECTOR, ".map-detail")
            Location.objects.get(name="Polygon-Location").save()
            # Updates are received in order: once the point has moved,
            # the update of the polygon has been processed too.
            point_location = Location.objects.get(name="Point-Location")
            point_location.geometry = Point(12.53, 41.96)
            point_location.save()
            try:
                self.wait_for_script(
                    """
                    const options = window._owGeoMap.echarts.getOption();
                    const series = options.series.find(
                        (s) => s.type === "scatter" || s.type === "effectScatter",
                    );
                    const item = series.data.find((d) => d.name === "Point-Location");
                    return item?.value[0] === 12.53;
                    """,
                    timeout=5,
                )
            except TimeoutException:
                self.fail("The update of the point location was not received")
            self.assertTrue(
                self.find_element(
                    By.CSS_SELECTOR, ".leaflet-popup", wait_for="presence"
                ).is_displayed(),
                "Updating a polygon location hid its open overlay",
            )

    def test_infinite_scroll_on_popup(self):
        location = self._create_location(type="indoor", name="Test-Location")
        for i in range(20):
            device = self._create_device(
                name=f"Test-Device-{i + 1}",
                mac_address=f"00:00:00:00:00:{i + 1:02d}",
                organization=location.organization,
            )
            self._create_object_location(
                content_object=device,
                location=location,
            )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self._open_popup("_owGeoMap", location.id)
        self.wait_for_visibility(By.CSS_SELECTOR, ".map-detail")
        table_container = self.find_element(
            By.CSS_SELECTOR, ".map-detail .table-container"
        )
        table_entries = self.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
        self.assertEqual(len(table_entries), 10)
        self.web_driver.execute_script(
            """
            arguments[0].scrollTop = arguments[0].scrollHeight;
            arguments[0].dispatchEvent(new Event("scroll"));
            """,
            table_container,
        )
        table_entries = self.wait_until(
            lambda d: (
                entries
                if len(
                    entries := d.find_elements(By.CSS_SELECTOR, ".map-detail tbody tr")
                )
                == 20
                else False
            ),
        )
        self.assertEqual(len(table_entries), 20)

    def test_url_fragment_actions_on_geo_map(self):
        device_location = self._create_object_location()
        device = device_location.device
        location = device_location.location
        self.login()
        mapId = "dashboard-geo-map"

        with self.subTest("Test setting url fragments on click event of node"):
            self._open_popup("_owGeoMap", location.id)
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "nodeId={location.id}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail("URL fragment was not updated after opening geo map popup")
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = f"id={mapId}&nodeId={location.id}"
            self.assertIn(expected_hash, current_hash)

        with self.subTest("Test applying url fragment state on map"):
            current_url = self.web_driver.current_url
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(current_url)
            popup = self.find_element(By.CSS_SELECTOR, ".map-detail")
            device_link = self.find_element(
                By.XPATH, f".//td[@class='col-name']/a[text()='{device.name}']"
            )
            self.assertTrue(popup.is_displayed())
            self.assertTrue(device_link.is_displayed())
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

        with self.subTest("Test with incorrect node Id"):
            incorrect_url = (
                f"{self.live_server_url}/admin/#id={mapId}&nodeId=incorrectId"
            )
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(incorrect_url)
            self.wait_for_invisibility(By.CSS_SELECTOR, ".map-detail")
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

    def test_floorplan_overlay(self):
        org = self._get_org()
        location = self._create_location(type="indoor", organization=org)
        floor1 = self._create_floorplan(floor=1, location=location)
        floor2 = self._create_floorplan(floor=2, location=location)
        device1 = self._create_device(
            name="Test-Device1", mac_address="00:00:00:00:00:01", organization=org
        )
        device2 = self._create_device(
            name="Test-Device2", mac_address="00:00:00:00:00:02", organization=org
        )
        self._create_object_location(
            content_object=device1,
            location=location,
            floorplan=floor1,
            organization=org,
        )
        self._create_object_location(
            content_object=device2,
            location=location,
            floorplan=floor2,
            organization=org,
        )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, "#device-map-container")
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self._open_popup("_owGeoMap", location.id)

        with self.subTest("Test floorplan rendering"):
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                ".map-detail .floorplan-btn",
            ).click()
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-1 canvas")
            self.assertGreater(len(canvases), 0)

        with self.subTest("Test floorplan navigation"):
            right_arrow = self.find_element(
                By.CSS_SELECTOR, "#floorplan-navigation .right-arrow"
            )
            right_arrow.click()
            floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
            self.assertIn("2nd floor", floor_heading.text.lower())
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-2 canvas")
            self.assertGreater(len(canvases), 0)

            left_arrow = self.find_element(
                By.CSS_SELECTOR, "#floorplan-navigation .left-arrow"
            )
            left_arrow.click()
            floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
            self.assertIn("1st floor", floor_heading.text.lower())
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-1 canvas")
            self.assertGreater(len(canvases), 0)

            second_floor_btn = self.find_element(
                By.CSS_SELECTOR, "#floorplan-navigation .floor-btn[data-floor='2']"
            )
            second_floor_btn.click()
            floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
            self.assertIn("2nd floor", floor_heading.text.lower())
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-2 canvas")
            self.assertGreater(len(canvases), 0)

        with self.subTest("Test redirecting to device page from indoor map"):
            try:
                self.wait_for_script(
                    "return window._owIndoorMap != null",
                )
            except TimeoutException:
                self.fail("Indoor map was not initialized")
            self._open_popup("_owIndoorMap", device2.id)
            open_device_btn = self.find_element(
                By.CSS_SELECTOR,
                ".open-device-btn-container .open-device-btn",
            )
            open_device_btn.click()
            try:
                self.wait_until(
                    EC.url_to_be(
                        f"{self.live_server_url}/admin/config/device/{device2.id}/change/"
                    ),
                )
            except TimeoutException:
                self.fail("Failed to redirect to device change page")
            self.assertIn(
                f"/config/device/{device2.id}/change/", self.web_driver.current_url
            )

    def test_hash_change_reopens_floorplan_for_another_location(self):
        org = self._get_org()
        first_location = self._create_location(type="indoor", organization=org)
        second_location = self._create_location(type="indoor", organization=org)
        first_floorplan = self._create_floorplan(floor=1, location=first_location)
        second_floorplan = self._create_floorplan(floor=1, location=second_location)
        first_device = self._create_device(
            name="First-Device",
            mac_address="00:00:00:00:00:01",
            organization=org,
        )
        second_device = self._create_device(
            name="Second-Device",
            mac_address="00:00:00:00:00:02",
            organization=org,
        )
        self._create_object_location(
            content_object=first_device,
            location=first_location,
            floorplan=first_floorplan,
            organization=org,
        )
        self._create_object_location(
            content_object=second_device,
            location=second_location,
            floorplan=second_floorplan,
            organization=org,
        )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        first_map_id = f"{first_location.id}_{first_floorplan.floor}"
        second_map_id = f"{second_location.id}_{second_floorplan.floor}"
        second_fragment = f"id={second_map_id}"
        self.web_driver.execute_script(
            """
            const floorplanUrl = window._owGeoMapConfig.indoorCoordinatesUrl.replace(
              "00000000-0000-0000-0000-000000000000",
              arguments[0],
            );
            window.openFloorPlan(floorplanUrl, arguments[0]);
            """,
            str(first_location.id),
        )
        self.wait_for_script(
            f"""
            return window._owIndoorMap?.config?.bookmarkableActions?.id === "{first_map_id}";
            """,
        )
        self.web_driver.execute_script(
            "window.location.hash = arguments[0];", second_fragment
        )
        try:
            self.wait_for_script(
                f"""
                return window._owIndoorMap?.config?.bookmarkableActions?.id === "{second_map_id}";
                """,
            )
        except TimeoutException:
            floorplan_state = self.web_driver.execute_script("""
                const state = django.jQuery("#floorplan-overlay").data("floorplanState");
                return {
                  activeMapId: window._owIndoorMap?.config?.bookmarkableActions?.id,
                  currentFloor: state?.state?.currentFloor,
                  hash: window.location.hash,
                  locationId: state?.state?.locationId,
                };
                """)
            self.fail(
                f"Hash change did not activate {second_map_id}; "
                f"state is {floorplan_state}; logs are {self.get_browser_logs()}"
            )

        self.web_driver.execute_script(
            "window.location.hash = arguments[0];", f"id={second_location.id}_999"
        )
        self.wait_for_script(
            f"""
            return decodeURIComponent(window.location.hash).includes("id={second_map_id}");
            """,
        )
        self.web_driver.execute_script("window.location.hash = '%';")
        self.wait_for_script(
            "return !Boolean(document.getElementById('floorplan-overlay'));",
        )
        self.assertTrue(
            self.web_driver.execute_script(
                "return typeof window.openFloorPlan === 'function';"
            )
        )

    def test_invalid_indoor_map_fragment_does_not_break_map_initialization(self):
        self._create_object_location()
        self.login()
        for fragment in ("id=not-a-uuid_1", "%"):
            with self.subTest(fragment=fragment):
                self.open(f"/admin/#{fragment}")
                self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
                self.assertTrue(
                    self.web_driver.execute_script(
                        "return typeof window.openFloorPlan === 'function';"
                    )
                )
                self.assertFalse(
                    self.web_driver.execute_script(
                        "return Boolean(document.getElementById('floorplan-overlay'));"
                    )
                )

    def test_closing_uninitialized_floorplan_does_not_add_history_entry(self):
        org = self._get_org()
        location = self._create_location(type="indoor", organization=org)
        floorplan = self._create_floorplan(floor=1, location=location)
        device = self._create_device(organization=org)
        self._create_object_location(
            content_object=device,
            location=location,
            floorplan=floorplan,
            organization=org,
        )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self._open_popup("_owGeoMap", location.id)
        self.wait_for_script(
            f"""
            return decodeURIComponent(window.location.hash).includes(
                "id=dashboard-geo-map&nodeId={location.id}",
            );
            """,
        )
        history_length = self.web_driver.execute_script("return window.history.length;")
        self.web_driver.execute_script(
            """
            const floorplanUrl = window._owGeoMapConfig.indoorCoordinatesUrl.replace(
              "00000000-0000-0000-0000-000000000000",
              arguments[0],
            );
            window.openFloorPlan(floorplanUrl, arguments[0]);
            django.jQuery("#floorplan-close-btn").trigger("click");
            """,
            str(location.id),
        )
        self.assertEqual(
            history_length,
            self.web_driver.execute_script("return window.history.length;"),
        )

    def test_floorplan_retries_failed_pages_without_duplicate_nodes(self):
        org = self._get_org()
        location = self._create_location(type="indoor", organization=org)
        floorplans = {
            floor: self._create_floorplan(floor=floor, location=location)
            for floor in (1, 2, 3)
        }
        for floor, device_count in ((1, 1), (2, 51), (3, 51)):
            for index in range(device_count):
                device = self._create_device(
                    name=f"Floor-{floor}-Device-{index}",
                    mac_address=f"00:00:00:00:{floor:02x}:{index:02x}",
                    organization=org,
                )
                self._create_object_location(
                    content_object=device,
                    location=location,
                    floorplan=floorplans[floor],
                    organization=org,
                )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self.web_driver.execute_script(
            """
            const floorplanUrl = window._owGeoMapConfig.indoorCoordinatesUrl.replace(
              "00000000-0000-0000-0000-000000000000",
              arguments[0],
            );
            const originalAjax = django.jQuery.ajax;
            let failContinuation = true;
            window.alert = () => {};
            django.jQuery.ajax = function (options) {
              const url = new URL(options.url, window.location.origin);
              if (
                failContinuation &&
                url.searchParams.get("floor") === "2" &&
                url.searchParams.get("page") === "2"
              ) {
                failContinuation = false;
                window.setTimeout(() => {
                  django.jQuery.ajax = originalAjax;
                  options.error({}, "error", "forced pagination failure");
                });
                return { abort() {} };
              }
              return originalAjax.apply(this, arguments);
            };
            window.openFloorPlan(floorplanUrl, arguments[0]);
            """,
            str(location.id),
        )
        floor1_map_id = f"{location.id}_{floorplans[1].floor}"
        self.wait_for_script(
            f"""
            return window._owIndoorMap?.config?.bookmarkableActions?.id === "{floor1_map_id}";
            """,
        )
        self.find_element(
            By.CSS_SELECTOR, "#floorplan-navigation .floor-btn[data-floor='2']"
        ).click()
        self.wait_for_script(
            """
            const state = django.jQuery("#floorplan-overlay").data("floorplanState");
            return (
              state?.state?.currentFloor === 1 &&
                !state.allResults[2] &&
                !state.floorRequests[2]
            );
            """,
        )
        self.find_element(
            By.CSS_SELECTOR, "#floorplan-navigation .floor-btn[data-floor='2']"
        ).click()
        self.wait_for_script(
            """
            const state = django.jQuery("#floorplan-overlay").data("floorplanState");
            return state?.allResults[2]?.length === 51;
            """,
        )
        self.web_driver.execute_script("""
            const floorButton = document.querySelector(
              "#floorplan-navigation .floor-btn[data-floor='3']",
            );
            floorButton.click();
            floorButton.click();
            """)
        self.wait_for_script(
            """
            const state = django.jQuery("#floorplan-overlay").data("floorplanState");
            return state?.allResults[3]?.length === 51;
            """,
        )

    def test_switching_floorplan_in_fullscreen_mode(self):
        org = self._get_org()
        location = self._create_location(type="indoor", organization=org)
        floor1 = self._create_floorplan(floor=1, location=location)
        floor2 = self._create_floorplan(floor=2, location=location)
        device1 = self._create_device(
            name="Test-Device1", mac_address="00:00:00:00:00:01", organization=org
        )
        device2 = self._create_device(
            name="Test-Device2", mac_address="00:00:00:00:00:02", organization=org
        )
        self._create_object_location(
            content_object=device1,
            location=location,
            floorplan=floor1,
            organization=org,
        )
        self._create_object_location(
            content_object=device2,
            location=location,
            floorplan=floor2,
            organization=org,
        )
        self.login()
        self.wait_for_visibility(By.CSS_SELECTOR, "#device-map-container")
        self.wait_for_visibility(By.CSS_SELECTOR, ".leaflet-container")
        self._open_popup("_owGeoMap", location.id)
        self.wait_for(
            "element_to_be_clickable", By.CSS_SELECTOR, ".map-detail .floorplan-btn"
        ).click()
        canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-1 canvas")
        self.assertGreater(len(canvases), 0)
        self.wait_for(
            "element_to_be_clickable",
            By.CSS_SELECTOR,
            "#floor-content-1 .leaflet-control-fullscreen-button",
        ).click()
        container = self.find_element(
            By.CSS_SELECTOR, "#floor-content-1 .leaflet-container"
        )
        self.assertIn("leaflet-fullscreen-on", container.get_attribute("class"))
        switcher_z_index = self.web_driver.execute_script(
            "return window.getComputedStyle("
            "document.getElementById('floorplan-navigation')).zIndex;"
        )
        self.assertEqual(switcher_z_index, "1001")
        switcher_is_on_top = self.web_driver.execute_script("""
            const navigation = document.getElementById("floorplan-navigation");
            const bounds = navigation.getBoundingClientRect();
            const element = document.elementFromPoint(
              bounds.left + bounds.width / 2,
              bounds.top + bounds.height / 2,
            );
            return navigation === element || navigation.contains(element);
            """)
        self.assertTrue(switcher_is_on_top)
        self.wait_for(
            "element_to_be_clickable",
            By.CSS_SELECTOR,
            "#floorplan-navigation .right-arrow",
        ).click()
        # Switching floors exits fullscreen on the previous floor. Wait until
        # the class is removed before asserting.
        self.wait_until(
            lambda driver: "leaflet-fullscreen-on"
            not in driver.find_element(
                By.CSS_SELECTOR, "#floor-content-1 .leaflet-container"
            ).get_attribute("class"),
        )
        container = self.find_element(
            By.CSS_SELECTOR, "#floor-content-1 .leaflet-container", wait_for="presence"
        )
        self.assertNotIn("leaflet-fullscreen-on", container.get_attribute("class"))
        floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
        self.assertIn("2nd floor", floor_heading.text.lower())
        canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-2 canvas")
        self.assertGreater(len(canvases), 0)

    def test_url_fragment_actions_on_indoor_map(self):
        org = self._get_org()
        device = self._create_device(organization=org)
        location = self._create_location(type="indoor", organization=org)
        floorplan = self._create_floorplan(floor=1, location=location)
        device_location = self._create_object_location(
            content_object=device,
            location=location,
            floorplan=floorplan,
            organization=org,
        )
        self.login()
        self._open_popup("_owGeoMap", location.id)
        self.wait_for(
            "element_to_be_clickable",
            By.CSS_SELECTOR,
            ".map-detail .floorplan-btn",
        ).click()
        canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-1 canvas")
        try:
            self.wait_for_script(
                "return window._owIndoorMap != null",
            )
        except TimeoutException:
            self.fail("Indoor map was not initialized")
        self.assertGreater(len(canvases), 0)
        mapId = "dashboard-geo-map"
        indoorMapId = f"{location.id}_{floorplan.floor}"

        with self.subTest("Test setting url fragments on click event of node"):
            self._open_popup("_owIndoorMap", device.id)
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "id={quote_plus(indoorMapId)}&nodeId={device_location.id}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening indoor map node popup"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};"
                f"id={quote_plus(indoorMapId)}&nodeId={device_location.id}"
            )
            self.assertIn(expected_hash, current_hash)

        with self.subTest("Test applying url fragment state on indoor map"):
            current_url = self.web_driver.current_url
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(current_url)
            popup = self.wait_for_visibility(By.CSS_SELECTOR, ".njg-tooltip-inner")
            self.assertTrue(popup.is_displayed())
            self.assertIn(device.name, popup.get_attribute("innerHTML"))
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

        with self.subTest("Test with incorrect node Id"):
            incorrect_url = (
                f"{self.live_server_url}/admin/#id={indoorMapId}&nodeId=incorrectId"
            )
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(incorrect_url)
            popup_not_displayed = self.wait_for_invisibility(
                By.CSS_SELECTOR, ".njg-tooltip-inner"
            )
            self.assertTrue(popup_not_displayed)
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

        with self.subTest("Test falling back from an unknown floor"):
            incorrect_floor_url = f"{self.live_server_url}/admin/#id={location.id}_999"
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(incorrect_floor_url)
            floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
            self.assertIn("1st floor", floor_heading.text.lower())
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-1 canvas")
            self.assertGreater(len(canvases), 0)
            self.assertIn(
                f"id={location.id}_{floorplan.floor}",
                self.web_driver.execute_script(
                    "return decodeURIComponent(window.location.hash);"
                ),
            )
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

        # Cleanup in case of failure to ensure the it does not end up with multiple tabs open
        if len(self.web_driver.window_handles) > 1:
            primary_tab = self.web_driver.window_handles[0]
            for tab in self.web_driver.window_handles[1:]:
                self.web_driver.switch_to.window(tab)
                self.web_driver.close()
            self.web_driver.switch_to.window(primary_tab)

    def test_dashboard_map_without_permissions(self):
        org = self._get_org()
        user = self._create_user(
            username="testuser",
            password="password",
            is_staff=True,
            is_superuser=False,
            email="user1@email.com",
        )
        self._create_org_user(user=user, organization=org, is_admin=True)
        permissions = Permission.objects.filter(codename__endswith="location")
        user.user_permissions.add(*permissions)
        self.login(username="testuser", password="password")
        no_data_div = self.find_element(By.CSS_SELECTOR, ".no-data")
        self.assertTrue(no_data_div.is_displayed())
        self.assertIn("No map data to show.", no_data_div.text)

    def test_mobile_location_updates_on_dashboard_map(self):
        org = self._get_org()
        device = self._create_device(organization=org)
        location = self._create_location(
            is_mobile=True, name="Test-Location", organization=org
        )
        self._create_object_location(
            content_object=device,
            location=location,
            organization=org,
        )
        self.login()
        location.geometry = Point(12.513124, 41.898903)
        location.full_clean()
        location.save()
        try:
            series_value = self.wait_for_script(
                """
                    const options = window._owGeoMap.echarts.getOption();
                    const series = options.series.find(
                        (s) => s.type === "scatter" || s.type === "effectScatter",
                    );
                    const item = series.data.find(d => d.name === "Test-Location");
                    if (!item) return false;
                    return item.value;
                """,
                timeout=5,
            )
        except TimeoutException:
            self.fail("Failed to retrieve mobile location data")
        self.assertEqual([location.geometry.x, location.geometry.y], series_value)

        with self.subTest("Test mobile location with open device list popup"):
            self._open_popup("_owGeoMap", location.id)
            self.wait_for_visibility(By.CSS_SELECTOR, ".map-detail")
            location.geometry = Point(12.511124, 41.898903)
            location.full_clean()
            location.save()
            try:
                series_value = self.wait_for_script(
                    """
                        const options = window._owGeoMap.echarts.getOption();
                        const series = options.series.find(
                            (s) => s.type === "scatter" || s.type === "effectScatter",
                        );
                        const item = series.data.find(d => d.name === "Test-Location");
                        if (!item) return false;
                        return item.value;
                    """,
                    timeout=5,
                )
            except TimeoutException:
                self.fail("Failed to retrieve updated mobile location data")
            self.assertEqual([location.geometry.x, location.geometry.y], series_value)

    def test_mobile_location_updates_on_dashboard_map_with_org_isolation(self):
        org1 = self._get_org(org_name="test1")
        org2 = self._get_org(org_name="test2")
        org1_location = self._create_location(
            name="Org1-Location",
            is_mobile=True,
            organization=org1,
            geometry="SRID=4326;POINT (12.513124 41.898903)",
        )
        org1_device = self._create_device(organization=org1)
        self._create_object_location(
            content_object=org1_device,
            location=org1_location,
            organization=org1,
        )
        org2_location = self._create_location(
            name="Org2-Location",
            is_mobile=True,
            organization=org2,
            geometry="SRID=4326;POINT (12.515124 41.898903)",
        )
        org2_device = self._create_device(organization=org2)
        self._create_object_location(
            content_object=org2_device,
            location=org2_location,
            organization=org2,
        )
        administrator = Group.objects.create(name="Administrator")
        perm = Permission.objects.filter(
            codename=get_permission_codename("change", self.location_model._meta),
        ).first()
        administrator.permissions.add(perm)

        with self.subTest("Org1 and Org2 location update is broadcast to superuser"):
            self.login()
            self.wait_for_invisibility(
                By.CSS_SELECTOR, ".leaflet-container .ow-loading-spinner"
            )
            org1_location.geometry = Point(12.515124, 41.898903, srid=4326)
            org1_location.full_clean()
            org1_location.save()
            org2_location.geometry = Point(12.515124, 41.899603, srid=4326)
            org2_location.full_clean()
            org2_location.save()
            try:
                series_locations = self.wait_for_script(
                    """
                        const echarts = window._owGeoMap?.echarts;
                        if (!echarts) return false;
                        const options = echarts.getOption();
                        const series = options.series.find(
                            (s) => s.type === "scatter" || s.type === "effectScatter",
                        );
                        const org1_location = series.data.find(l => l.name === "Org1-Location")
                        const org2_location = series.data.find(l => l.name === "Org2-Location")
                        if (!org1_location || !org2_location) return false;
                        if (
                            org1_location.value[0] !== 12.515124
                            || org1_location.value[1] !== 41.898903
                            || org2_location.value[0] !== 12.515124
                            || org2_location.value[1] !== 41.899603
                        ) return false;
                        return {org1_location, org2_location}
                    """,
                    timeout=5,
                )
            except TimeoutException:
                self.fail("Failed to retrieve org location data from superuser")
            self.assertEqual(
                [org1_location.geometry.x, org1_location.geometry.y],
                series_locations["org1_location"]["value"],
            )
            self.assertEqual(
                [org2_location.geometry.x, org2_location.geometry.y],
                series_locations["org2_location"]["value"],
            )

        with self.subTest("Org1 location update is broadcast to org1 user only"):
            self._create_administrator(
                organizations=[org1],
                username="user1",
                password="password",
                email="user1@test.org",
            )
            org1_driver = self.get_webdriver()
            self.login(username="user1", password="password", driver=org1_driver)
            org1_location.geometry = Point(12.517124, 41.898903, srid=4326)
            org1_location.full_clean()
            org1_location.save()
            try:
                series_locations = self.wait_for_script(
                    """
                        const echarts = window._owGeoMap?.echarts;
                        if (!echarts) return false;
                        const options = echarts.getOption();
                        const series = options.series.find(
                            (s) => s.type === "scatter" || s.type === "effectScatter",
                        );
                        const org1_location = series.data.find(l => l.name === "Org1-Location")
                        const org2_location = series.data.find(l => l.name === "Org2-Location")
                        if (!org1_location) return false;
                        if (org2_location !== undefined) return false;
                        if (
                            org1_location.value[0] !== 12.517124
                            || org1_location.value[1] !== 41.898903
                        ) return false;
                        return {org1_location, org2_location}
                    """,
                    timeout=5,
                    driver=org1_driver,
                )
            except TimeoutException:
                self.fail("Failed to retrieve org1 location data from org1 user")
            finally:
                org1_driver.quit()
            self.assertEqual(
                [org1_location.geometry.x, org1_location.geometry.y],
                series_locations["org1_location"]["value"],
            )
            self.assertIsNone(series_locations["org2_location"])

        with self.subTest("Org2 location update is broadcast to org2 user only"):
            self._create_administrator(
                organizations=[org2],
                username="user2",
                password="password",
                email="user2@test.org",
            )
            org2_driver = self.get_webdriver()
            self.login(username="user2", password="password", driver=org2_driver)
            org2_location.geometry = Point(12.517124, 41.899603, srid=4326)
            org2_location.full_clean()
            org2_location.save()
            try:
                series_locations = self.wait_for_script(
                    """
                        const echarts = window._owGeoMap?.echarts;
                        if (!echarts) return false;
                        const options = echarts.getOption();
                        const series = options.series.find(
                            (s) => s.type === "scatter" || s.type === "effectScatter",
                        );
                        const org1_location = series.data.find(l => l.name === "Org1-Location")
                        const org2_location = series.data.find(l => l.name === "Org2-Location")
                        if (org1_location !== undefined) return false;
                        if (!org2_location) return false;
                        if (
                            org2_location.value[0] !== 12.517124
                            || org2_location.value[1] !== 41.899603
                        ) return false;
                        return {org1_location, org2_location}
                    """,
                    timeout=5,
                    driver=org2_driver,
                )
            except TimeoutException:
                self.fail("Failed to retrieve org2 location data from org2 user")
            finally:
                org2_driver.quit()
            self.assertEqual(
                [org2_location.geometry.x, org2_location.geometry.y],
                series_locations["org2_location"]["value"],
            )
            self.assertIsNone(series_locations["org1_location"])

    def test_opening_full_page_map_view_from_device_detail_page(self):
        org = self._get_org()
        device = self._create_device(organization=org)
        location = self._create_location(type="indoor", organization=org)
        floorplan = self._create_floorplan(floor=1, location=location)
        device_location = self._create_object_location(
            content_object=device,
            location=location,
            floorplan=floorplan,
            organization=org,
        )
        self.login()
        mapId = "dashboard-geo-map"
        indoorMapId = f"{location.id}_{floorplan.floor}"

        with self.subTest("Open geographic location on full map page"):
            url = reverse(
                f"admin:{self.config_app_label}_device_change", args=[device.id]
            )
            self.open(f"{url}#devicelocation-group")
            self.wait_for_invisibility(
                By.CSS_SELECTOR,
                "#loading-overlay",
            )
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                "#open-location-btn",
            ).click()
            try:
                self.wait_for_script(
                    f'return window.location.hash.includes("nodeId={location.id}");',
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening location from device page"
                )
            current_hash = self.web_driver.execute_script(
                "return window.location.hash;"
            )
            expected_hash = f"id={mapId}&nodeId={location.id}"
            self.assertIn(expected_hash, current_hash)
            popup = self.find_element(By.CSS_SELECTOR, ".map-detail")
            device_link = self.find_element(
                By.XPATH, f".//td[@class='col-name']/a[text()='{device.name}']"
            )
            self.assertTrue(popup.is_displayed())
            self.assertTrue(device_link.is_displayed())

        with self.subTest("Open indoor location on full map page"):
            url = reverse(
                f"admin:{self.config_app_label}_device_change", args=[device.id]
            )
            self.open(f"{url}#devicelocation-group")
            self.wait_for_invisibility(
                By.CSS_SELECTOR,
                "#loading-overlay",
            )
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                "#open-indoor-device-btn",
            ).click()
            floorplan_overlay = self.wait_for_visibility(
                By.CSS_SELECTOR, "#floorplan-overlay"
            )
            popup = self.wait_for_visibility(By.CSS_SELECTOR, ".njg-tooltip-inner")
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "nodeId={device_location.id}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening indoor device from device page"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};"
                f"id={quote_plus(indoorMapId)}&nodeId={device_location.id}"
            )
            self.assertIn(expected_hash, current_hash)
            self.assertTrue(floorplan_overlay.is_displayed())
            self.assertTrue(popup.is_displayed())
            self.assertIn(device.name, popup.get_attribute("innerHTML"))

    def test_indoor_map_fragment_added_on_map_ready_without_node_click(self):
        org = self._get_org()
        location = self._create_location(type="indoor", organization=org)
        floorplan1 = self._create_floorplan(floor=1, location=location)
        floorplan2 = self._create_floorplan(floor=2, location=location)
        device1 = self._create_device(
            name="Test-Device1", mac_address="00:00:00:00:00:01", organization=org
        )
        device2 = self._create_device(
            name="Test-Device2", mac_address="00:00:00:00:00:02", organization=org
        )
        device_location1 = self._create_object_location(
            content_object=device1,
            location=location,
            floorplan=floorplan1,
            organization=org,
        )
        device_location2 = self._create_object_location(
            content_object=device2,
            location=location,
            floorplan=floorplan2,
            organization=org,
        )
        self.login()
        self._open_popup("_owGeoMap", location.id)
        mapId = "dashboard-geo-map"
        indoorMapId1 = f"{location.id}_{floorplan1.floor}"
        indoorMapId2 = f"{location.id}_{floorplan2.floor}"

        with self.subTest("Test URL fragment set when floorplan overlay is opened"):
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                ".map-detail .floorplan-btn",
            ).click()
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "id={quote_plus(indoorMapId1)}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening floorplan overlay"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};id={quote_plus(indoorMapId1)}"
            )
            self.assertIn(expected_hash, current_hash)

        with self.subTest(
            "Test nodeId param added on indoor map popup open and removed on close"
        ):
            try:
                self.wait_for_script(
                    "return window._owIndoorMap != null",
                )
            except TimeoutException:
                self.fail("Indoor map was not initialized")
            self._open_popup("_owIndoorMap", device1.id)
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "nodeId={device_location1.id}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening indoor map node popup"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};"
                f"id={quote_plus(indoorMapId1)}&nodeId={device_location1.id}"
            )
            self.assertIn(expected_hash, current_hash)
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                "#floorplan-container .leaflet-popup-close-button",
            ).click()
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "id={quote_plus(indoorMapId1)}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment nodeId was not removed after closing indoor map popup"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};id={quote_plus(indoorMapId1)}"
            )
            self.assertIn(expected_hash, current_hash)

        with self.subTest(
            "Test URL fragment updates when switching floors on indoor map and device popup opened/closed"
        ):
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                "#floorplan-navigation .right-arrow",
            ).click()
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "id={quote_plus(indoorMapId2)}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail("URL fragment was not updated after switching to floor 2")
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};id={quote_plus(indoorMapId2)}"
            )
            self.assertIn(expected_hash, current_hash)
            try:
                self.wait_for_script(
                    "return window._owIndoorMap != null",
                )
            except TimeoutException:
                self.fail("Indoor map was not initialized after opening floorplan")
            self._open_popup("_owIndoorMap", device2.id)
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "nodeId={device_location2.id}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment was not updated after opening device2 popup on floor 2"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};"
                f"id={quote_plus(indoorMapId2)}&nodeId={device_location2.id}"
            )
            self.assertIn(expected_hash, current_hash)
            self.wait_for(
                "element_to_be_clickable",
                By.CSS_SELECTOR,
                "#floorplan-container .leaflet-popup-close-button",
            ).click()
            try:
                self.wait_for_script(
                    f"""
                    return decodeURIComponent(window.location.hash).includes(
                        "id={quote_plus(indoorMapId2)}",
                    );
                    """,
                )
            except TimeoutException:
                self.fail(
                    "URL fragment nodeId was not removed after closing device2 popup"
                )
            current_hash = self.web_driver.execute_script(
                "return decodeURIComponent(window.location.hash);"
            )
            expected_hash = (
                f"#id={mapId}&nodeId={location.id};id={quote_plus(indoorMapId2)}"
            )
            self.assertIn(expected_hash, current_hash)

        with self.subTest(
            "Test URL fragment with only nodeId param: state applied on new tab, popup not shown"
        ):
            current_url = self.web_driver.current_url
            self.web_driver.switch_to.new_window("tab")
            tabs = self.web_driver.window_handles
            self.web_driver.switch_to.window(tabs[1])
            self.web_driver.get(current_url)
            floor_heading = self.find_element(By.CSS_SELECTOR, "#floorplan-title")
            self.assertIn("2nd floor", floor_heading.text.lower())
            canvases = self.find_elements(By.CSS_SELECTOR, "#floor-content-2 canvas")
            self.assertGreater(len(canvases), 0)
            popup_not_displayed = self.wait_for_invisibility(
                By.CSS_SELECTOR,
                ".njg-tooltip-inner",
            )
            self.assertTrue(popup_not_displayed)
            self.web_driver.close()
            self.web_driver.switch_to.window(tabs[0])

        # Cleanup in case of failure to ensure the it does not end up with multiple tabs open
        if len(self.web_driver.window_handles) > 1:
            primary_tab = self.web_driver.window_handles[0]
            for tab in self.web_driver.window_handles[1:]:
                self.web_driver.switch_to.window(tab)
                self.web_driver.close()
            self.web_driver.switch_to.window(primary_tab)


@tag("selenium_tests")
class TestDeviceAdmin(
    SeleniumTestMixin, TestDeviceMonitoringMixin, StaticLiveServerTestCase
):
    config_app_label = "config"

    @patch("openwisp_monitoring.device.admin.MONITORING_API_BASEURL", None)
    def test_device_issues_accordion_interaction(self):
        self.create_test_data()
        device = Device.objects.first()
        # Ensure device has an unhealthy metric to make the issues accordion visible
        disk_metric = Metric.objects.filter(
            configuration="disk", object_id=device.id
        ).first()
        self.assertNotEqual(disk_metric, None)
        disk_metric.write(disk_metric.alertsettings.threshold + 0.1)
        disk_metric.refresh_from_db()
        self.assertEqual(disk_metric.is_healthy, False)
        dm = device.monitoring
        self.assertEqual(dm.status, "problem")
        self.login()
        self.open(reverse(f"admin:{self.config_app_label}_device_changelist"))

        row = self.find_element(
            By.XPATH, f"//tr[.//a[contains(@href, '/{device.id}/change/')]]"
        )
        with self.subTest("expand accordion and verify metric name"):
            toggle = row.find_element(By.CSS_SELECTOR, ".issues-toggle")
            self.assertEqual(toggle.text, "show issues")
            toggle.click()
            self.wait_for_visibility(
                By.CSS_SELECTOR,
                ".device-issues-accordion.expanded .issues-content li",
            )
            content = row.find_element(By.CSS_SELECTOR, ".issues-content")
            self.assertIn("Disk usage", content.text)

        with self.subTest("collapse accordion"):
            toggle = row.find_element(By.CSS_SELECTOR, ".issues-toggle")
            self.assertEqual(toggle.text, "hide issues")
            toggle.click()
            self.wait_for_invisibility(
                By.CSS_SELECTOR, ".device-issues-accordion.expanded"
            )

        with self.subTest("re-expand accordion with cached DOM content"):
            toggle = row.find_element(By.CSS_SELECTOR, ".issues-toggle")
            self.assertEqual(toggle.text, "show issues")
            toggle.click()
            self.wait_for_visibility(
                By.CSS_SELECTOR,
                ".device-issues-accordion.expanded .issues-content li",
            )
            content = row.find_element(By.CSS_SELECTOR, ".issues-content")
            self.assertIn("Disk usage", content.text)

    def test_unhealthy_metric_sub_filter(self):
        org = self._get_org()
        device_ok = self._create_device(
            organization=org,
            name="ok-device",
            mac_address="00:11:22:33:44:66",
        )
        dm_ok = device_ok.monitoring
        dm_ok.update_status("ok")
        device_disk = self._create_device(
            organization=org,
            name="disk-problem-device",
            mac_address="00:11:22:33:44:67",
        )
        device_cpu = self._create_device(
            organization=org,
            name="cpu-problem-device",
            mac_address="00:11:22:33:44:68",
        )
        disk_metric = self._create_object_metric(
            content_object=device_disk,
            name="Disk usage",
            key="disk",
            is_healthy=False,
            configuration="disk",
        )
        self._create_alert_settings(
            metric=disk_metric,
            custom_threshold=90,
            custom_tolerance=0,
        )
        disk_metric.write(91)
        device_disk.monitoring.refresh_from_db()
        self.assertEqual(device_disk.monitoring.status, "problem")

        cpu_metric = self._create_object_metric(
            content_object=device_cpu,
            name="CPU Usage",
            key="cpu",
            configuration="cpu",
            is_healthy=False,
        )
        self._create_alert_settings(
            metric=cpu_metric,
            custom_threshold=90,
            custom_tolerance=0,
        )
        cpu_metric.write(91)
        device_cpu.monitoring.refresh_from_db()
        self.assertEqual(device_cpu.monitoring.status, "problem")

        self.login()
        url = reverse(f"admin:{self.config_app_label}_device_changelist")
        self.open(url)
        self.wait_for_visibility(By.CSS_SELECTOR, "#result_list")

        with self.subTest("apply health status filter to problem"):
            self.find_element(By.CSS_SELECTOR, "#health-status > div").click()
            self.find_element(
                By.CSS_SELECTOR, '#choices-health-status a[title="problem"]'
            ).click()
            self.find_element(By.CSS_SELECTOR, "#ow-apply-filter").click()
            self.wait_for_visibility(By.CSS_SELECTOR, "#result_list")
            rows = self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr")
            row_texts = " ".join(row.text for row in rows)
            self.assertIn("disk-problem-device", row_texts)
            self.assertIn("cpu-problem-device", row_texts)
            self.assertNotIn("ok-device", row_texts)

        with self.subTest("apply disk usage sub-filter"):
            self.wait_for_visibility(
                By.CSS_SELECTOR, "#problematic-metric:not(.hidden)"
            )
            self.find_element(By.CSS_SELECTOR, "#problematic-metric > div").click()
            self.find_element(
                By.CSS_SELECTOR,
                '#choices-problematic-metric a[title="Disk usage"]',
            ).click()
            self.find_element(By.CSS_SELECTOR, "#ow-apply-filter").click()
            self.wait_for_visibility(By.CSS_SELECTOR, "#result_list")
            rows = self.find_elements(By.CSS_SELECTOR, "#result_list tbody tr")
            row_texts = " ".join(row.text for row in rows)
            self.assertIn("disk-problem-device", row_texts)
            self.assertNotIn("cpu-problem-device", row_texts)
            self.assertNotIn("ok-device", row_texts)
