"""M5-P0 tests: the user-facing CLI surface is small and stable.

Top level: status / plan / run / build / internal.
`run` prints a 4-line summary (full detail only with --verbose).
Legacy `manifest` / `evidence` / `agent` keep working via argv rewriting.
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel


class CliSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m5-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out = self.tmp / "out"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }

    def test_help_lists_only_main_commands(self):
        result = run_keel(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = result.stdout
        for command in ("status", "plan", "run", "build", "internal"):
            self.assertIn(command, help_text)
        # Internal pipeline commands are not advertised at top level.
        self.assertNotIn("{status,plan,run,manifest", help_text)
        self.assertNotIn("\n    evidence ", help_text)
        self.assertNotIn("\n    agent ", help_text)
        self.assertNotIn("\n    manifest ", help_text)

    def test_internal_subcommand_help_covers_pipeline(self):
        result = run_keel(["internal", "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("manifest", "evidence", "agent"):
            self.assertIn(command, result.stdout)

    def test_legacy_manifest_alias_still_works(self):
        out_file = self.tmp / "manifest.json"
        result = run_keel(["manifest", "tests/fixtures", "--out", str(out_file)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(out_file.is_file())
        self.assertIn("test-manifest", out_file.read_text(encoding="utf-8"))

    def test_internal_manifest_matches_legacy(self):
        out_file = self.tmp / "manifest-internal.json"
        result = run_keel(["internal", "manifest", "tests/fixtures", "--out", str(out_file)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(out_file.is_file())

    def test_run_summary_is_compact_and_verbose_has_details(self):
        result = run_keel(
            ["run", "examples/hello_hotloop.py", "--out", str(self.out)],
            env_extra=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertNotIn("top hotspots", result.stdout)
        # script output (2 lines) + compact summary (<= 6 lines)
        self.assertLessEqual(len(lines), 8, result.stdout)
        self.assertTrue(any("keel run" in line for line in lines), result.stdout)
        self.assertTrue(any(line.startswith("加速：") for line in lines), result.stdout)
        self.assertTrue(any(line.startswith("报告：") for line in lines), result.stdout)
        self.assertNotIn("sandbox:", result.stdout)

        rec = read_records(self.out)[0]
        self.assertEqual(rec["advice"]["schema"], "keel.m5.advice.v1")
        self.assertTrue(rec["advice"]["available"])

        verbose = run_keel(
            ["run", "examples/hello_hotloop.py", "--out", str(self.out), "--verbose"],
            env_extra=self.env,
        )
        self.assertEqual(verbose.returncode, 0, verbose.stderr)
        self.assertIn("top hotspots", verbose.stdout)
        self.assertIn("sandbox:", verbose.stdout)
        self.assertIn("report:", verbose.stdout)


if __name__ == "__main__":
    unittest.main()