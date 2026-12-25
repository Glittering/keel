"""M8-S3: realistic workload expansion, deterministic outputs and gate rules.

Written before implementation:

* three new deterministic workloads (`call_chain.py`, `group_filter.py`,
  `io_batch.py`) run standalone and print a fixed `RESULT ...` line;
* `e2e.WORKLOADS` grows from 5 to 8 descriptors with category/function/script;
* the workload baseline records 8 cases truthfully, allowing known
  uncompiled new workloads only via `expected_uncompiled: true` + reason;
* the gate rejects missing new workloads in a stale baseline with a migration
  hint, rejects inconsistent uncompiled baselines, and accepts known
  `expected_uncompiled` cases.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import PYTHON_SRC, REPO, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

try:
    from keel import e2e as e2e_mod  # noqa: E402
except Exception:  # pragma: no cover - red phase before implementation
    e2e_mod = None  # type: ignore[assignment]


WORKLOADS_DIR = REPO / "bench" / "workloads"
BASELINE = WORKLOADS_DIR / "baseline.json"

EXPECTED_NEW = {
    "call_chain": {
        "script": "call_chain.py",
        "category": "call_chain",
        "function": "call_chain",
    },
    "group_filter": {
        "script": "group_filter.py",
        "category": "filter_aggregate",
        "function": "filtered_total",
    },
    "io_batch": {
        "script": "io_batch.py",
        "category": "io_batch",
        "function": "clean_parse_sum",
    },
}
EXPECTED_ALL = [
    "numeric_stats",
    "etl_rows",
    "text_clean",
    "nested_matrix",
    "mixed_io",
    "call_chain",
    "group_filter",
    "io_batch",
]


def _case(case_id: str, **overrides) -> dict:
    case = {
        "id": case_id,
        "category": "numeric",
        "compiled": True,
        "status": "ok",
        "python_wall_ms": 1000.0,
        "cold_wall_ms": 3000.0,
        "hot_wall_ms": 300.0,
        "e2e_speedup_cold": 0.3333,
        "e2e_speedup_hot": 3.0,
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


def _payload(cases: list[dict], *, kind: str = "report", gate: dict | None = None) -> dict:
    compiled = sum(1 for case in cases if case.get("compiled"))
    payload = {
        "schema": "keel.m7.e2e.v1",
        "kind": kind,
        "summary": {
            "cases": len(cases),
            "compiled_cases": compiled,
            "compile_coverage": (compiled / len(cases)) if cases else 0.0,
            "geomean_e2e_hot": 3.0,
            "geomean_e2e_cold": 0.3333,
            "geomean_python_speedup": 20.0,
            "fallback_rate": 0.0,
            "cache_writes": compiled,
            "cache_hits": compiled,
            "cache_invalidations": 0,
        },
        "cases": cases,
    }
    if kind == "baseline":
        payload["gate"] = dict(e2e_mod.DEFAULT_GATE) if e2e_mod is not None else {}
        if gate:
            payload["gate"].update(gate)
    return payload


class NewWorkloadScriptTests(unittest.TestCase):
    def test_three_new_workload_scripts_exist_and_run_deterministically(self):
        for wid, meta in EXPECTED_NEW.items():
            script = WORKLOADS_DIR / meta["script"]
            self.assertTrue(script.is_file(), f"missing workload script {script.name}")
        for name in ("call_chain.py", "group_filter.py", "io_batch.py"):
            script = WORKLOADS_DIR / name
            tmp = Path(tempfile.mkdtemp(prefix=f"keel-m8-{name}-"))
            self.addCleanup(shutil.rmtree, tmp, True)
            env = os.environ.copy()
            env["TMPDIR"] = str(tmp)
            env["TEMP"] = str(tmp)
            env["TMP"] = str(tmp)
            first = subprocess.run(
                [sys.executable, "-B", str(script)],
                env=env,
                cwd=REPO,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(first.returncode, 0, name + ": " + first.stdout + first.stderr)
            self.assertRegex(first.stdout.strip(), r"^RESULT -?[0-9]+(?:\.[0-9]+)?$", name)
            second = subprocess.run(
                [sys.executable, "-B", str(script)],
                env=env,
                cwd=REPO,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(second.returncode, 0, name + ": " + second.stdout + second.stderr)
            self.assertEqual(first.stdout, second.stdout, f"{name} must be deterministic")

    def test_new_workloads_represent_their_categories(self):
        call_chain = (WORKLOADS_DIR / "call_chain.py").read_text(encoding="utf-8")
        self.assertIn("def scale(", call_chain)
        self.assertIn("def bias(", call_chain)
        self.assertRegex(call_chain, r"bias\(scale\(")
        self.assertIn("range(40000)", call_chain)
        self.assertIn("range(CALLS)", call_chain)
        group_filter = (WORKLOADS_DIR / "group_filter.py").read_text(encoding="utf-8")
        self.assertIn('row["qty"] >= 3', group_filter)
        self.assertIn('row["price"] * row["qty"]', group_filter)
        self.assertRegex(group_filter, r"def \w+\(rows\)")
        io_batch = (WORKLOADS_DIR / "io_batch.py").read_text(encoding="utf-8")
        self.assertIn("TMPDIR", io_batch)
        self.assertTrue("read_text" in io_batch or "open(" in io_batch)
        self.assertIn("float(", io_batch)


class WorkloadDescriptorAndBaselineTests(unittest.TestCase):
    def test_e2e_workloads_table_has_eight_entries(self):
        if e2e_mod is None:
            self.fail("keel.e2e is not implemented")
        self.assertEqual(e2e_mod.SCHEMA, "keel.m7.e2e.v1")
        ids = [str(item["id"]) for item in e2e_mod.WORKLOADS]
        self.assertEqual(ids, EXPECTED_ALL)
        by_id = {str(item["id"]): item for item in e2e_mod.WORKLOADS}
        for wid, meta in EXPECTED_NEW.items():
            item = by_id[wid]
            self.assertEqual(item.get("script"), meta["script"], wid)
            self.assertEqual(item.get("category"), meta["category"], wid)
            self.assertEqual(item.get("function"), meta["function"], wid)
            self.assertTrue(str(item.get("description") or "").strip(), wid)
        for item in e2e_mod.WORKLOADS:
            self.assertTrue((WORKLOADS_DIR / str(item["script"])).is_file(), item)

    def test_baseline_records_all_eight_workloads_truthfully(self):
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        self.assertEqual(baseline.get("schema"), "keel.m7.e2e.v1")
        self.assertEqual(baseline.get("kind"), "baseline")
        cases = baseline.get("cases") or []
        by_id = {str(item.get("id")): item for item in cases}
        self.assertEqual(sorted(by_id), sorted(EXPECTED_ALL))
        for wid in EXPECTED_NEW:
            case = by_id[wid]
            self.assertEqual(case.get("status"), "ok", case)
            self.assertIn("e2e_speedup_hot", case)
            self.assertIn("cold_wall_ms", case)
            self.assertIn("hot_wall_ms", case)
            self.assertIn("verification_equal", case)
            if not case.get("compiled"):
                self.assertIs(case.get("expected_uncompiled"), True, case)
                self.assertTrue(str(case.get("reason") or "").strip(), case)
                self.assertIsNone(case.get("verification_equal"), case)
        # Self-check: the recorded baseline passes the gate as a report.
        ok, reasons = e2e_mod.evaluate_e2e_gate(baseline, baseline)
        self.assertTrue(ok, reasons)


class ExpectedUncompiledGateTests(unittest.TestCase):
    def _base(self, cases: list[dict], **kwargs) -> dict:
        if e2e_mod is None:
            self.fail("keel.e2e is not implemented")
        return _payload(cases, kind="baseline", **kwargs)

    def test_known_uncompiled_case_passes_when_recorded_in_baseline(self):
        cases = [
            _case("a"),
            _case("b"),
            _case(
                "new_uncompiled",
                compiled=False,
                cache_written=False,
                hot_cache_hit=False,
                verification_equal=None,
                python_speedup=1.0,
                e2e_speedup_hot=1.0,
                fallback_calls=0,
                kernel_calls=0,
                reason="call target not supported yet",
                expected_uncompiled=True,
            ),
        ]
        baseline = self._base(cases)
        current = copy.deepcopy(baseline)
        current["kind"] = "report"
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])

    def test_uncompiled_baseline_case_requires_expected_flag_and_reason(self):
        cases = [
            _case("a"),
            _case("b"),
            _case(
                "new_uncompiled",
                compiled=False,
                cache_written=False,
                hot_cache_hit=False,
                verification_equal=None,
                python_speedup=1.0,
                e2e_speedup_hot=1.0,
                reason=None,
            ),
        ]
        baseline = self._base(cases)
        ok, reasons = e2e_mod.evaluate_e2e_gate(baseline, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("expected_uncompiled" in r for r in reasons), reasons)

    def test_expected_uncompiled_baseline_with_compiled_true_is_rejected(self):
        cases = [_case("a"), _case("b"), _case("c", expected_uncompiled=True)]
        baseline = self._base(cases)
        ok, reasons = e2e_mod.evaluate_e2e_gate(baseline, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("expected_uncompiled" in r for r in reasons), reasons)

    def test_old_baseline_missing_new_workload_gives_migration_hint(self):
        all_cases = [_case("a"), _case("b"), _case("c")]
        baseline = self._base(all_cases[:2])
        current = _payload(all_cases)
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(
            any("baseline missing workload" in r and "refresh" in r for r in reasons),
            reasons,
        )

    def test_new_workload_missing_from_report_still_fails(self):
        all_cases = [_case("a"), _case("b"), _case("c")]
        baseline = self._base(all_cases)
        current = _payload(all_cases[:2])
        ok, reasons = e2e_mod.evaluate_e2e_gate(current, baseline)
        self.assertFalse(ok)
        self.assertTrue(any("missing workload: c" in r for r in reasons), reasons)


class NewWorkloadCliTests(unittest.TestCase):
    def test_cli_reports_new_workloads_with_required_fields(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m8-e2e-new-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "report.json"
        result = run_keel(
            [
                "bench",
                "--workloads",
                "--only",
                "call_chain,group_filter,io_batch",
                "--out",
                str(out),
            ],
            env_extra={"KEEL_E2E_REPS": "1"},
            timeout=420.0,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(report.get("schema"), "keel.m7.e2e.v1")
        self.assertEqual(
            [case["id"] for case in report["cases"]],
            ["call_chain", "group_filter", "io_batch"],
        )
        for case in report["cases"]:
            self.assertEqual(case.get("status"), "ok", case)
            self.assertGreater(case.get("python_wall_ms", 0), 0.0, case)
            self.assertGreater(case.get("cold_wall_ms", 0), 0.0, case)
            self.assertGreater(case.get("hot_wall_ms", 0), 0.0, case)
            self.assertGreater(case.get("e2e_speedup_hot", 0), 0.0, case)
            self.assertIsInstance(case.get("compiled"), bool, case)
            if case["compiled"]:
                self.assertIs(case.get("verification_equal"), True, case)
                self.assertTrue(case.get("cache_written"), case)
                self.assertTrue(case.get("hot_cache_hit"), case)
            else:
                self.assertTrue(str(case.get("reason") or "").strip(), case)
                self.assertIsNone(case.get("verification_equal"), case)
                self.assertFalse(case.get("cache_written"), case)


if __name__ == "__main__":
    unittest.main()
