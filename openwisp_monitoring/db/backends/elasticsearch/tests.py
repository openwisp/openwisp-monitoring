"""
Elasticsearch Database Client Tests
"""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, call, patch
from uuid import UUID

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.test import TestCase, TransactionTestCase, tag
from django.urls import reverse
from django.utils.timezone import now
from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig
from elasticsearch import ApiError
from freezegun import freeze_time
from swapper import load_model

from openwisp_monitoring.check import settings as check_settings
from openwisp_monitoring.check.tests import AutoDataCollectedCheck, AutoWifiClientCheck
from openwisp_monitoring.db.backends.elasticsearch.client import (
    DatabaseClient,
    QueryResultSet,
)
from openwisp_monitoring.db.backends.elasticsearch.queries import (
    ElasticsearchQuery,
    chart_query,
)
from openwisp_monitoring.device import tasks as device_tasks
from openwisp_monitoring.device.tests import TestDeviceMonitoringMixin
from openwisp_monitoring.device.utils import (
    DEFAULT_RP,
    SHORT_RP,
    manage_default_retention_policy,
    manage_short_retention_policy,
)
from openwisp_monitoring.monitoring import settings as monitoring_settings
from openwisp_monitoring.monitoring import tasks as monitoring_tasks
from openwisp_monitoring.monitoring.tests import (
    RequireTimeseriesBackendMixin,
    TestMonitoringMixin,
)
from openwisp_monitoring.settings import MONITORING_TIMESERIES_RETRY_OPTIONS
from openwisp_utils.tests import capture_stderr

from ... import timeseries_db
from ...exceptions import TimeseriesWriteException

Chart = load_model("monitoring", "Chart")
Check = load_model("check", "Check")
Device = load_model("config", "Device")
DeviceData = load_model("device_monitoring", "DeviceData")
Metric = load_model("monitoring", "Metric")
Notification = load_model("openwisp_notifications", "Notification")


def _search_response(*documents, aggregations=None):
    return {
        "hits": {
            "total": {"value": len(documents)},
            "hits": [{"_source": document} for document in documents],
        },
        "aggregations": aggregations or {},
    }


def _search_hit(document, sort):
    return {"_source": document, "sort": sort}


def _paginated_search_response(pit_id, *hits):
    return {"pit_id": pit_id, "hits": {"hits": list(hits)}}


def _field_exists_filter(field):
    return {
        "bool": {
            "should": [
                {"exists": {"field": f"indexed_fields.keyword.{field}"}},
                {"exists": {"field": f"indexed_fields.numeric.{field}"}},
                {"exists": {"field": f"indexed_fields.boolean.{field}"}},
                {"term": {"_ignored": f"indexed_fields.keyword.{field}"}},
            ],
            "minimum_should_match": 1,
        }
    }


def _resource_metadata(database="openwisp2"):
    return {
        "description": "OpenWISP Monitoring Elasticsearch data stream data",
        "openwisp_monitoring": {"database": database},
    }


def _api_error(status, body):
    meta = ApiResponseMeta(
        status=status,
        http_version="1.1",
        headers=HttpHeaders(),
        duration=0,
        node=NodeConfig("http", "localhost", 9200),
    )
    return ApiError("Elasticsearch API error", meta=meta, body=body)


@tag("timeseries_client", "elasticsearch")
class TestElasticsearchClient(RequireTimeseriesBackendMixin, TestCase):
    expected_backend = "elasticsearch"
    base_config = {
        "BACKEND": "openwisp_monitoring.db.backends.elasticsearch",
        "NAME": "openwisp2",
        "URL": "http://localhost:9200",
    }

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        assert settings.TIMESERIES_DATABASE["BACKEND"].endswith("elasticsearch")

    def setUp(self):
        super().setUp()
        self.timeseries_db = DatabaseClient().attach_queries(timeseries_db.queries)

    def _mock_db(self):
        mock_db = MagicMock()
        self.timeseries_db.__dict__["db"] = mock_db
        return mock_db

    def test_backend_name(self):
        self.assertEqual(self.timeseries_db.backend_name, "elasticsearch")
        self.assertFalse(self.timeseries_db.use_udp)

    def test_validate_settings_accepts_supported_connection_options(self):
        for config in (
            self.base_config,
            {
                **self.base_config,
                "URL": "",
                "HOST": "localhost",
                "PORT": "9200",
            },
            {**self.base_config, "URL": "", "CLOUD_ID": "cluster:cloud-id"},
        ):
            with self.subTest(config=config):
                self.assertEqual(DatabaseClient.validate_settings(config), config)

    def test_validate_settings_rejects_missing_connection_options(self):
        config = {
            "BACKEND": "openwisp_monitoring.db.backends.elasticsearch",
            "NAME": "openwisp2",
        }
        with self.assertRaisesMessage(
            ImproperlyConfigured,
            'Elasticsearch TIMESERIES_DATABASE must define "CLOUD_ID", "URL", or both "HOST" and "PORT".',
        ):
            DatabaseClient.validate_settings(config)

    def test_validate_settings_rejects_unsafe_data_stream_names(self):
        invalid_names = (
            "",
            "OpenWISP",
            "openwisp*",
            "-openwisp",
            ".",
            "a" * 256,
        )
        for name in invalid_names:
            with self.subTest(name=name), self.assertRaisesMessage(
                ImproperlyConfigured,
                '"NAME" must be a valid Elasticsearch data stream name.',
            ):
                DatabaseClient.validate_settings(
                    {
                        **self.base_config,
                        "NAME": name,
                    }
                )

    def test_validate_settings_rejects_invalid_advanced_options(self):
        invalid_settings = (
            ({"OPTIONS": []}, '"OPTIONS" must be a mapping.'),
            ({"VERIFY_CERTS": "false"}, '"VERIFY_CERTS" must be a boolean.'),
            (
                {"USER": "openwisp"},
                '"USER" and "PASSWORD" must be configured together.',
            ),
            (
                {"PASSWORD": "secret"},
                '"USER" and "PASSWORD" must be configured together.',
            ),
        )
        for invalid_setting, message in invalid_settings:
            with self.subTest(setting=invalid_setting), self.assertRaisesMessage(
                ImproperlyConfigured, message
            ):
                DatabaseClient.validate_settings(
                    {
                        **self.base_config,
                        **invalid_setting,
                    }
                )

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {
            **base_config,
            "API_KEY": "api-key",
            "BEARER_AUTH": "bearer",
            "USER": "openwisp",
            "PASSWORD": "secret",
            "CA_CERTS": "/tmp/ca.pem",
            "SSL_ASSERT_FINGERPRINT": "fingerprint",
            "VERIFY_CERTS": False,
            "OPTIONS": {
                "http_compress": True,
                "request_timeout": 30,
                "max_retries": 2,
                "retry_on_timeout": True,
            },
        },
        clear=True,
    )
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.Elasticsearch")
    def test_client_kwargs_use_api_key_first(self, mock_client):
        client = DatabaseClient()
        client.db
        mock_client.assert_called_once_with(
            hosts=["http://localhost:9200"],
            api_key="api-key",
            ca_certs="/tmp/ca.pem",
            ssl_assert_fingerprint="fingerprint",
            verify_certs=False,
            http_compress=True,
            request_timeout=30,
            max_retries=2,
            retry_on_timeout=True,
        )

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {
            **base_config,
            "BEARER_AUTH": "bearer",
            "USER": "openwisp",
            "PASSWORD": "secret",
        },
        clear=True,
    )
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.Elasticsearch")
    def test_client_kwargs_use_bearer_before_basic_auth(self, mock_client):
        client = DatabaseClient()
        client.db
        mock_client.assert_called_once_with(
            hosts=["http://localhost:9200"],
            bearer_auth="bearer",
        )

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {
            **base_config,
            "URL": "",
            "CLOUD_ID": "cluster:cloud-id",
            "USER": "openwisp",
            "PASSWORD": "secret",
        },
        clear=True,
    )
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.Elasticsearch")
    def test_client_kwargs_support_cloud_id_and_basic_auth(self, mock_client):
        client = DatabaseClient()
        client.db
        mock_client.assert_called_once_with(
            cloud_id="cluster:cloud-id",
            basic_auth=("openwisp", "secret"),
        )

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {
            **base_config,
            "URL": "",
            "HOST": "elasticsearch",
            "PORT": 9201,
        },
        clear=True,
    )
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.Elasticsearch")
    def test_client_kwargs_build_url_from_host_and_port(self, mock_client):
        DatabaseClient().db
        mock_client.assert_called_once_with(hosts=["http://elasticsearch:9201"])

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.Elasticsearch")
    def test_insecure_http_warning_only_with_credentials(self, mock_client):
        cases = (
            ({"API_KEY": "api-key"}, True, "http://localhost:9200"),
            ({"BEARER_AUTH": "bearer"}, True, "http://localhost:9200"),
            ({"USER": "openwisp", "PASSWORD": "secret"}, True, "http://localhost:9200"),
            # loopback is not exempted: credentials over HTTP always warn
            (
                {"URL": "http://127.0.0.1:9200", "API_KEY": "api-key"},
                True,
                "http://127.0.0.1:9200",
            ),
            (
                {"URL": "http://openwisp:secret@es.example.org:9200"},
                True,
                "http://es.example.org:9200",
            ),
            (
                {
                    "URL": "http://openwisp:secret@es.example.org:9200",
                    "API_KEY": "api-key",
                },
                True,
                "http://es.example.org:9200",
            ),
            # unauthenticated HTTP is supported for local development
            ({}, False, None),
            # HTTPS and cloud IDs are secure transports
            (
                {"URL": "https://es.example.org:9200", "API_KEY": "api-key"},
                False,
                None,
            ),
            (
                {"URL": "", "CLOUD_ID": "cluster:cloud-id", "API_KEY": "key"},
                False,
                None,
            ),
        )
        for config, expected, endpoint in cases:
            with self.subTest(config=config):
                with patch.dict(
                    "openwisp_monitoring.db.backends.elasticsearch.client."
                    "TIMESERIES_DB",
                    {**self.base_config, **config},
                    clear=True,
                ):
                    with patch("logging.Logger.warning") as mocked_warning:
                        DatabaseClient().db
                    self.assertEqual(mocked_warning.called, expected)
                    if expected:
                        self.assertIn("insecure HTTP", mocked_warning.call_args.args[0])
                        self.assertEqual(mocked_warning.call_args.args[1], endpoint)
                        self.assertNotIn("secret", mocked_warning.call_args.args[1])

    def test_reset_clears_cached_state(self):
        client = DatabaseClient(db_name="initial-db")
        client.__dict__["db"] = object()
        client.reset(db_name="reset-db")
        self.assertEqual(client.db_name, "reset-db")
        self.assertNotIn("db", client.__dict__)

    def test_reset_and_close_close_cached_client(self):
        for method in ("reset", "close"):
            with self.subTest(method=method):
                client = DatabaseClient(db_name="initial-db")
                mock_client = MagicMock()
                client.__dict__["db"] = mock_client
                getattr(client, method)()
                mock_client.close.assert_called_once_with()
                self.assertNotIn("db", client.__dict__)
        # closing is not attempted when the client was never instantiated
        client = DatabaseClient(db_name="initial-db")
        client.close()
        self.assertNotIn("db", client.__dict__)

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.debug")
    def test_reset_ignores_client_close_errors(self, mocked_debug):
        client = DatabaseClient(db_name="initial-db")
        mock_client = MagicMock()
        mock_client.close.side_effect = RuntimeError("close failed")
        client.__dict__["db"] = mock_client

        client.reset()

        mocked_debug.assert_called_once()
        self.assertNotIn("db", client.__dict__)

    def test_build_index_template_uses_data_stream_settings(self):
        body = self.timeseries_db._build_index_template_body(SHORT_RP)
        self.assertEqual(body["index_patterns"], ["openwisp2-short"])
        template_hash = body["_meta"].pop("openwisp_template_hash")
        self.assertRegex(template_hash, r"^[0-9a-f]{64}$")
        self.assertEqual(body["_meta"], _resource_metadata())
        self.assertEqual(
            self.timeseries_db._build_index_template_body(SHORT_RP)["_meta"][
                "openwisp_template_hash"
            ],
            template_hash,
            "The template hash must be stable across calls",
        )
        self.assertNotEqual(
            self.timeseries_db._build_index_template_body()["_meta"][
                "openwisp_template_hash"
            ],
            template_hash,
            "Different templates must have different hashes",
        )
        settings_body = body["template"]["settings"]
        self.assertEqual(settings_body["index.lifecycle.name"], "openwisp2-short-ilm")
        self.assertNotIn("lifecycle", body["template"])
        self.assertNotIn("index.mode", settings_body)
        self.assertNotIn("index.look_ahead_time", settings_body)
        self.assertNotIn("index.look_back_time", settings_body)
        self.assertNotIn("index.routing_path", settings_body)
        self.assertEqual(
            body["template"]["mappings"]["_source"],
            {"excludes": ["indexed_fields"]},
        )
        self.assertEqual(
            body["template"]["mappings"]["_meta"],
            _resource_metadata(),
        )
        mappings = body["template"]["mappings"]["properties"]
        self.assertEqual(mappings["@timestamp"], {"type": "date_nanos"})
        self.assertEqual(mappings["measurement"], {"type": "keyword"})
        self.assertNotIn("openwisp_series_id", mappings)
        self.assertNotIn("openwisp_doc_count", mappings)
        self.assertEqual(mappings["openwisp_write_sequence"]["type"], "long")
        self.assertEqual(
            mappings["fields"],
            {"type": "object", "enabled": False},
        )
        self.assertEqual(
            mappings["indexed_fields"],
            {"type": "object", "dynamic": True},
        )
        templates = body["template"]["mappings"]["dynamic_templates"]
        self.assertIn(
            {
                "keyword_fields": {
                    "path_match": "indexed_fields.keyword.*",
                    "mapping": {"type": "keyword", "ignore_above": 8192},
                }
            },
            templates,
        )
        self.assertIn(
            {
                "numeric_fields": {
                    "path_match": "indexed_fields.numeric.*",
                    "mapping": {"type": "double"},
                }
            },
            templates,
        )

    def test_build_lifecycle_policy_bounds_rollover_age(self):
        short_policy = self.timeseries_db._build_lifecycle_policy("24h0m0s")
        default_policy = self.timeseries_db._build_lifecycle_policy("26280h0m0s")
        no_retention_policy = self.timeseries_db._build_lifecycle_policy()
        self.assertEqual(short_policy["_meta"], _resource_metadata())
        self.assertEqual(
            short_policy["phases"]["hot"]["actions"]["rollover"]["max_age"],
            "86400s",
        )
        self.assertEqual(
            default_policy["phases"]["hot"]["actions"]["rollover"]["max_age"],
            "2592000s",
        )
        self.assertEqual(
            no_retention_policy["phases"]["hot"]["actions"]["rollover"]["max_age"],
            "2592000s",
        )
        self.assertNotIn("delete", no_retention_policy["phases"])

    def test_elasticsearch_9_api_type_errors_are_not_masked(self):
        mock_db = self._mock_db()
        mock_db.ilm.put_lifecycle.side_effect = TypeError("invalid policy")
        with self.assertRaisesMessage(TypeError, "invalid policy"):
            self.timeseries_db._put_lifecycle_policy("policy", {"phases": {}})
        mock_db.ilm.put_lifecycle.assert_called_once_with(
            name="policy",
            policy={"phases": {}},
        )

        mock_db.indices.put_index_template.side_effect = TypeError(
            "invalid index template"
        )
        with self.assertRaisesMessage(TypeError, "invalid index template"):
            self.timeseries_db._put_index_template()
        self.assertEqual(mock_db.indices.put_index_template.call_count, 1)

    def test_resource_error_classification(self):
        cases = (
            (RuntimeError("failure"), False),
            (_api_error(409, {}), False),
            (_api_error(400, {"error": {"type": "other"}}), False),
            (
                _api_error(
                    400,
                    {"error": {"type": "resource_already_exists_exception"}},
                ),
                True,
            ),
            (
                _api_error(400, {"error": "resource_already_exists_exception"}),
                True,
            ),
        )
        for exception, expected in cases:
            with self.subTest(exception=exception):
                self.assertEqual(
                    self.timeseries_db._is_resource_exists(exception), expected
                )

    def test_resource_lookups_handle_not_found_and_other_errors(self):
        mock_db = self._mock_db()
        cases = (
            (
                "_data_stream_exists",
                mock_db.indices.get_data_stream,
                ("openwisp2",),
                False,
            ),
            ("_get_data_stream_names", mock_db.indices.get_data_stream, (), []),
            ("_get_index_names", mock_db.indices.get, (), []),
            ("_get_index_templates", mock_db.indices.get_index_template, (), {}),
            ("_get_lifecycle_policies", mock_db.ilm.get_lifecycle, (), {}),
        )
        for method_name, api_method, args, expected in cases:
            with self.subTest(method=method_name, error="not_found"):
                api_method.side_effect = _api_error(404, {"error": "missing"})
                self.assertEqual(
                    getattr(self.timeseries_db, method_name)(*args), expected
                )

            with self.subTest(method=method_name, error="unexpected"):
                api_method.side_effect = RuntimeError("lookup failed")
                with self.assertRaisesMessage(RuntimeError, "lookup failed"):
                    getattr(self.timeseries_db, method_name)(*args)
            api_method.side_effect = None

    def test_resource_deletions_handle_not_found_and_other_errors(self):
        mock_db = self._mock_db()
        cases = (
            (
                "_delete_indices",
                "_get_index_names",
                mock_db.indices.delete,
                "openwisp2-index",
            ),
            (
                "_delete_index_templates",
                "_get_index_template_names",
                mock_db.indices.delete_index_template,
                "openwisp2-template",
            ),
            (
                "_delete_lifecycle_policies",
                "_get_lifecycle_policy_names",
                mock_db.ilm.delete_lifecycle,
                "openwisp2-autogen-ilm",
            ),
        )
        for method_name, getter_name, api_method, resource_name in cases:
            setattr(
                self.timeseries_db,
                getter_name,
                MagicMock(return_value=[resource_name]),
            )
            with self.subTest(method=method_name, error="not_found"):
                api_method.side_effect = _api_error(404, {"error": "missing"})
                getattr(self.timeseries_db, method_name)()
            with self.subTest(method=method_name, error="unexpected"):
                api_method.side_effect = RuntimeError("delete failed")
                with self.assertRaisesMessage(RuntimeError, "delete failed"):
                    getattr(self.timeseries_db, method_name)()
            api_method.side_effect = None

    @patch.object(DatabaseClient, "_data_stream_exists", side_effect=[False, True])
    def test_ensure_data_stream_resources_creates_policy_template_and_stream(
        self, mock_exists
    ):
        mock_db = self._mock_db()
        self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "24h0m0s")
        mock_db.ilm.put_lifecycle.assert_called_once()
        policy = mock_db.ilm.put_lifecycle.call_args.kwargs["policy"]
        self.assertEqual(policy["phases"]["delete"]["min_age"], "86400s")
        mock_db.indices.put_index_template.assert_called_once()
        mock_db.indices.create_data_stream.assert_called_once_with(
            name="openwisp2-short"
        )
        self.assertEqual(mock_exists.call_count, 1)

        self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "24h0m0s")
        self.assertEqual(mock_db.ilm.put_lifecycle.call_count, 2)
        self.assertEqual(mock_db.indices.put_index_template.call_count, 2)
        self.assertEqual(mock_db.indices.create_data_stream.call_count, 1)
        self.assertEqual(mock_exists.call_count, 2)

    @patch.object(DatabaseClient, "_data_stream_exists", return_value=True)
    def test_ensure_data_stream_resources_skips_when_matching(self, mock_exists):
        mock_db = self._mock_db()
        mock_db.ilm.get_lifecycle.return_value = {
            "openwisp2-short-ilm": {
                "policy": {
                    "_meta": _resource_metadata(),
                    "phases": {
                        "hot": {
                            "actions": {
                                "rollover": {
                                    "max_age": "1d",
                                    "max_primary_shard_size": "50gb",
                                }
                            }
                        },
                        "delete": {
                            "min_age": "1d",
                            "actions": {"delete": {}},
                        },
                    },
                }
            }
        }
        mock_db.indices.get_index_template.return_value = {
            "index_templates": [
                {
                    "name": "openwisp2-short-template",
                    "index_template": self.timeseries_db._build_index_template_body(
                        SHORT_RP
                    ),
                }
            ]
        }
        self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "24h0m0s")
        mock_db.ilm.put_lifecycle.assert_not_called()
        mock_db.indices.put_index_template.assert_not_called()
        mock_db.indices.create_data_stream.assert_not_called()

    @patch.object(DatabaseClient, "_data_stream_exists", return_value=True)
    def test_ensure_data_stream_resources_requires_delete_action(self, mock_exists):
        cases = (
            ("empty actions", {}, True),
            ("equivalent duration", {"delete": {}}, False),
            (
                "expanded default action",
                {"delete": {"delete_searchable_snapshot": True}},
                False,
            ),
        )
        for name, actions, should_update in cases:
            with self.subTest(name=name):
                mock_db = self._mock_db()
                mock_db.ilm.get_lifecycle.return_value = {
                    "openwisp2-short-ilm": {
                        "policy": {
                            "_meta": _resource_metadata(),
                            "phases": {
                                "hot": {
                                    "actions": {
                                        "rollover": {
                                            "max_age": "1d",
                                            "max_primary_shard_size": "50gb",
                                        }
                                    }
                                },
                                "delete": {"min_age": "1d", "actions": actions},
                            },
                        }
                    }
                }
                mock_db.indices.get_index_template.return_value = {
                    "index_templates": [
                        {
                            "name": "openwisp2-short-template",
                            "index_template": self.timeseries_db._build_index_template_body(
                                SHORT_RP
                            ),
                        }
                    ]
                }
                self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "24h0m0s")
                if should_update:
                    mock_db.ilm.put_lifecycle.assert_called_once()
                else:
                    mock_db.ilm.put_lifecycle.assert_not_called()

    @patch.object(DatabaseClient, "_data_stream_exists", return_value=True)
    @patch.object(
        DatabaseClient, "_lifecycle_policy_exists_and_matches", return_value=True
    )
    def test_ensure_data_stream_resources_updates_changed_template(self, *args):
        current = self.timeseries_db._build_index_template_body(SHORT_RP)
        missing_hash = deepcopy(current)
        del missing_hash["_meta"]["openwisp_template_hash"]
        stale_hash = deepcopy(current)
        stale_hash["_meta"]["openwisp_template_hash"] = "0" * 64
        with patch.object(DatabaseClient, "_OPENWISP_INDEX_TEMPLATE_PRIORITY", 501):
            changed_in_code = self.timeseries_db._build_index_template_body(SHORT_RP)
        cases = (
            ("missing hash", missing_hash),
            ("stale hash", stale_hash),
            ("template changed in code", changed_in_code),
        )
        for name, stored in cases:
            with self.subTest(name):
                mock_db = self._mock_db()
                mock_db.indices.get_index_template.return_value = {
                    "index_templates": [
                        {"name": "openwisp2-short-template", "index_template": stored}
                    ]
                }
                self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "24h0m0s")
                mock_db.indices.put_index_template.assert_called_once()
                mock_db.ilm.put_lifecycle.assert_not_called()

    @patch.object(DatabaseClient, "_data_stream_exists", return_value=True)
    def test_ensure_data_stream_resources_updates_when_duration_differs(
        self, mock_exists
    ):
        mock_db = self._mock_db()
        mock_db.ilm.get_lifecycle.return_value = {
            "openwisp2-short-ilm": {
                "policy": {
                    "_meta": _resource_metadata(),
                    "phases": {
                        "hot": {
                            "actions": {
                                "rollover": {
                                    "max_age": "1d",
                                    "max_primary_shard_size": "50gb",
                                }
                            }
                        },
                        "delete": {
                            "min_age": "1d",
                            "actions": {"delete": {}},
                        },
                    },
                }
            }
        }
        mock_db.indices.get_index_template.return_value = {
            "index_templates": [
                {
                    "name": "openwisp2-short-template",
                    "index_template": self.timeseries_db._build_index_template_body(
                        SHORT_RP
                    ),
                }
            ]
        }
        self.timeseries_db._ensure_data_stream_resources(SHORT_RP, "48h0m0s")
        mock_db.ilm.put_lifecycle.assert_called_once()
        policy = mock_db.ilm.put_lifecycle.call_args.kwargs["policy"]
        self.assertEqual(policy["phases"]["delete"]["min_age"], "172800s")
        mock_db.indices.put_index_template.assert_not_called()

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_create_database_ensures_default_stream(self, mock_ensure):
        self.timeseries_db.create_database()
        mock_ensure.assert_called_once_with()

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_create_or_alter_retention_policy_ensures_retention_stream(
        self, mock_ensure
    ):
        self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
        mock_ensure.assert_called_once_with(
            retention_policy=SHORT_RP,
            duration="24h0m0s",
        )

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_create_or_alter_retention_policy_validates_before_network_call(
        self, mock_ensure
    ):
        with self.assertRaisesMessage(ValueError, 'Invalid duration "one day"'):
            self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "one day")
        mock_ensure.assert_not_called()

    @patch.object(
        DatabaseClient,
        "_ensure_data_stream_resources",
        side_effect=[ConnectionError("temporary failure"), None],
    )
    def test_create_or_alter_retention_policy_retries_network_errors(self, mock_ensure):
        self.timeseries_db.create_or_alter_retention_policy(SHORT_RP, "24h0m0s")
        self.assertEqual(mock_ensure.call_count, 2)

    def test_get_list_retention_policies(self):
        mock_db = self._mock_db()
        mock_db.ilm.get_lifecycle.return_value = {
            "openwisp2-autogen-ilm": {
                "policy": {
                    "_meta": _resource_metadata(),
                    "phases": {"delete": {"min_age": "94608000s"}},
                }
            },
            "openwisp2-short-ilm": {
                "policy": {
                    "_meta": _resource_metadata(),
                    "phases": {"delete": {"min_age": "86400s"}},
                }
            },
            "openwisp2-prod-autogen-ilm": {
                "policy": {
                    "_meta": _resource_metadata("openwisp2-prod"),
                    "phases": {"delete": {"min_age": "60s"}},
                }
            },
        }
        policies = self.timeseries_db.get_list_retention_policies()
        self.assertEqual(
            policies,
            [
                {
                    "name": DEFAULT_RP,
                    "default": True,
                    "duration": "94608000s",
                    "replication": 1,
                },
                {
                    "name": SHORT_RP,
                    "default": False,
                    "duration": "86400s",
                    "replication": 1,
                },
            ],
        )
        mock_db.ilm.get_lifecycle.assert_called_once_with(name="openwisp2-*-ilm")

    def test_get_data_stream_names_filters_exact_owner(self):
        mock_db = self._mock_db()
        mock_db.indices.get_data_stream.return_value = {
            "data_streams": [
                {"name": "openwisp2", "_meta": _resource_metadata()},
                {"name": "openwisp2-short", "_meta": _resource_metadata()},
                {
                    "name": "openwisp2-prod",
                    "_meta": _resource_metadata("openwisp2-prod"),
                },
            ]
        }
        self.assertEqual(
            self.timeseries_db._get_data_stream_names(),
            ["openwisp2", "openwisp2-short"],
        )

    def test_get_index_names_filters_exact_owner(self):
        mock_db = self._mock_db()
        mock_db.indices.get.return_value = {
            "openwisp2": {"mappings": {"_meta": _resource_metadata()}},
            "openwisp2-short": {"mappings": {"_meta": _resource_metadata()}},
            "openwisp2-prod": {
                "mappings": {"_meta": _resource_metadata("openwisp2-prod")}
            },
            ".ds-openwisp2-2026.07.27-000001": {},
        }
        self.assertEqual(
            self.timeseries_db._get_index_names(), ["openwisp2", "openwisp2-short"]
        )

    @patch.object(DatabaseClient, "_delete_lifecycle_policies")
    @patch.object(DatabaseClient, "_delete_index_templates")
    @patch.object(DatabaseClient, "_get_data_stream_names", return_value=[])
    def test_drop_database_deletes_regular_namespace_indices(
        self, mock_streams, mock_templates, mock_policies
    ):
        mock_db = self._mock_db()
        mock_db.indices.get.return_value = {
            "openwisp2": {"mappings": {"_meta": _resource_metadata()}},
            "openwisp2-short": {"mappings": {"_meta": _resource_metadata()}},
            ".ds-openwisp2-2026.07.27-000001": {},
        }
        self.timeseries_db.drop_database()
        self.assertEqual(
            mock_db.indices.delete.call_args_list,
            [
                call(index="openwisp2"),
                call(index="openwisp2-short"),
            ],
        )
        mock_streams.assert_called_once()
        mock_templates.assert_called_once()
        mock_policies.assert_called_once()

    def test_drop_database_deletes_only_resources_with_exact_owner(self):
        mock_db = self._mock_db()
        mock_db.indices.get_data_stream.return_value = {
            "data_streams": [
                {"name": "openwisp2", "_meta": _resource_metadata()},
                {"name": "openwisp2-short", "_meta": _resource_metadata()},
                {
                    "name": "openwisp2-prod",
                    "_meta": _resource_metadata("openwisp2-prod"),
                },
            ]
        }
        mock_db.indices.get.return_value = {
            "openwisp2-legacy": {"mappings": {"_meta": _resource_metadata()}},
            "openwisp2-prod-legacy": {
                "mappings": {"_meta": _resource_metadata("openwisp2-prod")}
            },
        }
        mock_db.indices.get_index_template.return_value = {
            "index_templates": [
                {
                    "name": "openwisp2-template",
                    "index_template": {"_meta": _resource_metadata()},
                },
                {
                    "name": "openwisp2-short-template",
                    "index_template": {"_meta": _resource_metadata()},
                },
                {
                    "name": "openwisp2-prod-template",
                    "index_template": {"_meta": _resource_metadata("openwisp2-prod")},
                },
            ]
        }
        mock_db.ilm.get_lifecycle.return_value = {
            "openwisp2-autogen-ilm": {"policy": {"_meta": _resource_metadata()}},
            "openwisp2-short-ilm": {"policy": {"_meta": _resource_metadata()}},
            "openwisp2-prod-autogen-ilm": {
                "policy": {"_meta": _resource_metadata("openwisp2-prod")}
            },
        }
        self.timeseries_db.drop_database()
        self.assertEqual(
            mock_db.indices.delete_data_stream.call_args_list,
            [
                call(name="openwisp2"),
                call(name="openwisp2-short"),
            ],
        )
        mock_db.indices.delete.assert_called_once_with(index="openwisp2-legacy")
        self.assertEqual(
            mock_db.indices.delete_index_template.call_args_list,
            [
                call(name="openwisp2-template"),
                call(name="openwisp2-short-template"),
            ],
        )
        mock_db.indices.get_index_template.assert_called_once_with(name="openwisp2*")
        self.assertEqual(
            mock_db.ilm.delete_lifecycle.call_args_list,
            [
                call(name="openwisp2-autogen-ilm"),
                call(name="openwisp2-short-ilm"),
            ],
        )

    @patch.object(DatabaseClient, "_is_not_found")
    @patch.object(DatabaseClient, "_delete_lifecycle_policies")
    @patch.object(DatabaseClient, "_delete_index_templates")
    @patch.object(DatabaseClient, "_delete_indices")
    @patch.object(
        DatabaseClient,
        "_get_data_stream_names",
        return_value=["openwisp2", "openwisp2-short"],
    )
    def test_drop_database_retries_safely_after_partial_deletion(
        self,
        mock_streams,
        mock_indices,
        mock_templates,
        mock_policies,
        mock_is_not_found,
    ):
        mock_db = self._mock_db()
        transient_error = RuntimeError("temporary failure")
        missing_error = RuntimeError("already deleted")
        mock_db.indices.delete_data_stream.side_effect = [
            None,
            transient_error,
            missing_error,
            None,
        ]
        mock_is_not_found.side_effect = lambda exception: exception is missing_error
        self.timeseries_db.drop_database()
        self.assertEqual(mock_streams.call_count, 2)
        self.assertEqual(
            mock_db.indices.delete_data_stream.call_args_list,
            [
                call(name="openwisp2"),
                call(name="openwisp2-short"),
                call(name="openwisp2"),
                call(name="openwisp2-short"),
            ],
        )
        mock_indices.assert_called_once()
        mock_templates.assert_called_once()
        mock_policies.assert_called_once()

    def test_retention_policy_rejects_unsafe_stream_name(self):
        with self.assertRaisesMessage(
            ValueError,
            'Invalid Elasticsearch data stream name "openwisp2-other*"',
        ):
            self.timeseries_db.create_or_alter_retention_policy(
                "other*",
                "24h0m0s",
            )

    @patch.object(DatabaseClient, "_is_resource_exists", return_value=True)
    @patch.object(DatabaseClient, "_data_stream_exists", side_effect=[False, False])
    def test_ensure_data_stream_resources_raises_for_regular_index_collision(
        self, mock_exists, mock_resource_exists
    ):
        mock_db = self._mock_db()
        mock_db.indices.create_data_stream.side_effect = RuntimeError("name collision")
        with self.assertRaisesMessage(RuntimeError, "name collision"):
            self.timeseries_db._ensure_data_stream_resources()
        self.assertEqual(mock_exists.call_count, 2)
        mock_resource_exists.assert_called_once()

    @patch.object(DatabaseClient, "_is_resource_exists", return_value=False)
    @patch.object(DatabaseClient, "_data_stream_exists", return_value=False)
    def test_ensure_data_stream_resources_raises_create_error(
        self, mock_exists, mock_resource_exists
    ):
        mock_db = self._mock_db()
        mock_db.indices.create_data_stream.side_effect = RuntimeError("create failed")
        with self.assertRaisesMessage(RuntimeError, "create failed"):
            self.timeseries_db._ensure_data_stream_resources()
        mock_exists.assert_called_once_with("openwisp2")
        mock_resource_exists.assert_called_once()

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_write_single_point(self, mock_ensure):
        mock_db = self._mock_db()
        timestamp = datetime(2024, 3, 25, 12, 0, tzinfo=timezone.utc)
        self.timeseries_db.write(
            "cpu",
            {"usage": 10},
            tags={"host": "server1"},
            timestamp=timestamp,
            operation_id="operation-1",
        )
        mock_ensure.assert_not_called()
        mock_db.index.assert_called_once_with(
            index="openwisp2",
            id="operation-1",
            document={
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "openwisp_write_sequence": 0,
                "tags": {"host": "server1"},
                "fields": {"usage": 10},
                "indexed_fields": {"numeric": {"usage": 10}},
            },
            op_type="create",
            refresh="wait_for",
        )

    @patch.object(monitoring_tasks.timeseries_write, "delay")
    def test_write_operation_id_is_created_before_enqueue(self, mock_delay):
        monitoring_tasks._timeseries_write("cpu", {"usage": 10})
        operation_id = mock_delay.call_args.kwargs["operation_id"]
        self.assertEqual(UUID(operation_id).hex, operation_id)

    @patch.object(monitoring_tasks.timeseries_batch_write, "delay")
    def test_batch_operation_ids_are_created_before_enqueue(self, mock_delay):
        data = [
            {
                "name": "cpu",
                "values": {"usage": 10},
                "metric": MagicMock(pk="metric-1"),
            },
            {
                "name": "cpu",
                "values": {"usage": 10},
                "metric": MagicMock(pk="metric-2"),
            },
        ]
        monitoring_tasks._timeseries_batch_write(data)
        queued_data = mock_delay.call_args.kwargs["data"]
        operation_ids = [item["operation_id"] for item in queued_data]
        self.assertEqual(len(set(operation_ids)), 2)
        for operation_id in operation_ids:
            self.assertEqual(UUID(operation_id).hex, operation_id)

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_write_preserves_zero_timestamp(self, mock_ensure):
        mock_db = self._mock_db()
        self.timeseries_db.write("cpu", {"usage": 10}, timestamp=0)
        mock_ensure.assert_not_called()
        self.assertEqual(mock_db.index.call_args.kwargs["document"]["@timestamp"], 0)

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.bulk")
    def test_batch_write_builds_bulk_actions_without_stream_setup(
        self, mock_bulk, mock_ensure
    ):
        mock_db = self._mock_db()
        mock_bulk.return_value = (3, [])
        timestamp = datetime(2024, 3, 25, 12, 0, tzinfo=timezone.utc)
        self.timeseries_db.batch_write(
            [
                {
                    "name": "cpu",
                    "values": {"usage": 10},
                    "tags": {"host": "server1"},
                    "timestamp": timestamp,
                    "operation_id": "operation-1",
                },
                {
                    "name": "memory",
                    "values": {"used": 20},
                    "tags": {"host": "server1"},
                    "timestamp": timestamp,
                    "retention_policy": SHORT_RP,
                    "operation_id": "operation-2",
                },
                {
                    "name": "disk",
                    "values": {"used": 30},
                    "tags": {"host": "server1"},
                    "timestamp": timestamp,
                    "retention_policy": SHORT_RP,
                    "operation_id": "operation-3",
                },
            ]
        )
        mock_ensure.assert_not_called()
        actions = mock_bulk.call_args.args[1]
        self.assertEqual(actions[0]["_op_type"], "create")
        self.assertEqual(actions[0]["_index"], "openwisp2")
        self.assertEqual(actions[0]["_id"], "operation-1")
        self.assertEqual(actions[1]["_index"], "openwisp2-short")
        self.assertEqual(actions[2]["_source"]["fields"], {"used": 30})
        self.assertEqual(
            actions[2]["_source"]["indexed_fields"],
            {"numeric": {"used": 30}},
        )
        mock_bulk.assert_called_once_with(
            mock_db,
            actions,
            refresh="wait_for",
            ignore_status=(409,),
            raise_on_error=False,
        )

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.bulk")
    def test_batch_write_warns_once_per_distinct_database(
        self, mock_bulk, mocked_warning, mock_ensure
    ):
        self._mock_db()
        mock_bulk.return_value = (2, [])
        self.timeseries_db.batch_write(
            [
                {"name": "cpu", "values": {"usage": 10}, "database": "other"},
                {"name": "memory", "values": {"used": 20}, "database": "other"},
            ]
        )
        mocked_warning.assert_called_once()
        mock_ensure.assert_not_called()

    @patch(
        "openwisp_monitoring.db.backends.elasticsearch.client.bulk",
        side_effect=RuntimeError("bulk write failed"),
    )
    def test_batch_write_failure_raises_timeseries_exception(self, mock_bulk):
        self._mock_db()
        with self.assertRaises(TimeseriesWriteException):
            self.timeseries_db.batch_write([{"name": "cpu", "values": {"usage": 10}}])
        mock_bulk.assert_called_once()

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.bulk")
    def test_batch_write_retries_non_document_errors(self, mock_bulk, warning):
        self._mock_db()
        rejected = {
            "create": {"status": 400, "error": {"type": "document_parsing_exception"}}
        }
        for status in (403, 429, 500, 503):
            with self.subTest(status=status):
                warning.reset_mock()
                mock_bulk.return_value = (
                    0,
                    [
                        rejected,
                        {"create": {"status": status, "error": {"type": "other"}}},
                    ],
                )
                with self.assertRaises(TimeseriesWriteException):
                    self.timeseries_db.batch_write(
                        [{"name": "cpu", "values": {"usage": 10}}]
                    )
                warning.assert_called()

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_write_ignores_document_parse_error(self, warning):
        mock_db = self._mock_db()
        mock_db.index.side_effect = _api_error(
            400, {"error": {"type": "document_parsing_exception"}}
        )
        self.timeseries_db.write("cpu", {"usage": 10}, timestamp="not-a-date")
        warning.assert_called_once()

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.bulk")
    def test_bulk_request_error_is_retried(self, mock_bulk, warning):
        self._mock_db()
        mock_bulk.side_effect = _api_error(
            400, {"error": {"type": "document_parsing_exception"}}
        )
        with self.assertRaises(TimeseriesWriteException):
            self.timeseries_db.batch_write([{"name": "cpu", "values": {"usage": 10}}])
        warning.assert_called_once()

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.bulk")
    def test_batch_write_ignores_empty_payload(self, mock_bulk):
        self.timeseries_db.batch_write([])
        mock_bulk.assert_not_called()

    @patch.object(DatabaseClient, "_ensure_data_stream_resources")
    def test_write_failure_raises_timeseries_exception(self, mock_ensure):
        mock_db = self._mock_db()
        mock_db.index.side_effect = RuntimeError("write failed")
        with self.assertRaises(TimeseriesWriteException):
            self.timeseries_db.write("cpu", {"usage": 10})
        mock_ensure.assert_not_called()

    def test_query_result_set_get_points_keys_and_items(self):
        resultset = QueryResultSet(
            _search_response(
                {
                    "@timestamp": "2024-03-25T12:00:00Z",
                    "measurement": "cpu",
                    "tags": {"host": "server1"},
                    "fields": {"usage": 10, "load": 2},
                },
                {
                    "@timestamp": "2024-03-25T12:05:00Z",
                    "measurement": "memory",
                    "tags": {"host": "server2"},
                    "fields": {"used": 20},
                },
            )
        )
        self.assertEqual(len(resultset), 2)
        self.assertEqual(
            resultset.keys(),
            [
                ("cpu", {"host": "server1"}),
                ("memory", {"host": "server2"}),
            ],
        )
        cpu_points = list(resultset.get_points(measurement="cpu"))
        self.assertEqual(len(cpu_points), 2)
        self.assertEqual({point["_field"] for point in cpu_points}, {"usage", "load"})
        items = resultset.items()
        self.assertEqual(items[0][0], ("cpu", {"host": "server1"}))
        self.assertEqual(list(items[0][1]), cpu_points)

    def test_query_result_set_edge_cases(self):
        resultset = QueryResultSet(
            _search_response(
                {
                    "@timestamp": datetime(2024, 3, 25, 12, 0),
                    "measurement": "cpu",
                    "tags": {"host": "server1"},
                    "fields": {},
                },
                {
                    "@timestamp": 123,
                    "measurement": "memory",
                    "fields": {"used": 20},
                },
            )
        )

        points = list(resultset)

        self.assertEqual(points[0]["time"], 1711368000)
        self.assertNotIn("_field", points[0])
        self.assertEqual(points[1]["time"], 123)
        self.assertIs(resultset._build_points(), resultset._points)
        self.assertEqual(
            list(resultset.get_points(tags={"host": "server1"})), [points[0]]
        )
        self.assertEqual(list(resultset.get_points(tags={"host": "missing"})), [])
        self.assertEqual(list(resultset.get_points(measurement="missing")), [])
        self.assertIn("ResultSet", repr(resultset))

    def test_query_result_set_precision(self):
        response = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "fields": {"usage": 10},
            }
        )
        self.assertEqual(
            list(QueryResultSet(response, precision="ms").get_points())[0]["time"],
            1711368000000,
        )
        self.assertEqual(
            list(QueryResultSet(response, precision=None).get_points())[0]["time"],
            "2024-03-25T12:00:00Z",
        )

    def test_query_strips_internal_metadata(self):
        mock_db = self._mock_db()
        mock_db.search.return_value = _search_response()
        result = self.timeseries_db.query(
            {
                "__index": "openwisp2-short",
                "__openwisp_query_type": "chart",
                "query": {"match_all": {}},
            }
        )
        self.assertIsInstance(result, QueryResultSet)
        mock_db.search.assert_called_once_with(
            index="openwisp2-short",
            body={"query": {"match_all": {}}},
        )

    def test_query_syncs_once_and_retries_search(self):
        mock_db = self._mock_db()
        mock_db.search.side_effect = RuntimeError("search failed")
        with patch(
            "openwisp_monitoring.monitoring.utils.sync_timeseries_database",
            side_effect=RuntimeError("sync failed"),
        ) as mock_sync:
            with self.assertRaisesMessage(RuntimeError, "sync failed"):
                self.timeseries_db.query({"query": {"match_all": {}}})
            mock_sync.assert_called_once_with()
        mock_db.search.assert_not_called()

        with patch(
            "openwisp_monitoring.monitoring.utils.sync_timeseries_database"
        ) as mock_sync:
            with patch("openwisp_monitoring.utils.sleep"):
                with patch(
                    "openwisp_monitoring.db.backends.elasticsearch.client.logger.warning"
                ):
                    with self.assertRaisesMessage(RuntimeError, "search failed"):
                        self.timeseries_db.query({"query": {"match_all": {}}})
            mock_sync.assert_called_once_with()
        self.assertEqual(
            mock_db.search.call_count,
            MONITORING_TIMESERIES_RETRY_OPTIONS["max_retries"],
        )

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_query_handles_invalid_input_and_search_errors(self, mocked_warning):
        mock_db = self._mock_db()
        with self.assertRaisesMessage(
            self.timeseries_db.client_error,
            "Elasticsearch queries must be dictionaries.",
        ):
            self.timeseries_db._prepare_search_query("invalid")

        mock_db.search.side_effect = _api_error(404, {"error": "missing"})
        result = self.timeseries_db._query.__wrapped__(
            self.timeseries_db, {"query": {"match_all": {}}}
        )
        self.assertEqual(list(result), [])

        mock_db.search.side_effect = RuntimeError("search failed")
        with self.assertRaisesMessage(RuntimeError, "search failed"):
            self.timeseries_db._query.__wrapped__(
                self.timeseries_db, {"query": {"match_all": {}}}
            )
        mocked_warning.assert_called_once()

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_paginated_search_handles_edge_cases(self, mocked_warning):
        mock_db = self._mock_db()
        paginated_search = self.timeseries_db._get_paginated_hits.__wrapped__
        self.assertEqual(paginated_search(self.timeseries_db, {"size": 0}), [])

        mock_db.open_point_in_time.side_effect = _api_error(404, {"error": "missing"})
        self.assertEqual(
            paginated_search(self.timeseries_db, {"query": {"match_all": {}}}),
            [],
        )

        mock_db.open_point_in_time.side_effect = None
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        mock_db.search.return_value = _paginated_search_response(
            "pit-2", {"_source": {}}
        )
        with self.assertRaisesMessage(
            self.timeseries_db.client_error,
            "Elasticsearch paginated search response is missing sort values.",
        ):
            paginated_search(self.timeseries_db, {"size": 1})
        mock_db.close_point_in_time.assert_called_once_with(id="pit-2")

        mock_db.reset_mock()
        mock_db.open_point_in_time.return_value = {"id": "pit-3"}
        mock_db.search.return_value = _paginated_search_response("pit-3")
        mock_db.close_point_in_time.side_effect = RuntimeError("close failed")
        self.assertEqual(paginated_search(self.timeseries_db, {}), [])
        self.assertGreaterEqual(mocked_warning.call_count, 2)

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_distinct_search_handles_errors_and_close_failure(self, mocked_warning):
        mock_db = self._mock_db()
        count_distinct = self.timeseries_db._count_distinct_values.__wrapped__
        query = {"query": {"match_all": {}}}

        mock_db.open_point_in_time.side_effect = _api_error(404, {"error": "missing"})
        self.assertEqual(
            count_distinct(self.timeseries_db, query, "indexed_fields.keyword.client"),
            0,
        )

        mock_db.open_point_in_time.side_effect = RuntimeError("search failed")
        with self.assertRaisesMessage(RuntimeError, "search failed"):
            count_distinct(self.timeseries_db, query, "indexed_fields.keyword.client")

        mock_db.open_point_in_time.side_effect = None
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        mock_db.search.return_value = {"aggregations": {"distinct": {"buckets": []}}}
        mock_db.close_point_in_time.side_effect = RuntimeError("close failed")
        self.assertEqual(
            count_distinct(self.timeseries_db, query, "indexed_fields.keyword.client"),
            0,
        )
        self.assertGreaterEqual(mocked_warning.call_count, 2)

    @patch.object(DatabaseClient, "_get_paginated_hits", return_value=[])
    def test_read_builds_search_body(self, mock_get_hits):
        since = datetime(2024, 3, 25, 10, 0, tzinfo=timezone.utc)
        self.timeseries_db.read(
            key="cpu,memory",
            fields=["usage"],
            tags={"host": "server1"},
            since=since,
            where=[("usage", ">=", 80)],
            order_by="-time",
            limit=5,
            retention_policy=SHORT_RP,
        )
        query = mock_get_hits.call_args.args[0]
        self.assertEqual(query["size"], 10000)
        self.assertEqual(
            query["sort"],
            [
                {"@timestamp": {"order": "desc"}},
                {"openwisp_write_sequence": {"order": "asc", "unmapped_type": "long"}},
            ],
        )
        self.assertEqual(query["__retention_policy"], SHORT_RP)
        filters = query["query"]["bool"]["filter"]
        self.assertIn({"terms": {"measurement": ["cpu", "memory"]}}, filters)
        self.assertIn({"term": {"tags.host": "server1"}}, filters)
        self.assertIn(_field_exists_filter("usage"), filters)
        self.assertIn(
            {"range": {"@timestamp": {"gte": "2024-03-25T10:00:00Z"}}},
            filters,
        )

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_read_returns_selected_fields(self, mock_get_hits):
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "tags": {"host": "server1"},
                "fields": {"usage": 10, "load": 2},
            }
        )["hits"]["hits"]
        points = self.timeseries_db.read("cpu", "usage", {"host": "server1"})
        self.assertEqual(points, [{"time": 1711368000, "usage": 10}])

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_read_filters_by_unselected_field(self, mock_get_hits):
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "load",
                "fields": {"value": 10, "related": 100},
            }
        )["hits"]["hits"]
        points = self.timeseries_db.read(
            "load",
            "value",
            {},
            where=[("related", ">", 50)],
        )
        self.assertEqual(points, [{"time": 1711368000, "value": 10}])

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_read_deduplicates_same_timestamp_before_where_filtering(
        self, mock_get_hits
    ):
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "ping",
                "tags": {"object_id": "1"},
                "fields": {"reachable": 0},
            },
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "ping",
                "tags": {"object_id": "1"},
                "fields": {"reachable": 1},
            },
        )["hits"]["hits"]
        points = self.timeseries_db.read(
            "ping",
            "reachable",
            {"object_id": "1"},
            where=[("reachable", "<", 1)],
        )
        self.assertEqual(points, [])

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_read_keeps_measurements_and_tag_series_separate(self, mock_get_hits):
        timestamp = "2024-03-25T12:00:00Z"
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": timestamp,
                "measurement": "cpu",
                "tags": {"host": "router1", "ifname": "eth0"},
                "fields": {"usage": 72},
            },
            {
                "@timestamp": timestamp,
                "measurement": "cpu",
                "tags": {"ifname": "eth0", "host": "router1"},
                "fields": {"load": 1},
            },
            {
                "@timestamp": timestamp,
                "measurement": "memory",
                "tags": {"host": "router1", "ifname": "eth0"},
                "fields": {"usage": 91},
            },
            {
                "@timestamp": timestamp,
                "measurement": "cpu",
                "tags": {"host": "router2", "ifname": "eth0"},
                "fields": {"usage": 55},
            },
        )["hits"]["hits"]

        self.assertEqual(
            self.timeseries_db.read(
                "cpu,memory",
                ["usage", "load"],
                {},
            ),
            [
                {"time": 1711368000, "usage": 72, "load": 1},
                {"time": 1711368000, "usage": 91},
                {"time": 1711368000, "usage": 55},
            ],
        )

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_read_supports_wildcard_extra_fields(self, mock_get_hits):
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "fields": {"usage": 10, "load": 2},
            }
        )["hits"]["hits"]
        points = self.timeseries_db.read("cpu", "usage", {}, extra_fields="*")
        self.assertEqual(points, [{"time": 1711368000, "usage": 10, "load": 2}])

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {"OPTIONS": {"read_size": 2}},
    )
    def test_read_paginates_until_where_limit_after_timestamp_merge(self):
        mock_db = self._mock_db()
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        first_timestamp = "2024-03-25T10:00:00Z"
        matching_timestamp = "2024-03-25T11:00:00Z"
        last_timestamp = "2024-03-25T12:00:00Z"
        mock_db.search.side_effect = [
            _paginated_search_response(
                "pit-2",
                _search_hit(
                    {
                        "@timestamp": first_timestamp,
                        "measurement": "load",
                        "fields": {"value": 10, "related": 0},
                    },
                    [first_timestamp, 0, 0],
                ),
                _search_hit(
                    {
                        "@timestamp": matching_timestamp,
                        "measurement": "load",
                        "fields": {"value": 20},
                    },
                    [matching_timestamp, 1, 1],
                ),
            ),
            _paginated_search_response(
                "pit-3",
                _search_hit(
                    {
                        "@timestamp": matching_timestamp,
                        "measurement": "load",
                        "fields": {"related": 100},
                    },
                    [matching_timestamp, 2, 2],
                ),
                _search_hit(
                    {
                        "@timestamp": last_timestamp,
                        "measurement": "load",
                        "fields": {"value": 30, "related": 0},
                    },
                    [last_timestamp, 3, 3],
                ),
            ),
        ]

        points = self.timeseries_db.read(
            "load",
            "value",
            {},
            where=[("related", ">", 50)],
            limit=1,
        )

        self.assertEqual(points, [{"time": 1711364400, "value": 20}])
        mock_db.open_point_in_time.assert_called_once_with(
            index="openwisp2",
            keep_alive="1m",
        )
        self.assertEqual(mock_db.search.call_count, 2)
        first_body = mock_db.search.call_args_list[0].kwargs["body"]
        second_body = mock_db.search.call_args_list[1].kwargs["body"]
        self.assertEqual(first_body["pit"]["id"], "pit-1")
        self.assertEqual(first_body["sort"][-1], {"_shard_doc": "asc"})
        self.assertNotIn("search_after", first_body)
        self.assertEqual(second_body["pit"]["id"], "pit-2")
        self.assertEqual(second_body["search_after"], [matching_timestamp, 1, 1])
        mock_db.close_point_in_time.assert_called_once_with(id="pit-3")

    def test_read_count_distinct_single_field(self):
        mock_db = self._mock_db()
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        mock_db.search.return_value = {
            "aggregations": {"distinct": {"buckets": [{"key": {"value": "a"}}] * 3}}
        }
        points = self.timeseries_db.read(
            "wifi_clients",
            ["clients"],
            {"content_type": "config.device"},
            distinct_fields=["clients"],
            count_fields=["clients"],
        )
        self.assertEqual(points, [{"count": 3, "time": None}])
        body = mock_db.search.call_args.kwargs["body"]
        self.assertEqual(body["size"], 0)
        self.assertEqual(
            body["aggs"],
            {
                "distinct": {
                    "composite": {
                        "size": DatabaseClient._DISTINCT_PAGE_SIZE,
                        "sources": [
                            {
                                "value": {
                                    "terms": {"field": "indexed_fields.keyword.clients"}
                                }
                            }
                        ],
                    }
                }
            },
        )
        mock_db.close_point_in_time.assert_called_once_with(id="pit-1")

    def test_read_count_distinct_pages_until_exhausted(self):
        page_size = DatabaseClient._DISTINCT_PAGE_SIZE
        mock_db = self._mock_db()
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        mock_db.search.side_effect = [
            {
                "aggregations": {
                    "distinct": {
                        "buckets": [{"key": {"value": "a"}}] * page_size,
                        "after_key": {"value": "a"},
                    }
                }
            },
            {"aggregations": {"distinct": {"buckets": [{"key": {"value": "b"}}] * 5}}},
        ]
        points = self.timeseries_db.read(
            "wifi_clients",
            ["clients"],
            {"content_type": "config.device"},
            distinct_fields=["clients"],
            count_fields=["clients"],
        )
        self.assertEqual(points, [{"count": page_size + 5, "time": None}])
        self.assertEqual(mock_db.search.call_count, 2)
        first_composite = mock_db.search.call_args_list[0].kwargs["body"]["aggs"][
            "distinct"
        ]["composite"]
        second_composite = mock_db.search.call_args_list[1].kwargs["body"]["aggs"][
            "distinct"
        ]["composite"]
        self.assertNotIn("after", first_composite)
        self.assertEqual(second_composite["after"], {"value": "a"})
        mock_db.close_point_in_time.assert_called_once_with(id="pit-1")

    def test_read_count_distinct_unsupported_shape(self):
        with self.assertRaises(NotImplementedError):
            self.timeseries_db.read(
                "wifi_clients",
                ["clients"],
                {},
                distinct_fields=["clients"],
                count_fields=[],
            )

    def test_read_query_helpers_support_all_filter_operators(self):
        self.assertEqual(
            self.timeseries_db._normalize_fields(["usage"], "load"),
            ["usage", "load"],
        )
        self.assertIsNone(self.timeseries_db._build_measurement_filter(" , "))
        self.assertIsNone(self.timeseries_db._build_field_exists_filter(["*", "*"]))
        self.assertEqual(
            self.timeseries_db._add_filter(
                {"match_all": {}}, {"term": {"measurement": "cpu"}}
            ),
            {"bool": {"filter": [{"term": {"measurement": "cpu"}}]}},
        )
        self.assertEqual(
            self.timeseries_db._build_base_query(
                where=[
                    ("usage", "=", 10),
                    ("status", "!=", "down"),
                    ("load", ">", 1),
                    ("load", ">=", 2),
                    ("load", "<", 3),
                    ("load", "<=", 4),
                ]
            )["bool"]["filter"],
            [
                {"term": {"indexed_fields.numeric.usage": 10}},
                {
                    "bool": {
                        "must_not": [
                            {"term": {"indexed_fields.keyword.status": "down"}}
                        ]
                    }
                },
                {"range": {"indexed_fields.numeric.load": {"gt": 1}}},
                {"range": {"indexed_fields.numeric.load": {"gte": 2}}},
                {"range": {"indexed_fields.numeric.load": {"lt": 3}}},
                {"range": {"indexed_fields.numeric.load": {"lte": 4}}},
            ],
        )
        with self.assertRaisesMessage(
            self.timeseries_db.client_error, 'Invalid operator "contains" passed.'
        ):
            self.timeseries_db._build_field_filter("status", "contains", "up")
        self.assertFalse(
            self.timeseries_db._matches_where({"usage": 10}, [("usage", "=", 11)])
        )
        self.assertFalse(
            self.timeseries_db._matches_where({"usage": 10}, [("usage", "!=", 10)])
        )

    def test_timestamp_and_point_conversion_edge_cases(self):
        self.assertEqual(self.timeseries_db._get_timezone(), timezone.utc)
        self.assertIsNone(self.timeseries_db._resolve_timezone_name())
        self.assertEqual(
            self.timeseries_db._parse_timestamp("2024-03-25 12:00:00"),
            datetime(2024, 3, 25, 12, 0),
        )
        self.assertIsNone(self.timeseries_db._parse_timestamp("not-a-date"))
        self.assertEqual(self.timeseries_db._get_timestamp("not-a-date"), "not-a-date")
        self.assertEqual(self.timeseries_db._get_indexed_field_type(True), "boolean")
        point = self.timeseries_db._document_to_point(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "tags": {"host": "server1"},
                "fields": {"usage": 10},
            }
        )
        self.assertEqual(point["host"], "server1")
        resultset = QueryResultSet(_search_response())
        self.assertEqual(self.timeseries_db._get_hits(resultset), [])

    @patch(
        "openwisp_monitoring.db.backends.elasticsearch.client.parse_datetime",
        side_effect=[None, datetime(2024, 3, 25, 12, 0)],
    )
    def test_parse_timestamp_retries_space_separated_value(self, mock_parse):
        self.assertEqual(
            self.timeseries_db._parse_timestamp("2024-03-25 12:00:00"),
            datetime(2024, 3, 25, 12, 0),
        )
        self.assertEqual(
            mock_parse.call_args_list,
            [
                call("2024-03-25 12:00:00"),
                call("2024-03-25T12:00:00"),
            ],
        )

    @patch.object(DatabaseClient, "_get_paginated_hits", return_value=[])
    def test_read_rejects_invalid_order_and_handles_unbounded_limit(
        self, mock_get_hits
    ):
        with self.assertRaisesMessage(
            self.timeseries_db.client_error, 'Invalid order "value" passed.'
        ):
            self.timeseries_db.read("cpu", "usage", {}, order="value")

        self.timeseries_db.read("cpu", "usage", {}, limit=-1)
        should_stop = mock_get_hits.call_args.kwargs["should_stop"]
        self.assertFalse(should_stop([]))

    def test_get_query_builds_aggregate_chart_query(self):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={
                "key": "ping",
                "field_name": "reachable",
                "time": "2024-03-25 10:00:00",
                "end_date": "2024-03-25 11:00:00",
                "content_type": "config.device",
                "object_id": "device-id",
            },
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["elasticsearch"],
            timezone="Asia/Kolkata",
        )
        self.assertEqual(query["__index"], "openwisp2")
        self.assertEqual(query["__openwisp_query_type"], "chart")
        self.assertEqual(
            query["aggs"]["timeseries"]["date_histogram"],
            {
                "field": "@timestamp",
                "fixed_interval": "10m",
                "min_doc_count": 0,
                "extended_bounds": {
                    "min": "2024-03-25T04:30:00Z",
                    "max": "2024-03-25T05:30:00Z",
                },
                "time_zone": "Asia/Kolkata",
            },
        )
        filters = query["query"]["bool"]["filter"]
        self.assertIn(
            {
                "range": {
                    "@timestamp": {
                        "gte": "2024-03-25T04:30:00Z",
                        "lte": "2024-03-25T05:30:00Z",
                    }
                }
            },
            filters,
        )
        self.assertEqual(
            query["aggs"]["timeseries"]["aggs"]["uptime"],
            {
                "filter": {"exists": {"field": "indexed_fields.numeric.reachable"}},
                "aggs": {
                    "value": {"avg": {"field": "indexed_fields.numeric.reachable"}}
                },
            },
        )
        self.assertEqual(query["__openwisp_metrics"][0]["scale"], 100)

    def test_get_query_resolves_invalid_timezone_to_utc(self):
        params = {
            "key": "ping",
            "field_name": "reachable",
            "time": "2024-03-25 10:00:00",
            "end_date": "2024-03-25 11:00:00",
            "content_type": "config.device",
            "object_id": "device-id",
        }
        expected_range_filter = {
            "range": {
                "@timestamp": {
                    "gte": "2024-03-25T10:00:00Z",
                    "lte": "2024-03-25T11:00:00Z",
                }
            }
        }
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params=params,
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["elasticsearch"],
            timezone="Invalid/Timezone",
        )
        histogram = query["aggs"]["timeseries"]["date_histogram"]
        self.assertEqual(histogram["time_zone"], "UTC")
        self.assertEqual(
            histogram["extended_bounds"],
            {
                "min": "2024-03-25T10:00:00Z",
                "max": "2024-03-25T11:00:00Z",
            },
        )
        self.assertIn(expected_range_filter, query["query"]["bool"]["filter"])

        query = self._build_grouped_query(
            params={
                **params,
                "key": "radius_acc",
                "method": "mobile_phone",
            },
            timezone="Invalid/Timezone",
        )
        histogram = query["aggs"]["timeseries"]["date_histogram"]
        self.assertEqual(histogram["time_zone"], "UTC")
        self.assertIn(expected_range_filter, query["query"]["bool"]["filter"])

        query = self.timeseries_db.get_query(
            chart_type="line",
            params=params,
            time="1h",
            group_map={"1h": "5m"},
            fields=["reachable"],
            query={
                "__openwisp_query_type": "raw_chart",
                "aggregate": False,
                "fields": ["{field_name}"],
            },
            timezone="Invalid/Timezone",
        )
        self.assertEqual(query["__openwisp_query_type"], "raw_chart")
        self.assertNotIn("aggs", query)
        self.assertIn(expected_range_filter, query["query"]["bool"]["filter"])

    def test_build_metric_aggregation(self):
        cases = (
            ("avg", {"avg": {"field": "indexed_fields.numeric.value"}}),
            ("sum", {"sum": {"field": "indexed_fields.numeric.value"}}),
            (
                "cardinality",
                {
                    "cardinality": {
                        "field": "indexed_fields.keyword.value",
                        "precision_threshold": 40000,
                    }
                },
            ),
            (
                "mode",
                {"terms": {"field": "indexed_fields.numeric.value", "size": 1}},
            ),
            (
                "last",
                {
                    "top_metrics": {
                        "metrics": {"field": "indexed_fields.numeric.value"},
                        "sort": {"@timestamp": "desc"},
                    }
                },
            ),
            ("unknown", {"avg": {"field": "indexed_fields.numeric.value"}}),
        )
        for aggregation, expected in cases:
            with self.subTest(aggregation=aggregation):
                result = self.timeseries_db._build_metric_aggregation(
                    {"field": "value", "agg": aggregation}
                )
                self.assertEqual(result["aggs"]["value"], expected)

    def test_get_query_builds_summary_query(self):
        query = self.timeseries_db.get_query(
            chart_type="traffic",
            params={"key": "traffic", "retention_policy": SHORT_RP},
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["traffic"]["elasticsearch"],
            summary=True,
        )
        self.assertEqual(query["__index"], "openwisp2-short")
        self.assertNotIn("timeseries", query["aggs"])
        self.assertEqual(
            query["aggs"]["upload"],
            {
                "filter": {"exists": {"field": "indexed_fields.numeric.tx_bytes"}},
                "aggs": {
                    "value": {"sum": {"field": "indexed_fields.numeric.tx_bytes"}}
                },
            },
        )
        self.assertEqual(
            query["aggs"]["download"],
            {
                "filter": {"exists": {"field": "indexed_fields.numeric.rx_bytes"}},
                "aggs": {
                    "value": {"sum": {"field": "indexed_fields.numeric.rx_bytes"}}
                },
            },
        )

    def test_get_query_builds_raw_chart_query(self):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu", "field_name": "usage"},
            time="1h",
            group_map={"1h": "5m"},
            fields=["usage", "load"],
        )
        self.assertEqual(query["__openwisp_query_type"], "raw_chart")
        self.assertEqual(query["__openwisp_fields"], ["usage", "load"])
        self.assertEqual(query["sort"], [{"@timestamp": {"order": "asc"}}])
        self.assertEqual(
            query["query"]["bool"]["filter"][-1],
            {
                "bool": {
                    "should": [
                        _field_exists_filter("usage"),
                        _field_exists_filter("load"),
                    ],
                    "minimum_should_match": 1,
                }
            },
        )

    def test_get_query_builds_custom_raw_and_dynamic_chart_queries(self):
        raw_query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu", "field_name": "usage"},
            time="1h",
            group_map={"1h": "5m"},
            query={
                "__openwisp_query_type": "raw_chart",
                "aggregate": False,
                "fields": ["{field_name}", "load"],
            },
        )
        self.assertEqual(raw_query["__openwisp_fields"], ["usage", "load"])

        aggregate_query = self.timeseries_db.get_query(
            chart_type="histogram",
            params={"key": "cpu", "field_name": "usage"},
            time="1h",
            group_map={"1h": "5m"},
            fields=["usage", "load"],
            query={
                "__openwisp_query_type": "chart",
                "aggregate": True,
                "metrics": [],
                "dynamic_metric": {"agg": "sum"},
            },
        )
        self.assertEqual(
            aggregate_query["__openwisp_metrics"],
            [
                {"name": "usage", "field": "usage", "agg": "sum"},
                {"name": "load", "field": "load", "agg": "sum"},
            ],
        )

    def test_chart_query_builder_handles_empty_filters_and_field_selection(self):
        self.assertEqual(
            ElasticsearchQuery({"value": 1}).replace("old", "new"), {"value": 1}
        )
        self.assertFalse(self.timeseries_db._is_openwisp_query("query"))
        self.assertEqual(
            self.timeseries_db._build_chart_base_query({"key": ""}),
            {"match_all": {}},
        )
        self.assertEqual(
            self.timeseries_db._format_chart_metrics(
                {
                    "metrics": [
                        {"name": "usage", "field": "usage"},
                        {"name": "load", "field": "load"},
                    ]
                },
                {},
                fields=["load"],
            ),
            [{"name": "load", "field": "load"}],
        )
        self.assertEqual(self.timeseries_db._normalize_raw_chart_fields({}, {}), ["*"])
        self.assertEqual(self.timeseries_db._format_histogram_time({}, "s"), None)
        points = [{"time": 1, "usage": 10}, {"time": 2, "load": 20}]
        self.assertIs(
            self.timeseries_db._backfill_raw_chart_fields(points, None), points
        )
        self.assertEqual(
            self.timeseries_db._backfill_raw_chart_fields(points, ["*"]),
            [
                {"time": 1, "usage": 10, "load": None},
                {"time": 2, "load": 20, "usage": None},
            ],
        )

    def test_get_query_formats_native_query_mapping(self):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"object_id": "device-1", "retention_policy": SHORT_RP},
            time="1h",
            group_map={"1h": "5m"},
            fields=["usage", "load"],
            query={
                "query": {"term": {"tags.object_id": "{object_id}"}},
                "window": "{window}",
                "unknown": "{unknown}",
            },
            timezone=None,
        )
        self.assertEqual(
            query,
            {
                "query": {"term": {"tags.object_id": "device-1"}},
                "window": "5m",
                "unknown": "{unknown}",
                "__index": "openwisp2-short",
            },
        )

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_converts_native_search_results(self, mock_query):
        mock_query.return_value = QueryResultSet(
            _search_response(
                {
                    "@timestamp": "2024-03-25T12:00:00Z",
                    "measurement": "cpu",
                    "fields": {"usage": 10},
                }
            )
        )
        self.assertEqual(
            self.timeseries_db.get_list_query({"query": {"match_all": {}}}),
            [{"time": 1711368000, "usage": 10}],
        )

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields_ignores_non_positive_limit(self, mock_query):
        self.assertEqual(
            self.timeseries_db._get_top_fields(
                query=None,
                params={},
                chart_type="histogram",
                group_map={},
                number=0,
                time="1d",
            ),
            [],
        )
        mock_query.assert_not_called()

    def test_query_bundle_matches_backend_contract(self):
        self.timeseries_db.queries.validate(self.timeseries_db.backend_name)
        self.assertIsNone(self.timeseries_db.queries.summary_query)
        for key, config in self.timeseries_db.queries.chart_query.items():
            self.assertIn("elasticsearch", config)

    @patch.object(
        ElasticsearchQuery,
        "resolve",
        autospec=True,
        wraps=ElasticsearchQuery.resolve,
    )
    def test_default_chart_query_omits_unused_filter_metadata(self, mock_resolve):
        default_query = self.timeseries_db.queries.default_chart_query
        self.assertIsInstance(default_query, ElasticsearchQuery)
        query = self.timeseries_db.get_default_chart_query(has_object_scope=True)
        mock_resolve.assert_called_once_with(default_query, has_object_scope=True)
        self.assertNotIn("filters", query)
        self.assertIsNot(query, default_query)

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields(self, mock_query):
        field_caps = {
            "fields": {
                f"indexed_fields.numeric.{name}": {
                    "double": {"type": "double", "aggregatable": True}
                }
                for name in ("http2", "ssh", "udp", "zero")
            }
        }
        field_caps["fields"]["indexed_fields.numeric.nested"] = {
            "object": {"type": "object", "aggregatable": False}
        }
        field_caps["fields"]["indexed_fields.numeric.text"] = {
            "keyword": {"type": "keyword", "aggregatable": True}
        }
        with patch.object(
            self.timeseries_db.db, "field_caps", return_value=field_caps
        ) as mock_field_caps:
            mock_query.return_value = QueryResultSet(
                {
                    "aggregations": {
                        "top_fields": {
                            "field_0_sum": {"value": 101},
                            "field_0_count": {"value": 1},
                            "field_1_sum": {"value": 90},
                            "field_1_count": {"value": 1},
                            "field_2_sum": {"value": 80},
                            "field_2_count": {"value": 1},
                            "field_3_sum": {"value": 1000},
                            "field_3_count": {"value": 0},
                        }
                    }
                }
            )
            fields = self.timeseries_db._get_top_fields(
                query=self.timeseries_db.get_default_chart_query(
                    has_object_scope=False
                ),
                params={"key": "applications", "field_name": "app"},
                chart_type="histogram",
                group_map={"30d": "30d"},
                number=2,
                time="30d",
            )
        self.assertEqual(fields, ["http2", "ssh"])
        mock_field_caps.assert_called_once_with(
            index=self.timeseries_db._get_stream_name(),
            fields="indexed_fields.numeric.*",
            ignore_unavailable=True,
            allow_no_indices=True,
        )
        search = mock_query.call_args.args[0]
        self.assertEqual(search["size"], 0)
        self.assertNotIn("_source", search)
        self.assertEqual(
            search["aggs"]["top_fields"],
            {
                "filter": {"match_all": {}},
                "aggs": {
                    f"field_{index}_sum": {
                        "sum": {"field": f"indexed_fields.numeric.{name}"}
                    }
                    for index, name in enumerate(("http2", "ssh", "udp", "zero"))
                }
                | {
                    f"field_{index}_count": {
                        "value_count": {"field": f"indexed_fields.numeric.{name}"}
                    }
                    for index, name in enumerate(("http2", "ssh", "udp", "zero"))
                },
            },
        )

    @patch.object(DatabaseClient, "query")
    def test_get_top_fields_without_numeric_fields_does_not_search(self, mock_query):
        cases = (
            ("empty mapping", {"fields": {}}),
            (
                "object field only",
                {"fields": {"indexed_fields.numeric.nested": {"object": {}}}},
            ),
            ("missing stream", _api_error(404, {})),
        )
        for name, field_caps in cases:
            with self.subTest(name=name):
                with patch.object(
                    self.timeseries_db.db, "field_caps"
                ) as mock_field_caps:
                    if isinstance(field_caps, Exception):
                        mock_field_caps.side_effect = field_caps
                    else:
                        mock_field_caps.return_value = field_caps
                    self.assertEqual(
                        self.timeseries_db._get_top_fields(
                            query=None,
                            params={"key": "applications"},
                            chart_type="histogram",
                            group_map={},
                            number=2,
                            time="30d",
                        ),
                        [],
                    )
        mock_query.assert_not_called()

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_converts_chart_aggregations(self, mock_query):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={"key": "ping", "field_name": "reachable"},
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["elasticsearch"],
        )
        mock_query.return_value = QueryResultSet(
            {
                "hits": {"hits": []},
                "aggregations": {
                    "timeseries": {
                        "buckets": [
                            {
                                "key": 1711368000000,
                                "uptime": {"value": 0.5},
                            }
                        ]
                    }
                },
            }
        )
        self.assertEqual(
            self.timeseries_db.get_list_query(query),
            [{"time": 1711368000, "uptime": 50.0}],
        )

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_omits_empty_chart_aggregations(self, mock_query):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={"key": "ping", "field_name": "reachable"},
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["uptime"]["elasticsearch"],
        )
        mock_query.return_value = QueryResultSet(
            {
                "hits": {"hits": []},
                "aggregations": {
                    "timeseries": {
                        "buckets": [
                            {
                                "key": 1711368000000,
                                "doc_count": 0,
                                "uptime": {"value": None},
                            }
                        ]
                    }
                },
            }
        )
        self.assertEqual(self.timeseries_db.get_list_query(query), [])

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_keeps_zero_for_empty_cardinality_bucket(self, mock_query):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={"key": "wifi_clients", "field_name": "clients"},
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["wifi_clients"]["elasticsearch"],
        )
        mock_query.return_value = QueryResultSet(
            {
                "hits": {"hits": []},
                "aggregations": {
                    "timeseries": {
                        "buckets": [
                            {
                                "key": 1711368000000,
                                "doc_count": 0,
                                "wifi_clients": {
                                    "doc_count": 0,
                                    "value": {"value": 0},
                                },
                            },
                            {
                                "key": 1711368600000,
                                "doc_count": 2,
                                "wifi_clients": {
                                    "doc_count": 2,
                                    "value": {"value": 2},
                                },
                            },
                        ]
                    }
                },
            }
        )
        self.assertEqual(
            self.timeseries_db.get_list_query(query),
            [
                {"time": 1711368000, "wifi_clients": 0},
                {"time": 1711368600, "wifi_clients": 2},
            ],
        )

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_omits_chart_without_any_cardinality_document(
        self, mock_query
    ):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={"key": "wifi_clients", "field_name": "clients"},
            time="1d",
            group_map={"1d": "10m"},
            query=chart_query["wifi_clients"]["elasticsearch"],
        )
        mock_query.return_value = QueryResultSet(
            {
                "hits": {"hits": []},
                "aggregations": {
                    "timeseries": {
                        "buckets": [
                            {
                                "key": 1711368000000,
                                "doc_count": 0,
                                "wifi_clients": {
                                    "doc_count": 0,
                                    "value": {"value": 0},
                                },
                            },
                            {
                                "key": 1711368600000,
                                "doc_count": 0,
                                "wifi_clients": {
                                    "doc_count": 0,
                                    "value": {"value": 0},
                                },
                            },
                        ]
                    }
                },
            }
        )
        self.assertEqual(self.timeseries_db.get_list_query(query), [])

    @patch.object(DatabaseClient, "query")
    def test_get_list_query_omits_empty_chart_summary(self, mock_query):
        query = self.timeseries_db.get_query(
            chart_type="bar",
            params={"key": "ping", "field_name": "reachable"},
            time="1d",
            group_map={"1d": "10m"},
            summary=True,
            query=chart_query["uptime"]["elasticsearch"],
        )
        mock_query.return_value = QueryResultSet(
            {
                "hits": {"hits": []},
                "aggregations": {"uptime": {"value": None}},
            }
        )
        self.assertEqual(self.timeseries_db.get_list_query(query), [])

    _GROUPED_CHART_QUERY = {
        "__openwisp_query_type": "grouped_chart",
        "aggregate": True,
        "group_by": "method",
        "metric": {"name": "count", "field": "count", "agg": "sum"},
    }

    def _build_grouped_query(self, timezone=settings.TIME_ZONE, **overrides):
        params = {
            "key": "radius_acc",
            "content_type": "config.device",
            "object_id": "device-1",
            "method": "mobile_phone",
        }
        params.update(overrides.pop("params", {}))
        return self.timeseries_db.get_query(
            chart_type="stackedbar+lines",
            params=params,
            time="30d",
            group_map={"30d": "1d"},
            query={**self._GROUPED_CHART_QUERY, **overrides},
            timezone=timezone,
        )

    def test_grouped_chart_query_keeps_object_scope(self):
        query = self._build_grouped_query()
        filters = query["query"]["bool"]["filter"]
        self.assertIn({"term": {"tags.content_type": "config.device"}}, filters)
        self.assertIn({"term": {"tags.object_id": "device-1"}}, filters)
        self.assertEqual(
            query["aggs"]["timeseries"]["aggs"]["groups"]["terms"]["field"],
            "tags.method",
        )

    def test_grouped_chart_query_can_opt_out_of_object_scope(self):
        query = self._build_grouped_query(object_scope=False)
        filters = query["query"]["bool"]["filter"]
        self.assertNotIn({"term": {"tags.content_type": "config.device"}}, filters)
        self.assertNotIn({"term": {"tags.object_id": "device-1"}}, filters)
        self.assertEqual(
            query["aggs"]["timeseries"]["aggs"]["groups"]["terms"]["field"],
            "tags.method",
        )

    def test_grouped_chart_last_aggregation(self):
        query = self._build_grouped_query(
            metric={"name": "count", "field": "count", "agg": "last"}
        )
        aggregation = query["aggs"]["timeseries"]["aggs"]["groups"]["aggs"]["value"]
        self.assertEqual(
            aggregation["aggs"]["value"]["top_metrics"]["metrics"],
            {"field": "indexed_fields.numeric.count"},
        )
        response = {
            "aggregations": {
                "timeseries": {
                    "buckets": [
                        {
                            "key": 1711368000000,
                            "groups": {
                                "buckets": [
                                    {
                                        "key": "mobile_phone",
                                        "value": {
                                            "doc_count": 2,
                                            "value": {
                                                "top": [
                                                    {
                                                        "metrics": {
                                                            "indexed_fields."
                                                            "numeric.count": 7
                                                        }
                                                    }
                                                ]
                                            },
                                        },
                                    }
                                ]
                            },
                        }
                    ]
                }
            }
        }
        points = self.timeseries_db._get_grouped_chart_points(response, query)
        self.assertEqual(points, [{"time": 1711368000, "mobile_phone": 7}])

    def test_grouped_chart_fill_previous(self):
        query = self._build_grouped_query(
            metric={"name": "count", "field": "count", "agg": "sum"},
            fill="previous",
        )
        self.assertEqual(query["__openwisp_fill"], "previous")

        def bucket(key, value=None):
            groups = {"buckets": []}
            if value is not None:
                groups["buckets"].append(
                    {"key": "mobile_phone", "value": {"doc_count": 1, "value": value}}
                )
            return {"key": key, "groups": groups}

        response = {
            "aggregations": {
                "timeseries": {
                    "buckets": [
                        bucket(1711368000000, {"value": 3}),
                        bucket(1711454400000),
                        bucket(1711540800000, {"value": 5}),
                    ]
                }
            }
        }
        points = self.timeseries_db._get_grouped_chart_points(response, query)
        self.assertEqual(
            points,
            [
                {"time": 1711368000, "mobile_phone": 3},
                {"time": 1711454400, "mobile_phone": 3},
                {"time": 1711540800, "mobile_phone": 5},
            ],
        )

    def test_grouped_chart_truncation_logs_once(self):
        query = {
            "__openwisp_metric": {"name": "clients", "field": "clients"},
            "__openwisp_group_by": "organization_id",
            "__openwisp_summary": False,
        }
        response = {
            "aggregations": {
                "timeseries": {
                    "buckets": [
                        {
                            "key": 1711368000000,
                            "groups": {
                                "sum_other_doc_count": 2,
                                "buckets": [
                                    {
                                        "key": "org-1",
                                        "value": {"value": 3},
                                    }
                                ],
                            },
                        },
                        {
                            "key": 1711368600000,
                            "groups": {
                                "sum_other_doc_count": 4,
                                "buckets": [
                                    {
                                        "key": "org-1",
                                        "value": {"value": 5},
                                    }
                                ],
                            },
                        },
                    ]
                }
            }
        }
        with self.assertLogs(
            "openwisp_monitoring.db.backends.elasticsearch.client",
            level="WARNING",
        ) as captured:
            points = self.timeseries_db._get_grouped_chart_points(response, query)
        self.assertEqual(
            points,
            [
                {"time": 1711368000, "org-1": 3},
                {"time": 1711368600, "org-1": 5},
            ],
        )
        self.assertEqual(len(captured.output), 1)
        self.assertIn('tag "organization_id"', captured.output[0])
        self.assertIn("6 document(s)", captured.output[0])

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_get_list_query_converts_raw_hits(self, mock_get_hits):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "cpu", "field_name": "usage"},
            time="1h",
            group_map={"1h": "5m"},
        )
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "cpu",
                "tags": {"host": "server1"},
                "fields": {"usage": 10, "load": 2},
            }
        )["hits"]["hits"]
        self.assertEqual(
            self.timeseries_db.get_list_query(query),
            [{"time": 1711368000, "usage": 10}],
        )

    @patch.object(DatabaseClient, "_get_paginated_hits")
    def test_get_list_query_merges_raw_hits_by_time(self, mock_get_hits):
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "traffic", "field_name": "download"},
            time="1h",
            group_map={"1h": "5m"},
            fields=["download", "upload"],
        )
        mock_get_hits.return_value = _search_response(
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "traffic",
                "fields": {"download": 10},
            },
            {
                "@timestamp": "2024-03-25T12:00:00Z",
                "measurement": "traffic",
                "fields": {"upload": 20},
            },
        )["hits"]["hits"]
        self.assertEqual(
            self.timeseries_db.get_list_query(query),
            [{"time": 1711368000, "download": 10, "upload": 20}],
        )

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {"OPTIONS": {"read_size": 2}},
    )
    def test_get_list_query_paginates_raw_chart_hits(self):
        mock_db = self._mock_db()
        mock_db.open_point_in_time.return_value = {"id": "pit-1"}
        first_timestamp = "2024-03-25T12:00:00Z"
        second_timestamp = "2024-03-25T13:00:00Z"
        third_timestamp = "2024-03-25T14:00:00Z"
        mock_db.search.side_effect = [
            _paginated_search_response(
                "pit-2",
                _search_hit(
                    {
                        "@timestamp": first_timestamp,
                        "measurement": "traffic",
                        "fields": {"download": 10},
                    },
                    [first_timestamp, 0],
                ),
                _search_hit(
                    {
                        "@timestamp": second_timestamp,
                        "measurement": "traffic",
                        "fields": {"download": 20},
                    },
                    [second_timestamp, 1],
                ),
            ),
            _paginated_search_response(
                "pit-3",
                _search_hit(
                    {
                        "@timestamp": second_timestamp,
                        "measurement": "traffic",
                        "fields": {"upload": 30},
                    },
                    [second_timestamp, 2],
                ),
                _search_hit(
                    {
                        "@timestamp": third_timestamp,
                        "measurement": "traffic",
                        "fields": {"download": 40},
                    },
                    [third_timestamp, 3],
                ),
            ),
            _paginated_search_response("pit-4"),
        ]
        query = self.timeseries_db.get_query(
            chart_type="line",
            params={"key": "traffic", "field_name": "download"},
            time="1h",
            group_map={"1h": "5m"},
            fields=["download", "upload"],
        )

        self.assertEqual(
            self.timeseries_db.get_list_query(query),
            [
                {"time": 1711368000, "download": 10, "upload": None},
                {"time": 1711371600, "download": 20, "upload": 30},
                {"time": 1711375200, "download": 40, "upload": None},
            ],
        )
        self.assertEqual(mock_db.search.call_count, 3)
        self.assertEqual(
            mock_db.search.call_args_list[1].kwargs["body"]["search_after"],
            [second_timestamp, 1],
        )
        self.assertEqual(
            mock_db.search.call_args_list[2].kwargs["body"]["search_after"],
            [third_timestamp, 3],
        )
        mock_db.close_point_in_time.assert_called_once_with(id="pit-4")

    @patch.object(DatabaseClient, "read", return_value=[{"time": 1, "data": {}}])
    def test_get_device_data_query_is_consumed_by_get_list_query(self, mock_read):
        query = self.timeseries_db.get_device_data_query(SHORT_RP, "device_data", "1")
        self.assertEqual(
            query,
            {
                "__openwisp_query_type": "device_data",
                "retention_policy": SHORT_RP,
                "measurement": "device_data",
                "pk": "1",
            },
        )
        self.assertEqual(
            self.timeseries_db.get_list_query(query), [{"time": 1, "data": {}}]
        )
        mock_read.assert_called_once_with(
            key="device_data",
            fields="data",
            tags={"pk": "1"},
            retention_policy=SHORT_RP,
            limit=1,
            order="-time",
            precision="s",
        )

    def test_validate_query_rejects_non_mapping(self):
        with self.assertRaises(ValidationError) as context:
            self.timeseries_db.validate_query("BAD")
        self.assertIn("configuration", context.exception.message_dict)

    def test_validate_query_uses_elasticsearch_validate_api(self):
        mock_db = self._mock_db()
        mock_db.indices.validate_query.return_value = {"valid": True}
        aggregate = self.timeseries_db.validate_query({"query": {"match_all": {}}})
        self.assertFalse(aggregate)
        mock_db.indices.validate_query.assert_called_once_with(
            index="openwisp2",
            body={"query": {"match_all": {}}},
            explain=True,
        )

    def test_validate_query_rejects_native_aggregations(self):
        for aggregation_key in ("aggs", "aggregations"):
            with self.subTest(
                aggregation_key=aggregation_key
            ), self.assertRaisesMessage(
                ValidationError,
                "Native Elasticsearch aggregations are not supported in chart queries",
            ):
                self.timeseries_db.validate_query(
                    {
                        "query": {"match_all": {}},
                        aggregation_key: {
                            "usage": {"avg": {"field": "indexed_fields.numeric.usage"}}
                        },
                    }
                )

    def test_validate_query_raises_validation_error_for_invalid_query(self):
        mock_db = self._mock_db()
        mock_db.indices.validate_query.return_value = {
            "valid": False,
            "error": "bad query",
        }
        with self.assertRaises(ValidationError) as context:
            self.timeseries_db.validate_query({"query": {"bad": {}}})
        self.assertIn("bad query", context.exception.message_dict["configuration"])

    def test_validate_query_handles_empty_and_missing_index(self):
        self.assertFalse(self.timeseries_db.validate_query({}))
        mock_db = self._mock_db()
        mock_db.indices.validate_query.side_effect = _api_error(
            404, {"error": "missing"}
        )
        self.assertFalse(
            self.timeseries_db.validate_query({"query": {"match_all": {}}})
        )
        mock_db.indices.validate_query.side_effect = RuntimeError("validation failed")
        with self.assertRaisesMessage(RuntimeError, "validation failed"):
            self.timeseries_db.validate_query({"query": {"match_all": {}}})

    @patch.object(
        DatabaseClient,
        "_get_data_stream_names",
        return_value=["openwisp2", "openwisp2-short"],
    )
    @patch.object(DatabaseClient, "_get_index_names", return_value=[])
    def test_delete_metric_data_calls_delete_by_query_for_streams(
        self, mock_indices, mock_streams
    ):
        mock_db = self._mock_db()
        self.timeseries_db.delete_metric_data(
            key="cpu",
            tags={"host": "server1"},
        )
        self.assertEqual(mock_db.delete_by_query.call_count, 2)
        first_call = mock_db.delete_by_query.call_args_list[0]
        self.assertEqual(first_call.kwargs["index"], "openwisp2")
        filters = first_call.kwargs["body"]["query"]["bool"]["filter"]
        self.assertIn({"term": {"measurement": "cpu"}}, filters)
        self.assertIn({"term": {"tags.host": "server1"}}, filters)
        self.assertTrue(first_call.kwargs["refresh"])
        mock_indices.assert_called_once()

    @patch.object(DatabaseClient, "_get_data_stream_names", return_value=["openwisp2"])
    @patch.object(DatabaseClient, "_get_index_names", return_value=[])
    def test_delete_metric_data_at_timestamp(self, mock_indices, mock_streams):
        mock_db = self._mock_db()
        timestamp = datetime(2026, 8, 19, 10, 30, tzinfo=timezone.utc)
        self.timeseries_db.delete_metric_data(
            key="radius_acc",
            tags={"organization_id": "org"},
            timestamp=timestamp,
        )
        filters = mock_db.delete_by_query.call_args.kwargs["body"]["query"]["bool"][
            "filter"
        ]
        serialized_timestamp = self.timeseries_db._get_timestamp(timestamp)
        self.assertIn(
            {
                "range": {
                    "@timestamp": {
                        "gte": serialized_timestamp,
                        "lte": serialized_timestamp,
                    }
                }
            },
            filters,
        )
        self.assertIn({"term": {"tags.organization_id": "org"}}, filters)

    @patch("openwisp_monitoring.utils.sleep")
    @patch.object(DatabaseClient, "_get_data_stream_names", return_value=["openwisp2"])
    @patch.object(DatabaseClient, "_get_index_names", return_value=[])
    def test_delete_metric_data_raises_on_incomplete_deletion(
        self, mock_indices, mock_streams, mock_sleep
    ):
        for response in (
            {"timed_out": True},
            {"failures": [{"cause": {"type": "version_conflict_engine_exception"}}]},
            {"version_conflicts": 2},
        ):
            with self.subTest(response=response):
                mock_db = self._mock_db()
                mock_db.delete_by_query.return_value = response
                with self.assertRaises(TimeseriesWriteException):
                    self.timeseries_db.delete_metric_data(key="cpu")
                self.assertEqual(
                    mock_db.delete_by_query.call_count,
                    MONITORING_TIMESERIES_RETRY_OPTIONS.get("max_retries"),
                )
        mock_db = self._mock_db()
        mock_db.delete_by_query.return_value = {"timed_out": False, "deleted": 1}
        self.timeseries_db.delete_metric_data(key="cpu")
        self.assertEqual(mock_db.delete_by_query.call_count, 1)

    @patch.object(DatabaseClient, "_get_data_stream_names")
    @patch.object(DatabaseClient, "_get_index_names")
    def test_delete_series_requires_filter(self, mock_indices, mock_streams):
        with self.assertRaises(ValueError):
            self.timeseries_db.delete_series()
        mock_streams.assert_not_called()
        mock_indices.assert_not_called()

    @patch.object(DatabaseClient, "_get_data_stream_names", return_value=["openwisp2"])
    @patch.object(DatabaseClient, "_get_index_names", return_value=[])
    def test_delete_by_query_handles_missing_and_other_errors(
        self, mock_indices, mock_streams
    ):
        mock_db = self._mock_db()
        delete_by_query = self.timeseries_db._delete_by_query.__wrapped__
        mock_db.delete_by_query.side_effect = _api_error(404, {"error": "missing"})
        delete_by_query(self.timeseries_db, {"match_all": {}})

        mock_db.delete_by_query.side_effect = RuntimeError("delete failed")
        with self.assertRaisesMessage(RuntimeError, "delete failed"):
            delete_by_query(self.timeseries_db, {"match_all": {}})
        mock_indices.assert_called()
        mock_streams.assert_called()


class ElasticsearchIntegrationMixin:
    @classmethod
    def _get_class_patchers(cls):
        return (
            patch.object(
                monitoring_tasks.timeseries_write,
                "delay",
                side_effect=monitoring_tasks.timeseries_write.run,
            ),
            patch.object(
                monitoring_tasks.timeseries_batch_write,
                "delay",
                side_effect=monitoring_tasks.timeseries_batch_write.run,
            ),
        )

    @classmethod
    def setUpClass(cls):
        cls._class_patchers = cls._get_class_patchers()
        started_patchers = []
        super_setup_completed = False
        try:
            for patcher in cls._class_patchers:
                patcher.start()
                started_patchers.append(patcher)
            super().setUpClass()
            super_setup_completed = True
            manage_short_retention_policy()
        except Exception:
            for patcher in reversed(started_patchers):
                patcher.stop()
            if super_setup_completed:
                super().tearDownClass()
            raise
        assert settings.TIMESERIES_DATABASE["BACKEND"].endswith("elasticsearch")

    @classmethod
    def tearDownClass(cls):
        for patcher in reversed(cls._class_patchers):
            patcher.stop()
        super().tearDownClass()


@tag("timeseries_client", "elasticsearch")
class TestElasticsearchClientIntegration(
    ElasticsearchIntegrationMixin,
    RequireTimeseriesBackendMixin,
    TestMonitoringMixin,
    TestCase,
):
    expected_backend = "elasticsearch"

    @classmethod
    def _get_class_patchers(cls):
        return super()._get_class_patchers() + (
            patch.object(
                device_tasks.write_device_metrics,
                "delay",
                side_effect=device_tasks.write_device_metrics.run,
            ),
        )

    def test_metric_write_and_read_round_trip(self):
        metric = self._create_general_metric(name="load")
        self._write_metric(metric, 50, check=False)
        points = self._read_metric(metric)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 50)

    @patch.object(Metric, "_notify_users")
    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_rejected_batch_document_does_not_block_other_metric_alerts(
        self, warning, notify
    ):
        cpu = self._create_general_metric(name="batch-cpu")
        self._create_alert_settings(
            metric=cpu, custom_operator=">", custom_threshold=90, custom_tolerance=0
        )
        data = [
            {
                "name": cpu.key,
                "values": {cpu.field_name: 98.0},
                "tags": cpu.tags,
                "metric": cpu.pk,
                "check_threshold_kwargs": {"value": 98.0},
            },
            {
                "name": "invalid-timestamp",
                "values": {"value": 1},
                "timestamp": "not-a-date",
                "metric": None,
            },
        ]
        monitoring_tasks.timeseries_batch_write.run(data)
        warning.assert_called()
        notify.assert_called_once()
        cpu.refresh_from_db()
        self.assertFalse(cpu.is_healthy)
        self.assertEqual(self._read_metric(cpu)[0][cpu.field_name], 98.0)

    @patch("openwisp_monitoring.db.backends.elasticsearch.client.logger.warning")
    def test_rejected_document_does_not_stop_later_bulk_chunks(self, warning):
        timestamp = now().replace(microsecond=0)
        data = [
            {"name": "bulk-test", "values": {"value": 0}, "timestamp": "not-a-date"}
        ]
        data.extend(
            {
                "name": "bulk-test",
                "values": {"value": value},
                "timestamp": timestamp - timedelta(seconds=value),
            }
            for value in range(501)
        )
        timeseries_db.batch_write(data)
        warning.assert_called_once()
        points = timeseries_db.read("bulk-test", "value", {}, limit=None)
        self.assertEqual(len(points), 501)
        self.assertEqual({point["value"] for point in points}, set(range(501)))

    def test_default_chart_excludes_future_points(self):
        metric = self._create_object_metric(name="disk", configuration="disk")
        chart = self._create_chart(metric=metric, test_data=False, configuration="disk")
        metric.write(25.0, time=now() - timedelta(minutes=30), check=False)
        metric.write(95.0, time=now() + timedelta(days=3650), check=False)
        data = self._read_chart(chart, time="1d", timezone="UTC")
        self.assertLessEqual(len(data["x"]), 146)
        self.assertEqual(data["summary"], {"disk_usage": 25.0})

    @patch.dict(
        "openwisp_monitoring.db.backends.elasticsearch.client.TIMESERIES_DB",
        {"OPTIONS": {"read_size": 2}},
    )
    def test_paginated_read_and_raw_chart_round_trip(self):
        measurement = "paginated_round_trip"
        tags = {"object_id": "paginated-round-trip"}
        first_timestamp = now().replace(microsecond=0) - timedelta(minutes=3)
        second_timestamp = first_timestamp + timedelta(minutes=1)
        third_timestamp = second_timestamp + timedelta(minutes=1)
        timeseries_db.write(
            measurement,
            {"value": 10, "related": 0},
            tags=tags,
            timestamp=first_timestamp,
        )
        timeseries_db.write(
            measurement,
            {"value": 20},
            tags=tags,
            timestamp=second_timestamp,
        )
        timeseries_db.write(
            measurement,
            {"related": 100},
            tags=tags,
            timestamp=second_timestamp,
        )
        timeseries_db.write(
            measurement,
            {"value": 30, "related": 0},
            tags=tags,
            timestamp=third_timestamp,
        )

        self.assertEqual(
            timeseries_db.read(
                measurement,
                "value",
                tags,
                where=[("related", ">", 50)],
                limit=1,
            ),
            [{"time": int(second_timestamp.timestamp()), "value": 20}],
        )
        query = {
            "size": 2,
            "query": timeseries_db._build_base_query(
                key=measurement,
                tags=tags,
            ),
            "sort": [{"@timestamp": {"order": "asc"}}],
            "__index": timeseries_db.db_name,
            "__openwisp_query_type": "raw_chart",
            "__openwisp_fields": ["value", "related"],
        }
        self.assertEqual(
            timeseries_db.get_list_query(query),
            [
                {
                    "time": int(first_timestamp.timestamp()),
                    "value": 10,
                    "related": 0,
                },
                {
                    "time": int(second_timestamp.timestamp()),
                    "value": 20,
                    "related": 100,
                },
                {
                    "time": int(third_timestamp.timestamp()),
                    "value": 30,
                    "related": 0,
                },
            ],
        )

    def test_sparse_raw_chart_keeps_traces_aligned(self):
        chart = self._create_chart(test_data=False, configuration="multiple_test")
        first_metric = chart.metric
        second_metric = self._create_object_metric(
            name="test metric 2",
            key=first_metric.key,
            field_name="value2",
            content_object=first_metric.content_object,
        )
        timestamp = now().replace(microsecond=0)
        first_metric.write(1, time=timestamp - timedelta(minutes=2), check=False)
        second_metric.write(2, time=timestamp - timedelta(minutes=1), check=False)

        data = self._read_chart(chart)
        traces = dict(data["traces"])
        self.assertEqual(traces[first_metric.field_name], [1, None])
        self.assertEqual(traces[second_metric.field_name], [None, 2])
        for trace in traces.values():
            self.assertEqual(len(trace), len(data["x"]))

    def test_read_keeps_same_timestamp_series_separate(self):
        timestamp = now().replace(microsecond=0)
        timeseries_db.batch_write(
            [
                {
                    "name": "series_cpu",
                    "values": {"usage": 72},
                    "tags": {"host": "router1", "ifname": "eth0"},
                    "timestamp": timestamp,
                },
                {
                    "name": "series_cpu",
                    "values": {"load": 1},
                    "tags": {"ifname": "eth0", "host": "router1"},
                    "timestamp": timestamp,
                },
                {
                    "name": "series_memory",
                    "values": {"usage": 91},
                    "tags": {"host": "router1", "ifname": "eth0"},
                    "timestamp": timestamp,
                },
                {
                    "name": "series_cpu",
                    "values": {"usage": 55},
                    "tags": {"host": "router2", "ifname": "eth0"},
                    "timestamp": timestamp,
                },
            ]
        )

        self.assertEqual(
            timeseries_db.read(
                "series_cpu,series_memory",
                ["usage", "load"],
                {},
            ),
            [
                {"time": int(timestamp.timestamp()), "usage": 72, "load": 1},
                {"time": int(timestamp.timestamp()), "usage": 91},
                {"time": int(timestamp.timestamp()), "usage": 55},
            ],
        )

    def test_retried_writes_are_idempotent(self):
        timestamp = now()
        tags = {"object_id": "idempotent-write-test"}
        write_kwargs = {
            "tags": tags,
            "timestamp": timestamp,
            "operation_id": "single-operation",
        }
        timeseries_db.write("single_retry", {"value": 1}, **write_kwargs)
        timeseries_db.write("single_retry", {"value": 1}, **write_kwargs)
        single_count = timeseries_db.db.count(
            index=timeseries_db.db_name,
            query={"term": {"measurement": "single_retry"}},
        )["count"]
        self.assertEqual(single_count, 1)

        batch_item = {
            "name": "batch_retry",
            "values": {"value": 1},
            "tags": tags,
            "timestamp": timestamp,
            "operation_id": "batch-operation-1",
        }
        retry_batch = [
            batch_item,
            {**batch_item, "operation_id": "batch-operation-2"},
        ]
        timeseries_db.batch_write([batch_item])
        timeseries_db.batch_write(retry_batch)
        timeseries_db.batch_write(retry_batch)
        batch_count = timeseries_db.db.count(
            index=timeseries_db.db_name,
            query={"term": {"measurement": "batch_retry"}},
        )["count"]
        self.assertEqual(batch_count, 2)

    def test_field_types_are_stable_across_measurements(self):
        timestamp = now()
        tags = {"object_id": "field-type-test"}
        samples = (
            ("wifi_clients", "00:11:22:33:44:55"),
            ("wifi_clients_max", 3),
        )
        for order in ("keyword-first", "numeric-first"):
            with self.subTest(order=order):
                client = DatabaseClient(
                    db_name=f"{timeseries_db.db_name}-field-types-{order}"
                )
                client.create_database()
                try:
                    write_order = samples if order == "keyword-first" else samples[::-1]
                    for measurement, value in write_order:
                        client.write(
                            measurement,
                            {"clients": value},
                            tags=tags,
                            timestamp=timestamp,
                        )
                    response = client.db.search(
                        index=client.db_name,
                        query={"match_all": {}},
                    )
                    for hit in response["hits"]["hits"]:
                        self.assertIn("fields", hit["_source"])
                        self.assertNotIn("indexed_fields", hit["_source"])
                    wifi_clients = client.read(
                        "wifi_clients",
                        ["clients"],
                        tags,
                        limit=None,
                    )
                    self.assertEqual(
                        wifi_clients[0]["clients"],
                        "00:11:22:33:44:55",
                    )
                    healthy_points = client.read(
                        "wifi_clients_max",
                        ["clients"],
                        tags,
                        where=[("clients", "<", 10)],
                        limit=None,
                    )
                    self.assertEqual(
                        healthy_points[0]["clients"],
                        3,
                    )
                    self.assertEqual(
                        client.read(
                            "wifi_clients_max",
                            ["clients"],
                            tags,
                            where=[("clients", ">", 10)],
                            limit=None,
                        ),
                        [],
                    )
                finally:
                    client.drop_database()

    def test_large_device_data_snapshot_round_trip(self):
        device_id = "large-device-data"
        snapshot = json.dumps({"payload": "x" * 9000})
        timeseries_db.write(
            "device_data",
            {"data": snapshot},
            tags={"pk": device_id},
            retention_policy=SHORT_RP,
        )
        query = timeseries_db.get_device_data_query(
            SHORT_RP,
            "device_data",
            device_id,
        )
        points = timeseries_db.get_list_query(query, precision=None)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["data"], snapshot)

    def test_metric_read_omit_since(self):
        metric = self._create_general_metric(name="historical-load")
        metric.write(50, time=now() - timedelta(days=2), current=False)
        points = self._read_metric(metric, limit=None)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 50)

    def test_metric_read_order_and_same_key_different_fields(self):
        metric = self._create_general_metric(name="load")
        self._write_metric(metric, 30, check=False)
        self._write_metric(metric, 40, check=False, time=now() - timedelta(hours=2))
        ascending = self._read_metric(metric, limit=2, order="time")
        descending = self._read_metric(metric, limit=2, order="-time")
        self.assertEqual([point["value"] for point in ascending], [40, 30])
        self.assertEqual([point["value"] for point in descending], [30, 40])
        download = self._create_general_metric(
            name="traffic (download)",
            key="traffic",
            field_name="download",
        )
        upload = self._create_general_metric(
            name="traffic (upload)",
            key="traffic",
            field_name="upload",
        )
        timestamp = now() - timedelta(hours=1)
        self._write_metric(download, 200, check=False, time=timestamp)
        self._write_metric(upload, 100, check=False, time=timestamp)
        self.assertEqual(self._read_metric(download, order="-time")[0]["download"], 200)
        self.assertEqual(self._read_metric(upload, order="-time")[0]["upload"], 100)

    def test_metric_read_limit_applies_to_latest_point_only(self):
        metric = self._create_general_metric(
            name="optional-field-metric",
            configuration="test_alert_field",
        )
        old_time = now() - timedelta(hours=2)
        new_time = now() - timedelta(hours=1)
        metric.write(
            10,
            extra_values={"test_related_1": 100},
            time=old_time,
            check=False,
        )
        metric.write(20, time=new_time, check=False)
        points = self._read_metric(
            metric,
            limit=1,
            order="-time",
            extra_fields="*",
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0][metric.field_name], 20)
        self.assertNotIn("test_related_1", points[0])

    def test_metric_batch_write_round_trip(self):
        metric = self._create_general_metric(name="batch-load")
        Metric.batch_write(
            [
                (
                    metric,
                    {
                        "value": 11,
                        "time": now() - timedelta(minutes=5),
                        "current": False,
                    },
                ),
                (
                    metric,
                    {
                        "value": 22,
                        "time": now(),
                        "current": False,
                    },
                ),
            ]
        )
        values = self._read_metric(metric, limit=2, order="time")
        self.assertEqual([point["value"] for point in values], [11, 22])

    @patch.object(monitoring_settings, "TOLERANCE_INTERVAL", 300)
    def test_alert_tolerance_uses_read_contract(self):
        self._create_admin()
        metric = self._create_general_metric(name="load")
        self._create_alert_settings(
            metric=metric,
            custom_operator=">",
            custom_threshold=90,
            custom_tolerance=5,
        )
        base_time = now().replace(second=0, microsecond=0)
        with freeze_time(base_time):
            metric.write(99)
        with freeze_time(base_time + timedelta(minutes=2)):
            metric.write(99)
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, True)
        self.assertEqual(Notification.objects.count(), 0)
        with freeze_time(base_time + timedelta(minutes=6)):
            metric.write(99)
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, False)
        self.assertEqual(Notification.objects.count(), 1)

    @patch.object(monitoring_settings, "TOLERANCE_INTERVAL", 60)
    def test_alert_tolerance_uses_unselected_related_field(self):
        self._create_admin()
        metric = self._create_general_metric(configuration="test_alert_field")
        self._create_alert_settings(
            metric=metric,
            custom_operator=">",
            custom_threshold=30,
            custom_tolerance=1,
        )
        base_time = now().replace(second=0, microsecond=0)
        with freeze_time(base_time):
            metric.write(10, extra_values={"test_related_2": 35})
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, True)
        self.assertEqual(Notification.objects.count(), 0)
        with freeze_time(base_time + timedelta(seconds=61)):
            metric.write(10, extra_values={"test_related_2": 35})
        metric.refresh_from_db(fields=["is_healthy", "is_healthy_tolerant"])
        self.assertEqual(metric.is_healthy, False)
        self.assertEqual(metric.is_healthy_tolerant, False)
        self.assertEqual(Notification.objects.count(), 1)

    def test_chart_read_default_query_round_trip(self):
        chart = self._create_chart(configuration="dummy")
        data = self._read_chart(chart)
        self.assertIn("x", data)
        self.assertIn("traces", data)
        self.assertEqual(len(data["x"]), 3)
        self.assertEqual(data["traces"], [("value", [3, 6, 9])])
        self.assertEqual(data["summary"], {"value": None})

    def test_chart_top_fields_round_trip(self):
        metric = self._create_object_metric(
            name="applications",
            configuration="get_top_fields",
        )
        chart = Chart(metric=metric, configuration="histogram")
        self.assertEqual(chart.get_top_fields(number=3), [])
        metric.write(
            None,
            extra_values={
                "http2": 100,
                "ssh": 90,
                "udp": 80,
                "spdy": 70,
            },
        )
        self.assertEqual(chart.get_top_fields(number=3), ["http2", "ssh", "udp"])

    def test_chart_top_fields_aggregates_all_documents(self):
        metric = self._create_object_metric(
            name="top-fields-all-documents",
            configuration="get_top_fields",
        )
        chart = Chart(metric=metric, configuration="histogram")
        metric.write(None, extra_values={"http2": 100, "ssh": 0})
        metric.write(None, extra_values={"http2": 0, "ssh": 200})
        self.assertEqual(chart.get_top_fields(number=1), ["ssh"])

    def test_ping_uptime_chart_summary_round_trip(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        timestamp = now()
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.2, "rtt_avg": 2.4, "rtt_max": 3.6},
            time=timestamp - timedelta(days=2),
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.1, "rtt_avg": 2.1, "rtt_max": 3.1},
            time=timestamp - timedelta(days=1),
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=timestamp,
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_chart_summary_does_not_sum_split_tag_series(self):
        metric = self._create_object_metric(name="disk", configuration="disk")
        timestamp = now()
        timeseries_db.write(
            metric.key,
            {metric.field_name: 75},
            tags=metric.tags,
            timestamp=timestamp - timedelta(days=2),
        )
        tags = {**metric.tags, "host": "openwisp-staging"}
        timeseries_db.write(
            metric.key,
            {metric.field_name: 76},
            tags=tags,
            timestamp=timestamp,
        )
        chart = Chart(metric=metric, configuration="disk")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        self.assertEqual(data["summary"], {"disk_usage": 75.5})

    def test_chart_read_does_not_hide_split_tag_series(self):
        metric = self._create_object_metric(name="disk", configuration="disk")
        timestamp = now()
        timeseries_db.write(
            metric.key,
            {metric.field_name: 75},
            tags=metric.tags,
            timestamp=timestamp - timedelta(days=2),
        )
        tags = {**metric.tags, "host": "openwisp-staging"}
        timeseries_db.write(
            metric.key,
            {metric.field_name: 76},
            tags=tags,
            timestamp=timestamp,
        )
        chart = Chart(metric=metric, configuration="disk")
        chart.full_clean()
        chart.save()
        data = self._read_chart(chart, time="7d")
        values = [value for value in data["traces"][0][1] if value is not None]
        self.assertEqual(values, [75.0, 76.0])

    def test_ping_uptime_chart_uses_uniform_10_minute_buckets_for_1d(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        base_time = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=5, second=0, microsecond=0)
        )
        range_start = base_time - timedelta(days=1) + timedelta(minutes=2)
        range_end = base_time + timedelta(minutes=2)
        timestamps = [
            base_time - timedelta(minutes=30),
            base_time - timedelta(minutes=20),
            base_time - timedelta(minutes=10),
            base_time,
        ]
        for timestamp in timestamps:
            metric.write(
                1,
                extra_values={
                    "loss": 0,
                    "rtt_min": 1.0,
                    "rtt_avg": 2.0,
                    "rtt_max": 3.0,
                },
                time=timestamp,
            )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=range_end.strftime("%Y-%m-%d %H:%M:%S"),
            timezone="UTC",
        )
        non_null_points = [
            datetime.strptime(timestamp, "%Y-%m-%d %H:%M")
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]
        self.assertGreaterEqual(len(non_null_points), 1)
        self.assertTrue(all(point.minute % 10 == 0 for point in non_null_points))
        if len(non_null_points) > 1:
            self.assertEqual(
                {
                    int((current - previous).total_seconds())
                    for previous, current in zip(non_null_points, non_null_points[1:])
                },
                {600},
            )
        self.assertEqual(
            non_null_points[-1].strftime("%Y-%m-%d %H:%M"),
            base_time.replace(minute=0).strftime("%Y-%m-%d %H:%M"),
        )
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_wifi_clients_chart_uses_uniform_10_minute_buckets_for_1d(self):
        metric = self._create_object_metric(
            name="wifi associations",
            key="hostapd",
            field_name="mac",
            extra_tags={"ifname": "wlan0"},
        )
        range_start = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=7, second=0, microsecond=0)
        )
        for minutes, mac in (
            (1, "00:14:5c:00:00:01"),
            (11, "00:14:5c:00:00:02"),
            (21, "00:14:5c:00:00:03"),
        ):
            metric.write(mac, time=range_start + timedelta(minutes=minutes))
        chart = Chart(metric=metric, configuration="wifi_clients")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=(range_start + timedelta(minutes=30)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            timezone="UTC",
        )
        non_null_points = [
            datetime.strptime(timestamp, "%Y-%m-%d %H:%M")
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]
        self.assertGreaterEqual(len(non_null_points), 1)
        self.assertTrue(all(point.minute % 10 == 0 for point in non_null_points), data)
        self.assertEqual(data["summary"], {"wifi_clients": 3})

    def test_access_tech_chart_keeps_sparse_range_buckets(self):
        metric = self._create_object_metric(
            name="access technology",
            key="signal",
            field_name="access_tech",
            configuration="access_tech",
            extra_tags={"ifname": "wwan0"},
        )
        range_start = (
            (now() - timedelta(days=1))
            .astimezone(timezone.utc)
            .replace(hour=10, minute=7, second=0, microsecond=0)
        )
        metric.write(4, time=range_start + timedelta(minutes=1))
        metric.write(4, time=range_start + timedelta(minutes=11))
        chart = Chart(metric=metric, configuration="access_tech")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=range_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=(range_start + timedelta(minutes=60)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            timezone="UTC",
        )
        non_null_values = [value for value in data["traces"][0][1] if value is not None]
        self.assertEqual(non_null_values, [4, 4])
        self.assertGreaterEqual(len(data["x"]), 6, data)

    def test_ping_uptime_chart_zoom_range_uses_request_timezone(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        request_day = (now() - timedelta(days=1)).astimezone(timezone.utc).date()
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=datetime(
                request_day.year,
                request_day.month,
                request_day.day,
                4,
                40,
                tzinfo=timezone.utc,
            ),
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="1d",
            start_date=f"{request_day:%Y-%m-%d} 10:00:00",
            end_date=f"{request_day:%Y-%m-%d} 11:00:00",
            timezone="Asia/Kolkata",
        )
        self.assertIn("x", data)
        self.assertTrue(data["traces"], data)
        self.assertEqual(data["traces"][0][0], "uptime")
        self.assertIn(100.0, data["traces"][0][1])
        self.assertEqual(data["summary"], {"uptime": 100.0})

    def test_ping_uptime_chart_daily_window_uses_request_timezone(self):
        metric = self._create_object_metric(name="ping", configuration="ping")
        india_timezone = timezone(timedelta(hours=5, minutes=30))
        write_day = (now() - timedelta(days=2)).astimezone(timezone.utc).date()
        write_time = datetime(
            write_day.year,
            write_day.month,
            write_day.day,
            20,
            0,
            tzinfo=timezone.utc,
        )
        local_midnight = write_time.astimezone(india_timezone).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        window_start = local_midnight - timedelta(days=1)
        window_end = local_midnight + timedelta(
            days=1,
            hours=23,
            minutes=59,
            seconds=59,
        )
        metric.write(
            1,
            extra_values={"loss": 0, "rtt_min": 1.0, "rtt_avg": 2.0, "rtt_max": 3.0},
            time=write_time,
        )
        chart = Chart(metric=metric, configuration="uptime")
        chart.full_clean()
        chart.save()
        data = self._read_chart(
            chart,
            time="30d",
            start_date=window_start.strftime("%Y-%m-%d %H:%M:%S"),
            end_date=window_end.strftime("%Y-%m-%d %H:%M:%S"),
            timezone="Asia/Kolkata",
        )
        non_null_points = [
            timestamp
            for timestamp, value in zip(data["x"], data["traces"][0][1])
            if value is not None
        ]
        self.assertEqual(non_null_points, [local_midnight.strftime("%Y-%m-%d %H:%M")])

    def test_grouped_chart_counts_distinct_values_per_tag(self):
        timestamp = now()
        device = {"content_type": "config.device", "object_id": "device-1"}
        other_device = {"content_type": "config.device", "object_id": "device-2"}
        sessions = (
            ({**device, "method": "mobile_phone"}, "user1"),
            ({**device, "method": "mobile_phone"}, "user2"),
            ({**device, "method": "mobile_phone"}, "user2"),
            ({**device, "method": "email"}, "user3"),
            ({**other_device, "method": "email"}, "user4"),
        )
        for tags, username in sessions:
            timeseries_db.write(
                "radius_acc",
                {"username": username},
                tags=tags,
                timestamp=timestamp,
            )
        query = timeseries_db.get_query(
            chart_type="stackedbar+lines",
            params={
                "key": "radius_acc",
                "time": timestamp - timedelta(days=1),
                **device,
            },
            time="30d",
            group_map={"30d": "1d"},
            query={
                "__openwisp_query_type": "grouped_chart",
                "aggregate": True,
                "group_by": "method",
                "metric": {
                    "name": "sessions",
                    "field": "username",
                    "agg": "cardinality",
                },
            },
        )
        values = {}
        for point in timeseries_db.get_list_query(query):
            for key, value in point.items():
                if key != "time" and value:
                    values[key] = value
        # user2 is counted once and the session of device-2 is not counted
        self.assertEqual(values, {"mobile_phone": 2, "email": 1})

    def test_delete_metric_data_and_delete_series_round_trip(self):
        general_metric = self._create_general_metric(name="delete-general")
        object_metric = self._create_object_metric(name="delete-object")
        short_metric = self._create_general_metric(name="delete-short")
        self._write_metric(general_metric, 100, check=False)
        self._write_metric(object_metric, 50, check=False)
        self._write_metric(short_metric, 75, check=False, retention_policy=SHORT_RP)
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(self._read_metric(object_metric)[0]["value"], 50)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"],
            75,
        )
        timeseries_db.delete_series(key=object_metric.key, tags=object_metric.tags)
        self.assertEqual(self._read_metric(object_metric), [])
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"],
            75,
        )
        timeseries_db.delete_metric_data(key=general_metric.key)
        self.assertEqual(self._read_metric(general_metric), [])
        timeseries_db.delete_metric_data(key=short_metric.key)
        self.assertEqual(self._read_metric(short_metric, retention_policy=SHORT_RP), [])

    def test_delete_metric_data_at_same_millisecond_preserves_other_points(self):
        def to_microseconds(timestamp):
            return int(timestamp.timestamp()) * 1000000 + timestamp.microsecond

        client = DatabaseClient(db_name="delete-same-millisecond-db").attach_queries(
            timeseries_db.queries
        )
        client.drop_database()
        client.create_database()
        self.addCleanup(client.drop_database)
        measurement = "delete-same-millisecond"
        tags = {"object_id": "same-millisecond"}
        first_timestamp = datetime(2026, 8, 19, 10, 30, 0, 100, tzinfo=timezone.utc)
        second_timestamp = datetime(2026, 8, 19, 10, 30, 0, 900, tzinfo=timezone.utc)
        client.write(
            measurement,
            {"value": 10},
            tags=tags,
            timestamp=first_timestamp,
        )
        client.write(
            measurement,
            {"value": 20},
            tags=tags,
            timestamp=second_timestamp,
        )
        self.assertEqual(
            client.read(measurement, "value", tags, precision="u"),
            [
                {"time": to_microseconds(first_timestamp), "value": 10},
                {"time": to_microseconds(second_timestamp), "value": 20},
            ],
        )
        client.delete_metric_data(
            key=measurement,
            tags=tags,
            timestamp=first_timestamp,
        )
        self.assertEqual(
            client.read(measurement, "value", tags, precision="u"),
            [{"time": to_microseconds(second_timestamp), "value": 20}],
        )

    def test_delete_metric_data_without_filters_clears_default_and_short_streams(self):
        general_metric = self._create_general_metric(name="delete-all-general")
        short_metric = self._create_general_metric(name="delete-all-short")
        self._write_metric(general_metric, 100, check=False)
        self._write_metric(short_metric, 75, check=False, retention_policy=SHORT_RP)
        self.assertEqual(self._read_metric(general_metric)[0]["value"], 100)
        self.assertEqual(
            self._read_metric(short_metric, retention_policy=SHORT_RP)[0]["value"],
            75,
        )
        timeseries_db.delete_metric_data()
        self.assertEqual(self._read_metric(general_metric), [])
        self.assertEqual(self._read_metric(short_metric, retention_policy=SHORT_RP), [])

    def test_retention_policy_utilities_match_current_backend_behavior(self):
        manage_default_retention_policy()
        manage_short_retention_policy()
        policies = timeseries_db.get_list_retention_policies()
        self.assertEqual(len(policies), 2)
        self.assertEqual(policies[0]["name"], DEFAULT_RP)
        self.assertEqual(policies[0]["default"], True)
        self.assertEqual(policies[0]["duration"], "94608000s")
        self.assertEqual(policies[0]["replication"], 1)
        self.assertEqual(policies[1]["name"], SHORT_RP)
        self.assertEqual(policies[1]["default"], False)
        self.assertEqual(policies[1]["duration"], "86400s")
        self.assertEqual(policies[1]["replication"], 1)

    @capture_stderr()
    def test_write_failure_raises_timeseries_exception(self):
        mock_db = MagicMock()
        mock_db.index.side_effect = RuntimeError("write failed")
        with patch.dict(timeseries_db.__dict__, {"db": mock_db}), self.assertRaises(
            TimeseriesWriteException
        ):
            timeseries_db.write("test_write", {"value": 1})


@tag("timeseries_client", "elasticsearch")
class TestElasticsearchCheckIntegration(
    ElasticsearchIntegrationMixin,
    RequireTimeseriesBackendMixin,
    AutoWifiClientCheck,
    AutoDataCollectedCheck,
    TestDeviceMonitoringMixin,
    TransactionTestCase,
):
    _WIFI_CLIENTS = next(
        path
        for path, _name, _setting in check_settings.CHECK_CLASSES
        if path.endswith(".WifiClients")
    )
    _DATA_COLLECTED = next(
        path
        for path, _name, _setting in check_settings.CHECK_CLASSES
        if path.endswith(".DataCollected")
    )
    expected_backend = "elasticsearch"

    def _create_device(self, monitoring_status="ok", *args, **kwargs):
        device = super()._create_device(*args, **kwargs)
        device.monitoring.status = monitoring_status
        device.monitoring.save()
        return device

    def test_wifi_clients_check_round_trip(self):
        device = self._create_device()
        device_data = DeviceData(pk=device.pk)
        device_data.data = {"interfaces": []}
        sample_data = self._data()
        sample_data.pop("resources")
        device_data.writer.write(sample_data, current=False)
        raw_metric = Metric.objects.filter(
            key="wifi_clients",
            object_id=device.pk,
        ).first()
        self.assertIsNotNone(
            raw_metric,
            list(
                Metric.objects.filter(object_id=device.pk).values_list(
                    "key",
                    flat=True,
                )
            ),
        )
        self.assertGreaterEqual(len(self._read_metric(raw_metric, limit=None)), 1)
        check = Check.objects.get(
            name="WiFi Clients",
            check_type=self._WIFI_CLIENTS,
            content_type=ContentType.objects.get_for_model(Device),
            object_id=device.pk,
        )
        result = check.perform_check()
        self.assertEqual(result, {"wifi_clients_min": 3, "wifi_clients_max": 3})
        for key in ("wifi_clients_min", "wifi_clients_max"):
            metric = Metric.objects.get(key=key, object_id=device_data.id)
            points = self._read_metric(metric, limit=None)
            self.assertEqual(len(points), 1)
            self.assertEqual(points[0]["clients"], 3)

    def test_wifi_clients_check_counts_distinct_clients_exactly(self):
        # more than the default precision_threshold of the cardinality
        # aggregation, which would return an approximate result
        clients_count = 4000
        device = self._create_device()
        timestamp = now()
        timeseries_db.batch_write(
            [
                {
                    "name": "wifi_clients",
                    "values": {
                        "clients": (f"00:00:00:00:{index // 256:02x}:{index % 256:02x}")
                    },
                    "tags": {
                        "content_type": Device._meta.label_lower,
                        "object_id": str(device.pk),
                    },
                    "timestamp": timestamp,
                }
                for index in range(clients_count)
            ]
        )
        check = Check.objects.get(
            name="WiFi Clients",
            check_type=self._WIFI_CLIENTS,
            content_type=ContentType.objects.get_for_model(Device),
            object_id=device.pk,
        )
        result = check.perform_check()
        self.assertEqual(
            result,
            {"wifi_clients_min": clients_count, "wifi_clients_max": clients_count},
        )

    def test_data_collected_check_round_trip(self):
        device = self._create_device()
        device_data = DeviceData(pk=device.pk)
        device_data.data = {"interfaces": []}
        sample_data = self._data()
        sample_data.pop("resources")
        device_data.writer.write(sample_data, current=False)
        cache.clear()
        self.assertGreater(len(DeviceData(pk=device.pk).data["interfaces"]), 0)
        passive_metric = device.monitoring.related_metrics.exclude(
            configuration__in=device.monitoring.get_active_metrics()
        ).first()
        self.assertIsNotNone(
            passive_metric,
            list(
                device.monitoring.related_metrics.values_list(
                    "configuration",
                    "key",
                )
            ),
        )
        self.assertGreaterEqual(len(self._read_metric(passive_metric, limit=None)), 1)
        check = Check.objects.create(
            name="Data Collected",
            check_type=self._DATA_COLLECTED,
            content_type=ContentType.objects.get_for_model(Device),
            object_id=device.pk,
        )
        result = check.perform_check()
        self.assertEqual(result, {"data_collected": 1})
        metric = Metric.objects.get(key="data_collected", object_id=device_data.id)
        points = self._read_metric(metric, retention_policy=SHORT_RP)
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["data_collected"], 1)


@tag("timeseries_client", "elasticsearch")
class TestElasticsearchDeviceApiIntegration(
    ElasticsearchIntegrationMixin,
    RequireTimeseriesBackendMixin,
    TestDeviceMonitoringMixin,
    TestCase,
):
    expected_backend = "elasticsearch"

    @classmethod
    def _get_class_patchers(cls):
        return super()._get_class_patchers() + (
            patch.object(
                device_tasks.write_device_metrics,
                "delay",
                side_effect=device_tasks.write_device_metrics.run,
            ),
        )

    def test_device_metric_post_and_get_round_trip(self):
        device_data = self.create_test_data()
        device = self.device_model.objects.get(pk=device_data.pk)
        response = self.client.get(
            f"{self._url(device.pk, device.key)}&time=1d&status=1&timezone=Asia/Kolkata"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("data", response.data)
        self.assertEqual(response.data["data"], device_data.data)
        self.assertIn("charts", response.data)
        self.assertGreater(len(response.data["charts"]), 0)
        for chart in response.data["charts"]:
            self.assertIn("traces", chart)
            self.assertIn("summary", chart)
            self.assertIn("summary_labels", chart)
            self.assertIn("colors", chart)

    def test_device_metric_csv_export_round_trip(self):
        device_data = self.create_test_data(no_resources=True)
        device = self.device_model.objects.get(pk=device_data.pk)
        response = self.client.get(f"{self._url(device.pk, device.key)}&csv=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get("Content-Disposition"), "attachment; filename=data.csv"
        )
        self.assertEqual(response.get("Content-Type"), "text/csv")
        rows = response.content.decode("utf8").strip().split("\n")
        header = rows[0].strip().split(",")
        self.assertEqual(header[0], "time")
        self.assertIn("wifi_clients - WiFi clients: wlan0", header)
        self.assertIn("download - Traffic: wlan0", header)
        self.assertTrue(any(row.strip() for row in rows[1:]))

    def test_dashboard_timeseries_endpoint_round_trip(self):
        path = reverse("monitoring_general:api_dashboard_timeseries")
        org = self._create_org(name="org1", slug="org1")
        metric = self._create_general_metric(
            name="wifi_clients",
            configuration="general_clients",
            field_name="clients",
            main_tags={"ifname": "wlan0"},
            extra_tags={"organization_id": str(org.id)},
        )
        metric.write("00:23:4a:00:00:00")
        self.client.force_login(self._create_admin())
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn("x", response.data)
        self.assertIn("charts", response.data)
        chart = response.data["charts"][0]
        self.assertEqual(chart["traces"][0][0], "wifi_clients")
        self.assertEqual(chart["traces"][0][1][-1], 1)
        self.assertEqual(chart["summary"]["wifi_clients"], 1)
