from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from swapper import load_model

from ..utils import get_device_group_content_type
from . import settings as app_settings


def is_group_check(check):
    if not check.content_type_id:
        return False
    return check.content_type_id == get_device_group_content_type().pk


def get_group_checks(group):
    Check = load_model("check", "Check")
    return Check.objects.filter(
        content_type=get_device_group_content_type(),
        object_id=str(group.pk),
    )


def group_has_checks(group):
    return get_group_checks(group).exists()


def get_group_check_for_device(device, check_type):
    if not device.group_id:
        return None
    return get_group_checks(device.group).filter(check_type=check_type).first()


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
    if device is not None:
        group_check = get_group_check_for_device(device, check.check_type)
        if group_check is not None and not group_check.is_active:
            return False
    return check.is_active


def get_default_is_active(check_type):
    for class_string, _name, setting_name in app_settings.CHECK_CLASSES:
        if class_string == check_type:
            return bool(getattr(app_settings, setting_name, True))
    return True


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
    group_checks = list(get_group_checks(group)) if group is not None else []
    device_ct = ContentType.objects.get_for_model(Device)
    existing = {
        check.check_type: check
        for check in Check.objects.filter(
            content_type=device_ct, object_id=str(device.pk)
        )
    }
    if not group_checks:
        if reset_unspecified:
            for check in existing.values():
                default = get_default_is_active(check.check_type)
                if check.is_active != default:
                    check.is_active = default
                    check.save(update_fields=["is_active", "modified"])
        return
    group_check_types = set()
    for group_check in group_checks:
        group_check_types.add(group_check.check_type)
        device_check = existing.get(group_check.check_type)
        if device_check is None:
            device_check = Check(
                name=group_check.name,
                check_type=group_check.check_type,
                content_type=device_ct,
                object_id=str(device.pk),
                is_active=group_check.is_active,
            )
            device_check.full_clean()
            device_check.save()
        elif device_check.is_active != group_check.is_active:
            device_check.is_active = group_check.is_active
            device_check.save(update_fields=["is_active", "modified"])
    for check_type, device_check in existing.items():
        if check_type not in group_check_types and device_check.is_active:
            device_check.is_active = False
            device_check.save(update_fields=["is_active", "modified"])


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


def handle_group_check_saved(instance, created, **kwargs):
    if not is_group_check(instance):
        return
    group = instance.content_object
    if group is not None:
        sync_group_devices(group)


def handle_group_check_deleted(instance, **kwargs):
    if not is_group_check(instance):
        return
    DeviceGroup = load_model("config", "DeviceGroup")
    if not DeviceGroup.objects.filter(pk=instance.object_id).exists():
        return
    group = DeviceGroup.objects.get(pk=instance.object_id)
    Device = load_model("config", "Device")
    Check = load_model("check", "Check")
    device_ct = ContentType.objects.get_for_model(Device)
    for device in Device.objects.filter(group_id=group.pk).iterator():
        Check.objects.filter(
            content_type=device_ct,
            object_id=str(device.pk),
            check_type=instance.check_type,
            is_active=True,
        ).update(is_active=False, modified=timezone.now())


def delete_group_checks(instance, **kwargs):
    get_group_checks(instance).delete()
