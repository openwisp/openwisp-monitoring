from django.apps import AppConfig
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.utils.translation import gettext_lazy as _
from swapper import load_model

from openwisp_controller.config.signals import device_group_changed
from openwisp_monitoring.check import checks  # noqa


class CheckConfig(AppConfig):
    name = "openwisp_monitoring.check"
    label = "check"
    verbose_name = _("Network Monitoring Checks")

    def ready(self):
        self._connect_signals()

    def _connect_signals(self):
        from .group import (
            delete_group_checks,
            handle_device_group_changed,
            handle_group_check_deleted,
            handle_group_check_saved,
            invalidate_group_check_cache_before_save,
            reset_group_device_checks,
        )

        Check = load_model("check", "Check")
        Device = load_model("config", "Device")
        DeviceGroup = load_model("config", "DeviceGroup")

        post_save.connect(
            Check.auto_create_check_receiver,
            sender=Device,
            dispatch_uid="auto_create_check",
        )
        post_save.connect(
            handle_group_check_saved,
            sender=Check,
            dispatch_uid="monitoring_group_check_saved",
        )
        post_delete.connect(
            handle_group_check_deleted,
            sender=Check,
            dispatch_uid="monitoring_group_check_deleted",
        )
        pre_save.connect(
            invalidate_group_check_cache_before_save,
            sender=Check,
            dispatch_uid="monitoring_group_check_cache_pre_save",
        )
        pre_delete.connect(
            reset_group_device_checks,
            sender=DeviceGroup,
            dispatch_uid="monitoring_device_group_checks_reset",
        )
        post_delete.connect(
            delete_group_checks,
            sender=DeviceGroup,
            dispatch_uid="monitoring_device_group_deleted",
        )
        device_group_changed.connect(
            handle_device_group_changed,
            sender=Device,
            dispatch_uid="monitoring_device_group_changed",
        )
