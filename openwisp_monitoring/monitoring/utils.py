from django.utils.text import slugify

_TIMESERIES_SYNCED = False


def clean_timeseries_data_key(value):
    value = value.replace(".", "_")
    return slugify(value).replace("-", "_")


def sync_timeseries_database(force=False):
    """
    Idempotently ensures time series database structures, index templates,
    and retention policies are synchronized with configuration settings.
    """
    global _TIMESERIES_SYNCED
    if _TIMESERIES_SYNCED and not force:
        return
    from ..db import timeseries_db
    from ..device.utils import (
        manage_default_retention_policy,
        manage_short_retention_policy,
    )

    timeseries_db.create_database()
    manage_default_retention_policy()
    manage_short_retention_policy()
    _TIMESERIES_SYNCED = True
