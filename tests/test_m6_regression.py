"""M6-S10 tests: performance regression gate and benchmark metrics (`keel bench`).

Written before the implementation:

* the benchmark suite runs every `bench/cases` sample (numeric, list[dict]
  business rows, strings, nested loops, I/O mix) and emits a reproducible JSON
  report with geometric-mean speedups (vs CPython and vs `clang -O3` C),
  compile coverage, fallback rate, cache hit/miss flags and cold/hot startup;
* the gate rejects speed regressions beyond the recorded threshold, compile
  coverage/fallback regressions, failed verification and cache invalidation
  (cold cache write missing or warm run not hitting the cache);
* `keel bench --check <baseline>` exits non-zero when the gate fails;
* the CI script `bench/run_ci.sh` runs the full suite and the gate.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import PYTHON_SRC, REPO, read_records, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

try:
    from keel import bench as bench_mod  # noqa: E402
except Exception:  # pragma: no cover - red phase before implementation
    bench_mod = None  # type: ignore[assignment]


def _case(case_id: str = "numeric_sum", **overrides) -> dict:
    case = {
        "id": case_id,
        "category": "numeric",
        "compiled": True,
        "status": "ok",
        "python_speedup": 30.0,
        "vs_c": 1.1,
        "c_reference": "numeric_sum",
        "cache_written": True,
        "hot_cache_hit": True,
        "cache_invalidated": False,
        "kernel_calls": 8,
        "fallback_calls": 0,
        "guard_failed": 0,
        "verification_equal": True,
        "reason": None,
    }
    case.update(overrides)
    return case


def _report(summary_overrides: dict | None = None, cases: list[dict] | None = None) -> dict:
    cases = cases if cases is not None else [_case()]
    summary = {
        "cases": len(cases),
        "compiled_cases": sum(1 for c in cases if c.get("compiled")),
        "compile_coverage": 1.0,
        "geomean_python_speedup": 30.0,
        "geomean_vs_c": 1.1,
        "geomean_vs_c_all": 1.1,
        "fallback_rate": 0.0,
        "kernel_calls": 8,
        "fallback_calls": 0,
        "cold_startup_ms": 1200.0,
        "hot_startup_ms": 1000.0,
        "cache_writes": 1,
        "cache_hits": 1,
        "cache_invalidations": 0,
    }
    if summary_overrides:
        summary.update(summary_overrides)
    return {
        "schema": "keel.m6.bench.v1",
        "kind": "report",
        "summary": summary,
        "cases": cases,
    }


def _baseline(gate: dict | None = None) -> dict:
    payload = _report()
    payload["kind"] = "baseline"
    payload["gate"] = {
        "max_geomean_regression_pct": 40.0,
        "max_vs_c_regression_pct": 40.0,
        "min_compile_coverage": 0.6,
        "max_fallback_rate": 0.0,
        "require_cache_hit": True,
        "require_cache_written": True,
        "require_verification": True,
        "require_status_ok": True,
    }
    if gate:
        payload["gate"].update(gate)
    return payload


class BenchReportTests(unittest.TestCase):
    def test_bench_cli_emits_reproducible_metrics_json(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-bench-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out1 = tmp / "one.json"
        out2 = tmp / "two.json"

        first = run_keel(
            ["bench", "--only", "numeric_sum,strings", "--out", str(out1)],
            timeout=120.0,
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertTrue(out1.is_file(), first.stdout + first.stderr)
        report = json.loads(out1.read_text(encoding="utf-8"))
        self.assertEqual(report.get("schema"), "keel.m6.bench.v1")
        summary = report["summary"]
        for key in (
            "cases",
            "compiled_cases",
            "compile_coverage",
            "geomean_python_speedup",
            "geomean_vs_c",
            "geomean_vs_c_all",
            "fallback_rate",
            "cold_startup_ms",
            "hot_startup_ms",
            "cache_writes",
            "cache_hits",
            "cache_invalidations",
        ):
            self.assertIn(key, summary)
        cases = {item["id"]: item for item in report["cases"]}
        self.assertEqual(set(cases), {"numeric_sum", "strings"})
        self.assertEqual([item["id"] for item in report["cases"]], ["numeric_sum", "strings"])
        self.assertEqual(summary["cases"], 2)
        self.assertEqual(summary["compiled_cases"], 1)
        self.assertAlmostEqual(summary["compile_coverage"], 0.5)

        numeric = cases["numeric_sum"]
        self.assertTrue(numeric["compiled"])
        self.assertEqual(numeric["status"], "ok")
        self.assertGreater(numeric["python_speedup"], 1.2)
        self.assertGreater(numeric["kernel_calls"], 0)
        self.assertEqual(numeric["fallback_calls"], 0)
        self.assertTrue(numeric["cache_written"])
        self.assertTrue(numeric["hot_cache_hit"])
        self.assertFalse(numeric["cache_invalidated"])
        self.assertTrue(numeric["verification_equal"])
        self.assertGreater(numeric["cold_wall_ms"], 0.0)
        self.assertGreater(numeric["hot_wall_ms"], 0.0)
        self.assertEqual(numeric["c_reference"], "numeric_sum")
        self.assertIsNotNone(numeric["c_median_ms"])
        self.assertGreater(numeric["c_median_ms"], 0.0)
        self.assertGreater(numeric["vs_c"], 0.0)

        strings = cases["strings"]
        self.assertFalse(strings["compiled"])
        self.assertEqual(strings["status"], "ok")
        self.assertIsNone(strings["kernel_median_ms"])
        self.assertGreater(strings["python_median_ms"], 0.0)
        self.assertTrue(strings.get("reason"))
        self.assertIsNotNone(strings["c_median_ms"])
        self.assertGreater(strings["c_median_ms"], 0.0)
        # Uncompiled case compares its Python baseline against the C reference.
        self.assertGreater(strings["vs_c"], 0.0)
        self.assertLess(strings["vs_c"], 1.0)
        self.assertGreater(summary["geomean_python_speedup"], 1.2)
        self.assertGreater(summary["geomean_vs_c_all"], 0.0)
        self.assertEqual(summary["fallback_rate"], 0.0)
        self.assertGreater(summary["cold_startup_ms"], 0.0)
        self.assertGreater(summary["hot_startup_ms"], 0.0)

        # Running the same subset again yields the same structure and verdicts.
        second = run_keel(
            ["bench", "--only", "numeric_sum,strings", "--out", str(out2)],
            timeout=120.0,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        again = json.loads(out2.read_text(encoding="utf-8"))
        self.assertEqual(
            [item["id"] for item in again["cases"]],
            [item["id"] for item in report["cases"]],
        )
        for before, after in zip(report["cases"], again["cases"]):
            self.assertEqual(before["compiled"], after["compiled"])
            self.assertEqual(before["status"], after["status"])
            self.assertEqual(before["cache_written"], after["cache_written"])
            self.assertEqual(before["hot_cache_hit"], after["hot_cache_hit"])
        self.assertEqual(again["summary"]["compiled_cases"], summary["compiled_cases"])

    def test_suite_samples_cover_five_categories(self):
        suite = REPO / "bench"
        self.assertTrue((suite / "baseline.json").is_file())
        self.assertTrue((suite / "run_ci.sh").is_file())
        cases_dir = suite / "cases"
        self.assertTrue(cases_dir.is_dir())
        names = sorted(path.name for path in cases_dir.glob("*.py"))
        self.assertGreaterEqual(len(names), 5)
        c_refs = sorted(path.name for path in (suite / "c_reference").glob("*.c"))
        self.assertGreaterEqual(len(c_refs), 4)
        if bench_mod is not None:
            categories = {case["category"] for case in bench_mod.CASES}
            self.assertTrue(
                {"numeric", "business_rows", "strings", "nested", "io_mix"} <= categories
            )


class BenchGateTests(unittest.TestCase):
    def setUp(self):
        if bench_mod is None:
            self.fail("keel.bench is not implemented")
        self.addCleanup(lambda: None)

    def test_gate_passes_on_consistent_report(self):
        ok, reasons = bench_mod.evaluate_gate(_report(), _baseline())
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])

    def test_gate_fails_on_speedup_regression(self):
        current = _report({"geomean_python_speedup": 10.0})
        ok, reasons = bench_mod.evaluate_gate(current, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("speedup regression" in r for r in reasons), reasons)

    def test_gate_fails_on_vs_c_regression(self):
        current = _report({"geomean_vs_c": 0.5})
        ok, reasons = bench_mod.evaluate_gate(current, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("vs C" in r or "vs_c" in r for r in reasons), reasons)

    def test_gate_fails_on_compile_coverage_and_newly_uncompiled_case(self):
        current = _report(
            {
                "compiled_cases": 0,
                "compile_coverage": 0.0,
                "geomean_python_speedup": 30.0,
            },
            cases=[_case("numeric_sum", compiled=False, kernel_median_ms=None)],
        )
        ok, reasons = bench_mod.evaluate_gate(current, _baseline())
        self.assertFalse(ok)
        joined = " | ".join(reasons)
        self.assertIn("compile coverage", joined)
        self.assertIn("expected compiled", joined)

    def test_gate_fails_on_fallback_rate_and_verification_mismatch(self):
        current = _report({"fallback_rate": 0.25})
        ok, reasons = bench_mod.evaluate_gate(current, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("fallback" in r for r in reasons), reasons)

        current = _report(
            cases=[_case("numeric_sum", verification_equal=False)]
        )
        ok, reasons = bench_mod.evaluate_gate(current, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("verification" in r for r in reasons), reasons)

    def test_gate_fails_when_cache_written_missing_or_cache_invalidated(self):
        not_written = _report(cases=[_case("numeric_sum", cache_written=False)])
        ok, reasons = bench_mod.evaluate_gate(not_written, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("cache" in r for r in reasons), reasons)

        invalidated = _report(
            cases=[_case("numeric_sum", hot_cache_hit=False, cache_invalidated=True)]
        )
        ok, reasons = bench_mod.evaluate_gate(invalidated, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("invalidated" in r or "cache" in r for r in reasons), reasons)

    def test_gate_fails_on_missing_case_or_failed_status(self):
        missing = _report(cases=[_case("other_case")])
        ok, reasons = bench_mod.evaluate_gate(missing, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("missing case" in r for r in reasons), reasons)

        failed = _report(cases=[_case("numeric_sum", status="failed")])
        ok, reasons = bench_mod.evaluate_gate(failed, _baseline())
        self.assertFalse(ok)
        self.assertTrue(any("status" in r for r in reasons), reasons)


class BenchCliGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-bench-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_cli_check_fails_with_reasons_on_regression(self):
        baseline = _baseline(
            gate={
                "max_geomean_regression_pct": 0.0,
                "max_vs_c_regression_pct": 0.0,
            }
        )
        baseline["summary"]["geomean_python_speedup"] = 99999.0
        baseline["summary"]["geomean_vs_c"] = 99999.0
        baseline["cases"] = []
        baseline_path = self.tmp / "baseline.json"
        baseline_path.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
        out = self.tmp / "report.json"
        result = run_keel(
            [
                "bench",
                "--only",
                "numeric_sum",
                "--out",
                str(out),
                "--check",
                str(baseline_path),
            ],
            timeout=120.0,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("门禁：失败", result.stdout)
        self.assertIn("speedup regression", result.stdout)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["gate"]["ok"], False)
        self.assertTrue(report["gate"]["reasons"])

    def test_ci_script_runs_full_suite_and_gate(self):
        script = REPO / "bench" / "run_ci.sh"
        self.assertTrue(script.is_file())
        self.assertTrue(os.access(script, os.X_OK), "bench/run_ci.sh must be executable")
        out = self.tmp / "ci-report.json"
        env = os.environ.copy()
        env["PYTHON"] = sys.executable
        env["KEEL_BENCH_OUT"] = str(out)
        completed = subprocess.run(
            ["bash", str(script)],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=180.0,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("门禁：通过", completed.stdout)
        self.assertTrue(out.is_file(), completed.stdout + completed.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report["schema"], "keel.m6.bench.v1")
        self.assertTrue(report["gate"]["ok"])
        summary = report["summary"]
        self.assertEqual(summary["cases"], 5)
        self.assertGreaterEqual(summary["compile_coverage"], 0.6)
        self.assertEqual(summary["fallback_rate"], 0.0)
        self.assertGreater(summary["cache_hits"], 0)
        self.assertEqual(summary["cache_invalidations"], 0)
        self.assertGreater(summary["geomean_python_speedup"], 1.2)
        self.assertGreater(summary["geomean_vs_c"], 0.0)
        self.assertGreater(summary["geomean_vs_c_all"], 0.0)
        categories = {item["category"] for item in report["cases"]}
        self.assertEqual(
            categories,
            {"numeric", "business_rows", "strings", "nested", "io_mix"},
        )
        c_refs = [item for item in report["cases"] if item.get("c_median_ms")]
        self.assertGreaterEqual(len(c_refs), 4)


if __name__ == "__main__":
    unittest.main()
