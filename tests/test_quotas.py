"""M1 S3 tests: wall, CPU and memory quota enforcement."""

from __future__ import annotations

import shutil
import signal
import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel


class QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.out = self.tmp / "out"
        self.env = {"KEEL_HOME": str(self.home), "KEEL_CACHE_DIR": str(self.tmp / "cache")}

    def test_wall_quota_kills_and_marks_timeout(self):
        result = run_keel(
            [
                "run",
                "tests/fixtures/long_loop.py",
                "--out",
                str(self.out),
                "--wall-ms",
                "700",
                "--cpu-ms",
                "10000",
            ],
            env_extra=self.env,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        records = read_records(self.out)
        self.assertEqual(len(records), 1, result.stderr)
        rec = records[0]
        self.assertEqual(rec["quota"]["wall_ms"], 700)
        self.assertEqual(rec["exit"]["reason"], "timeout")
        self.assertTrue(rec["exit"]["timeout"])
        self.assertFalse(rec["exit"]["cpu_limit"])
        self.assertFalse(rec["exit"]["memory_limit"])
        self.assertEqual(rec["exit"]["signal"], int(signal.SIGKILL))
        self.assertEqual(rec["exit"]["code"], 128 + int(signal.SIGKILL))
        self.assertEqual(rec["status"], "timeout")
        self.assertGreaterEqual(rec["quota_used"]["wall_ms"], 650)
        self.assertLess(rec["quota_used"]["wall_ms"], 3500)
        self.assertFalse(rec["profile"]["available"])

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("timeout", report)
        self.assertIn("timeout", result.stdout.lower())

    def test_infinite_loop_example_times_out(self):
        # M1 acceptance #2, directly against the shipped example.
        result = run_keel(
            [
                "run",
                "examples/infinite_loop.py",
                "--out",
                str(self.out),
                "--wall-ms",
                "800",
            ],
            env_extra=self.env,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        rec = read_records(self.out)[0]
        self.assertTrue(rec["exit"]["timeout"])
        self.assertEqual(rec["exit"]["reason"], "timeout")
        self.assertEqual(rec["status"], "timeout")
        self.assertLess(rec["quota_used"]["wall_ms"], 3500)

    def test_cpu_quota_kills_and_marks_cpu_limit(self):
        result = run_keel(
            [
                "run",
                "tests/fixtures/long_loop.py",
                "--out",
                str(self.out),
                "--wall-ms",
                "10000",
                "--cpu-ms",
                "500",
            ],
            env_extra=self.env,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        records = read_records(self.out)
        self.assertEqual(len(records), 1, result.stderr)
        rec = records[0]
        self.assertEqual(rec["quota"]["cpu_ms"], 500)
        self.assertEqual(rec["exit"]["reason"], "cpu_limit")
        self.assertTrue(rec["exit"]["cpu_limit"])
        self.assertFalse(rec["exit"]["timeout"])
        self.assertFalse(rec["exit"]["memory_limit"])
        self.assertEqual(rec["exit"]["signal"], int(signal.SIGXCPU))
        self.assertEqual(rec["exit"]["code"], 128 + int(signal.SIGXCPU))
        self.assertEqual(rec["status"], "cpu_limit")
        self.assertGreaterEqual(rec["quota_used"]["cpu_ms"], 500)
        self.assertLess(rec["quota_used"]["wall_ms"], 5000)

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("cpu_limit", report)

    def test_memory_quota_kills_and_marks_memory_limit(self):
        result = run_keel(
            [
                "run",
                "tests/fixtures/memory_hog.py",
                "--out",
                str(self.out),
                "--mem-mb",
                "96",
                "--wall-ms",
                "10000",
                "--cpu-ms",
                "10000",
            ],
            env_extra=self.env,
            timeout=15,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        records = read_records(self.out)
        self.assertEqual(len(records), 1, result.stderr)
        rec = records[0]
        self.assertEqual(rec["quota"]["mem_mb"], 96)
        self.assertEqual(rec["exit"]["reason"], "memory_limit")
        self.assertTrue(rec["exit"]["memory_limit"])
        self.assertFalse(rec["exit"]["timeout"])
        self.assertFalse(rec["exit"]["cpu_limit"])
        self.assertEqual(rec["exit"]["signal"], int(signal.SIGKILL))
        self.assertEqual(rec["status"], "memory_limit")
        self.assertGreaterEqual(rec["quota_used"]["peak_mem_mb"], 90)
        self.assertLess(rec["quota_used"]["wall_ms"], 5000)

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("memory_limit", report)

    def test_invalid_quota_override_is_rejected(self):
        result = run_keel(
            ["run", "tests/fixtures/ok.py", "--out", str(self.out), "--wall-ms", "0"],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("wall_ms must be a positive integer", result.stderr)
        self.assertFalse((self.out / "runs.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
