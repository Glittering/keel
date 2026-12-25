"""M1 S2 tests: safe run, hotspot profile, exception summary, records and reports."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    EXAMPLES,
    PYTHON_SRC,
    REPO,
    read_records,
    run_keel,
    sha256_file,
)


class BasicRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.out = self.tmp / "out"
        self.env = {"KEEL_HOME": str(self.home), "KEEL_CACHE_DIR": str(self.tmp / "cache")}

    def test_hello_hotloop_records_and_reports_dot_hotspot(self):
        result = run_keel(
            ["run", "examples/hello_hotloop.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dot=150000.000000", result.stdout)
        self.assertIn("keel run", result.stdout)
        self.assertIn("加速：", result.stdout)
        self.assertIn("dot", result.stdout)
        self.assertIn("报告：", result.stdout)

        records = read_records(self.out)
        self.assertEqual(len(records), 1)
        rec = records[0]

        self.assertTrue(rec["run_id"].startswith("r_"))
        self.assertTrue(rec["created_at"].endswith("Z"))
        self.assertEqual(rec["entry"], "examples/hello_hotloop.py")
        self.assertEqual(rec["code_hash"], sha256_file(EXAMPLES / "hello_hotloop.py"))
        self.assertEqual(rec["policy_version"], "default-v1")
        self.assertEqual(
            rec["quota"], {"wall_ms": 30000, "cpu_ms": 10000, "mem_mb": 512}
        )
        self.assertIn(rec["sandbox"]["strength"], ("partial", "full"))
        self.assertEqual(rec["sandbox"]["network"], "deny")
        self.assertEqual(rec["sandbox"]["workspace"], "ro")

        self.assertEqual(rec["exit"]["code"], 0)
        self.assertIsNone(rec["exit"]["signal"])
        self.assertFalse(rec["exit"]["timeout"])
        self.assertEqual(rec["status"], "ok")
        self.assertIsNone(rec["exception"])

        self.assertGreaterEqual(rec["quota_used"]["wall_ms"], 0)
        self.assertGreaterEqual(rec["quota_used"]["cpu_ms"], 0)
        self.assertGreater(rec["quota_used"]["peak_mem_mb"], 1)

        self.assertTrue(rec["profile"]["available"])
        self.assertTrue(rec["trace_digest"].startswith("sha256:"))
        top = rec["profile"]["top"]
        self.assertGreaterEqual(len(top), 1)
        first = top[0]
        self.assertEqual(first["func"], "dot")
        self.assertTrue(first["file"].endswith("examples/hello_hotloop.py"))
        self.assertIsInstance(first["line"], int)
        self.assertGreater(first["self_ms"], 0)
        self.assertGreaterEqual(first["calls"], 1)
        self.assertGreater(first["share"], 0)
        self.assertLessEqual(first["share"], 1)

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("# Keel Run Report", report)
        self.assertIn("dot", report)
        self.assertIn("hello_hotloop.py", report)
        self.assertIn(rec["sandbox"]["strength"], report)
        self.assertTrue((self.out / "profile.json").exists())

        artifacts = [Path(p).name for p in rec["artifacts"]]
        self.assertIn("report.md", artifacts)
        self.assertIn("profile.json", artifacts)
        for artifact in rec["artifacts"]:
            self.assertTrue(Path(artifact).exists(), artifact)

    def test_works_with_network_disabled_in_process(self):
        # M1 acceptance #5: no part of Keel (parent CLI or bootstrap) needs network
        # access. A sitecustomize shim poisons socket use in every Python process
        # of this run; the plain example must still complete normally.
        shim = self.tmp / "offline_shim"
        shim.mkdir()
        (shim / "sitecustomize.py").write_text(
            "import socket\n"
            "def _deny(*args, **kwargs):\n"
            "    raise RuntimeError('network disabled in offline test')\n"
            "socket.socket.connect = _deny\n"
            "socket.socket.connect_ex = _deny\n"
            "socket.create_connection = _deny\n"
            "socket.getaddrinfo = _deny\n",
            encoding="utf-8",
        )
        pythonpath = str(shim) + os.pathsep + str(PYTHON_SRC)
        result = run_keel(
            ["run", "examples/hello_hotloop.py", "--out", str(self.out)],
            env_extra={**self.env, "PYTHONPATH": pythonpath},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dot=150000.000000", result.stdout)
        rec = read_records(self.out)[0]
        self.assertEqual(rec["status"], "ok")
        self.assertEqual(rec["profile"]["top"][0]["func"], "dot")
        self.assertNotIn("network disabled", result.stderr)

    def test_exception_is_captured_in_record_and_report(self):
        result = run_keel(
            ["run", "tests/fixtures/raises_value_error.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Traceback", result.stderr)
        self.assertIn("ValueError: boom", result.stderr)

        rec = read_records(self.out)[0]
        self.assertEqual(rec["status"], "error")
        self.assertEqual(rec["exit"]["code"], 1)
        self.assertIsNone(rec["exit"]["signal"])
        self.assertIsInstance(rec["exception"], dict)
        self.assertEqual(rec["exception"]["type"], "ValueError")
        self.assertEqual(rec["exception"]["message"], "boom")
        self.assertIn("Traceback", rec["exception"]["traceback"])

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("ValueError", report)
        self.assertIn("boom", report)
        self.assertIn("ValueError", result.stdout)

    def test_sys_exit_code_is_preserved(self):
        result = run_keel(
            ["run", "tests/fixtures/exit_code.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 7)
        self.assertIn("exiting with 7", result.stdout)
        rec = read_records(self.out)[0]
        self.assertEqual(rec["exit"]["code"], 7)
        self.assertIsNone(rec["exception"])
        self.assertEqual(rec["status"], "error")

    def test_home_default_appends_records_across_runs(self):
        for _ in range(2):
            result = run_keel(
                ["run", "tests/fixtures/ok.py"], env_extra=self.env
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("KEEL_FIXTURE_OK", result.stdout)

        records = read_records(self.home)
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[0]["run_id"], records[1]["run_id"])
        for rec in records:
            self.assertEqual(rec["entry"], "tests/fixtures/ok.py")
            self.assertEqual(rec["status"], "ok")
            self.assertTrue((self.home / "report.md").exists())
            self.assertTrue(all(Path(p).parent == self.home for p in rec["artifacts"]))

    def test_missing_script_returns_2_without_writing_record(self):
        result = run_keel(
            ["run", "tests/fixtures/does_not_exist.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("file not found", result.stderr)
        self.assertFalse((self.out / "runs.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
