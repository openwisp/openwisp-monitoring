from collections import defaultdict

from cache_memoize import cache_memoize
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from swapper import load_model

from ..settings import CACHE_TIMEOUT
from ..utils import get_device_group_content_type
from . import settings as app_settings


def is_group_check(check):
    if not check.content_type_id:
        return False
    return check.content_type_id == get_device_group_content_type().pk


def get_group_checks(group):
    return _group_checks(group.pk)


def _group_checks(group_id):
    Check = load_model("check", "Check")
    return Check.objects.filter(
        content_type=get_device_group_content_type(),
        object_id=str(group_id),
    ).order_by("pk")


def group_has_checks(group):
    return get_group_checks(group).exists()


@cache_memoize(CACHE_TIMEOUT)
def _group_has_checks_cached(group_id):
    return _group_checks(group_id).exists()


def get_group_check_for_device(device, check_type):
    if not device.group_id:
        return None
    # Uncommitted group settings must never populate the shared cache.
    if transaction.get_connection(device._state.db).in_atomic_block:
        return _find_group_check(device.group_id, check_type)
    return _get_group_check(device.group_id, check_type)


def _group_check_cache_key(group_id, check_type):
    return f"monitoring_group_check:{str(group_id)}:{check_type}"


@cache_memoize(CACHE_TIMEOUT, key_generator_callable=_group_check_cache_key)
def _get_group_check(group_id, check_type):
    return _find_group_check(group_id, check_type)


def _find_group_check(group_id, check_type):
    return _group_checks(group_id).filter(check_type=check_type).first()


def invalidate_group_check_cache(
    group_id, check_type, using=None, *, old_check_type=None
):
    def invalidate():
        _get_group_check.invalidate(group_id, check_type)
        if old_check_type and old_check_type != check_type:
            _get_group_check.invalidate(group_id, old_check_type)
        _group_has_checks_cached.invalidate(group_id)

    transaction.on_commit(invalidate, using=using)


def remember_group_check_type(instance, using=None, **kwargs):
    if not is_group_check(instance) or instance.pk is None:
        return
    Check = load_model("check", "Check")
    instance._old_group_check_type = (
        Check.objects.using(using)
        .filter(pk=instance.pk)
        .values_list("check_type", flat=True)
        .first()
    )


def get_device_for_check(check):
    if not check.content_type_id or not check.object_id:
        return None
    Device = load_model("config", "Device")
    content_object = check.content_object
    if isinstance(content_object, Device):
        return content_object
    return None


def get_effective_params(check):
    if check.params:
        return check.params
    device = get_device_for_check(check)
    if device is None:
        return check.params
    group_check = get_group_check_for_device(device, check.check_type)
    if group_check is not None:
        return group_check.params
    return check.params


def get_effective_is_active(check):
    if not check.is_active:
        return False
    if is_group_check(check):
        return check.is_active
    device = get_device_for_check(check)
    if device is None or not device.group_id:
        return check.is_active
    group_check = get_group_check_for_device(device, check.check_type)
    if group_check is None:
        if transaction.get_connection(device._state.db).in_atomic_block:
            return not _group_checks(device.group_id).exists()
        return not _group_has_checks_cached(device.group_id)
    return group_check.is_active


def get_default_is_active(check_type):
    for class_string, _name, setting_name in app_settings.CHECK_CLASSES:
        if class_string == check_type:
            return bool(getattr(app_settings, setting_name, True))
    return True


def _create_missing_auto_checks(device, existing, names):
    from .tasks import auto_create_check

    Device = device.__class__
    for check_type, name, _setting in app_settings.CHECK_CLASSES:
        if check_type in existing or not get_default_is_active(check_type):
            continue
        name = _available_check_name(str(name), check_type, names)
        auto_create_check(
            model=Device._meta.model_name,
            app_label=Device._meta.app_label,
            object_id=str(device.pk),
            check_type=check_type,
            check_name=name,
        )
        names.add(name)


def _critical_check_types():
    from ..device import settings as device_settings

    critical_types = set()
    for metric in device_settings.CRITICAL_DEVICE_METRICS:
        if metric.get("key"):
            critical_types.add(metric["key"])
        if metric.get("check"):
            critical_types.add(metric["check"])
    return critical_types


def _update_status_unknown(device):
    DeviceMonitoring = load_model("device_monitoring", "DeviceMonitoring")
    try:
        device.monitoring.update_status("unknown")
    except DeviceMonitoring.DoesNotExist:
        pass


def _save_check_is_active(device, check, is_active, critical_types):
    if check.is_active == is_active:
        return
    check.is_active = is_active
    check.save(update_fields=["is_active", "modified"])
    if (
        not is_active
        and check.check_type in critical_types
        and not device.is_deactivated()
    ):
        _update_status_unknown(device)


_GROUP_UNSET = object()


def sync_device_checks(device, group=_GROUP_UNSET, reset_unspecified=False):
    """Creates or updates device checks from the device group configuration.

    Group checks define the expected check set when at least one group check
    exists. Device-level params are left untouched so they keep overriding
    group-level params at runtime.
    """
    Check = load_model("check", "Check")
    Device = load_model("config", "Device")
    if group is _GROUP_UNSET:
        group = device.group if device.group_id else None
    group_checks = get_group_checks(group) if group is not None else []
    device_ct = ContentType.objects.get_for_model(Device)
    existing = defaultdict(list)
    names = set()
    for check in Check.objects.filter(
        content_type=device_ct, object_id=str(device.pk)
    ).iterator():
        existing[check.check_type].append(check)
        names.add(check.name)
    if not group_checks:
        if reset_unspecified:
            critical_types = _critical_check_types()
            for check_type, checks in existing.items():
                is_active = get_default_is_active(check_type)
                for check in checks:
                    _save_check_is_active(device, check, is_active, critical_types)
            _create_missing_auto_checks(device, existing, names)
        return
    critical_types = _critical_check_types()
    group_check_types = set()
    for group_check in group_checks:
        if group_check.check_type in group_check_types:
            continue
        group_check_types.add(group_check.check_type)
        device_checks = existing.get(group_check.check_type)
        if not device_checks:
            name = _available_check_name(
                group_check.name, group_check.check_type, names
            )
            device_check = Check(
                name=name,
                check_type=group_check.check_type,
                content_type=device_ct,
                object_id=str(device.pk),
                is_active=group_check.is_active,
            )
            device_check.full_clean()
            device_check.save()
            existing[group_check.check_type].append(device_check)
            names.add(device_check.name)
        else:
            for check in device_checks:
                _save_check_is_active(
                    device, check, group_check.is_active, critical_types
                )
    for check_type, checks in existing.items():
        if check_type not in group_check_types:
            for check in checks:
                _save_check_is_active(device, check, False, critical_types)


def _available_check_name(base, check_type, names):
    if base not in names:
        return base
    Check = load_model("check", "Check")
    max_length = Check._meta.get_field("name").max_length
    label = check_type.rsplit(".", 1)[-1]
    index = 1
    while True:
        number = "" if index == 1 else f" {index}"
        suffix = f" ({label[: max_length - len(number) - 3]}{number})"
        name = f"{base[: max_length - len(suffix)]}{suffix}"
        if name not in names:
            return name
        index += 1


def sync_group_devices(group):
    Device = load_model("config", "Device")
    for device in Device.objects.filter(group_id=group.pk).iterator():
        sync_device_checks(device, group=group)


def handle_device_group_changed(instance, group_id, old_group_id, **kwargs):
    DeviceGroup = load_model("config", "DeviceGroup")
    new_group = DeviceGroup.objects.filter(pk=group_id).first() if group_id else None
    old_group_had_checks = False
    if old_group_id:
        old_group = DeviceGroup.objects.filter(pk=old_group_id).first()
        if old_group is not None:
            old_group_had_checks = group_has_checks(old_group)
    if new_group is not None and group_has_checks(new_group):
        sync_device_checks(instance, group=new_group)
    elif old_group_had_checks:
        sync_device_checks(instance, group=new_group, reset_unspecified=True)


def handle_group_check_saved(instance, created, using=None, **kwargs):
    if not is_group_check(instance):
        return
    invalidate_group_check_cache(
        instance.object_id,
        instance.check_type,
        using,
        old_check_type=getattr(instance, "_old_group_check_type", None),
    )
    if kwargs.get("raw"):
        return
    group = instance.content_object
    if group is not None:
        sync_group_devices(group)


def _disable_device_checks(group, check_types):
    check_types = set(check_types)
    if not check_types:
        return
    Device = load_model("config", "Device")
    Check = load_model("check", "Check")
    device_ct = ContentType.objects.get_for_model(Device)
    critical_types = _critical_check_types()
    for device in Device.objects.filter(group_id=group.pk).iterator():
        for device_check in Check.objects.filter(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type__in=check_types,
            is_active=True,
        ).iterator():
            _save_check_is_active(device, device_check, False, critical_types)


def handle_group_check_deleted(instance, using=None, **kwargs):
    if not is_group_check(instance):
        return
    invalidate_group_check_cache(instance.object_id, instance.check_type, using)
    DeviceGroup = load_model("config", "DeviceGroup")
    group = DeviceGroup.objects.filter(pk=instance.object_id).first()
    if group is None:
        return
    group_checks = get_group_checks(group)
    if not group_checks.exists():
        Device = load_model("config", "Device")
        for device in Device.objects.filter(group_id=group.pk).iterator():
            sync_device_checks(device, group=group, reset_unspecified=True)
        return
    elif group_checks.filter(check_type=instance.check_type).exists():
        sync_group_devices(group)
    else:
        _disable_device_checks(group, [instance.check_type])


def reset_group_device_checks(instance, **kwargs):
    if not group_has_checks(instance):
        return
    Device = load_model("config", "Device")
    for device in Device.objects.filter(group_id=instance.pk).iterator():
        sync_device_checks(device, group=None, reset_unspecified=True)


def delete_group_checks(instance, **kwargs):
    get_group_checks(instance).delete()
