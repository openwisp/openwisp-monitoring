"""Check monitoring full-suite configuration selection."""

import os
import runpy
import unittest
from unittest.mock import patch


class TestFullSuite(unittest.TestCase):
    def test_full_suite_selects_default_sample_and_udp(self):
        runner = runpy.run_path("runtests")
        inherited = {"SAMPLE_APP": "1", "TIMESERIES_UDP": "1"}
        with patch.dict(os.environ, inherited):
            with patch("subprocess.run") as run:
                runner["run_full_suite"]()
            calls = run.call_args_list
            self.assertEqual(len(calls), 6)
            self.assertNotIn("SAMPLE_APP", calls[1].kwargs["env"])
            self.assertNotIn("TIMESERIES_UDP", calls[1].kwargs["env"])
            self.assertEqual(calls[2].kwargs["env"]["SAMPLE_APP"], "1")
            self.assertNotIn("TIMESERIES_UDP", calls[2].kwargs["env"])
            self.assertEqual(calls[3].kwargs["env"]["TIMESERIES_UDP"], "1")
            self.assertNotIn("SAMPLE_APP", calls[3].kwargs["env"])
