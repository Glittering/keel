"""M4 S2 tests: isolated branch/PR workflow, audit log, rejection and advisory."""

from __future__ import annotations

import hashlib
import unittest

from tests.agent_helpers import AgentRepo, git


class AgentWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.repo = AgentRepo("keel-agent-workspace-")
        self.addCleanup(self.repo.cleanup)

    def test_pr_mode_creates_branch_pr_artifacts_evidence_and_audit(self):
        proposal = self.repo.write_proposal()
        out = self.repo.out_root / "agent-pr"

        result = self.repo.agent(mode="pr", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Diagnosis", result.stdout)
        self.assertIn("dot", result.stdout)

        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["schema"], "keel.m4.agent.v1")
        self.assertEqual(agent["status"], "pr_ready")
        self.assertEqual(agent["mode"], "pr")
        self.assertEqual(agent["mode_effective"], "pr")
        self.assertEqual(agent["base_branch"], "main")
        branch = agent["branch"]
        self.assertTrue(branch.startswith("keel/agent-"), branch)
        self.assertEqual(agent["base_commit"], self.repo.head("main"))
        self.assertEqual(agent["head_commit"], self.repo.head(branch))
        self.assertNotEqual(agent["head_commit"], agent["base_commit"])
        self.assertIsNone(agent.get("merge_commit"))
        self.assertEqual(agent["script"], self.repo.script_rel)

        # Workspace untouched: still on main at base, clean status, original source.
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.head("HEAD"), agent["base_commit"])
        self.assertEqual(self.repo.status(), "")
        self.assertIn("    total = 0.0\n", self.repo.source())
        self.assertNotIn("total: float", self.repo.source())

        # The PR branch contains the annotation commit.
        branch_source = git(
            self.repo.repo, "show", f"{branch}:{self.repo.script_rel}"
        ).stdout
        self.assertIn("    total: float = 0.0\n", branch_source)
        parent = git(self.repo.repo, "rev-parse", f"{branch}^").stdout.strip()
        self.assertEqual(parent, agent["base_commit"])

        # Evidence bundle is attached and passes for the patched candidate.
        bundle = self.repo.read_json(out, "evidence.json")
        self.assertEqual(bundle["schema"], "keel.m3.evidence.v1")
        self.assertEqual(bundle["verdict"], "pass", bundle.get("reasons"))
        self.assertEqual(bundle["reasons"], [])
        self.assertEqual(bundle["baseline"]["entry"], self.repo.script_rel)
        self.assertEqual(bundle["candidate"]["kind"], "patch")
        expected_sha = "sha256:" + hashlib.sha256(
            branch_source.encode("utf-8")
        ).hexdigest()
        self.assertEqual(bundle["candidate"]["patch_sha"], expected_sha)
        tests_check = bundle["checks"]["tests"]
        self.assertEqual(tests_check["status"], "pass")
        self.assertEqual(tests_check["passed"], 2)
        self.assertEqual(tests_check["total"], 2)
        self.assertIs(tests_check["protected"], True)
        self.assertEqual(bundle["checks"]["differential"]["status"], "pass")
        self.assertEqual(bundle["checks"]["differential"]["oracle"], "baseline_vs_candidate")
        self.assertEqual(bundle["checks"]["fuzz"]["status"], "pass")
        self.assertEqual(bundle["checks"]["bench"]["status"], "not_applicable")
        self.assertEqual(agent["evidence"]["bundle_id"], bundle["bundle_id"])
        self.assertEqual(agent["evidence"]["verdict"], "pass")
        self.assertTrue(agent["evidence"]["path"].endswith("evidence.json"))

        # PR record + readable PR body reference the evidence.
        pr = self.repo.read_json(out, "pr.json")
        self.assertEqual(pr["schema"], "keel.m4.pr.v1")
        self.assertEqual(pr["branch"], branch)
        self.assertEqual(pr["base_branch"], "main")
        self.assertEqual(pr["base_commit"], agent["base_commit"])
        self.assertEqual(pr["head_commit"], agent["head_commit"])
        self.assertEqual(pr["changed_files"], [self.repo.script_rel])
        self.assertEqual(pr["evidence"]["bundle_id"], bundle["bundle_id"])
        self.assertEqual(pr["evidence"]["verdict"], "pass")
        pr_md = (out / "pr.md").read_text(encoding="utf-8")
        self.assertIn(branch, pr_md)
        self.assertIn(self.repo.script_rel, pr_md)
        self.assertIn(bundle["bundle_id"], pr_md)
        self.assertIn("pass", pr_md.lower())
        self.assertIn("dot", pr_md)

        diagnosis_md = (out / "diagnosis.md").read_text(encoding="utf-8")
        self.assertIn("Diagnosis", diagnosis_md)
        self.assertIn("`dot`", diagnosis_md)
        self.assertIn(bundle["bundle_id"], diagnosis_md)
        self.assertIn("total: float = 0.0", diagnosis_md)

        # Audit log: every event timestamped, records the full PR flow.
        audit = self.repo.read_audit(out)
        self.assertTrue(audit)
        for event in audit:
            self.assertIn("ts", event)
            self.assertIn("event", event)
        events = [event["event"] for event in audit]
        for required in (
            "baseline_run",
            "proposal_validated",
            "branch_created",
            "changes_applied",
            "evidence_built",
            "commit_created",
            "pr_created",
        ):
            self.assertIn(required, events, events)
        self.assertEqual(agent["audit_log"], str((out / "audit.jsonl").resolve()))
        self.assertTrue((out / "test-manifest.json").is_file())

    def test_advisory_mode_only_diagnoses_and_never_touches_workspace(self):
        proposal = self.repo.write_proposal()
        out = self.repo.out_root / "agent-advisory"

        result = self.repo.agent(mode="advisory", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Diagnosis", result.stdout)
        self.assertIn("dot", result.stdout)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "report_only")
        self.assertEqual(agent["mode"], "advisory")
        self.assertEqual(agent["mode_effective"], "advisory")
        self.assertIsNone(agent.get("branch"))
        self.assertIsNone(agent.get("evidence"))
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.status(), "")
        self.assertIn("    total = 0.0\n", self.repo.source())
        self.assertFalse((out / "evidence.json").exists())
        self.assertTrue((out / "diagnosis.md").is_file())
        self.assertIn("total += x * y", (out / "diagnosis.md").read_text(encoding="utf-8"))
        audit = self.repo.read_audit(out)
        events = [event["event"] for event in audit]
        self.assertIn("baseline_run", events)
        self.assertIn("proposal_not_applied", events)
        self.assertNotIn("branch_created", events)

    def test_no_proposal_reports_diagnosis_without_creating_branch(self):
        out = self.repo.out_root / "agent-report"
        result = self.repo.agent(proposal=None, out=out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "report_only")
        self.assertEqual(agent["mode"], "pr")  # default requested mode
        self.assertEqual(agent["mode_effective"], "advisory")
        self.assertIsNone(agent.get("branch"))
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertTrue((out / "diagnosis.md").is_file())
        self.assertIn("dot", (out / "diagnosis.md").read_text(encoding="utf-8"))
        self.assertIn("no proposal", " ".join(agent.get("reasons") or []).lower())

    def test_proposal_modifying_existing_test_is_rejected_and_audited(self):
        weakened = self.repo.test_file().replace(
            "self.assertEqual(1 + 1, 2)", "self.assertTrue(True)"
        )
        proposal = self.repo.write_proposal(
            changes=[
                {"path": self.repo.script_rel, "content": self.repo.annotated_source()},
                {"path": "tests/test_sample.py", "content": weakened},
            ]
        )
        out = self.repo.out_root / "agent-reject-test"
        before_source = self.repo.source()
        before_tests = self.repo.test_file()

        result = self.repo.agent(mode="pr", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "rejected")
        reasons = " ".join(agent.get("reasons") or [])
        self.assertIn("tests/test_sample.py", reasons)
        self.assertIn("protected", reasons.lower())
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.test_file(), before_tests)
        self.assertEqual(self.repo.source(), before_source)
        audit = self.repo.read_audit(out)
        rejected = [e for e in audit if e["event"] == "proposal_rejected"]
        self.assertTrue(rejected, audit)
        self.assertIn("tests/test_sample.py", str(rejected[-1]))
        self.assertIn("protected", str(rejected[-1]["reason"]).lower())
        # Baseline diagnosis still produced; no evidence/PR for a rejected proposal.
        self.assertTrue((out / "diagnosis.md").is_file())
        self.assertFalse((out / "evidence.json").exists())

    def test_dirty_workspace_rejects_proposal_without_changes(self):
        dirty_source = self.repo.source() + "# uncommitted local edit\n"
        (self.repo.repo / self.repo.script_rel).write_text(dirty_source, encoding="utf-8")
        proposal = self.repo.write_proposal(
            changes=[
                {"path": self.repo.script_rel, "content": self.repo.annotated_source()}
            ]
        )
        out = self.repo.out_root / "agent-reject-dirty"
        branch_count_before = len(self.repo.branches())

        result = self.repo.agent(mode="pr", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "rejected")
        reasons = " ".join(agent.get("reasons") or []).lower()
        self.assertIn("workspace", reasons)
        self.assertIn("clean", reasons)
        self.assertEqual(len(self.repo.branches()), branch_count_before)
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(
            (self.repo.repo / self.repo.script_rel).read_text(encoding="utf-8"),
            dirty_source,
        )
        self.assertIn(" M examples/hello_hotloop.py", self.repo.status())
        audit = self.repo.read_audit(out)
        self.assertTrue(
            any(e["event"] == "proposal_rejected" for e in audit), audit
        )


if __name__ == "__main__":
    unittest.main()
