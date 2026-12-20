# Manually created
import swapper
from django.db import migrations


def backfill_group_metrics(apps, schema_editor):
    from openwisp_monitoring.monitoring.utils import ensure_group_metrics

    DeviceGroup = swapper.load_model("config", "DeviceGroup")
    for group in DeviceGroup.objects.all().iterator():
        ensure_group_metrics(group)


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0014_alertsettings_is_active_overridden"),
        swapper.dependency("config", "DeviceGroup"),
    ]

    operations = [
        migrations.RunPython(
            backfill_group_metrics,
            reverse_code=migrations.RunPython.noop,
        )
    ]
