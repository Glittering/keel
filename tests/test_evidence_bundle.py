"""M3 S1 tests: EvidenceBundle construction, verdict rules and markdown summary."""

from __future__ import annotations

import copy
import unittest

from keel import evidence


def passing_checks() -> dict:
    return {
        "tests": {
            "runner": "unittest",
            "source": "existing",
            "status": "pass",
            "total": 2,
            "passed": 2,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "protected": True,
            "modified_tests": [],
            "missing_tests": [],
            "added_tests": [],
            "detail": "OK",
        },
        "differential": {
            "oracle": "interpreted_python_vs_kernel",
            "cases": 3,
            "mismatches": 0,
            "status": "pass",
            "details": [],
        },
        "fuzz": {
            "cases": 12,
            "mismatches": 0,
            "crashes": 0,
            "guard_cases": 5,
            "guard_rejections": 5,
            "guard_failures": 0,
            "status": "pass",
            "details": [],
        },
        "bench": {
            "unit": "median_ms",
            "same_machine": True,
            "reps": 7,
            "baseline": 13.2,
            "candidate": 0.117,
            "speedup": 112.8,
            "threshold": 1.2,
            "accepted": True,
            "manual": {
                "reps": 9,
                "baseline": 13.3,
                "candidate": 0.119,
                "speedup": 111.7,
                "relative_error_pct": 1.0,
                "tolerance_pct": 15.0,
                "within_tolerance": True,
            },
            "status": "pass",
        },
    }


def candidate(kind: str = "kernel") -> dict:
    if kind == "patch":
        return {
            "kind": "patch",
            "candidate_path": "candidate.py",
            "patch_sha": "sha256:candidate",
            "kernel_path": None,
            "kernel_sha": None,
            "function": "dot",
            "line": 19,
            "shapes": [[200_000], [200_000]],
        }
    return {
        "kind": "kernel",
        "kernel_path": "/tmp/kernel.dylib",
        "kernel_sha": "sha256:kernel",
        "patch_sha": None,
        "function": "dot",
        "line": 19,
        "shapes": [[200_000], [200_000]],
    }


def baseline() -> dict:
    return {
        "entry": "examples/hello_hotloop.py",
        "code_hash": "sha256:entry",
        "run_id": None,
    }


class EvidenceBundleTests(unittest.TestCase):
    def test_pass_bundle_is_complete_and_markdown_rendered(self):
        bundle = evidence.make_bundle(
            candidate=candidate(),
            baseline=baseline(),
            checks=passing_checks(),
            fallback={"triggered": 4, "reasons": {"arg0: dtype float32 != float64": 1}},
        )
        self.assertEqual(bundle["schema"], evidence.SCHEMA)
        self.assertTrue(bundle["bundle_id"].startswith("e_"), bundle["bundle_id"])
        self.assertIn("created_at", bundle)
        self.assertEqual(bundle["candidate"]["function"], "dot")
        self.assertEqual(bundle["baseline"]["code_hash"], "sha256:entry")
        self.assertEqual(bundle["verdict"], "pass", bundle["reasons"])
        self.assertEqual(bundle["reasons"], [])
        self.assertEqual(bundle["fallback"]["triggered"], 4)
        for check in ("tests", "differential", "fuzz", "bench"):
            self.assertIn(check, bundle["checks"])

        markdown = evidence.render_markdown(bundle)
        self.assertIn("# EvidenceBundle", markdown)
        self.assertIn(bundle["bundle_id"], markdown)
        self.assertIn("pass", markdown)
        self.assertIn("dot", markdown)
        self.assertIn("112.8", markdown)
        for section in ("Tests", "Differential", "Fuzz", "Benchmark", "Fallback", "Reasons"):
            self.assertIn(section, markdown)
        self.assertIn("arg0: dtype float32 != float64", markdown)

    def test_failed_differential_sets_verdict_fail(self):
        checks = passing_checks()
        checks["differential"].update(
            {
                "mismatches": 1,
                "status": "fail",
                "details": [
                    {
                        "suite": "differential",
                        "case": 0,
                        "shape": [[200_000], [200_000]],
                        "expected": 150000.0,
                        "actual": 42.0,
                        "reason": "mismatch: python=150000.0 kernel=42.0",
                    }
                ],
            }
        )
        bundle = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=checks
        )
        self.assertEqual(bundle["verdict"], "fail")
        joined = " ".join(bundle["reasons"]).lower()
        self.assertIn("differential", joined)
        self.assertIn("mismatch", joined)
        markdown = evidence.render_markdown(bundle).lower()
        self.assertIn("fail", markdown)
        self.assertIn("mismatch", markdown)
        self.assertIn("42.0", markdown)

    def test_rejected_weakened_tests_set_verdict_fail(self):
        checks = passing_checks()
        checks["tests"].update(
            {
                "status": "rejected",
                "protected": False,
                "total": 0,
                "passed": 0,
                "modified_tests": ["tests/test_dot.py"],
                "detail": "protected test files modified: tests/test_dot.py",
            }
        )
        bundle = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=checks
        )
        self.assertEqual(bundle["verdict"], "fail")
        joined = " ".join(bundle["reasons"])
        self.assertIn("test protection", joined.lower())
        self.assertIn("tests/test_dot.py", joined)
        markdown = evidence.render_markdown(bundle)
        self.assertIn("tests/test_dot.py", markdown)
        self.assertIn("fail", markdown.lower())

    def test_missing_evidence_yields_insufficient_evidence(self):
        checks = passing_checks()
        checks["tests"].update(
            {
                "status": "no_tests",
                "protected": None,
                "total": 0,
                "passed": 0,
                "detail": "no tests found",
            }
        )
        checks["differential"].update({"status": "error", "cases": 0, "detail": "child failed"})
        bundle = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=checks
        )
        self.assertEqual(bundle["verdict"], "insufficient_evidence", bundle["reasons"])
        joined = " ".join(bundle["reasons"]).lower()
        self.assertIn("test", joined)
        self.assertIn("differential", joined)
        self.assertIn("insufficient", evidence.render_markdown(bundle).lower())

    def test_benchmark_threshold_and_manual_tolerance_control_verdict(self):
        checks = passing_checks()
        checks["bench"].update(
            {
                "accepted": False,
                "status": "fail",
                "speedup": 0.8,
                "manual": {**checks["bench"]["manual"], "speedup": 0.8, "within_tolerance": True},
            }
        )
        bundle = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=checks
        )
        self.assertEqual(bundle["verdict"], "fail")
        self.assertIn("threshold", " ".join(bundle["reasons"]).lower())

        checks = passing_checks()
        checks["bench"]["manual"].update(
            {
                "speedup": 80.0,
                "relative_error_pct": 40.0,
                "within_tolerance": False,
            }
        )
        bundle = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=checks
        )
        self.assertEqual(bundle["verdict"], "fail")
        joined = " ".join(bundle["reasons"]).lower()
        self.assertIn("manual", joined)
        self.assertIn("tolerance", joined)
        self.assertIn("40.0", joined)

        patch_checks = passing_checks()
        patch_checks["bench"] = {
            "unit": "median_ms",
            "same_machine": True,
            "reps": 0,
            "baseline": None,
            "candidate": None,
            "speedup": 0.0,
            "threshold": 1.2,
            "accepted": False,
            "manual": None,
            "status": "not_applicable",
        }
        bundle = evidence.make_bundle(
            candidate=candidate("patch"), baseline=baseline(), checks=patch_checks
        )
        self.assertEqual(bundle["verdict"], "pass", bundle["reasons"])

    def test_bundle_id_is_deterministic_for_same_candidate_and_baseline(self):
        first = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=passing_checks()
        )
        second = evidence.make_bundle(
            candidate=candidate(), baseline=baseline(), checks=passing_checks()
        )
        self.assertEqual(first["bundle_id"], second["bundle_id"])

        other = copy.deepcopy(candidate())
        other["kernel_sha"] = "sha256:other"
        third = evidence.make_bundle(
            candidate=other, baseline=baseline(), checks=passing_checks()
        )
        self.assertNotEqual(first["bundle_id"], third["bundle_id"])


if __name__ == "__main__":
    unittest.main()
