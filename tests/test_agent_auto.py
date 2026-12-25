"""M4 S3 tests: auto-merge whitelist, PR fallback and evidence-blocked PRs."""

from __future__ import annotations

import unittest

from tests.agent_helpers import AgentRepo, git


class AgentAutoTests(unittest.TestCase):
    def setUp(self):
        self.repo = AgentRepo("keel-agent-auto-")
        self.addCleanup(self.repo.cleanup)

    def _assert_unchanged_main(self, agent: dict) -> None:
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.head("HEAD"), agent["base_commit"])
        self.assertEqual(self.repo.status(), "")
        self.assertNotIn("total: float", self.repo.source())

    def test_auto_merges_whitelisted_passing_change_and_records_rollback(self):
        proposal = self.repo.write_proposal()
        out = self.repo.out_root / "agent-auto-merge"

        result = self.repo.agent(mode="auto", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "merged")
        self.assertEqual(agent["mode"], "auto")
        self.assertEqual(agent["mode_effective"], "auto")
        branch = agent["branch"]
        self.assertTrue(branch.startswith("keel/agent-"), branch)
        self.assertEqual(agent["base_branch"], "main")
        self.assertEqual(agent["head_commit"], self.repo.head(branch))
        self.assertNotEqual(agent["head_commit"], agent["base_commit"])
        merge_commit = agent["merge_commit"]
        self.assertEqual(merge_commit, self.repo.head("HEAD"))
        self.assertNotEqual(merge_commit, agent["head_commit"])

        # A real merge commit: first parent is the old main, second is the PR branch.
        self.assertEqual(
            git(self.repo.repo, "rev-parse", f"{merge_commit}^1").stdout.strip(),
            agent["base_commit"],
        )
        self.assertEqual(
            git(self.repo.repo, "rev-parse", f"{merge_commit}^2").stdout.strip(),
            agent["head_commit"],
        )

        # Workspace is clean and now contains the merged annotation.
        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.status(), "")
        self.assertIn("    total: float = 0.0\n", self.repo.source())
        self.assertEqual(agent["whitelist"]["eligible"], True, agent["whitelist"])
        self.assertIn("local-annotation", agent["whitelist"]["reason"])

        bundle = self.repo.read_json(out, "evidence.json")
        self.assertEqual(bundle["verdict"], "pass", bundle.get("reasons"))
        self.assertEqual(agent["evidence"]["bundle_id"], bundle["bundle_id"])
        self.assertEqual(agent["evidence"]["verdict"], "pass")

        pr = self.repo.read_json(out, "pr.json")
        self.assertTrue(pr["merged"])
        self.assertEqual(pr["status"], "merged")
        self.assertEqual(pr["merge_commit"], merge_commit)
        self.assertEqual(pr["evidence"]["bundle_id"], bundle["bundle_id"])
        rollback = agent["rollback"]
        self.assertEqual(rollback["merge_commit"], merge_commit)
        self.assertIn("git revert -m 1", rollback["command"])
        self.assertIn(merge_commit, rollback["command"])
        self.assertIn("git revert -m 1", (out / "pr.md").read_text(encoding="utf-8"))

        audit = self.repo.read_audit(out)
        events = [event["event"] for event in audit]
        for required in (
            "whitelist_checked",
            "evidence_built",
            "commit_created",
            "auto_merged",
            "pr_created",
        ):
            self.assertIn(required, events, events)
        whitelist_event = [e for e in audit if e["event"] == "whitelist_checked"][-1]
        self.assertTrue(whitelist_event["eligible"])

        # Rollback works with the recorded command and leaves a clean workspace.
        reverted = git(
            self.repo.repo,
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            "revert",
            "-m",
            "1",
            merge_commit,
            "--no-edit",
        )
        self.assertEqual(reverted.returncode, 0, reverted.stdout + reverted.stderr)
        self.assertIn("    total = 0.0\n", self.repo.source())
        self.assertNotIn("total: float", self.repo.source())
        self.assertEqual(self.repo.status(), "")

    def test_auto_accepts_pure_specialization_marker_whitelist(self):
        marked = self.repo.source().replace(
            "def dot(a, b):", "# keel: specialize\ndef dot(a, b):", 1
        )
        proposal = self.repo.write_proposal(
            transform="pure-specialization-marker",
            changes=[{"path": self.repo.script_rel, "content": marked}],
            summary="Mark dot for pure-function specialization",
        )
        out = self.repo.out_root / "agent-auto-marker"

        result = self.repo.agent(mode="auto", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "merged")
        self.assertEqual(agent["mode_effective"], "auto")
        self.assertTrue(agent["whitelist"]["eligible"], agent["whitelist"])
        self.assertIn("# keel: specialize\ndef dot(a, b):", self.repo.source())
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.read_json(out, "evidence.json")["verdict"], "pass")

    def test_auto_with_out_of_scope_change_falls_back_to_pr(self):
        # The label claims a whitelisted transform, but the actual diff is only a
        # local annotation, so the whitelist check (not the label) must reject auto.
        proposal = self.repo.write_proposal(transform="loop-invariant-hoist")
        out = self.repo.out_root / "agent-auto-fallback"

        result = self.repo.agent(mode="auto", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "fallback_pr")
        self.assertEqual(agent["mode"], "auto")
        self.assertEqual(agent["mode_effective"], "pr")
        self.assertEqual(agent["whitelist"]["eligible"], False)
        self.assertTrue(agent["branch"].startswith("keel/agent-"))
        self.assertIsNone(agent["merge_commit"])
        reasons = " ".join(agent.get("reasons") or [])
        self.assertIn("whitelist", reasons.lower())
        self.assertIn("fallback", reasons.lower())

        # No merge: main stays at base and the source is unchanged.
        self._assert_unchanged_main(agent)
        self.assertEqual(self.repo.head(agent["branch"]), agent["head_commit"])
        branch_source = git(
            self.repo.repo, "show", f"{agent['branch']}:{self.repo.script_rel}"
        ).stdout
        self.assertIn("total: float", branch_source)

        bundle = self.repo.read_json(out, "evidence.json")
        self.assertEqual(bundle["verdict"], "pass", bundle.get("reasons"))
        pr = self.repo.read_json(out, "pr.json")
        self.assertFalse(pr["merged"])
        self.assertEqual(pr["branch"], agent["branch"])
        self.assertEqual(pr["evidence"]["bundle_id"], bundle["bundle_id"])
        audit = self.repo.read_audit(out)
        events = [event["event"] for event in audit]
        self.assertIn("auto_fallback", events)
        self.assertNotIn("auto_merged", events)
        fallback = [e for e in audit if e["event"] == "auto_fallback"][-1]
        self.assertIn("whitelist", str(fallback["reason"]).lower())

    def test_evidence_failure_blocks_pr_and_keeps_workspace_untouched(self):
        # Semantically wrong candidate: passes the test suite but differential/fuzz
        # against the baseline catch it, so no PR branch may be kept.
        wrong = self.repo.source().replace(
            "    total = 0.0\n", "    total: float = 1.0\n", 1
        )
        proposal = self.repo.write_proposal(
            changes=[{"path": self.repo.script_rel, "content": wrong}],
            summary="Wrong accumulator initial value",
        )
        out = self.repo.out_root / "agent-blocked"

        result = self.repo.agent(mode="pr", proposal=proposal, out=out)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        agent = self.repo.read_json(out, "agent.json")
        self.assertEqual(agent["status"], "blocked")
        self.assertIsNone(agent.get("branch"))
        self.assertEqual(agent["mode"], "pr")
        self.assertEqual(agent["mode_effective"], "pr")
        self.assertIsNone(agent.get("pr"))
        self.assertEqual(self.repo.agent_branches(), [])
        self._assert_unchanged_main(agent)
        self.assertEqual(self.repo.head("HEAD"), agent["base_commit"])

        bundle = self.repo.read_json(out, "evidence.json")
        self.assertEqual(bundle["verdict"], "fail")
        self.assertEqual(bundle["checks"]["differential"]["status"], "fail")
        self.assertGreater(bundle["checks"]["differential"]["mismatches"], 0)
        self.assertEqual(agent["evidence"]["verdict"], "fail")
        self.assertTrue(agent["evidence"]["reasons"])
        self.assertIn("differential", " ".join(agent["reasons"]))
        self.assertFalse((out / "pr.json").exists())
        self.assertFalse((out / "pr.md").exists())

        audit = self.repo.read_audit(out)
        events = [event["event"] for event in audit]
        self.assertIn("evidence_built", events)
        self.assertIn("proposal_blocked", events)
        self.assertNotIn("commit_created", events)
        self.assertNotIn("pr_created", events)


if __name__ == "__main__":
    unittest.main()
