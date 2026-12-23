Settings
========

.. include:: /partials/settings-note.rst

.. _monitoring_tolerance_interval:

``OPENWISP_MONITORING_TOLERANCE_INTERVAL``
------------------------------------------

============ ==============================
**type**:    ``int``
**default**: ``300`` (5 minutes in seconds)
============ ==============================

This setting defines the **minimum tolerance interval** (in seconds) for
metric threshold violations.

If an ``AlertSetting`` specifies a tolerance lower than this value, it
will be considered as zero. In such cases, OpenWISP will send a
notification immediately when a metric crosses its threshold.

To ensure consistent alerting behavior, this value should match the
``interval`` setting of the the :doc:`OpenWrt Monitoring Agent
</openwrt-monitoring-agent/user/settings>`.

.. _timeseries_database:

``TIMESERIES_DATABASE``
-----------------------

============ =========
**type**:    ``dict``
**default**: see below
============ =========

Example configurations:

Default ``influxdb`` backend configuration:

.. code-block:: python

    TIMESERIES_DATABASE = {
        "BACKEND": "openwisp_monitoring.db.backends.influxdb",
        "USER": "openwisp",
        "PASSWORD": "openwisp",
        "NAME": "openwisp2",
        "HOST": "localhost",
        "PORT": "8086",
        "OPTIONS": {
            "udp_writes": False,
            "udp_port": 8089,
        },
    }

Alternative ``influxdb2`` backend configuration:

.. code-block:: python

    TIMESERIES_DATABASE = {
        "BACKEND": "openwisp_monitoring.db.backends.influxdb2",
        "NAME": "openwisp2",
        "USER": "openwisp",  # InfluxDB organization
        "PASSWORD": "openwisp-token",  # InfluxDB API token
        "URL": "http://localhost:8087",
        "OPTIONS": {
            "udp_writes": False,
            "udp_port": 8089,
        },
    }

.. note::

    InfluxDB 2 can omit historical values from a Flux query when the same
    measurement and field have integer values in one shard and floating
    point values in another. Casting values in the query does not recover
    points omitted by the database. Keep the type of each field consistent
    when writing or importing data. Existing mixed-type history requires a
    data migration to a consistent type for reliable chart results.

Alternative ``elasticsearch`` backend configuration:

.. code-block:: python

    TIMESERIES_DATABASE = {
        "BACKEND": "openwisp_monitoring.db.backends.elasticsearch",
        "NAME": "openwisp2",
        "URL": "https://localhost:9200",
        "API_KEY": "openwisp-api-key",
        "CA_CERTS": "/etc/elasticsearch/certs/http_ca.crt",
        "OPTIONS": {
            "refresh": "wait_for",
            "read_size": 10000,
            "terms_size": 1000,
        },
    }

The following table describes the keys available in the
``TIMESERIES_DATABASE`` setting:

============ =============================================================
**Key**      ``Description``
``BACKEND``  The Python path of the timeseries backend to use, as shown in
             the examples above
``USER``     Username or organization, depending on the selected backend
``PASSWORD`` Password or API token, depending on the selected backend
``NAME``     Name of the timeseries database
``URL``      Connection URL supported by the ``influxdb2`` and
             ``elasticsearch`` backends; required when ``HOST`` and
             ``PORT`` are not configured, except that Elasticsearch can
             use ``CLOUD_ID`` instead of ``URL``, ``HOST`` and ``PORT``
``HOST``     IP address/hostname of machine where the timeseries database
             is running
``PORT``     Port for connecting to the timeseries database
``OPTIONS``  These settings depend on the timeseries backend. Refer to
             :ref:`timeseries_backend_options` for available options
============ =============================================================

The ``elasticsearch`` backend uses ``URL``, or ``HOST`` and ``PORT``, to
connect to the cluster, and ``NAME`` as the name of the data streams
created by OpenWISP. It also supports the following additional keys:

========================== ==============================================
**Key**                    ``Description``
``CLOUD_ID``               Elastic Cloud identifier, used instead of
                           ``URL`` or ``HOST`` and ``PORT``
``API_KEY``                Elasticsearch API key
``BEARER_AUTH``            Elasticsearch bearer token
``CA_CERTS``               Path to the CA certificate used to verify the
                           TLS certificate of Elasticsearch
``SSL_ASSERT_FINGERPRINT`` SHA-256 fingerprint of the TLS certificate of
                           Elasticsearch, which can be used instead of
                           ``CA_CERTS``
``VERIFY_CERTS``           Boolean, passed to the Elasticsearch client
                           only when configured, otherwise the default of
                           the client is used
========================== ==============================================

``API_KEY``, ``BEARER_AUTH``, and ``USER`` with ``PASSWORD`` are
alternative authentication methods, which are used in this order when more
than one is configured. ``USER`` and ``PASSWORD`` must be configured
together.

.. important::

    Use an ``https://`` URL whenever Elasticsearch credentials are
    configured: API keys, bearer tokens, and passwords sent over
    ``http://`` can be read by anyone with access to the network. The
    backend logs a warning when credentials are configured on an
    ``http://`` URL.

.. _timeseries_backend_options:

Timeseries Database Options
~~~~~~~~~~~~~~~~~~~~~~~~~~~

============== ===========================================================
``udp_writes`` Whether to use UDP for writing data to the timeseries
               database. The ``influxdb2`` backend requires Telegraf as a
               UDP listener because InfluxDB 2.x does not support UDP
               natively
``udp_host``   Optional Telegraf UDP listener hostname. Available only for
               the ``influxdb2`` backend. Defaults to ``HOST`` when
               configured, otherwise ``localhost``
``udp_port``   Timeseries database port for writing data using UDP on the
               ``influxdb`` backend, or Telegraf listener port for the
               ``influxdb2`` backend
``refresh``    Refresh policy applied to writes and deletions. Available
               only for the ``elasticsearch`` backend. Defaults to
               ``wait_for``, which keeps alert tolerance queries
               consistent by waiting until new points are searchable.
               Overriding it can improve write throughput, but may delay
               or miss alert transitions
``read_size``  Number of documents read from Elasticsearch in a single
               request. Available only for the ``elasticsearch`` backend.
               Defaults to ``10000``
``terms_size`` Maximum number of groups returned by charts which group
               data by tag. Available only for the ``elasticsearch``
               backend. Defaults to ``1000``
============== ===========================================================

The ``influxdb2`` backend supports UDP writes only through Telegraf.
OpenWISP sends Influx line protocol to Telegraf over UDP, then Telegraf
forwards the data to InfluxDB 2.x over HTTP.

.. important::

    UDP packets can have a maximum size of 64KB. When using UDP writes, if
    the size of the data exceeds 64KB, TCP mode will be used instead.

.. note::

    If you want to use the ``influxdb`` backend with UDP writes enabled,
    then you need to enable two different ports for UDP (each for a
    different retention policy) in your InfluxDB configuration. The UDP
    configuration section of your InfluxDB should look similar to the
    following:

    .. code-block:: text

        # For writing data with the "default" retention policy
        [[udp]]
        enabled = true
        bind-address = "127.0.0.1:8089"
        database = "openwisp2"

        # For writing data with the "short" retention policy
        [[udp]]
        enabled = true
        bind-address = "127.0.0.1:8090"
        database = "openwisp2"
        retention-policy = 'short'

    If you are using :doc:`ansible-openwisp2 </ansible/index>` for
    deploying OpenWISP, you can set the ``influxdb_udp_mode`` ansible
    variable to ``true`` in your playbook, this will make the ansible role
    automatically configure the InfluxDB UDP listeners. You can refer to
    the `ansible-ow-influxdb's
    <https://github.com/openwisp/ansible-ow-influxdb#role-variables>`_ (a
    dependency of ansible-openwisp2) documentation to learn more.

    If you want to use the ``influxdb2`` backend with UDP writes enabled,
    then you need a Telegraf UDP listener. The UDP listener on
    ``udp_port`` writes to the main InfluxDB 2.x bucket, while the next
    UDP port writes to the bucket mapped to the ``short`` retention
    policy. The Telegraf configuration should look similar to the
    following:

    .. code-block:: toml

        [agent]
          # Disable Telegraf's automatic hostname tag. If enabled on an
          # existing OpenWISP bucket, it creates different series from the
          # historical data, making charts look empty as if the timeseries
          # database had been reset.
          omit_hostname = true

        [[inputs.socket_listener]]
          service_address = "udp://:8089"
          data_format = "influx"
          [inputs.socket_listener.tags]
            bucket = "openwisp2"

        [[inputs.socket_listener]]
          service_address = "udp://:8090"
          data_format = "influx"
          [inputs.socket_listener.tags]
            bucket = "openwisp2_short"

        [[outputs.influxdb_v2]]
          urls = ["http://influxdb2:8086"]
          token = "openwisp-token"
          organization = "openwisp"
          bucket = "openwisp2"
          bucket_tag = "bucket"
          exclude_bucket_tag = true

The ``elasticsearch`` backend writes over HTTP only and does not support
UDP writes. It also accepts the ``http_compress``, ``max_retries``,
``request_timeout``, and ``retry_on_timeout`` options, which are passed to
the Elasticsearch client unchanged: when these are not configured, the
defaults of the client are used.

.. _openwisp_monitoring_default_retention_policy:

``OPENWISP_MONITORING_DEFAULT_RETENTION_POLICY``
------------------------------------------------

============ ========================
**type**:    ``str``
**default**: ``26280h0m0s`` (3 years)
============ ========================

The default retention policy that applies to the timeseries data.

.. _openwisp_monitoring_short_retention_policy:

``OPENWISP_MONITORING_SHORT_RETENTION_POLICY``
----------------------------------------------

============ ===========
**type**:    ``str``
**default**: ``24h0m0s``
============ ===========

The default retention policy used to store raw device data.

This data is only used to assess the recent status of devices, keeping it
for a long time would not add much benefit and would cost a lot more in
terms of disk space.

.. _openwisp_monitoring_management_ip_only:

``OPENWISP_MONITORING_MANAGEMENT_IP_ONLY``
------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

By default, only the management IP will be used to perform active checks
to the devices.

If the devices are connecting to your OpenWISP instance using a shared
layer2 network, hence the OpenWSP server can reach the devices using the
``last_ip`` field, you can set this to ``False``.

.. note::

    If this setting is not configured, it will fallback to the value of
    :ref:`OPENWISP_CONTROLLER_MANAGEMENT_IP_ONLY setting
    <openwisp_controller_management_ip_only>`. If
    ``OPENWISP_CONTROLLER_MANAGEMENT_IP_ONLY`` also not configured, then
    it will fallback to ``True``.

.. _openwisp_monitoring_device_recovery_detection:

``OPENWISP_MONITORING_DEVICE_RECOVERY_DETECTION``
-------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

When device recovery detection is enabled, recoveries are discovered as
soon as a device contacts the openwisp system again (e.g.: to get the
configuration checksum or to send monitoring metrics).

This feature is enabled by default.

If you use OpenVPN as the management VPN, you may want to check out a
similar integration built in **openwisp-network-topology**: when the
status of an OpenVPN link changes (detected by monitoring the status
information of OpenVPN), the network topology module will trigger the
monitoring checks. For more information see: :doc:`Network Topology Device
Integration </network-topology/user/integrations>`.

.. _openwisp_monitoring_mac_vendor_detection:

``OPENWISP_MONITORING_MAC_VENDOR_DETECTION``
--------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Indicates whether mac addresses will be complemented with hardware vendor
information by performing lookups on the OUI (Organization Unique
Identifier) table.

This feature is enabled by default.

.. _openwisp_monitoring_write_retry_options:

``OPENWISP_MONITORING_WRITE_RETRY_OPTIONS``
-------------------------------------------

============ =========
**type**:    ``dict``
**default**: see below
============ =========

.. code-block:: python

    # default value of OPENWISP_MONITORING_RETRY_OPTIONS:

    dict(
        max_retries=None,
        retry_backoff=True,
        retry_backoff_max=600,
        retry_jitter=True,
    )

Retry settings for recoverable failures during metric writes.

By default if a metric write fails (e.g.: due to excessive load on
timeseries database at that moment) then the operation will be retried
indefinitely with an exponential random backoff and a maximum delay of 10
minutes.

This feature makes the monitoring system resilient to temporary outages
and helps to prevent data loss.

For more information regarding these settings, consult the `celery
documentation regarding automatic retries for known errors
<https://docs.celeryproject.org/en/stable/userguide/tasks.html#automatic-retry-for-known-exceptions>`_.

.. note::

    The retry mechanism does not work when using ``UDP`` for writing data
    to the timeseries database on the ``influxdb`` or ``influxdb2``
    backend. This is due to the nature of the ``UDP`` protocol, which does
    not acknowledge receipt of data packets.

.. _openwisp_monitoring_timeseries_retry_options:

``OPENWISP_MONITORING_TIMESERIES_RETRY_OPTIONS``
------------------------------------------------

============ =========
**type**:    ``dict``
**default**: see below
============ =========

.. code-block:: python

    # default value of OPENWISP_MONITORING_RETRY_OPTIONS:

    dict(max_retries=6, delay=2)

On busy systems, communication with the timeseries DB can occasionally
fail. The timeseries DB backend will retry on any exception according to
these settings. The delay kicks in only after the third consecutive
attempt.

This setting shall not be confused with
``OPENWISP_MONITORING_WRITE_RETRY_OPTIONS``, which is used to configure
the infinite retrying of the celery task which writes metric data to the
timeseries DB, while ``OPENWISP_MONITORING_TIMESERIES_RETRY_OPTIONS``
deals with any other read/write operation on the timeseries DB which may
fail.

However these retries are not handled by celery but are simple python
loops, which will eventually give up if a problem persists.

.. _openwisp_monitoring_timeseries_retry_delay:

``OPENWISP_MONITORING_TIMESERIES_RETRY_DELAY``
----------------------------------------------

============ =======
**type**:    ``int``
**default**: ``2``
============ =======

This settings allow you to configure the retry delay time (in seconds)
after 3 failed attempt in timeseries database.

This retry setting is used in retry mechanism to make the requests to the
timeseries database resilient.

This setting is independent of celery retry settings.

.. _openwisp_monitoring_dashboard_map:

``OPENWISP_MONITORING_DASHBOARD_MAP``
-------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Whether the :ref:`geographic map in the dashboard
<openwisp_monitoring_geographic_map>` is enabled or not.

Set it to ``False`` if you do not use the geographic features of OpenWISP.

This feature also depends on the ``OPENWISP_ADMIN_DASHBOARD_ENABLED``
setting from :ref:`openwisp-utils <utils_admin_dashboard_enabled>` being
set to ``True``, which is the default.

.. _openwisp_monitoring_dashboard_traffic_chart:

``OPENWISP_MONITORING_DASHBOARD_TRAFFIC_CHART``
-----------------------------------------------

============ ==========================================
**type**:    ``dict``
**default**: ``{'__all__': ['wan', 'eth1', 'eth0.2']}``
============ ==========================================

This settings allows to configure the interfaces which should be included
in the **General Traffic** chart in the admin dashboard.

This setting should be defined in the following format:

.. code-block:: python

    OPENWISP_MONITORING_DASHBOARD_TRAFFIC_CHART = {
        "<organization-uuid>": ["<list-of-interfaces>"]
    }

E.g., if you want the **General Traffic** chart to show data from two
interfaces for an organization, you need to configure this setting as
follows:

.. code-block:: python

    OPENWISP_MONITORING_DASHBOARD_TRAFFIC_CHART = {
        # organization uuid
        "f9601bbd-b6d5-4704-85e3-5851894437bf": ["eth1", "eth2"]
    }

.. note::

    The value of ``__all__`` key is used if an organization does not have
    list of interfaces defined in
    ``OPENWISP_MONITORING_DASHBOARD_TRAFFIC_CHART``.

.. note::

    If a user can manage more than one organization (e.g. superusers),
    then the **General Traffic** chart will always show data from
    interfaces defined in the ``__all__`` dictionary key.

.. _openwisp_monitoring_metrics:

``OPENWISP_MONITORING_METRICS``
-------------------------------

============ ========
**type**:    ``dict``
**default**: ``{}``
============ ========

This setting allows to define additional metric configuration or to
override the default metric configuration defined in
``openwisp_monitoring.monitoring.configuration.DEFAULT_METRICS``.

For example, if you want to change only the **field_name** of ``clients``
metric to ``wifi_clients`` you can use:

.. code-block:: python

    from django.utils.translation import gettext_lazy as _

    OPENWISP_MONITORING_METRICS = {
        "clients": {
            "label": _("WiFi clients"),
            "field_name": "wifi_clients",
        },
    }

For example, if you want to change only the default alert settings of
``memory`` metric you can use:

.. code-block:: python

    OPENWISP_MONITORING_METRICS = {
        "memory": {"alert_settings": {"threshold": 75, "tolerance": 10}},
    }

For example, if you want to change only the notification of
``config_applied`` metric you can use:

.. code-block:: python

    from django.utils.translation import gettext_lazy as _

    OPENWISP_MONITORING_METRICS = {
        "config_applied": {
            "notification": {
                "problem": {
                    "verbose_name": "Configuration PROBLEM",
                    "verb": _("has not been applied"),
                    "email_subject": _(
                        "[{site.name}] PROBLEM: {notification.target} configuration "
                        "status issue"
                    ),
                    "message": _(
                        "The configuration for device [{notification.target}]"
                        "({notification.target_link}) {notification.verb} in a timely manner."
                    ),
                },
                "recovery": {
                    "verbose_name": "Configuration RECOVERY",
                    "verb": _("configuration has been applied again"),
                    "email_subject": _(
                        "[{site.name}] RECOVERY: {notification.target} {notification.verb} "
                        "successfully"
                    ),
                    "message": _(
                        "The device [{notification.target}]({notification.target_link}) "
                        "{notification.verb} successfully."
                    ),
                },
            },
        },
    }

Or if you want to define a new metric configuration, which you can then
call in your custom code (e.g.: a custom check class), you can do so as
follows:

.. code-block:: python

    from django.utils.translation import gettext_lazy as _

    OPENWISP_MONITORING_METRICS = {
        "top_fields_mean": {
            "name": "Top Fields Mean",
            "key": "{key}",
            "field_name": "{field_name}",
            "label": "_(Top fields mean)",
            "related_fields": ["field1", "field2", "field3"],
        },
    }

.. _openwisp_monitoring_charts:

``OPENWISP_MONITORING_CHARTS``
------------------------------

============ ========
**type**:    ``dict``
**default**: ``{}``
============ ========

This setting allows to define additional charts or to override the default
chart configuration defined in
``openwisp_monitoring.monitoring.configuration.DEFAULT_CHARTS``.

In the following example, we modify the description of the traffic chart:

.. code-block:: python

    OPENWISP_MONITORING_CHARTS = {
        "traffic": {
            "description": (
                "Network traffic, download and upload, measured on "
                'the interface "{metric.key}", custom message here.'
            ),
        }
    }

Or if you want to define a new chart configuration, which you can then
call in your custom code (e.g.: a custom check class), you can do so as
follows:

.. code-block:: python

    from django.utils.translation import gettext_lazy as _

    OPENWISP_MONITORING_CHARTS = {
        "ram": {
            "type": "line",
            "title": "RAM usage",
            "description": "RAM usage",
            "unit": "bytes",
            "order": 100,
            "query": {
                "influxdb": (
                    "SELECT MEAN(total) AS total, MEAN(free) AS free, "
                    "MEAN(buffered) AS buffered FROM {key} WHERE time >= '{time}' {end_date} AND "
                    "content_type = '{content_type}' AND object_id = '{object_id}' "
                    "GROUP BY time(1d)"
                ),
                "influxdb2": (
                    'import "date"\n{timezone_import}from(bucket: "{bucket}")'
                    " |> range(start: {time_start}{end_range})"
                    ' |> filter(fn: (r) => r._measurement == "{key}")'
                    "{content_type_filter}{object_id_filter}"
                    " |> filter(fn: (r) => r._field =~ /^(total|free|buffered)$/)"
                    ' |> group(columns: ["_field"])'
                    " |> aggregateWindow(every: {window}, fn: mean, "
                    'timeSrc: "_start"{window_timezone})'
                    " |> map(fn: (r) => ({{r with _time: date.truncate("
                    "t: r._time, unit: {window}{window_timezone})}}))"
                ),
                "elasticsearch": {
                    "__openwisp_query_type": "chart",
                    "aggregate": True,
                    "metrics": [
                        {"name": "total", "field": "total", "agg": "avg"},
                        {"name": "free", "field": "free", "agg": "avg"},
                        {"name": "buffered", "field": "buffered", "agg": "avg"},
                    ],
                },
            },
            "summary_query": {
                "influxdb2": (
                    'from(bucket: "{bucket}")'
                    " |> range(start: {time_start}{end_range})"
                    ' |> filter(fn: (r) => r._measurement == "{key}")'
                    "{content_type_filter}{object_id_filter}"
                    " |> filter(fn: (r) => r._field =~ /^(total|free|buffered)$/)"
                    ' |> group(columns: ["_field"]) |> mean()'
                ),
            },
        }
    }

Supply a query for each backend that may be used by your installation.
Charts without a query for the active backend are skipped and a warning is
logged. InfluxDB 2 windowed queries also require a ``summary_query`` for
the full time range.

In case you just want to change the colors used in a chart here's how to
do it:

.. code-block:: python

    OPENWISP_MONITORING_CHARTS = {"traffic": {"colors": ["#000000", "#cccccc", "#111111"]}}

Adaptive Size Charts
~~~~~~~~~~~~~~~~~~~~

.. figure:: https://raw.githubusercontent.com/openwisp/openwisp-monitoring/docs/docs/1.1/adaptive-chart.png
    :target: https://raw.githubusercontent.com/openwisp/openwisp-monitoring/docs/docs/1.1/adaptive-chart.png
    :align: center

When configuring charts, it is possible to flag their unit as
``adaptive_prefix``, this allows to make the charts more readable because
the units are shown in either `KB`, `MB`, `GB` and `TB` depending on the
size of each point, the summary values and Y axis are also resized.

Example taken from the default configuration of the traffic chart:

.. code-block:: python

    OPENWISP_MONITORING_CHARTS = {
        "traffic": {
            # other configurations for this chart
            # traffic measured in 'B' (bytes)
            # unit B, KB, MB, GB, TB
            "unit": "adaptive_prefix+B",
        },
        "bandwidth": {
            # other configurations for this chart
            # adaptive unit for bandwidth related charts
            # bandwidth measured in 'bps'(bits/sec)
            # unit bps, Kbps, Mbps, Gbps, Tbps
            "unit": "adaptive_prefix+bps",
        },
    }

.. _openwisp_monitoring_default_chart_time:

``OPENWISP_MONITORING_DEFAULT_CHART_TIME``
------------------------------------------

=================== ===========================================
**type**:           ``str``
**default**:        ``7d``
**possible values** ``1d``, ``3d``, ``7d``, ``30d`` or ``365d``
=================== ===========================================

Allows to set the default time period of the time series charts.

.. _openwisp_monitoring_auto_clear_management_ip:

``OPENWISP_MONITORING_AUTO_CLEAR_MANAGEMENT_IP``
------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

This setting allows you to automatically clear management_ip of a device
when it goes offline. It is enabled by default.

.. _openwisp_monitoring_api_urlconf:

``OPENWISP_MONITORING_API_URLCONF``
-----------------------------------

============ ==========
**type**:    ``string``
**default**: ``None``
============ ==========

Changes the ``urlconf`` option of django URLs to point the monitoring API
URLs to another installed module, example, ``myapp.urls``. (Useful when
you have a separate API instance.)

.. _openwisp_monitoring_api_baseurl:

``OPENWISP_MONITORING_API_BASEURL``
-----------------------------------

============ ==========
**type**:    ``string``
**default**: ``None``
============ ==========

If you have a separate instance of the OpenWISP Monitoring API on a
different domain, you can use this option to change the base of the URL,
this will enable you to point all the API URLs to your API server's
domain, example: ``https://api.myservice.com``.

.. _openwisp_monitoring_cache_timeout:

``OPENWISP_MONITORING_CACHE_TIMEOUT``
-------------------------------------

============ ===============================
**type**:    ``int``
**default**: ``86400`` (24 hours in seconds)
============ ===============================

This setting allows to configure timeout (in seconds) for monitoring data
cache.

.. _openwisp_monitoring_auto_charts:

``OPENWISP_MONITORING_AUTO_CHARTS``
-----------------------------------

============ ======================================================
**type**:    ``list``
**default**: ``('traffic', 'wifi_clients', 'uptime', 'packet_loss',
             'rtt')``
============ ======================================================

Automatically created charts.

.. _openwisp_monitoring_critical_device_metrics:

``OPENWISP_MONITORING_CRITICAL_DEVICE_METRICS``
-----------------------------------------------

============ ===================================================================================
**type**:    ``list`` of ``dict`` objects
**default**: .. code-block:: python

                 [
                     {
                         "key": "ping",
                         "field_name": "reachable",
                         "check": "openwisp_monitoring.check.classes.Ping",  # optional
                     },
                     {
                         "key": "data_collected",
                         "field_name": "data_collected",
                         "check": "openwisp_monitoring.check.classes.DataCollected",  # optional
                     },
                 ]
============ ===================================================================================

Device metrics that are considered critical.

When all critical metrics have values outside their expected range, the
device's health status changes to ``CRITICAL``.

The ``check`` field is optional for each metric. These checks are executed
when attempting to detect the recovery of a device.

.. _openwisp_monitoring_health_status_labels:

``OPENWISP_MONITORING_HEALTH_STATUS_LABELS``
--------------------------------------------

============ ==========================================================
**type**:    ``dict``
**default**: ``{'unknown': 'unknown', 'ok': 'ok', 'problem': 'problem',
             'critical': 'critical', 'deactivated': 'deactivated'}``
============ ==========================================================

This setting allows to change the health status labels, for example, if we
want to use ``online`` instead of ``ok`` and ``offline`` instead of
``critical``, you can use the following configuration:

.. code-block:: python

    OPENWISP_MONITORING_HEALTH_STATUS_LABELS = {
        "ok": "online",
        "problem": "problem",
        "critical": "offline",
    }

.. _openwisp_monitoring_wifi_sessions_enabled:

``OPENWISP_MONITORING_WIFI_SESSIONS_ENABLED``
---------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Setting this to ``False`` will disable :doc:`wifi-sessions` feature.

.. _openwisp_monitoring_auto_ping:

``OPENWISP_MONITORING_AUTO_PING``
---------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

Whether ping checks are created automatically for devices.

.. _openwisp_monitoring_ping_check_config:

``OPENWISP_MONITORING_PING_CHECK_CONFIG``
-----------------------------------------

============ ========
**type**:    ``dict``
**default**: ``{}``
============ ========

This setting allows to override the default ping check configuration
defined in
``openwisp_monitoring.check.classes.ping.DEFAULT_PING_CHECK_CONFIG``.

For example, if you want to change only the **timeout** of ``ping`` you
can use:

.. code-block:: python

    OPENWISP_MONITORING_PING_CHECK_CONFIG = {
        "timeout": {
            "default": 1000,
        },
    }

If you are overriding the default value for any parameter beyond the
maximum or minimum value defined in
``openwisp_monitoring.check.classes.ping.DEFAULT_PING_CHECK_CONFIG``, you
will also need to override the ``maximum`` or ``minimum`` fields as
following:

.. code-block:: python

    OPENWISP_MONITORING_PING_CHECK_CONFIG = {
        "timeout": {
            "default": 2000,
            "minimum": 1500,
            "maximum": 2500,
        },
    }

.. note::

    Above ``maximum`` and ``minimum`` values are only used for validating
    custom parameters of a ``Check`` object.

.. _openwisp_monitoring_auto_device_config_check:

``OPENWISP_MONITORING_AUTO_DEVICE_CONFIG_CHECK``
------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

This setting allows you to choose whether :ref:`config_applied
<config_applied_check>` checks should be created automatically for newly
registered devices. It's enabled by default.

.. _openwisp_monitoring_config_check_interval:

``OPENWISP_MONITORING_CONFIG_CHECK_INTERVAL``
---------------------------------------------

============ =======
**type**:    ``int``
**default**: ``5``
============ =======

This setting allows you to configure the config check interval used by
:ref:`config_applied <config_applied_check>`. By default it is set to 5
minutes.

.. _openwisp_monitoring_auto_data_collected_check:

``OPENWISP_MONITORING_AUTO_DATA_COLLECTED_CHECK``
-------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

This setting allows you to choose whether :ref:`monitoring data collected
<monitoring_data_collected_check>` checks should be created automatically
for newly registered devices. It's enabled by default.

.. _openwisp_monitoring_data_collected_check_interval:

``OPENWISP_MONITORING_DATA_COLLECTED_CHECK_INTERVAL``
-----------------------------------------------------

============ =======
**type**:    ``int``
**default**: ``60``
============ =======

This setting allows you to configure the data collected check interval
used by :ref:`data collected <monitoring_data_collected_check>`. By
default it is set to 60 minutes.

.. _openwisp_monitoring_auto_wifi_clients_check:

``OPENWISP_MONITORING_AUTO_WIFI_CLIENTS_CHECK``
-----------------------------------------------

============ =========
**type**:    ``bool``
**default**: ``False``
============ =========

This setting allows you to choose whether :ref:`WiFi Clients
<wifi_clients_check>` checks should be created automatically for newly
registered devices. It's disabled by default.

.. _openwisp_monitoring_wifi_clients_check_snooze_schedule:

``OPENWISP_MONITORING_WIFI_CLIENTS_CHECK_SNOOZE_SCHEDULE``
----------------------------------------------------------

============ ========
**type**:    ``list``
**default**: ``[]``
============ ========

This setting allows you to configure date-time ranges when the :ref:`WiFi
Clients <wifi_clients_check>` check should not be executed. The date-time
ranges should be in the format ``(start_datetime, end_datetime)`` where
both date-time are in the format ``MM-DD HH:MM`` (24 hours). Both start
date and end date are inclusive. You can omit the date or time part as
needed.

E.g.:

.. code-block:: python

    OPENWISP_MONITORING_WIFI_CLIENTS_CHECK_SNOOZE_SCHEDULE = [
        # Date ranges spanning across months
        ("12-24", "01-05"),
        # Single-day exclusion
        ("01-26", "01-26"),
        # Daily exclusion between specific times
        ("22:00", "06:00"),
        # Specific date and time range exclusion
        ("08-15 12:00", "08-15 14:00"),
    ]

.. note::

    **Date or Time Omission**:

    - If you omit the date, the time range will be considered for **every
      day**.
    - If you omit the time, the exclusion will apply to the **entire
      day**.

.. _openwisp_monitoring_wifi_clients_max_check_interval:

``OPENWISP_MONITORING_WIFI_CLIENTS_MAX_CHECK_INTERVAL``
-------------------------------------------------------

============ ==================
**type**:    ``int``
**default**: ``5`` (in minutes)
============ ==================

Time period in minutes used by :ref:`WiFi Clients checks
<wifi_clients_check>` to monitor the maximum number of connected clients.

It checks for clients that have connected at least once between the
current time and the specified interval. For example, if the interval is
set to *5 minutes*, OpenWISP will look for clients that connected within
the last 5 minutes.

.. _openwisp_monitoring_wifi_clients_min_check_interval:

``OPENWISP_MONITORING_WIFI_CLIENTS_MIN_CHECK_INTERVAL``
-------------------------------------------------------

============ ============================
**type**:    ``int``
**default**: ``4320`` (3 days in minutes)
============ ============================

Time period in minutes used by :ref:`WiFi Clients checks
<wifi_clients_check>` to monitor the minimum number of connected clients.

It checks for clients that have connected at least once between the
current time and the specified interval. For example, if the interval is
set to *4320 minutes (3 days)*, OpenWISP will look for clients that
connected within the last 3 days.

.. note::

    The default value of this setting is intentionally set higher to avoid
    false alerts that could occur when no devices are connected over
    holidays (e.g., weekends).

.. _openwisp_monitoring_auto_iperf3:

``OPENWISP_MONITORING_AUTO_IPERF3``
-----------------------------------

============ =========
**type**:    ``bool``
**default**: ``False``
============ =========

This setting allows you to choose whether :ref:`iperf3 <iperf3_check>`
checks should be created automatically for newly registered devices. It's
disabled by default.

.. _openwisp_monitoring_iperf3_check_config:

``OPENWISP_MONITORING_IPERF3_CHECK_CONFIG``
-------------------------------------------

============ ========
**type**:    ``dict``
**default**: ``{}``
============ ========

This setting allows to override the default iperf3 check configuration
defined in
``openwisp_monitoring.check.classes.iperf3.DEFAULT_IPERF3_CHECK_CONFIG``.

For example, you can change the values of :ref:`supported iperf3 check
parameters <iperf3_check_parameters>`.

.. code-block:: python

    OPENWISP_MONITORING_IPERF3_CHECK_CONFIG = {
        # 'org_pk' : {'host' : [], 'client_options' : {}}
        "a9734710-db30-46b0-a2fc-01f01046fe4f": {
            # Some public iperf3 servers
            # https://iperf.fr/iperf-servers.php#public-servers
            "host": ["iperf3.openwisp.io", "2001:db8::1", "192.168.5.2"],
            "client_options": {
                "port": 6209,
                # Number of parallel client streams to run
                # note that iperf3 is single threaded
                # so if you are CPU bound this will not
                # yield higher throughput
                "parallel": 5,
                # Set the connect_timeout (in milliseconds) for establishing
                # the initial control connection to the server, the lower the value
                # the faster the down iperf3 server will be detected (ex. 1000 ms (1 sec))
                "connect_timeout": 1000,
                # Window size / socket buffer size
                "window": "300K",
                # Only one reverse condition can be chosen,
                # reverse or bidirectional
                "reverse": True,
                # Only one test end condition can be chosen,
                # time, bytes or blockcount
                "blockcount": "1K",
                "udp": {"bitrate": "50M", "length": "1460K"},
                "tcp": {"bitrate": "20M", "length": "256K"},
            },
        }
    }

``OPENWISP_MONITORING_IPERF3_CHECK_DELETE_RSA_KEY``
---------------------------------------------------

============ ========
**type**:    ``bool``
**default**: ``True``
============ ========

This setting allows you to set whether :ref:`iperf3 check RSA public key
<configure_iperf3_check_auth_parameters>` will be deleted after successful
completion of the check or not.

``OPENWISP_MONITORING_IPERF3_CHECK_LOCK_EXPIRE``
------------------------------------------------

============ =======
**type**:    ``int``
**default**: ``600``
============ =======

This setting allows you to set a cache lock expiration time for the iperf3
check when running on multiple servers. Make sure it is always greater
than the total iperf3 check time, i.e. greater than the TCP + UDP test
time. By default, it is set to **600 seconds (10 mins)**.
