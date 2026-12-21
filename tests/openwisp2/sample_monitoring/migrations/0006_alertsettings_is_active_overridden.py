from django.db import migrations, models

from openwisp_monitoring.monitoring.migrations import preserve_disabled_iperf3_alerts


class Migration(migrations.Migration):
    dependencies = [
        ("sample_monitoring", "0005_replace_jsonfield_with_django_builtin"),
    ]

    operations = [
        migrations.AddField(
            model_name="alertsettings",
            name="is_active_overridden",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(
            preserve_disabled_iperf3_alerts, reverse_code=migrations.RunPython.noop
        ),
    ]
