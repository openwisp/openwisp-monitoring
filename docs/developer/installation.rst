Developer Installation Instructions
===================================

.. include:: ../partials/developer-docs.rst

The following diagram illustrates the role of the Monitoring module within
the OpenWISP architecture.

.. figure:: ../images/architecture-v2-openwisp-monitoring.png
    :target: ../../_images/architecture-v2-openwisp-monitoring.png
    :align: center
    :alt: OpenWISP Architecture: Monitoring module

    **OpenWISP Architecture: highlighted monitoring module**

.. important::

    For an enhanced viewing experience, open the image above in a new
    browser tab.

    Refer to :doc:`/general/architecture` for more information.

.. contents:: **Table of contents**:
    :depth: 2
    :local:

Dependencies
------------

- Python >= 3.11
- InfluxDB 1.x, InfluxDB 2.x, or Elasticsearch 9.x
- fping
- OpenSSL

Installing for Development
--------------------------

Install the system dependencies:

Install system packages:

.. code-block:: shell

    sudo apt update
    sudo apt install -y sqlite3 libsqlite3-dev openssl libssl-dev
    sudo apt install -y gdal-bin libproj-dev libgeos-dev libspatialite-dev libsqlite3-mod-spatialite
    sudo apt install -y fping
    # For running E2E Selenium tests (Firefox is the default browser)
    sudo apt install firefox chromium

Fork the `openwisp-monitoring repository
<https://github.com/openwisp/openwisp-monitoring>`_ on GitHub, then clone
your fork. Replace ``YOUR_GITHUB_USERNAME`` with your GitHub username:

.. code-block:: shell

    git clone git@github.com:YOUR_GITHUB_USERNAME/openwisp-monitoring.git

Navigate into the cloned repository:

.. code-block:: shell

    cd openwisp-monitoring/

Start Redis and InfluxDB using Docker:

.. code-block:: shell

    docker compose up -d redis influxdb

If you want to use InfluxDB 2.x instead, start ``influxdb2``:

.. code-block:: shell

    docker compose up -d redis influxdb2

If you want to test InfluxDB 2.x with UDP writes, start ``telegraf`` as
well:

.. code-block:: shell

    docker compose stop influxdb
    docker compose up -d redis influxdb2 telegraf

Setup and activate a virtual-environment. (we'll be using `virtualenv
<https://pypi.org/project/virtualenv/>`_)

If you want to use Elasticsearch 9.x instead, start ``elasticsearch``:

.. code-block:: shell

    docker compose up -d redis elasticsearch

.. code-block:: shell

    python -m virtualenv env
    source env/bin/activate

Make sure that you are using pip version 20.2.4 before moving to the next
step:

.. code-block:: shell

    pip install -U pip wheel setuptools

Install development dependencies:

.. code-block:: shell

    pip install -e .
    pip install -r requirements-test.txt
    npm install -g prettier

If you are using InfluxDB 2.0, export the following environment variable
before running migrations, celery, or the development server:

.. code-block:: shell

    export TIMESERIES_BACKEND=influxdb2

If you are using the ``influxdb2`` and ``redis`` containers provided in
this repository's ``docker-compose.yml``, no additional variables are
needed because the default values in ``tests/openwisp2/settings.py``
already match that setup.

If you are not using the provided containers, or if you changed ports or
credentials, you can override the defaults with:

.. code-block:: shell

    # Optional overrides for non-default setups
    export INFLUXDB2_URL=http://localhost:8087
    export INFLUXDB2_ORG=openwisp
    export INFLUXDB2_TOKEN=openwisp-token
    export INFLUXDB2_BUCKET=openwisp2
    export REDIS_HOST=localhost

When overriding ``INFLUXDB2_BUCKET``, set ``TIMESERIES_DB`` to the same
value before starting the Docker Compose stack; the Telegraf configuration
uses ``TIMESERIES_DB`` to select its bucket.

If you are using Elasticsearch 9.x, the only required environment variable
for local development is:

.. code-block:: shell

    export TIMESERIES_BACKEND=elasticsearch

If you are using the ``elasticsearch`` and ``redis`` containers provided
in this repository's ``docker-compose.yml``, no additional variables are
needed because the default values in ``tests/openwisp2/settings.py``
already match that setup.

Optional Elasticsearch connection overrides are:

.. code-block:: shell

    # Defaults to TIMESERIES_DB, or openwisp2
    export ELASTICSEARCH_NAME=openwisp2

    # Defaults to localhost and 9200
    export ELASTICSEARCH_HOST=localhost
    export ELASTICSEARCH_PORT=9200

    # Defaults to http://<ELASTICSEARCH_HOST>:<ELASTICSEARCH_PORT>
    export ELASTICSEARCH_URL=http://localhost:9200

If ``ELASTICSEARCH_CLOUD_ID`` is set, it is used instead of
``ELASTICSEARCH_URL`` or ``ELASTICSEARCH_HOST``/``ELASTICSEARCH_PORT``:

.. code-block:: shell

    export ELASTICSEARCH_CLOUD_ID=<cloud-id>

Advanced authentication and TLS settings are unset by default. If your
cluster requires authentication, use one of these methods:

.. code-block:: shell

    # API key authentication
    export ELASTICSEARCH_API_KEY=<api-key>

    # Bearer token authentication
    export ELASTICSEARCH_BEARER_AUTH=<bearer-token>

    # Username and password authentication
    export ELASTICSEARCH_USER=elastic
    export ELASTICSEARCH_PASSWORD=<password>

``ELASTICSEARCH_USER`` and ``ELASTICSEARCH_PASSWORD`` must be configured
together.

When multiple authentication methods are configured, the backend uses them
in this order: ``ELASTICSEARCH_API_KEY``, ``ELASTICSEARCH_BEARER_AUTH``,
then ``ELASTICSEARCH_USER``/``ELASTICSEARCH_PASSWORD``.

For self-managed TLS-enabled clusters, configure an HTTPS endpoint and the
required certificate options:

.. code-block:: shell

    export ELASTICSEARCH_URL=https://<host>:<port>
    export ELASTICSEARCH_CA_CERTS=/path/to/http_ca.crt
    export ELASTICSEARCH_SSL_ASSERT_FINGERPRINT=<fingerprint>
    export ELASTICSEARCH_VERIFY_CERTS=true

``ELASTICSEARCH_VERIFY_CERTS`` is passed to the Elasticsearch client only
when explicitly set; otherwise the client default is used. Elastic Cloud
deployments can use ``ELASTICSEARCH_CLOUD_ID`` instead of configuring the
URL.

Elasticsearch index templates, refresh behavior, retry policy, and
lifecycle settings are managed by the backend.

Elasticsearch uses HTTP/TCP only, so no UDP or Telegraf service is needed.

Install WebDriver for Chromium for your browser version from
https://chromedriver.chromium.org/home and extract ``chromedriver`` to one
of directories from your ``$PATH`` (example: ``~/.local/bin/``).

Create database:

.. code-block:: shell

    cd tests/
    ./manage.py migrate
    ./manage.py createsuperuser

Run celery and celery-beat with the following commands (separate terminal
windows are needed):

.. code-block:: shell

    cd tests/
    celery -A openwisp2 worker -l info
    celery -A openwisp2 beat -l info

Launch development server:

.. code-block:: shell

    ./manage.py runserver 0.0.0.0:8000

You can access the admin interface at ``http://127.0.0.1:8000/admin/``.

From the repository root, run tests with (make sure you have the
:ref:`selenium dependencies <selenium_dependencies>` installed locally
first):

.. code-block:: shell

    ./runtests  # default: runs tests with InfluxDB 1.x over HTTP
    TIMESERIES_UDP=1 ./runtests  # InfluxDB 1.x over UDP
    TIMESERIES_BACKEND=influxdb2 ./runtests  # InfluxDB 2.x over HTTP
    TIMESERIES_BACKEND=influxdb2 TIMESERIES_UDP=1 ./runtests  # InfluxDB 2.x over UDP (via Telegraf)
    TIMESERIES_BACKEND=elasticsearch ./runtests  # Elasticsearch over HTTP

These examples assume ``TIMESERIES_BACKEND`` and ``TIMESERIES_UDP`` are
not already exported in your shell; unset them first if needed.

The ``./runtests`` script is the main test entry point. By default it runs
the InfluxDB test flow. Set ``TIMESERIES_BACKEND=influxdb2`` or
``TIMESERIES_BACKEND=elasticsearch`` to run the corresponding backend test
flow instead. Set ``TIMESERIES_UDP=1`` to run the UDP flow for an InfluxDB
backend. When using ``TIMESERIES_BACKEND=influxdb2 TIMESERIES_UDP=1``,
Telegraf must be running because InfluxDB 2.x does not support UDP
natively. Using ``--parallel`` is not supported in this module.

For focused tests, pass a dotted path, for example ``./runtests
openwisp_monitoring.check.tests.test_models``. Run sample app tests
separately because they use different models.

Run quality assurance tests with:

.. code-block:: shell

    ./run-qa-checks

Alternative Sources
-------------------

PyPI
~~~~

To install the latest Pypi:

.. code-block:: shell

    pip install openwisp-monitoring

Github
~~~~~~

To install the latest development version tarball via HTTPs:

.. code-block:: shell

    pip install https://github.com/openwisp/openwisp-monitoring/tarball/master

Alternatively you can install the latest development version from Git:

.. code-block:: shell

    pip install -e git+https://github.com/openwisp/openwisp-monitoring#egg=openwisp_monitoring

Install and Run on Docker
-------------------------

.. warning::

    This Docker image is for development purposes only.

    For the official OpenWISP Docker images, see: :doc:`/docker/index`.

Build from the Dockerfile:

.. code-block:: shell

    docker compose build

Run the docker container:

.. code-block:: shell

    docker compose up monitoring

By default, the Docker setup uses InfluxDB 1.8. To use another supported
backend instead, run one of the following:

.. code-block:: shell

    TIMESERIES_BACKEND=influxdb2 docker compose up monitoring
    TIMESERIES_BACKEND=elasticsearch docker compose up monitoring
