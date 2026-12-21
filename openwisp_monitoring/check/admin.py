from django.contrib import admin
from swapper import load_model

from openwisp_utils.admin import TimeReadonlyAdminMixin

from ..utils import get_device_group_content_type

Check = load_model("check", "Check")


@admin.register(Check)
class CheckAdmin(TimeReadonlyAdminMixin, admin.ModelAdmin):
    list_display = ["__str__", "check_type", "created", "modified"]
    search_fields = ["name", "object_id"]
    # TODO: filters
    save_on_top = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .exclude(content_type=get_device_group_content_type())
        )
