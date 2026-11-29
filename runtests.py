#!/usr/bin/env python

"""Run monitoring tests and validate focused test labels."""

import os
import sys

from openwisp_utils.test.runner import (
    InvalidTestArgument,
    compile_test_label_pattern,
    prepare_focused_django_tests,
    validate_test_labels,
)

sys.path.insert(0, "tests")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "openwisp2.settings")


def run_focused_tests(arguments):
    import django

    sample_modules = (
        "openwisp2.sample_monitoring.tests",
        "openwisp2.sample_device_monitoring.tests",
        "openwisp2.sample_check.tests",
    )
    pattern = compile_test_label_pattern(
        module_roots=(
            "openwisp_monitoring.tests",
            "openwisp_monitoring.check.tests",
            "openwisp_monitoring.device.tests",
            "openwisp_monitoring.monitoring.tests",
        ),
        exact_modules=(
            *sample_modules,
            "openwisp_monitoring.db.backends.influxdb.tests",
        ),
    )
    try:
        labels = prepare_focused_django_tests(
            arguments, pattern, sample_modules, ("--failfast", "--noinput")
        )
        django.setup()
        validate_test_labels(labels)
    except InvalidTestArgument as error:
        print(error, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    from django.core.management import execute_from_command_line

    if sys.argv[1:2] == ["--focused"]:
        run_focused_tests(sys.argv[2:])
        execute_from_command_line(sys.argv)
        sys.exit(0)

    args = sys.argv
    args.insert(1, "test")
    if not os.environ.get("SAMPLE_APP", False):
        args.insert(2, "openwisp_monitoring")
    else:
        args.insert(2, "openwisp2")
    if os.environ.get("TIMESERIES_UDP", False):
        args.extend(["--exclude-tag", "timeseries_client"])
        # These tests read immediately after writing, sometimes inside product
        # code such as Metric.write(). That is unreliable with UDP writes, and
        # the same behavior is already covered by the TCP test runs.
        args.extend(["--exclude-tag", "flaky_with_udp_writes"])
    execute_from_command_line(args)
