"""Check monitoring full-suite configuration selection."""

import contextlib
import io
import os
import runpy
import subprocess
import sys
import unittest
from unittest.mock import patch


class TestFullSuite(unittest.TestCase):
    def test_full_suite_selects_backend_and_transport(self):
        cases = (
            ("influxdb", "0", 5, True),
            ("influxdb2", "", 5, True),
            ("elasticsearch", "", 4, False),
            ("influxdb2", "1", 4, False),
        )
        for backend, udp, count, sample in cases:
            with self.subTest(backend=backend, udp=udp):
                with patch.dict(
                    os.environ,
                    {
                        "TIMESERIES_BACKEND": backend,
                        "TIMESERIES_UDP": udp,
                        "SAMPLE_APP": "1",
                    },
                ), patch.object(sys, "path", sys.path[:]):
                    runner = runpy.run_path("runtests")
                    with patch("subprocess.run") as run:
                        runner["run_full_suite"]()
                calls = run.call_args_list
                self.assertEqual(len(calls), count)
                self.assertEqual(calls[1].kwargs["env"]["TIMESERIES_BACKEND"], backend)
                self.assertNotIn("SAMPLE_APP", calls[1].kwargs["env"])
                self.assertEqual(
                    calls[1].kwargs["env"].get("TIMESERIES_UDP"),
                    "1" if udp == "1" else None,
                )
                if sample:
                    self.assertEqual(calls[2].kwargs["env"]["SAMPLE_APP"], "1")

    def test_full_suite_rejects_invalid_backend_configuration(self):
        for backend, udp in (("invalid", ""), ("elasticsearch", "1")):
            with self.subTest(backend=backend, udp=udp):
                with patch.dict(
                    os.environ,
                    {"TIMESERIES_BACKEND": backend, "TIMESERIES_UDP": udp},
                ), patch.object(sys, "path", sys.path[:]):
                    runner = runpy.run_path("runtests")
                    with patch("subprocess.run") as run:
                        with self.assertRaises(ValueError):
                            runner["run_full_suite"]()
                    run.assert_not_called()

    def test_full_suite_stops_on_coverage_failure(self):
        with patch.dict(os.environ), patch.object(sys, "path", sys.path[:]):
            runner = runpy.run_path("runtests")
            failure = subprocess.CalledProcessError(1, "coverage")
            with patch("subprocess.run", side_effect=[None, failure]) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    runner["run_full_suite"]()
            self.assertEqual(run.call_count, 2)
            self.assertTrue(run.call_args_list[1].kwargs["check"])

    def test_focused_label_dispatches_to_django(self):
        label = "openwisp_monitoring.check.tests.test_models"
        with patch.dict(os.environ, {"SAMPLE_APP": "1"}), patch.object(
            sys, "path", sys.path[:]
        ), patch.object(sys, "argv", ["runtests", label, "--failfast"]):
            with patch("django.setup"), patch(
                "openwisp_utils.test.runner.validate_test_labels"
            ) as validate, patch(
                "django.core.management.execute_from_command_line"
            ) as execute:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            self.assertNotIn("SAMPLE_APP", os.environ)
            validate.assert_called_once()
            execute.assert_called_once_with(["runtests", "test", label, "--failfast"])

    def test_focused_tests_use_timeseries_backend(self):
        label = "openwisp_monitoring.db.backends.influxdb2.tests"
        with patch.dict(os.environ, {"TIMESERIES_BACKEND": "influxdb2"}), patch.object(
            sys, "path", sys.path[:]
        ), patch.object(sys, "argv", ["runtests", label]):
            with patch("django.setup"), patch(
                "openwisp_utils.test.runner.validate_test_labels"
            ), patch("django.core.management.execute_from_command_line") as execute:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(os.environ["TIMESERIES_BACKEND"], "influxdb2")
            execute.assert_called_once_with(["runtests", "test", label])

    def test_suite_rejects_unsupported_options(self):
        with patch.dict(os.environ), patch.object(
            sys, "path", sys.path[:]
        ), patch.object(sys, "argv", ["runtests", "--suite", "--invalid"]):
            with patch("django.core.management.execute_from_command_line") as execute:
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as result:
                        runpy.run_path("runtests", run_name="__main__")
            self.assertEqual(result.exception.code, 2)
            self.assertIn("Unsupported test argument", stderr.getvalue())
            execute.assert_not_called()

    def test_focused_sample_label_selects_sample_configuration(self):
        label = "openwisp2.sample_monitoring.tests"
        with patch.dict(os.environ), patch.object(
            sys, "path", sys.path[:]
        ), patch.object(sys, "argv", ["runtests", label]):
            os.environ.pop("SAMPLE_APP", None)
            with patch("django.setup"), patch(
                "openwisp_utils.test.runner.validate_test_labels"
            ) as validate, patch(
                "django.core.management.execute_from_command_line"
            ) as execute:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
            self.assertEqual(result.exception.code, 0)
            self.assertEqual(os.environ["SAMPLE_APP"], "1")
            validate.assert_called_once()
            execute.assert_called_once_with(["runtests", "test", label])

    def test_full_entrypoint_runs_runner_tests(self):
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(
            run.call_args_list[0].args[0],
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_runner.py",
            ],
        )

    def test_full_entrypoint_rejects_invalid_configuration_before_runner_tests(self):
        cases = (
            (
                {"TIMESERIES_BACKEND": "invalid", "TIMESERIES_UDP": ""},
                "Unsupported TIMESERIES_BACKEND: invalid",
            ),
            (
                {"TIMESERIES_BACKEND": "elasticsearch", "TIMESERIES_UDP": "1"},
                "Elasticsearch does not support UDP writes.",
            ),
        )
        for environment, expected_error in cases:
            with self.subTest(environment=environment):
                with patch.dict(os.environ, environment), patch.object(
                    sys, "path", sys.path[:]
                ), patch.object(sys, "argv", ["runtests"]):
                    with patch("subprocess.run") as run:
                        with contextlib.redirect_stderr(io.StringIO()) as stderr:
                            with self.assertRaises(SystemExit) as result:
                                runpy.run_path("runtests", run_name="__main__")
                self.assertEqual(result.exception.code, 2)
                self.assertIn(expected_error, stderr.getvalue())
                run.assert_not_called()

    def test_focused_runner_tests_do_not_run_full_suite(self):
        with patch.object(sys, "argv", ["runtests", "tests/test_runner.py"]):
            with patch("subprocess.run") as run:
                run.return_value.returncode = 0
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 0)
        run.assert_called_once()

    def test_failing_runner_tests_stop_full_suite(self):
        failure = subprocess.CalledProcessError(1, "unittest")
        with patch.object(sys, "argv", ["runtests"]):
            with patch("subprocess.run", side_effect=failure) as run:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path("runtests", run_name="__main__")
        self.assertEqual(result.exception.code, 1)
        run.assert_called_once()
