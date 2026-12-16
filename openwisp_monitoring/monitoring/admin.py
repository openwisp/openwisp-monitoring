from django.contrib import admin
from django.contrib.admin.utils import quote, unquote
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import router, transaction
from django.forms import ModelForm
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from reversion import add_to_revision, set_comment
from reversion.admin import VersionAdmin
from swapper import load_model

from openwisp_users.multitenancy import MultitenantAdminMixin
from openwisp_utils.admin import TimeReadonlyAdminMixin

from ..admin import (
    DisabledOrgReadOnlyInlineMixin,
    DisabledOrgReadOnlyMixin,
    MonitoringBlockedObjectFormMixin,
)
from ..utils import is_monitoring_blocked

Chart = load_model("monitoring", "Chart")
Metric = load_model("monitoring", "Metric")
AlertSettings = load_model("monitoring", "AlertSettings")
Device = load_model("config", "Device")
Organization = load_model("openwisp_users", "Organization")


class AlertSettingsForm(ModelForm):
    def __init__(self, *args, **kwargs):
        instance = kwargs.get("instance")
        if instance:
            kwargs["initial"] = {
                "custom_tolerance": instance.tolerance,
                "custom_threshold": instance.threshold,
                "custom_operator": instance.operator,
            }
        super().__init__(*args, **kwargs)


class MetricForm(MonitoringBlockedObjectFormMixin, ModelForm):
    pass


class MetricRelatedDeleteInline:
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and is_monitoring_blocked(obj.content_object):
            if self.has_delete_permission(request, obj):
                return (*fields, "delete_related")
        return fields

    @admin.display(description=_("Delete"))
    def delete_related(self, obj):
        metric = obj.metric
        url = reverse(
            f"admin:{Metric._meta.app_label}_{Metric._meta.model_name}_delete_related",
            args=[
                metric.content_type_id,
                quote(metric.object_id),
                quote(str(metric.pk)),
                self.delete_related_kind,
                quote(str(obj.pk)),
            ],
        )
        return format_html('<a href="{}">{}</a>', url, _("Delete"))


class AlertSettingsInline(
    MetricRelatedDeleteInline,
    DisabledOrgReadOnlyInlineMixin,
    TimeReadonlyAdminMixin,
    admin.StackedInline,
):
    model = AlertSettings
    form = AlertSettingsForm
    extra = 0
    delete_related_kind = "alertsettings"


class ChartInline(
    MetricRelatedDeleteInline, DisabledOrgReadOnlyInlineMixin, admin.StackedInline
):
    model = Chart
    extra = 0
    template = "admin/chart_inline.html"
    exclude = ["created", "modified"]
    delete_related_kind = "chart"


@admin.register(Metric)
class MetricAdmin(DisabledOrgReadOnlyMixin, TimeReadonlyAdminMixin, VersionAdmin):
    form = MetricForm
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

    def get_urls(self):
        urls = super().get_urls()
        delete_url = path(
            "target/<int:content_type_id>/<str:target_id>/"
            "<str:metric_id>/delete-<str:kind>/<str:related_id>/",
            self.admin_site.admin_view(self.delete_related_view),
            name=f"{self.opts.app_label}_{self.opts.model_name}_delete_related",
        )
        return [delete_url, *urls]

    def delete_related_view(
        self, request, content_type_id, target_id, metric_id, kind, related_id
    ):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        target_id = unquote(target_id)
        metric_id = unquote(metric_id)
        related_id = unquote(related_id)
        related_model = {"chart": Chart, "alertsettings": AlertSettings}.get(kind)
        if related_model is None or not request.user.has_perm(
            f"{related_model._meta.app_label}.delete_{related_model._meta.model_name}"
        ):
            raise PermissionDenied
        content_type = get_object_or_404(ContentType, pk=content_type_id)
        target_model = content_type.model_class()
        if target_model is None:
            raise Http404
        target_admin = self.admin_site._registry.get(target_model)
        if request.user.is_superuser:
            targets = target_model._default_manager.all()
        else:
            # Only admins with a known organization scope can authorize targets.
            if not isinstance(target_admin, MultitenantAdminMixin) or not (
                hasattr(target_model, "organization")
                or target_admin.multitenant_parent
                or target_model in (get_user_model(), Organization)
            ):
                raise Http404
            targets = target_admin.get_queryset(request)
        try:
            target = get_object_or_404(targets, pk=target_id)
        except (ValueError, ValidationError) as error:
            raise Http404 from error
        if (
            not request.user.is_superuser
            and not target_admin.has_view_or_change_permission(request, target)
        ):
            raise PermissionDenied
        if not is_monitoring_blocked(target):
            raise PermissionDenied
        try:
            metric = get_object_or_404(
                Metric.objects.filter(content_type=content_type, object_id=target_id),
                pk=metric_id,
            )
        except (ValueError, ValidationError) as error:
            raise Http404 from error
        if not self.has_view_permission(request, metric):
            raise PermissionDenied
        inline = next(
            (
                inline
                for inline in self.get_inline_instances(request, metric)
                if inline.model == related_model
            ),
            None,
        )
        if (
            inline is None
            or not inline.can_delete
            or not inline.has_delete_permission(request, metric)
        ):
            raise PermissionDenied
        try:
            related = get_object_or_404(
                related_model.objects.filter(metric=metric), pk=related_id
            )
        except (ValueError, ValidationError) as error:
            raise Http404 from error
        if request.method == "POST":
            # Do not keep a deletion log if a concurrent change prevents deletion.
            with transaction.atomic(using=router.db_for_write(related_model)):
                related = get_object_or_404(
                    related_model.objects.select_for_update().filter(metric=metric),
                    pk=related_id,
                )
                _deleted_objects, _model_count, perms_needed, protected = (
                    self.get_deleted_objects([related], request)
                )
                if perms_needed or protected:
                    raise PermissionDenied
                # Save the metric and its inlines before deleting a child so it
                # remains available in the metric's revision history.
                with self.create_revision(request):
                    add_to_revision(metric)
                    set_comment(_("Deleted %(item)s.") % {"item": related})
                self.log_deletions(request, [related])
                related.delete()
            return redirect(
                f"admin:{self.opts.app_label}_{self.opts.model_name}_change", metric.pk
            )
        deleted_objects, _model_count, perms_needed, protected = (
            self.get_deleted_objects([related], request)
        )
        return TemplateResponse(
            request,
            "admin/monitoring/delete_inline_confirmation.html",
            {
                **self.admin_site.each_context(request),
                "title": _("Confirm deletion"),
                "object": related,
                "deleted_objects": deleted_objects,
                "perms_needed": perms_needed,
                "protected": protected,
                "cancel_url": reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_change",
                    args=[metric.pk],
                ),
            },
        )
