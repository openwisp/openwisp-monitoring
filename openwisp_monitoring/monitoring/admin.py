from django.contrib import admin
from django.forms import ModelForm
from django.utils.translation import gettext_lazy as _
from reversion.admin import VersionAdmin
from swapper import load_model

from openwisp_utils.admin import TimeReadonlyAdminMixin

from ..utils import get_device_group_content_type

Chart = load_model("monitoring", "Chart")
Metric = load_model("monitoring", "Metric")
AlertSettings = load_model("monitoring", "AlertSettings")
Device = load_model("config", "Device")
Organization = load_model("openwisp_users", "Organization")


class AlertSettingsForm(ModelForm):
    def __init__(self, *args, **kwargs):
        instance = kwargs.get("instance")
        self._original_is_active = None
        self._original_is_active_overridden = None
        if instance:
            self._original_is_active = instance.is_active
            self._original_is_active_overridden = instance.is_active_overridden
            kwargs["initial"] = {
                "custom_tolerance": instance.tolerance,
                "custom_threshold": instance.threshold,
                "custom_operator": instance.operator,
            }
            if (
                instance.metric_id
                and not instance._default_is_active
                and not instance.is_active
            ):
                kwargs["initial"]["is_active"] = instance.effective_is_active
        super().__init__(*args, **kwargs)

    def save(self, commit=True):
        instance = super().save(commit=False)
        if "is_active" in self.changed_data:
            instance.is_active_overridden = True
        elif self._original_is_active is not None:
            instance.is_active = self._original_is_active
            instance.is_active_overridden = self._original_is_active_overridden
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class AlertSettingsInline(TimeReadonlyAdminMixin, admin.StackedInline):
    model = AlertSettings
    form = AlertSettingsForm
    extra = 0


class ChartInline(admin.StackedInline):
    model = Chart
    extra = 0
    template = "admin/chart_inline.html"
    exclude = ["created", "modified"]


@admin.register(Metric)
class MetricAdmin(TimeReadonlyAdminMixin, VersionAdmin):
    list_display = ["__str__", "created", "modified"]
    readonly_fields = ["is_healthy"]
    search_fields = ["name"]
    save_on_top = True
    inlines = [ChartInline, AlertSettingsInline]
    fieldsets = [
        (None, {"fields": ("name", "content_type", "object_id", "configuration")}),
        (
            _("Advanced options"),
            {"classes": ("collapse",), "fields": ("key", "field_name")},
        ),
    ]

    class Media:
        css = {"all": ("monitoring/css/monitoring.css", "monitoring/css/chart.css")}
        js = ("monitoring/js/lib/plotly-cartesian.min.js", "monitoring/js/chart.js")

    def reversion_register(self, model, **options):
        if model == Metric:
            options["follow"] = (
                *(options["follow"]),
                "content_object",
                "chart_set",
            )
        if model == AlertSettings:
            options["follow"] = (
                *(options["follow"]),
                "metric",
            )
        if model == Chart:
            options["follow"] = (*options["follow"], "metric")
        return super().reversion_register(model, **options)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .exclude(content_type=get_device_group_content_type())
        )
