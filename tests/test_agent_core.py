"""M4 S1 tests: diagnosis, proposal safety validation and whitelist checks."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from keel import agent


class DiagnosisTests(unittest.TestCase):
    def test_diagnosis_summarizes_hotspot_optimization_fallback_snippet_and_evidence(self):
        source = "\n".join(
            [
                "import numpy as np",
                "",
                "def dot(a, b):",
                "    total = 0.0",
                "    for x, y in zip(a, b):",
                "        total += x * y",
                "    return total",
                "",
            ]
        )
        record = {
            "status": "ok",
            "entry": "examples/hello_hotloop.py",
            "exit": {"code": 0},
            "quota_used": {"wall_ms": 101.5, "cpu_ms": 88.0},
            "profile": {
                "available": True,
                "top": [
                    {
                        "func": "dot",
                        "file": "examples/hello_hotloop.py",
                        "line": 19,
                        "self_ms": 2.8,
                        "share": 0.71,
                    }
                ],
            },
            "optimization": {
                "status": "prepared",
                "function": "dot",
                "line": 19,
                "backend": "clang-llvm",
                "reason": None,
                "benchmark": {
                    "speedup": 102.75,
                    "threshold": 1.2,
                    "accepted": True,
                },
                "runtime": {
                    "calls": 2,
                    "kernel_calls": 1,
                    "fallback_calls": 1,
                    "reasons": {"arg0: dtype float32 != float64": 1},
                },
            },
            "exception": None,
        }
        bundle = {
            "schema": "keel.m3.evidence.v1",
            "bundle_id": "e_abc123def456",
            "verdict": "pass",
            "reasons": [],
            "checks": {
                "tests": {"status": "pass", "passed": 2, "total": 2},
                "bench": {"speedup": 102.75, "threshold": 1.2},
            },
        }

        text = agent.diagnose(record, bundle=bundle, source_text=source)

        self.assertIn("Diagnosis", text)
        self.assertIn("`dot`", text)
        self.assertIn("examples/hello_hotloop.py:19", text)
        self.assertIn("prepared", text)
        self.assertIn("clang-llvm", text)
        self.assertIn("102.75", text)
        self.assertIn("arg0: dtype float32 != float64", text)
        self.assertIn("e_abc123def456", text)
        self.assertIn("Evidence", text)
        self.assertIn("pass", text)
        self.assertIn("def dot(a, b):", text)
        self.assertIn("total += x * y", text)
        # A readable snippet, not the entire source file.
        self.assertNotIn("import numpy as np", text)

    def test_diagnosis_reports_exception_and_missing_optimization(self):
        record = {
            "status": "error",
            "entry": "examples/broken.py",
            "exit": {"code": 1},
            "quota_used": {"wall_ms": 20.0, "cpu_ms": 10.0},
            "profile": {"available": True, "top": []},
            "optimization": {
                "status": "skipped",
                "function": None,
                "reason": "baseline run did not finish with status ok",
            },
            "exception": {
                "type": "ValueError",
                "message": "boom",
                "traceback": "Traceback (most recent call last): ...",
            },
        }

        text = agent.diagnose(record)

        self.assertIn("ValueError", text)
        self.assertIn("boom", text)
        self.assertIn("skipped", text)
        self.assertIn("error", text)


class ProposalValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-agent-core-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "examples").mkdir()
        (self.tmp / "tests").mkdir()
        (self.tmp / "python" / "src" / "keel").mkdir(parents=True)
        (self.tmp / "examples" / "app.py").write_text(
            "def f(x):\n    return x + 1\n", encoding="utf-8"
        )
        (self.tmp / "tests" / "test_app.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (self.tmp / "python" / "src" / "keel" / "policy.py").write_text(
            "DEFAULT = 1\n", encoding="utf-8"
        )

    def _proposal(self, changes, transform="local-annotation", schema=agent.PROPOSAL_SCHEMA):
        return {
            "schema": schema,
            "summary": "test proposal",
            "transform": transform,
            "changes": changes,
        }

    def test_valid_proposal_is_normalized(self):
        content = "def f(x):\n    y: int = x + 1\n    return y\n"
        proposal = self._proposal(
            [{"path": "examples/app.py", "content": content}]
        )
        normalized = agent.validate_proposal(proposal, workspace=self.tmp)
        self.assertEqual(normalized["summary"], "test proposal")
        self.assertEqual(normalized["transform"], "local-annotation")
        self.assertEqual(normalized["changes"][0]["path"], "examples/app.py")
        self.assertEqual(normalized["changes"][0]["content"], content)
        self.assertTrue(normalized["changes"][0]["existed"])

    def test_modifying_existing_test_is_rejected_with_reason(self):
        proposal = self._proposal(
            [
                {
                    "path": "tests/test_app.py",
                    "content": "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)  # weakened\n",
                }
            ]
        )
        with self.assertRaises(agent.ProposalRejected) as ctx:
            agent.validate_proposal(proposal, workspace=self.tmp, tests_dir="tests")
        message = str(ctx.exception)
        self.assertIn("tests/test_app.py", message)
        self.assertIn("protected", message.lower())

    def test_changing_policy_file_is_rejected(self):
        proposal = self._proposal(
            [
                {
                    "path": "python/src/keel/policy.py",
                    "content": "DEFAULT = 1000000\n",
                }
            ]
        )
        with self.assertRaises(agent.ProposalRejected) as ctx:
            agent.validate_proposal(proposal, workspace=self.tmp)
        self.assertIn("policy", str(ctx.exception).lower())

    def test_path_traversal_and_bad_schema_are_rejected(self):
        traversal = self._proposal(
            [{"path": "../outside.py", "content": "x = 1\n"}]
        )
        with self.assertRaises(agent.ProposalRejected):
            agent.validate_proposal(traversal, workspace=self.tmp)

        bad_schema = self._proposal(
            [{"path": "examples/app.py", "content": "x = 2\n"}], schema="wrong"
        )
        with self.assertRaises(agent.ProposalRejected) as ctx:
            agent.validate_proposal(bad_schema, workspace=self.tmp)
        self.assertIn("schema", str(ctx.exception).lower())

    def test_adding_a_new_test_file_is_allowed_but_source_must_change(self):
        proposal = self._proposal(
            [
                {
                    "path": "examples/app.py",
                    "content": "def f(x):\n    return x + 2\n",
                },
                {
                    "path": "tests/test_more.py",
                    "content": "import unittest\n\nclass T(unittest.TestCase):\n    def test_two(self):\n        self.assertEqual(2, 2)\n",
                },
            ],
            transform="pure-specialization-marker",
        )
        normalized = agent.validate_proposal(
            proposal, workspace=self.tmp, tests_dir="tests"
        )
        paths = [change["path"] for change in normalized["changes"]]
        self.assertEqual(paths, ["examples/app.py", "tests/test_more.py"])
        self.assertTrue(normalized["changes"][1]["existed"] is False)

    def test_noop_proposal_is_rejected(self):
        original = (self.tmp / "examples" / "app.py").read_text(encoding="utf-8")
        proposal = self._proposal(
            [{"path": "examples/app.py", "content": original}]
        )
        with self.assertRaises(agent.ProposalRejected) as ctx:
            agent.validate_proposal(proposal, workspace=self.tmp)
        self.assertIn("no changes", str(ctx.exception).lower())


class WhitelistTests(unittest.TestCase):
    def test_local_annotation_whitelist_accepts_annotation_only_change(self):
        before = "def dot(a, b):\n    total = 0.0\n    for x, y in zip(a, b):\n        total += x * y\n    return total\n"
        after = "def dot(a, b):\n    total: float = 0.0\n    for x, y in zip(a, b):\n        total += x * y\n    return total\n"
        ok, reason = agent.check_whitelist("local-annotation", before, after)
        self.assertTrue(ok, reason)

    def test_local_annotation_whitelist_rejects_semantic_change(self):
        before = "def dot(a, b):\n    total = 0.0\n    return total\n"
        after = "def dot(a, b):\n    total: float = 1.0\n    return total\n"
        ok, reason = agent.check_whitelist("local-annotation", before, after)
        self.assertFalse(ok)
        self.assertTrue(reason)

        # Parameter annotations are not local annotations.
        after_param = "def dot(a: object, b):\n    total = 0.0\n    return total\n"
        ok2, _ = agent.check_whitelist("local-annotation", before, after_param)
        self.assertFalse(ok2)

    def test_pure_specialization_marker_accepts_only_marker_lines_before_def(self):
        before = "def dot(a, b):\n    return a + b\n"
        after = "# keel: specialize\ndef dot(a, b):\n    return a + b\n"
        ok, reason = agent.check_whitelist(
            "pure-specialization-marker", before, after
        )
        self.assertTrue(ok, reason)

        # Marker plus an unrelated semantic edit must not pass.
        changed = "# keel: specialize\ndef dot(a, b):\n    return a - b\n"
        ok2, _ = agent.check_whitelist(
            "pure-specialization-marker", before, changed
        )
        self.assertFalse(ok2)

        # Marker not attached to a function definition must not pass.
        floating = "x = 1\n# keel: specialize\ny = 2\n"
        ok3, _ = agent.check_whitelist(
            "pure-specialization-marker", "x = 1\ny = 2\n", floating
        )
        self.assertFalse(ok3)

    def test_loop_invariant_hoist_accepts_verified_hoist_and_rejects_wrong_use(self):
        before = (
            "def scaled(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += x * 2.0\n"
            "    return total\n"
        )
        after = (
            "def scaled(xs):\n"
            "    total = 0.0\n"
            "    factor = 2.0\n"
            "    for x in xs:\n"
            "        total += x * factor\n"
            "    return total\n"
        )
        ok, reason = agent.check_whitelist("loop-invariant-hoist", before, after)
        self.assertTrue(ok, reason)

        wrong = after.replace("x * factor", "x * factor + 1.0")
        ok2, _ = agent.check_whitelist("loop-invariant-hoist", before, wrong)
        self.assertFalse(ok2)

        # A value depending on the loop variable is not loop-invariant.
        dependent = after.replace("factor = 2.0", "factor = x * 0.0 + 2.0")
        ok3, _ = agent.check_whitelist("loop-invariant-hoist", before, dependent)
        self.assertFalse(ok3)

    def test_unknown_transform_is_not_whitelisted(self):
        text = "def f():\n    return 1\n"
        ok, reason = agent.check_whitelist("rewrite-everything", text, text + "# x\n")
        self.assertFalse(ok)
        self.assertIn("whitelist", reason.lower())


if __name__ == "__main__":
    unittest.main()
