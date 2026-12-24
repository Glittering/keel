"""M2 S1 tests: optimizer reads profile/source, selects hotspots, explains refusals."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from keel.optimizer import analyze_record
from tests.helpers import EXAMPLES, FIXTURES, REPO, read_records, run_keel


def _record_for(entry: Path, func: str, line: int, *, top: bool = True) -> dict:
    return {
        "run_id": "r_test",
        "entry": str(entry),
        "workspace": str(REPO),
        "profile": {
            "available": True,
            "total_ms": 5.0,
            "top": [{"func": func, "file": str(entry), "line": line, "calls": 1, "self_ms": 3.0, "cum_ms": 3.0, "share": 0.6}] if top else [],
        },
    }


def _def_line(path: Path, name: str) -> int:
    for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if text.startswith(f"def {name}("):
            return number
    raise AssertionError(f"def {name} not found in {path}")


class OptimizerAnalysisTests(unittest.TestCase):
    def test_selects_dot_hotspot_as_specializable_reduction(self):
        entry = EXAMPLES / "hello_hotloop.py"
        rec = _record_for(entry, "dot", _def_line(entry, "dot"))
        analysis = analyze_record(rec, workspace=REPO)
        self.assertEqual(analysis["status"], "specializable", analysis)
        self.assertEqual(analysis["function"], "dot")
        self.assertEqual(analysis["line"], _def_line(entry, "dot"))
        self.assertIsNone(analysis["reason"])
        pattern = analysis["pattern"]
        self.assertEqual(pattern["args"], ["a", "b"])
        self.assertEqual(pattern["accumulator"], "total")
        self.assertEqual(pattern["init_value"], 0.0)
        self.assertEqual(pattern["loop_vars"], ["x", "y"])
        self.assertEqual(pattern["iter_args"], ["a", "b"])
        self.assertEqual(pattern["expression"], "x * y")

    def test_dynamic_attribute_loop_is_rejected_with_reason(self):
        entry = FIXTURES / "dynamic_attr.py"
        rec = _record_for(entry, "total", _def_line(entry, "total"))
        analysis = analyze_record(rec, workspace=REPO)
        self.assertEqual(analysis["status"], "not_supported", analysis)
        self.assertEqual(analysis["function"], "total")
        self.assertIsNone(analysis["pattern"])
        self.assertIn("attribute", analysis["reason"].lower())

    def test_hotspot_in_imported_module_is_not_yet_supported(self):
        helper = FIXTURES / "helper_dot.py"
        rec = _record_for(helper, "dot", _def_line(helper, "dot"))
        rec["entry"] = str(FIXTURES / "uses_helper.py")
        analysis = analyze_record(rec, workspace=REPO)
        self.assertEqual(analysis["status"], "not_supported", analysis)
        self.assertIn("entry", analysis["reason"].lower())

    def test_missing_profile_reports_no_hotspot(self):
        entry = EXAMPLES / "hello_hotloop.py"
        rec = _record_for(entry, "dot", 1, top=False)
        rec["profile"] = {"available": False, "total_ms": 0.0, "top": []}
        analysis = analyze_record(rec, workspace=REPO)
        self.assertEqual(analysis["status"], "no_hotspot", analysis)
        self.assertIn("profile", analysis["reason"].lower())



if __name__ == "__main__":
    unittest.main()
