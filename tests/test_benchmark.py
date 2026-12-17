from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.benchmark import DEFAULT_WORKLOADS, WORKLOADS, benchmark, main, measure


class TestBenchmarkOptions(unittest.TestCase):
    def test_wide_workload_is_opt_in(self):
        with patch("tests.benchmark.benchmark", return_value={}) as run, patch("builtins.print"):
            self.assertEqual(main([]), 0)
            run.assert_called_once_with([1000, 10000, 100000], DEFAULT_WORKLOADS, 3, 1)
            run.reset_mock()
            self.assertEqual(main(["--workloads", "diff-wide", "--sizes", "21",
                                   "--repeats", "1", "--warmups", "0"]), 0)
            run.assert_called_once_with([21], ["diff-wide"], 1, 0)

    def test_worker_scratch_is_removed_on_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)

            def time_out(command, *, env, timeout, **options):
                scratch = Path(env["TMPDIR"])
                self.assertEqual(scratch.parent, folder)
                self.assertEqual(env["TEMP"], env["TMPDIR"])
                self.assertEqual(env["TMP"], env["TMPDIR"])
                (scratch / "unfinished.sqlite").touch()
                raise subprocess.TimeoutExpired(command, timeout)

            with patch("tests.benchmark.subprocess.run", side_effect=time_out):
                with self.assertRaises(subprocess.TimeoutExpired):
                    measure(folder, "diff-wide", [], 21)
            self.assertEqual(list(folder.iterdir()), [])


@unittest.skipUnless(sys.platform in {"win32", "linux", "darwin"}, "Peak RSS is OS-specific.")
class TestBenchmark(unittest.TestCase):
    def test_workloads_report_time_and_process_peak_memory(self):
        report = benchmark([21], list(WORKLOADS), 1, warmups=0)
        self.assertEqual(report["warmups"], 0)
        self.assertEqual(report["repeats"], 1)
        self.assertEqual({result["workload"] for result in report["results"]}, set(WORKLOADS))
        for result in report["results"]:
            with self.subTest(workload=result["workload"]):
                self.assertEqual(result["records_per_input"], 21)
                self.assertGreater(result["median_seconds"], 0)
                self.assertGreater(result["max_peak_resident_bytes"], 0)
                self.assertGreater(result["input_bytes"], 0)
                self.assertEqual(len(result["samples"]), 1)
                if result["workload"] in ("diff", "diff-wide"):
                    self.assertEqual(result["key_stores"], ["memory"])
