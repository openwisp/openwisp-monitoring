from django.db import migrations

from . import backfill_group_metrics, device_group_dependency


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0014_alertsettings_is_active_overridden"),
        device_group_dependency(),
    ]

    operations = [
        migrations.RunPython(
            backfill_group_metrics,
            reverse_code=migrations.RunPython.noop,
        )
    ]
