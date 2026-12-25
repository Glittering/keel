"""M7-S1 tests: end-to-end workload measurement and regression gate.

Written before the implementation:

* `bench/workloads/` has five realistic-shaped workloads and a real baseline;
* `keel bench --workloads` measures the whole process wall clock for plain
  Python (`python -B script`) vs Keel cold build (`python -m keel build`) and
  warm run (`python -m keel run`), emitting a reproducible
  `keel.m7.e2e.v1` JSON report with both end-to-end and kernel metrics;
* at least `numeric_stats` and `etl_rows` show >=2x end-to-end hot speedup;
* `evaluate_e2e_gate` and `--check` reject end-to-end regressions, lost
  compilation, cache invalidation, failed verification, bad status and
  missing workloads;
* `bench/run_ci.sh` can optionally run the workload gate.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import PYTHON_SRC, REPO, run_keel, perf_gate

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

try:
    from keel import e2e as e2e_mod  # noqa: E402
except Exception:  # pragma: no cover - red phase before implementation
    e2e_mod = None  # type: ignore[assignment]


WORKLOADS_DIR = REPO / "bench" / "workloads"
BASELINE = WORKLOADS_DIR / "baseline.json"


def _workload_case(case_id: str = "numeric_stats", **overrides) -> dict:
    case = {
        "id": case_id,
        "category": "numeric",
        "compiled": True,
        "status": "ok",
        "python_wall_ms": 1000.0,
        "cold_wall_ms": 3000.0,
        "hot_wall_ms": 300.0,
        "e2e_speedup_cold": 0.3333,
        "e2e_speedup_hot": 3.3333,
        "python_speedup": 20.0,
        "hotspot_share": 0.7,
        "cache_written": True,
        "hot_cache_hit": True,
        "verification_equal": True,
        "kernel_calls": 50,
        "fallback_calls": 0,
        "reason": None,
    }
    case.update(overrides)
    return case


def _e2e_report(summary_overrides: dict | None = None, cases: list[dict] | None = None) -> dict:
    cases = cases if cases is not None else [_workload_case()]
    summary = {
        "cases": len(cases),
        "compiled_cases": sum(1 for c in cases if c.get("compiled")),
        "compile_coverage": 1.0,
        "geomean_e2e_hot": 3.3333,
        "geomean_e2e_cold": 0.3333,
        "geomean_python_speedup": 20.0,
        "fallback_rate": 0.0,
        "cold_wall_median_ms": 3000.0,
        "hot_wall_median_ms": 300.0,
        "python_wall_median_ms": 1000.0,
        "cache_writes": 1,
        "cache_hits": 1,
        "cache_invalidations": 0,
    }
    if summary_overrides:
        summary.update(summary_overrides)
    return {
        "schema": "keel.m7.e2e.v1",
        "kind": "report",
        "summary": summary,
        "cases": cases,
    }


def _e2e_baseline(gate: dict | None = None) -> dict:
    payload = _e2e_report()
    payload["kind"] = "baseline"
    payload["gate"] = dict(e2e_mod.DEFAULT_GATE) if e2e_mod is not None else {}
    if gate:
        payload["gate"].update(gate)
    return payload


class E2EWorkloadTests(unittest.TestCase):
    def test_workload_scripts_cover_five_categories_and_baseline(self):
        self.assertTrue(WORKLOADS_DIR.is_dir(), "bench/workloads must exist")
        names = sorted(path.name for path in WORKLOADS_DIR.glob("*.py"))
        self.assertGreaterEqual(len(names), 5, names)
        for name in ("numeric_stats.py", "etl_rows.py", "text_clean.py", "nested_matrix.py", "mixed_io.py"):
            self.assertIn(name, names)
        self.assertTrue(BASELINE.is_file(), "bench/workloads/baseline.json must exist")
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        self.assertEqual(baseline.get("schema"), "keel.m7.e2e.v1")
        self.assertEqual(baseline.get("kind"), "baseline")
        self.assertIsInstance(baseline.get("gate"), dict)
        self.assertGreaterEqual(len(baseline.get("cases") or []), 5)
        script = (REPO / "bench" / "run_ci.sh").read_text(encoding="utf-8")
        self.assertIn("KEEL_WORKLOADS_CI", script)
        self.assertIn("workloads", script)

    @perf_gate
    def test_cli_emits_e2e_report_and_meets_hot_speedup_targets(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-e2e-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "report.json"
        first = run_keel(
            ["bench", "--workloads", "--only", "numeric_stats,etl_rows", "--out", str(out)],
            timeout=300.0,
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(out.is_file(), first.stdout + first.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report.get("schema"), "keel.m7.e2e.v1")
        summary = report["summary"]
        for key in (
            "cases",
            "compiled_cases",
            "compile_coverage",
            "geomean_e2e_hot",
            "geomean_e2e_cold",
            "geomean_python_speedup",
            "fallback_rate",
            "cold_wall_median_ms",
            "hot_wall_median_ms",
            "python_wall_median_ms",
            "cache_writes",
            "cache_hits",
            "cache_invalidations",
        ):
            self.assertIn(key, summary)
        self.assertEqual([c["id"] for c in report["cases"]], ["numeric_stats", "etl_rows"])
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["compiled_cases"], 2)
        self.assertAlmostEqual(summary["compile_coverage"], 1.0)
        self.assertEqual(summary["fallback_rate"], 0.0)
        self.assertGreater(summary["geomean_e2e_hot"], 2.0)
        self.assertGreater(summary["geomean_e2e_cold"], 0.0)
        env = report.get("environment") or {}
        self.assertEqual(env.get("reps"), 3)
        for case in report["cases"]:
            self.assertTrue(case["compiled"], case)
            self.assertEqual(case["status"], "ok")
            self.assertGreater(case["python_wall_ms"], 0.0)
            self.assertGreater(case["cold_wall_ms"], 0.0)
            self.assertGreater(case["hot_wall_ms"], 0.0)
            self.assertGreater(case["e2e_speedup_hot"], 0.0)
            self.assertGreater(case["e2e_speedup_cold"], 0.0)
            self.assertGreater(case["python_speedup"], 1.2)
            self.assertGreater(case["hotspot_share"], 0.0)
            self.assertTrue(case["cache_written"])
            self.assertTrue(case["hot_cache_hit"])
            self.assertTrue(case["verification_equal"])
            self.assertGreaterEqual(case["e2e_speedup_hot"], 2.0, case)
            self.assertGreater(case["kernel_calls"], 0)
            self.assertEqual(case["fallback_calls"], 0)
        # Workload stdout must not leak into the bench CLI output.
        self.assertNotIn("RESULT", first.stdout)

        # Repeating a subset keeps structure and compilation decisions stable.
        again_out = tmp / "again.json"
        second = run_keel(
            ["bench", "--workloads", "--only", "numeric_stats", "--out", str(again_out)],
            timeout=240.0,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        again = json.loads(again_out.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in again["cases"]], ["numeric_stats"])
        before = {c["id"]: c for c in report["cases"]}["numeric_stats"]
        after = again["cases"][0]
        for key in ("compiled", "status", "cache_written", "hot_cache_hit"):
            self.assertEqual(before[key], after[key], key)

    def test_gate_passes_consistent_report_and_rejects_regressions(self):
        if e2e_mod is None:
            self.fail("keel.e2e is not implemented")
        baseline = _e2e_baseline()
        ok, reasons = e2e_mod.evaluate_e2e_gate(_e2e_report(), baseline)
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])

        current = _e2e_report({"geomean_e2e_hot": 1.0})
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("e2e regression" in r for r in reasons), reasons)

        current = _e2e_report(cases=[_workload_case(e2e_speedup_hot=0.5)])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("e2e regression" in r for r in reasons), reasons)

        current = _e2e_report(cases=[_workload_case(compiled=False, reason="unsupported")])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("expected compiled" in r for r in reasons), reasons)

        current = _e2e_report(cases=[_workload_case(hot_cache_hit=False, cache_written=False)])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("cache" in r for r in reasons), reasons)

        current = _e2e_report(cases=[_workload_case(verification_equal=False)])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("verification" in r for r in reasons), reasons)

        current = _e2e_report(cases=[_workload_case(status="failed")])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("status" in r for r in reasons), reasons)

        current = _e2e_report(cases=[], summary_overrides={"cases": 0})
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("missing workload" in r for r in reasons), reasons)

    def test_cli_check_fails_with_reasons_on_e2e_regression(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-e2e-gate-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        baseline["gate"] = dict(baseline.get("gate") or {})
        baseline["gate"].update(
            {
                "max_e2e_regression_pct": 0.0,
                "max_geomean_regression_pct": 0.0,
            }
        )
        baseline["summary"]["geomean_e2e_hot"] = 99999.0
        for case in baseline.get("cases") or []:
            case["e2e_speedup_hot"] = 99999.0
        baseline_path = tmp / "baseline.json"
        baseline_path.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
        out = tmp / "report.json"
        result = run_keel(
            [
                "bench",
                "--workloads",
                "--only",
                "numeric_stats",
                "--out",
                str(out),
                "--check",
                str(baseline_path),
            ],
            timeout=240.0,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("门禁：失败", result.stdout)
        self.assertIn("e2e regression", result.stdout)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertFalse(report["gate"]["ok"])
        self.assertTrue(report["gate"]["reasons"])


if __name__ == "__main__":
    unittest.main()
