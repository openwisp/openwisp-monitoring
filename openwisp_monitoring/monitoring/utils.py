from functools import partial

from cache_memoize import cache_memoize
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils.module_loading import import_string
from django.utils.text import slugify
from swapper import load_model

from ..settings import CACHE_TIMEOUT
from ..utils import get_device_group_content_type


def clean_timeseries_data_key(value):
    value = value.replace(".", "_")
    return slugify(value).replace("-", "_")


def get_alertable_metric_configurations():
    from ..check import settings as check_settings
    from .configuration import get_metric_configuration

    configurations = get_metric_configuration()
    names = {
        name
        for name, configuration in configurations.items()
        if "alert_settings" in configuration
    }
    for class_string, _name, _setting in check_settings.CHECK_CLASSES:
        try:
            check_class = import_string(class_string)
        except ImportError:
            continue
        names.update(check_class.get_related_metrics())
    return sorted(name for name in names if name in configurations)


def is_group_metric(metric):
    if not metric.content_type_id:
        return False
    return metric.content_type_id == get_device_group_content_type().pk


def ensure_group_metrics(group):
    Metric = load_model("monitoring", "Metric")
    AlertSettings = load_model("monitoring", "AlertSettings")
    group_ct = get_device_group_content_type()
    for configuration in get_alertable_metric_configurations():
        metric, _created = Metric._get_or_create(
            content_type_id=group_ct.pk,
            object_id=str(group.pk),
            configuration=configuration,
        )
        try:
            metric.alertsettings
        except ObjectDoesNotExist:
            alert_settings = AlertSettings(
                metric=metric,
                is_active=configuration
                not in AlertSettings._DEFAULT_INACTIVE_CONFIGURATIONS,
            )
            alert_settings.full_clean()
            alert_settings.save()


def delete_group_metrics(instance):
    Metric = load_model("monitoring", "Metric")
    Metric.objects.filter(
        content_type=get_device_group_content_type(),
        object_id=str(instance.pk),
    ).delete()


def _group_metric_cache_key(group_id, configuration=None, key=None):
    return f"monitoring_group_metric:{group_id}:{configuration or ''}:{key or ''}"


@cache_memoize(CACHE_TIMEOUT, key_generator_callable=_group_metric_cache_key)
def _get_group_metric(group_id, configuration=None, key=None):
    return _find_group_metric(group_id, configuration=configuration, key=key)


def _find_group_metric(group_id, configuration=None, key=None):
    Metric = load_model("monitoring", "Metric")
    lookup = {
        "content_type_id": get_device_group_content_type().pk,
        "object_id": str(group_id),
    }
    if configuration:
        lookup["configuration"] = configuration
    else:
        lookup["key"] = key
    return Metric.objects.select_related("alertsettings").filter(**lookup).first()


def get_group_metric(metric):
    if not metric.content_type_id or not metric.object_id:
        return None
    Device = load_model("config", "Device")
    content_object = metric.content_object
    if not isinstance(content_object, Device) or not content_object.group_id:
        return None
    lookup = _get_group_metric
    if transaction.get_connection(metric._state.db).in_atomic_block:
        lookup = _find_group_metric
    if metric.configuration:
        return lookup(content_object.group_id, configuration=metric.configuration)
    return lookup(content_object.group_id, key=metric.key)


def invalidate_group_metric_cache(
    group_id, configuration=None, key=None, *, using=None
):
    lookup = {"configuration": configuration} if configuration else {"key": key}
    transaction.on_commit(
        partial(_get_group_metric.invalidate, group_id, **lookup),
        using=using,
    )


def get_group_alert_settings(alert_settings):
    group_metric = get_group_metric(alert_settings.metric)
    if group_metric is None:
        return None
    try:
        return group_metric.alertsettings
    except ObjectDoesNotExist:
        return None
