"""M4 S4 tests: CLI boundaries, Skill documentation and agent status wiring."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tests.agent_helpers import AgentRepo
from tests.helpers import REPO, run_keel


class AgentCliSkillTests(unittest.TestCase):
    def setUp(self):
        self.repo = AgentRepo("keel-agent-cli-")
        self.addCleanup(self.repo.cleanup)

    def test_skill_guides_coding_agent_and_forbids_test_weakening(self):
        skill = REPO / "skills" / "keel" / "SKILL.md"
        self.assertTrue(skill.is_file(), skill)
        text = skill.read_text(encoding="utf-8")
        self.assertIn("keel run", text)
        self.assertIn("keel agent", text)
        self.assertIn("--mode", text)
        for mode in ("advisory", "pr", "auto"):
            self.assertIn(mode, text)
        self.assertIn("keel.m4.proposal.v1", text)
        self.assertIn("evidence", text.lower())
        self.assertIn("audit", text.lower())
        for transform in (
            "local-annotation",
            "loop-invariant-hoist",
            "pure-specialization-marker",
        ):
            self.assertIn(transform, text)
        lower = text.lower()
        self.assertTrue(
            "never modify" in lower or "禁止" in text or "do not modify" in lower,
            "skill must explicitly forbid modifying tests/expectations/policy",
        )
        self.assertIn("test", lower)

        readme = (REPO / "skills" / "README.md").read_text(encoding="utf-8")
        self.assertIn("keel/SKILL.md", readme)
        self.assertNotIn("占位", readme)

    def test_cli_usage_errors_exit_2(self):
        missing = run_keel(
            ["agent", "examples/does_not_exist.py", "--out", str(self.repo.out_root / "missing")],
            env_extra=self.repo.env,
            cwd=self.repo.repo,
        )
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
        self.assertIn("keel agent", missing.stderr)
        self.assertIn("file not found", missing.stderr.lower())

        bad_mode = self.repo.agent(mode="yolo")  # type: ignore[arg-type]
        self.assertEqual(bad_mode.returncode, 2, bad_mode.stdout + bad_mode.stderr)
        self.assertIn("invalid choice", bad_mode.stderr.lower())
        self.assertEqual(self.repo.agent_branches(), [])

    def test_invalid_proposal_json_is_rejected_and_audited(self):
        proposal = self.repo.root / "broken.json"
        proposal.write_text("{ not valid json", encoding="utf-8")
        out = self.repo.out_root / "agent-bad-json"

        result = self.repo.agent(mode="pr", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "rejected")
        self.assertIn("proposal", " ".join(agent["reasons"]).lower())
        self.assertIn("json", " ".join(agent["reasons"]).lower())
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")
        audit = self.repo.read_audit(out)
        self.assertTrue(any(e["event"] == "proposal_rejected" for e in audit), audit)
        # Baseline diagnosis is still available even when the proposal is malformed.
        self.assertTrue((out / "diagnosis.md").is_file())

    def test_advisory_rejects_test_modification_and_records_reason(self):
        weakened = self.repo.test_file().replace(
            "self.assertEqual(1 + 1, 2)", "self.assertTrue(True)"
        )
        proposal = self.repo.write_proposal(
            changes=[{"path": "tests/test_sample.py", "content": weakened}]
        )
        out = self.repo.out_root / "agent-advisory-reject"

        result = self.repo.agent(mode="advisory", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "rejected")
        self.assertIn("protected", " ".join(agent["reasons"]).lower())
        self.assertIn("tests/test_sample.py", " ".join(agent["reasons"]))
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.test_file().count("assertEqual"), 2)
        audit = self.repo.read_audit(out)
        rejected = [e for e in audit if e["event"] == "proposal_rejected"]
        self.assertTrue(rejected, audit)
        self.assertIn("tests/test_sample.py", str(rejected[-1]))

    def test_auto_falls_back_to_pr_when_proposal_adds_new_test(self):
        extra_test = (
            "import unittest\n\n"
            "class ExtraTests(unittest.TestCase):\n"
            "    def test_extra(self):\n"
            "        self.assertEqual(2 + 2, 4)\n"
        )
        proposal = self.repo.write_proposal(
            changes=[
                {"path": self.repo.script_rel, "content": self.repo.annotated_source()},
                {"path": "tests/test_extra.py", "content": extra_test},
            ]
        )
        out = self.repo.out_root / "agent-extra-test"

        result = self.repo.agent(mode="auto", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "fallback_pr")
        self.assertEqual(agent["mode"], "auto")
        self.assertEqual(agent["mode_effective"], "pr")
        self.assertFalse(agent["whitelist"]["eligible"])
        self.assertIn("single change", agent["whitelist"]["reason"])
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.status(), "")
        self.assertNotIn("total: float", self.repo.source())
        self.assertFalse((self.repo.repo / "tests" / "test_extra.py").exists())
        branch = agent["branch"]
        self.assertTrue(branch.startswith("keel/agent-"))

        bundle = self.repo.read_json(out, "evidence.json")
        self.assertEqual(bundle["verdict"], "pass", bundle.get("reasons"))
        tests = bundle["checks"]["tests"]
        self.assertEqual(tests["status"], "pass")
        self.assertEqual(tests["total"], 3)
        self.assertEqual(tests["passed"], 3)
        self.assertIs(tests["protected"], True)
        self.assertIn("test_extra.py", tests.get("added_tests") or [])
        self.assertIn(
            "tests/test_extra.py", agent["changed_files"]
        )
        self.assertEqual(self.repo.agent_branches(), [branch])

    def test_status_mentions_internal_commands_and_completed_stage(self):
        result = run_keel(["status"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("internal", result.stdout.lower())
        self.assertIn("agent", result.stdout.lower())
        self.assertIn("M5", result.stdout)
        self.assertIn("keel build", result.stdout)


if __name__ == "__main__":
    unittest.main()
