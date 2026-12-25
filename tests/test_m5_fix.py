"""M5-P2 tests: `keel build --fix` (prompt-only + external agent -> M4 pipeline)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

from tests.agent_helpers import AgentRepo
from tests.helpers import run_keel


def _write_stub(path: Path, template: Path, *, to_stdout: bool = False) -> Path:
    if to_stdout:
        body = (
            "import pathlib, sys\n"
            f"sys.stdout.write(pathlib.Path({str(template)!r}).read_text(encoding='utf-8'))\n"
        )
    else:
        body = (
            "import os, pathlib, shutil\n"
            f"shutil.copyfile({str(template)!r}, os.environ['KEEL_FIX_OUT'])\n"
        )
    path.write_text(body, encoding="utf-8")
    return path


class BuildFixTests(unittest.TestCase):
    def setUp(self):
        self.repo = AgentRepo("keel-m5-fix-")
        self.addCleanup(self.repo.cleanup)

    def build_fix(self, out_name: str, *extra: str, template: Path | None = None, to_stdout=False):
        out = self.repo.out_root / out_name
        args = ["build", self.repo.script_rel, "--out", str(out), "--tests", "tests"]
        if template is not None:
            stub = _write_stub(
                self.repo.root / f"stub_{out_name}.py", template, to_stdout=to_stdout
            )
            cmd = f'"{sys.executable}" "{stub}"'
            args += ["--fix", "--agent-cmd", cmd, *extra]
        else:
            args += [*extra]
        completed = run_keel(args, env_extra=self.repo.env, timeout=120, cwd=self.repo.repo)
        fix_path = out / "fix.json"
        fix = json.loads(fix_path.read_text(encoding="utf-8")) if fix_path.is_file() else None
        report_path = out / "report.md"
        report = report_path.read_text(encoding="utf-8") if report_path.is_file() else ""
        return completed, fix, report, out

    def test_fix_with_agent_cmd_passes_evidence_and_creates_pr(self):
        template = self.repo.write_proposal(name="template.json")
        completed, fix, report, out = self.build_fix(
            "fix-pr", template=template
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("AI 修复：已通过证据", completed.stdout)
        self.assertIsNotNone(fix)
        self.assertEqual(fix["schema"], "keel.m5.fix.v1")
        self.assertEqual(fix["status"], "pr_ready")
        self.assertEqual(fix["transform"], "local-annotation")
        self.assertEqual(fix["changed_files"], [self.repo.script_rel])
        self.assertTrue(fix["branch"].startswith("keel/agent-"))
        self.assertTrue(Path(fix["prompt"]).is_file())
        self.assertTrue(Path(fix["proposal"]).is_file())
        self.assertEqual(fix["evidence"]["verdict"], "pass")
        self.assertTrue(Path(fix["pr"]["json"]).is_file())
        self.assertTrue(Path(fix["pr"]["markdown"]).is_file())
        self.assertIn("git branch -D", completed.stdout)

        self.assertIn("## AI 建议（已通过证据）", report)
        self.assertIn(fix["branch"], report)
        self.assertIn(fix["pr"]["markdown"], report)
        self.assertIn("回滚", report)

        agent = json.loads((out / "agent" / "agent.json").read_text(encoding="utf-8"))
        self.assertEqual(agent["schema"], "keel.m4.agent.v1")
        self.assertEqual(agent["status"], "pr_ready")
        audit = self.repo.read_audit(out / "agent")
        events = [event["event"] for event in audit]
        self.assertIn("proposal_validated", events)
        self.assertIn("pr_created", events)

        prompt = (out / "agent" / "prompt.md").read_text(encoding="utf-8")
        self.assertIn("keel.m4.proposal.v1", prompt)
        self.assertIn("Diagnosis", prompt)
        self.assertIn("KEEL_FIX_OUT", prompt)

        self.assertEqual(self.repo.current_branch(), "main")
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(len(self.repo.agent_branches()), 1)

    def test_fix_auto_merges_whitelisted_change(self):
        template = self.repo.write_proposal(name="template-auto.json")
        completed, fix, report, _out = self.build_fix(
            "fix-auto", "--auto", template=template
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "merged")
        self.assertTrue(fix["merged"])
        self.assertTrue(fix["merge_commit"])
        self.assertIn("git revert -m 1", fix["rollback"]["command"])
        self.assertIn("## AI 建议（已通过证据）", report)
        self.assertIn("回滚", report)
        self.assertIn("total: float = 0.0", self.repo.source())
        self.assertEqual(self.repo.status(), "")

    def test_fix_accepts_proposal_on_stdout(self):
        template = self.repo.write_proposal(name="template-stdout.json")
        completed, fix, report, _out = self.build_fix(
            "fix-stdout", template=template, to_stdout=True
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "pr_ready")
        self.assertIn("## AI 建议（已通过证据）", report)

    def test_fix_without_agent_cmd_is_prompt_only_and_clean(self):
        completed, fix, report, out = self.build_fix("fix-prompt", "--fix")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("AI 修复：未执行", completed.stdout)
        self.assertEqual(fix["status"], "prompt_ready")
        prompt = out / "agent" / "prompt.md"
        self.assertTrue(prompt.is_file())
        self.assertIn("keel.m4.proposal.v1", prompt.read_text(encoding="utf-8"))
        self.assertIn("## AI 建议（未执行）", report)
        self.assertIn(str(prompt), completed.stdout)
        # Nothing in the workspace changed; no branch created.
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.head("main"), self.repo.head("HEAD"))

    def test_fix_rejects_test_tampering(self):
        source = self.repo.script_rel
        annotated = self.repo.annotated_source()
        tampered_tests = self.repo.test_file() + "\n# tampered\n"
        template = self.repo.write_proposal(
            name="template-tamper.json",
            changes=[
                {"path": source, "content": annotated},
                {"path": "tests/test_sample.py", "content": tampered_tests},
            ],
        )
        completed, fix, report, _out = self.build_fix("fix-tamper", template=template)
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertIn("AI 修复：被拒绝", completed.stdout)
        self.assertEqual(fix["status"], "rejected")
        self.assertTrue(fix["reasons"])
        self.assertIn("test", " ".join(fix["reasons"]).lower())
        self.assertIn("## AI 建议（被拒绝：原因）", report)
        self.assertIn(fix["reasons"][0], report)
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.current_branch(), "main")

    def test_fix_agent_command_failure_is_reported(self):
        completed, fix, report, _out = self.build_fix(
            "fix-fail", "--fix", "--agent-cmd", f'"{sys.executable}" -c "import sys; sys.exit(3)"'
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "agent_failed")
        self.assertTrue(fix["reasons"])
        self.assertIn("## AI 建议（被拒绝：原因）", report)
        self.assertEqual(self.repo.agent_branches(), [])
        self.assertEqual(self.repo.status(), "")

    def test_fix_without_proposal_is_rejected(self):
        noop = self.repo.root / "stub_noop.py"
        noop.write_text("print('nothing to say')\n", encoding="utf-8")
        completed, fix, report, _out = self.build_fix(
            "fix-noop", "--fix", "--agent-cmd", f'"{sys.executable}" "{noop}"'
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "rejected")
        self.assertIn("没有产出提案", fix["reasons"][0])
        self.assertIn("## AI 建议（被拒绝：原因）", report)
        self.assertEqual(self.repo.agent_branches(), [])


if __name__ == "__main__":
    unittest.main()