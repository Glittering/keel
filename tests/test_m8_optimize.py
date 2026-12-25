"""M8-S7 tests: `keel optimize` config resolution, one-command loop and
uncompilable-hotspot rewrite closed loop.

Written before the S7 implementation:
- no --agent-cmd reads KEEL_AGENT_CMD, then `.keel/optimize.json` `agent_cmd`
  (string or array); explicit --agent-cmd overrides both;
- no agent configured => prompt_ready exit 0, single-line Chinese next_step
  with copyable `export KEEL_AGENT_CMD=` / `--agent-cmd` commands, zero real
  cache entries and zero workspace changes;
- configured stub agent completes multi-round selection, rejects bad/worse
  candidates, keeps the best and a rollback command;
- uncompilable hotspots (generator expression) put category/reason/before/after
  advice into the prompt and route source candidates through the evidence
  pipeline (tests/differential/benchmark), reporting failures in Chinese while
  leaving the workspace intact.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import unittest
from pathlib import Path

from tests.helpers import run_keel
from tests.test_m6_ai import BytecodeRepo, _bundle, _ir_candidate

GENERATOR_SCRIPT = '''"""Hot loop with a generator expression (bytecode-NotCompilable)."""


def gen_sum(xs):
    total = 0.0
    for value in (x * x for x in xs):
        total += value
    return total


def main():
    xs = [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0] * 6000
    for _ in range(8):
        print(f"{gen_sum(xs):.6f}")


if __name__ == "__main__":
    main()
'''

REWRITTEN_GENERATOR_SCRIPT = GENERATOR_SCRIPT.replace(
    "for value in (x * x for x in xs):",
    "for value in [x * x for x in xs]:",
)


class OptimizeM8Repo(BytecodeRepo):
    prefix = "keel-m8-optimize-"

    def __init__(self, *, script: str | None = None):
        super().__init__(prefix=self.prefix)
        if script is not None:
            (self.repo / self.script_rel).write_text(script, encoding="utf-8")
            self._git("add", self.script_rel)
            self._git("commit", "-q", "-m", "set test script")

    def write_config(self, payload) -> Path:
        # `.keel/` is gitignored in the fixture, so config never dirties status.
        cfg = self.repo / ".keel" / "optimize.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, (dict, list)):
            cfg.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        else:
            cfg.write_text(str(payload), encoding="utf-8")
        return cfg

    def make_stub(self, name: str, *, template: Path | str) -> str:
        stub = self.root / f"stub_{name}.py"
        if isinstance(template, Path):
            stub.write_text(
                "import os, shutil\n"
                "for key in ('KEEL_OPTIMIZE_CONTEXT', 'KEEL_OPTIMIZE_ROUND', 'KEEL_OPTIMIZE_OUT'):\n"
                "    if not os.environ.get(key):\n"
                "        raise SystemExit('missing env ' + key)\n"
                f"shutil.copyfile({str(template)!r}, os.environ['KEEL_OPTIMIZE_OUT'])\n",
                encoding="utf-8",
            )
        else:
            stub.write_text(
                "import os, pathlib, shutil\n"
                "for key in ('KEEL_OPTIMIZE_CONTEXT', 'KEEL_OPTIMIZE_ROUND', 'KEEL_OPTIMIZE_OUT'):\n"
                "    if not os.environ.get(key):\n"
                "        raise SystemExit('missing env ' + key)\n"
                "round_no = int(os.environ['KEEL_OPTIMIZE_ROUND'])\n"
                f"root = pathlib.Path({template!r})\n"
                "files = sorted(root.glob('round-*.json'))\n"
                "selected = files[min(round_no, len(files)) - 1]\n"
                "shutil.copyfile(selected, os.environ['KEEL_OPTIMIZE_OUT'])\n",
                encoding="utf-8",
            )
        return f'"{sys.executable}" "{stub}"'

    def write_rounds(self, name: str, payloads: list[dict]) -> Path:
        root = self.root / name
        root.mkdir(parents=True, exist_ok=True)
        for index, payload in enumerate(payloads, start=1):
            (root / f"round-{index}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return root

    def optimize(
        self,
        out_name: str,
        *,
        rounds: int | None = None,
        extra: list[str] | None = None,
        env_extra: dict[str, str] | None = None,
        json_output: bool = False,
        timeout: float = 240.0,
    ):
        out = self.root / "out" / out_name
        args = ["optimize", self.script_rel, "--out", str(out), "--tests", "tests"]
        if rounds is not None:
            args += ["--rounds", str(rounds)]
        if extra:
            args += extra
        if json_output:
            args += ["--json"]
        env = dict(self.env)
        env["KEEL_AGENT_CMD"] = ""
        if env_extra:
            env.update(env_extra)
        completed = run_keel(args, env_extra=env, timeout=timeout, cwd=self.repo)
        report_path = out / "optimize.json"
        report = (
            json.loads(report_path.read_text(encoding="utf-8"))
            if report_path.is_file()
            else None
        )
        markdown_path = out / "optimize.md"
        markdown = (
            markdown_path.read_text(encoding="utf-8") if markdown_path.is_file() else ""
        )
        return completed, report, markdown, out

    def all_cache_entries(self) -> list[Path]:
        if not self.cache_dir.is_dir():
            return []
        return [entry for entry in self.cache_dir.iterdir() if entry.is_dir()]


class AgentConfigTests(unittest.TestCase):
    def setUp(self):
        self.repo = OptimizeM8Repo()
        self.addCleanup(self.repo.cleanup)

    def test_no_agent_prompt_ready_next_step_and_zero_side_effects(self):
        completed, report, markdown, out = self.repo.optimize(
            "no-agent", rounds=1, json_output=True
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        stdout = json.loads(completed.stdout)
        self.assertEqual(stdout["schema"], "keel.m7.optimize.v1")
        self.assertEqual(stdout["status"], "prompt_ready")
        self.assertEqual(stdout["exit_code"], 0)
        self.assertIsNone(stdout["agent_cmd"])
        config = stdout.get("agent_config")
        self.assertIsInstance(config, dict, stdout.keys())
        self.assertEqual(config.get("source"), "none")
        next_step = stdout.get("next_step")
        self.assertIsInstance(next_step, str)
        self.assertTrue(next_step.strip())
        self.assertNotIn("\n", next_step)
        self.assertIn("export KEEL_AGENT_CMD=", next_step)
        self.assertIn("--agent-cmd", next_step)
        self.assertIn("keel optimize", next_step)
        self.assertIn("下一步", next_step)
        self.assertEqual(report["status"], "prompt_ready")
        self.assertEqual(report["next_step"], next_step)
        self.assertIn("prompt_ready", markdown)
        prompt = Path(report["prompt"])
        self.assertTrue(prompt.is_file())

        # Human-readable stdout also carries the single-line next_step.
        plain_completed, _plain_report, _md, _out = self.repo.optimize(
            "no-agent-plain", rounds=1
        )
        self.assertEqual(
            plain_completed.returncode, 0, plain_completed.stdout + plain_completed.stderr
        )
        next_lines = [
            line
            for line in plain_completed.stdout.splitlines()
            if "export KEEL_AGENT_CMD=" in line
        ]
        self.assertEqual(len(next_lines), 1, plain_completed.stdout)
        self.assertIn("--agent-cmd", next_lines[0])

        self.assertEqual(self.repo.all_cache_entries(), [])
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    def test_config_json_agent_cmd_array_works_without_flag(self):
        template = self.repo.write_template(
            _bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl.json"
        )
        stub_cmd = self.repo.make_stub("cfg-array", template=template)
        self.repo.write_config(
            {"agent_cmd": [sys.executable, str(self.repo.root / "stub_cfg-array.py")]}
        )
        # Sanity: the config must reference the generated stub path.
        self.assertIn("stub_cfg-array.py", stub_cmd)
        completed, report, _markdown, _out = self.repo.optimize("cfg-array", rounds=1)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "adopted", report)
        self.assertEqual(report["agent_config"]["source"], "config")
        self.assertTrue(
            str(report["agent_config"].get("config_path", "")).endswith(
                ".keel/optimize.json"
            )
        )
        self.assertEqual(report["best"]["id"], "ir-fast")
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(len(self.repo.ai_entries()), 1)

    def test_config_json_agent_cmd_string_form_works(self):
        template = self.repo.write_template(
            _bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl.json"
        )
        stub = self.repo.root / "stub_cfg-string.py"
        stub.write_text(
            "import os, shutil\n"
            f"shutil.copyfile({str(template)!r}, os.environ['KEEL_OPTIMIZE_OUT'])\n",
            encoding="utf-8",
        )
        self.repo.write_config({"agent_cmd": f'"{sys.executable}" "{stub}"'})
        completed, report, _markdown, _out = self.repo.optimize("cfg-string", rounds=1)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "adopted", report)
        self.assertEqual(report["agent_config"]["source"], "config")
        self.assertEqual(report["best"]["id"], "ir-fast")

    def test_env_overrides_config_and_explicit_overrides_env(self):
        template = self.repo.write_template(
            _bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl.json"
        )
        stub_cmd = self.repo.make_stub("priority", template=template)
        # Config points at a command that does not exist.
        self.repo.write_config({"agent_cmd": ["/nonexistent/keel-agent-config-cmd"]})
        completed, report, _md, _out = self.repo.optimize(
            "env-wins", rounds=1, env_extra={"KEEL_AGENT_CMD": stub_cmd}
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "adopted", report)
        self.assertEqual(report["agent_config"]["source"], "env")
        self.assertEqual(report["best"]["id"], "ir-fast")

        # Explicit --agent-cmd beats a broken KEEL_AGENT_CMD and config.
        completed2, report2, _md2, _out2 = self.repo.optimize(
            "explicit-wins",
            rounds=1,
            env_extra={"KEEL_AGENT_CMD": "/nonexistent/keel-agent-env-cmd"},
            extra=["--agent-cmd", stub_cmd],
        )
        self.assertEqual(completed2.returncode, 0, completed2.stdout + completed2.stderr)
        self.assertEqual(report2["status"], "adopted", report2)
        self.assertEqual(report2["agent_config"]["source"], "explicit")
        self.assertEqual(report2["best"]["id"], "ir-fast")


class OneClickMultiRoundTests(unittest.TestCase):
    def setUp(self):
        self.repo = OptimizeM8Repo()
        self.addCleanup(self.repo.cleanup)

    def test_env_agent_runs_two_rounds_rejects_bad_round_and_keeps_best_rollback(self):
        rounds_root = self.repo.write_rounds(
            "rounds",
            [
                _bundle([_ir_candidate("ir-fast", parallel=False)]),
                {"schema": "keel.m6.ai.v1", "summary": "empty second round", "candidates": []},
            ],
        )
        stub_cmd = self.repo.make_stub("rounds", template=str(rounds_root))
        completed, report, markdown, out = self.repo.optimize(
            "multi-bad-round",
            rounds=2,
            env_extra={"KEEL_AGENT_CMD": stub_cmd},
            json_output=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        stdout = json.loads(completed.stdout)
        self.assertEqual(stdout["schema"], "keel.m7.optimize.v1")
        self.assertEqual(stdout["status"], "adopted")
        self.assertEqual(stdout["rounds_requested"], 2)
        self.assertEqual(stdout["rounds_run"], 2)
        self.assertEqual(stdout["best"]["id"], "ir-fast")
        self.assertEqual(
            [item["status"] for item in stdout["rounds"]],
            ["adopted", "rejected"],
        )
        self.assertIn("rm -rf", stdout["rollback"]["command"])
        self.assertEqual(stdout["agent_config"]["source"], "env")
        self.assertTrue(markdown)
        self.assertTrue((out / "optimize" / "round-1" / "result.json").is_file())
        self.assertTrue((out / "optimize" / "round-2" / "result.json").is_file())
        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]["ai_candidate"]["id"], "ir-fast")
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    def test_empty_candidate_via_env_agent_returns_one_with_report(self):
        template = self.repo.write_template(
            {"schema": "keel.m6.ai.v1", "summary": "empty", "candidates": []},
            "empty.json",
        )
        stub_cmd = self.repo.make_stub("empty", template=template)
        completed, report, markdown, out = self.repo.optimize(
            "empty-env",
            rounds=1,
            env_extra={"KEEL_AGENT_CMD": stub_cmd},
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["agent_config"]["source"], "env")
        self.assertTrue(report["rejected"])
        self.assertTrue(markdown)
        self.assertTrue((out / "optimize.json").is_file())
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")


class UncompilableHotspotTests(unittest.TestCase):
    def setUp(self):
        self.repo = OptimizeM8Repo(script=GENERATOR_SCRIPT)
        self.addCleanup(self.repo.cleanup)

    def test_prompt_only_includes_reason_category_and_before_after_advice(self):
        completed, report, _markdown, _out = self.repo.optimize(
            "gen-prompt", rounds=1
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "prompt_ready")
        hotspot = report.get("hotspot") or {}
        self.assertEqual(hotspot.get("function"), "gen_sum")
        self.assertEqual(hotspot.get("status"), "not_supported")
        prompt = Path(report["prompt"]).read_text(encoding="utf-8")
        self.assertIn("类别", prompt)
        self.assertIn("unsupported_bytecode", prompt)
        self.assertIn("原因", prompt)
        self.assertIn("生成器表达式", prompt)
        self.assertIn("改前", prompt)
        self.assertIn("改后", prompt)
        self.assertIn("for value in (x * x for x in xs):", prompt)
        self.assertIn("for value in [x * x for x in xs]:", prompt)
        self.assertEqual(self.repo.all_cache_entries(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    def test_source_candidate_rewrite_goes_through_evidence_pipeline(self):
        bundle = _bundle(
            [
                {
                    "id": "src-gen-list",
                    "kind": "source",
                    "summary": "把生成器表达式改成列表推导",
                    "transform": "generator-to-list-comprehension",
                    "changes": [
                        {
                            "path": self.repo.script_rel,
                            "content": REWRITTEN_GENERATOR_SCRIPT,
                        }
                    ],
                }
            ]
        )
        template = self.repo.write_template(bundle, "src-gen.json")
        stub_cmd = self.repo.make_stub("src-gen", template=template)
        completed, report, markdown, out = self.repo.optimize(
            "gen-source",
            rounds=1,
            env_extra={"KEEL_AGENT_CMD": stub_cmd},
            extra=["--auto"],
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn(
            report["status"], ("merged", "pr_ready", "fallback_pr"), report
        )
        self.assertEqual(report["best"]["kind"], "source")
        self.assertEqual(report["evidence"]["verdict"], "pass")
        self.assertTrue(report["reasons"] or report["status"] in ("merged", "pr_ready", "fallback_pr"))
        nested_dir = out / "optimize" / "round-1" / "source-src-gen-list"
        self.assertTrue((nested_dir / "evidence.json").is_file(), nested_dir)
        nested_evidence = json.loads(
            (nested_dir / "evidence.json").read_text(encoding="utf-8")
        )
        self.assertEqual(nested_evidence["verdict"], "pass")
        audit_path = nested_dir / "audit.jsonl"
        events = [
            json.loads(line).get("event")
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertIn("evidence_built", events)
        self.assertIn("proposal_validated", events)
        self.assertIn("changes_applied", events)
        self.assertTrue(
            isinstance(nested_evidence.get("checks", {}).get("tests"), dict),
            nested_evidence.get("checks"),
        )
        self.assertIn("src-gen-list", markdown)
        self.assertEqual(self.repo.status(), "")
        if report["status"] == "merged":
            self.assertIn("[x * x for x in xs]", self.repo.source())
        else:
            # PR/fallback keeps main untouched and leaves a review branch.
            self.assertIn("(x * x for x in xs)", self.repo.source())
            self.assertGreaterEqual(len(self.repo.branches()), 2)

    def test_failed_source_candidate_reports_reason_and_keeps_workspace(self):
        broken = GENERATOR_SCRIPT.replace("return total", "return total + 1.0")
        bundle = _bundle(
            [
                {
                    "id": "src-bad-gen",
                    "kind": "source",
                    "summary": "错误的生成器改写",
                    "transform": "generator-to-list-comprehension",
                    "changes": [
                        {"path": self.repo.script_rel, "content": broken}
                    ],
                }
            ]
        )
        template = self.repo.write_template(bundle, "src-bad.json")
        stub_cmd = self.repo.make_stub("src-bad", template=template)
        before = self.repo.source()
        completed, report, markdown, _out = self.repo.optimize(
            "gen-bad-source",
            rounds=1,
            env_extra={"KEEL_AGENT_CMD": stub_cmd},
            extra=["--auto"],
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["exit_code"], 1)
        self.assertIsNone(report["best"])
        self.assertTrue(report["reasons"], report)
        self.assertTrue(markdown)
        self.assertEqual(self.repo.source(), before)
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])
        self.assertEqual(self.repo.ai_entries(), [])


if __name__ == "__main__":
    unittest.main()
