"""M12-S1: Core-1 real-scenario validation gate (red first).

The gate ships three realistic Core-1 workloads, each with a Python reference
and a hand-written C reference.  An external Agent can supply a candidate
directory; every candidate must pass `keel core check`, match reference output
and meet the vs-C / vs-Python gates before it is accepted.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCEN_DIR = ROOT / "bench" / "core1_scenarios"
RUNNER = SCEN_DIR / "run_scenarios.py"
MANIFEST = SCEN_DIR / "manifest.json"


class Core1ScenarioGateTests(unittest.TestCase):
    def test_manifest_and_three_scenarios_are_core1_complete(self):
        from keel.corelang import check_source

        self.assertTrue(MANIFEST.is_file())
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("schema"), "keel.core1.scenarios.v1")
        names = [c["name"] for c in manifest["cases"]]
        self.assertEqual(names, ["batch_metrics", "risk_rules", "mc_pricing"])
        for case in manifest["cases"]:
            for key in ("script", "python_ref", "c_ref", "input"):
                path = SCEN_DIR / case[key]
                self.assertTrue(path.is_file(), path)
            src = (SCEN_DIR / case["script"]).read_text(encoding="utf-8")
            diags = check_source(src, filename=case["script"])
            self.assertEqual(diags, [], (case["name"], diags))

    def test_runner_passes_all_scenarios_and_reports_honest_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "report.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER),
                    "--out",
                    str(out),
                    "--work-dir",
                    str(root / "work"),
                    "--repeats",
                    "2",
                    "--warmup",
                    "1",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report.get("schema"), "keel.core1.scenarios.report.v1")
            self.assertIs(report.get("ok"), True)
            cases = report.get("cases") or []
            self.assertEqual([c["name"] for c in cases], ["batch_metrics", "risk_rules", "mc_pricing"])
            for c in cases:
                self.assertIs(c.get("correct"), True, c)
                self.assertGreaterEqual(c["vs_c"], 0.8, c)
                self.assertGreaterEqual(c["vs_python"], 10.0, c)
                self.assertIn("authoring", c)
            self.assertIn("geomean_vs_c", report["summary"])
            self.assertIn("geomean_vs_python", report["summary"])

    def test_runner_rejects_bad_agent_candidate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cand = root / "candidates" / "batch_metrics"
            cand.mkdir(parents=True)
            (cand / "core1.py").write_text(
                "def main() -> int:\n    print_int(999)\n    return 0\n",
                encoding="utf-8",
            )
            out = root / "report.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER),
                    "--only",
                    "batch_metrics",
                    "--candidates",
                    str(root / "candidates"),
                    "--out",
                    str(out),
                    "--work-dir",
                    str(root / "work"),
                    "--repeats",
                    "1",
                    "--warmup",
                    "0",
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc.returncode, 0)
            report = json.loads(out.read_text(encoding="utf-8"))
            self.assertIs(report.get("ok"), False)
            case = report["cases"][0]
            self.assertIs(case.get("correct"), False)
            self.assertIn("candidate", case.get("source", ""))
