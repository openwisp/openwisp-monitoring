import logging
import warnings

from celery import shared_task
from django.core.exceptions import ObjectDoesNotExist
from django.utils.timezone import now, timedelta
from swapper import load_model

from openwisp_utils.tasks import OpenwispCeleryTask

from ..check.tasks import perform_check
from . import settings as app_settings

logger = logging.getLogger(__name__)


@shared_task(base=OpenwispCeleryTask)
def trigger_device_critical_checks(pk, recovery=True):
    """Triggers the monitoring checks for the specified device pk.

    Retrieves all related checks to the passed ``device`` and calls the
    ``perform_check`` task from each of them.

    If no check exists changes the status according to the ``recovery``
    argument.
    """
    DeviceData = load_model("device_monitoring", "DeviceData")
    try:
        device = DeviceData.objects.select_related("monitoring", "organization").get(
            pk=pk
        )
    except ObjectDoesNotExist:
        logger.warning(f"The device with uuid {pk} has been deleted")
        return
    if not device.is_operational():
        return
    check_ids = list(
        device.checks.filter(
            is_active=True, check_type__in=device.monitoring.get_critical_checks()
        ).values_list("id", flat=True)
    )
    if not check_ids:
        status = "ok" if recovery else "critical"
        device.monitoring.update_status(status)
        return
    if recovery and device.monitoring.status == "critical":
        status = device.monitoring._get_status_from_metrics()
        # If metrics no longer imply critical status, move to problem.
        # The checks triggered below will confirm if the device is ok.
        if status != "critical":
            device.monitoring.update_status("problem")
    for check_id in check_ids:
        perform_check.delay(check_id)


@shared_task(base=OpenwispCeleryTask)
def trigger_device_checks(pk, recovery=True):
    """
    Deprecated, use trigger_device_critical_checks instead.
    """
    warnings.warn(
        "trigger_device_checks is deprecated, use trigger_device_critical_checks instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    trigger_device_critical_checks(pk, recovery)


@shared_task(base=OpenwispCeleryTask)
def delete_wifi_clients_and_sessions(days=6 * 30):
    WifiClient = load_model("device_monitoring", "WifiClient")
    WifiSession = load_model("device_monitoring", "WifiSession")

    WifiSession.objects.filter(start_time__lte=(now() - timedelta(days=days))).delete()
    WifiClient.objects.exclude(
        mac_address__in=WifiSession.objects.values_list("wifi_client")
    ).delete()


@shared_task(base=OpenwispCeleryTask)
def offline_device_close_session(device_id):
    WifiSession = load_model("device_monitoring", "WifiSession")
    WifiSession.objects.filter(device_id=device_id, stop_time__isnull=True).update(
        stop_time=now()
    )


@shared_task(base=OpenwispCeleryTask)
def write_device_metrics(pk, data, time=None, current=False):
    DeviceData = load_model("device_monitoring", "DeviceData")
    # Cached device data may predate deactivation or organization disabling.
    if not DeviceData.filter_operational(DeviceData.objects.filter(pk=pk)).exists():
        return
    try:
        device_data = DeviceData.get_devicedata(pk)
    except DeviceData.DoesNotExist:
        return
    device_data.writer.write(data, time, current)


@shared_task(base=OpenwispCeleryTask)
def handle_disabled_organization(organization_id):
    DeviceMonitoring = load_model("device_monitoring", "DeviceMonitoring")
    Organization = load_model("openwisp_users", "Organization")
    # The organization may have been re-enabled while this task was queued.
    if Organization.objects.filter(pk=organization_id, is_active=False).exists():
        DeviceMonitoring.handle_disabled_organization(organization_id)
        if app_settings.WIFI_SESSIONS_ENABLED:
            WifiSession = load_model("device_monitoring", "WifiSession")
            WifiSession.close_organization_sessions(organization_id)
    invalidate_organization_device_cache(organization_id)


@shared_task(base=OpenwispCeleryTask)
def invalidate_organization_device_cache(organization_id):
    from .api.views import DeviceMetricView

    Device = load_model("config", "Device")
    DeviceData = load_model("device_monitoring", "DeviceData")
    # A cached disabled organization would otherwise keep rejecting metrics
    # after it is enabled, even if its device was never deactivated.
    for device in (
        Device.objects.filter(organization_id=organization_id).only("id").iterator()
    ):
        DeviceData.invalidate_cache(device)
        DeviceMetricView.invalidate_get_device_cache(device)
