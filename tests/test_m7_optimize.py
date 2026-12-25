"""M7-S6 tests: `keel optimize` one-command multi-round AI loop.

Written before the implementation.  The loop is intentionally offline: Keel
packs the bytecode context into prompt + context JSON, calls a user-supplied
external agent command (`KEEL_OPTIMIZE_CONTEXT/ROUND/OUT`), and gates every
returned candidate through the existing whitelist + differential/fuzz +
benchmark evidence pipeline.  Only the best measured candidate is installed
into the workspace cache; every round leaves evidence and audit files behind.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

from tests.helpers import run_keel, perf_gate
from tests.test_m6_ai import BytecodeRepo, _bundle, _ir_candidate


class OptimizeRepo(BytecodeRepo):
    def optimize(
        self,
        out_name: str,
        *,
        template: Path | str | None = None,
        rounds: int | None = None,
        extra: list[str] | None = None,
        json_output: bool = False,
        timeout: float = 180.0,
    ):
        out = self.root / "out" / out_name
        args = ["optimize", self.script_rel, "--out", str(out), "--tests", "tests"]
        if rounds is not None:
            args += ["--rounds", str(rounds)]
        if template is not None:
            stub = self.root / f"stub_{out_name}.py"
            if isinstance(template, Path):
                stub.write_text(
                    "import os, pathlib, shutil\n"
                    "for key in ('KEEL_OPTIMIZE_CONTEXT', 'KEEL_OPTIMIZE_ROUND', 'KEEL_OPTIMIZE_OUT'):\n"
                    "    if not os.environ.get(key):\n"
                    "        raise SystemExit('missing env ' + key)\n"
                    f"shutil.copyfile({str(template)!r}, os.environ['KEEL_OPTIMIZE_OUT'])\n",
                    encoding="utf-8",
                )
            elif isinstance(template, str):
                # Multi-round stub: {template} is a directory with
                # round-1.json, round-2.json, ...; missing rounds reuse last.
                stub.write_text(
                    "import os, pathlib, shutil\n"
                    "for key in ('KEEL_OPTIMIZE_CONTEXT', 'KEEL_OPTIMIZE_ROUND', 'KEEL_OPTIMIZE_OUT'):\n"
                    "    if not os.environ.get(key):\n"
                    "        raise SystemExit('missing env ' + key)\n"
                    "round_no = int(os.environ['KEEL_OPTIMIZE_ROUND'])\n"
                    f"root = pathlib.Path({template!r})\n"
                    "candidates = sorted(root.glob('round-*.json'))\n"
                    "selected = candidates[min(round_no, len(candidates)) - 1]\n"
                    "shutil.copyfile(selected, os.environ['KEEL_OPTIMIZE_OUT'])\n",
                    encoding="utf-8",
                )
            args += ["--agent-cmd", f'"{sys.executable}" "{stub}"']
        if extra:
            args += extra
        if json_output:
            args += ["--json"]
        completed = run_keel(args, env_extra=self.env, timeout=timeout, cwd=self.repo)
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

    def write_round_dir(self, payloads: list[dict], name: str) -> Path:
        root = self.root / name
        root.mkdir(parents=True, exist_ok=True)
        for index, payload in enumerate(payloads, start=1):
            (root / f"round-{index}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return root


class OptimizePromptOnlyTests(unittest.TestCase):
    def setUp(self):
        self.repo = OptimizeRepo()
        self.addCleanup(self.repo.cleanup)

    def test_prompt_only_writes_prompt_and_plan_without_touching_workspace_or_cache(self):
        completed, report, markdown, out = self.repo.optimize("prompt")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIsNotNone(report, completed.stdout + completed.stderr)
        self.assertEqual(report["schema"], "keel.m7.optimize.v1")
        self.assertEqual(report["status"], "prompt_ready")
        self.assertEqual(report["rounds"], [])
        self.assertEqual(report["adopted"], [])
        self.assertEqual(report["rejected"], [])
        self.assertIsNone(report["evidence"])
        self.assertIsNone(report["rollback"])
        self.assertFalse(report["rounds_run"])
        self.assertEqual(report["hotspot"]["function"], "sum_list")
        self.assertTrue(Path(report["prompt"]).is_file())
        self.assertTrue(Path(report["plan"]).is_file())
        prompt = Path(report["prompt"]).read_text(encoding="utf-8")
        self.assertIn("keel.m6.ai.v1", prompt)
        self.assertIn("sum_list", prompt)
        self.assertTrue((out / "optimize" / "prompt.md").is_file())
        self.assertTrue((out / "optimize" / "plan.json").is_file())
        self.assertIn("prompt_ready", markdown)

        # No workspace changes and no bytecode cache entries in workspace cache.
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])
        self.assertEqual(self.repo.ai_entries(), [])
        cache_dir = self.repo.cache_dir
        entries = list(cache_dir.iterdir()) if cache_dir.is_dir() else []
        self.assertEqual(entries, [], f"prompt-only must not write cache entries: {entries}")


class OptimizeClosedLoopTests(unittest.TestCase):
    def setUp(self):
        self.repo = OptimizeRepo()
        self.addCleanup(self.repo.cleanup)

    def test_single_round_valid_candidate_adopted_and_reported(self):
        template = self.repo.write_template(_bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl.json")
        completed, report, markdown, out = self.repo.optimize(
            "one", template=template, rounds=1
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "adopted", report)
        self.assertEqual(report["rounds_run"], 1)
        self.assertEqual(report["rounds_requested"], 1)
        self.assertEqual(len(report["adopted"]), 1)
        self.assertEqual(report["adopted"][0]["id"], "ir-fast")
        self.assertEqual(report["adopted"][0]["kind"], "ir-pass")
        self.assertEqual(report["best"]["id"], "ir-fast")
        self.assertEqual(report["evidence"]["verdict"], "pass")
        self.assertGreater(report["best"]["benchmark"]["speedup"], 1.2)
        self.assertIn("rm -rf", report["rollback"]["command"])
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(len(report["rounds"]), 1)
        self.assertEqual(report["rounds"][0]["round"], 1)
        self.assertEqual(report["rounds"][0]["status"], "adopted")
        self.assertEqual(report["rounds"][0]["candidates"][0]["id"], "ir-fast")
        self.assertTrue((out / "optimize" / "round-1" / "candidates.json").is_file())
        self.assertTrue((out / "optimize" / "round-1" / "context.json").is_file())
        self.assertTrue((out / "optimize" / "round-1" / "evidence.json").is_file())
        audit_path = out / "optimize" / "round-1" / "audit.jsonl"
        self.assertTrue(audit_path.is_file())
        events = [
            json.loads(line).get("event")
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        for name in (
            "agent_started",
            "candidate_received",
            "whitelist_checked",
            "evidence_built",
            "candidate_adopted",
            "agent_finished",
        ):
            self.assertIn(name, events)
        self.assertTrue((out / "optimize" / "round-1" / "result.json").is_file())
        self.assertIn("ir-fast", markdown)

        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        entry, meta = entries[0]
        self.assertEqual(meta["ai_candidate"]["id"], "ir-fast")
        self.assertEqual(meta["status"], "verified")
        self.assertEqual(str(entry), report["best"]["cache_path"])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    @perf_gate
    def test_multi_round_adopts_better_candidate_and_stops_when_not_better(self):
        # Round 1: slow candidate; round 2: better; round 3: slower again.
        slow = _ir_candidate("ir-slow", vectorize=False, parallel=False)
        fast = _ir_candidate("ir-fast", vectorize=True, parallel=True)
        later = _ir_candidate("ir-slow-3", vectorize=False, parallel=False)
        root = self.repo.write_round_dir(
            [_bundle([slow]), _bundle([fast]), _bundle([later])], "rounds"
        )
        completed, report, markdown, _out = self.repo.optimize(
            "multi", template=str(root), rounds=3
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "adopted", report)
        self.assertEqual(report["best"]["id"], "ir-fast")
        self.assertEqual([item["round"] for item in report["rounds"]], [1, 2, 3])
        statuses = [item["status"] for item in report["rounds"]]
        self.assertEqual(statuses, ["adopted", "adopted", "not_better"])
        self.assertEqual(report["rounds"][2]["reason"].count("ir-fast"), 1)
        # Round 1 candidate was superseded by round 2 and its reason is recorded.
        adopted = {item["id"]: item for item in report["adopted"]}
        self.assertIn("ir-slow", adopted)
        self.assertEqual(adopted["ir-fast"]["status"], "adopted")
        self.assertEqual(adopted["ir-slow"]["status"], "superseded")
        self.assertIn("ir-fast", adopted["ir-slow"]["reason"])
        # Only the best kernel remains in the workspace cache.
        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]["ai_candidate"]["id"], "ir-fast")
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    def test_default_rounds_is_two_and_round_limit_is_enforced(self):
        template = self.repo.write_template(_bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl.json")
        completed, report, _markdown, _out = self.repo.optimize(
            "default-rounds", template=template
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(report["rounds_requested"], 2)
        self.assertLessEqual(report["rounds_run"], 2)
        self.assertGreaterEqual(report["rounds_run"], 1)
        self.assertEqual(report["best"]["id"], "ir-fast")

        bad = run_keel(
            ["optimize", self.repo.script_rel, "--out", str(self.repo.root / "out" / "bad"), "--rounds", "6"],
            env_extra=self.repo.env,
            timeout=30.0,
            cwd=self.repo.repo,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--rounds", bad.stderr + bad.stdout)

    def test_invalid_unsafe_candidates_rejected_with_reasons_and_clean_workspace(self):
        bad_c = (
            '#include "evil.h"\n'
            "#include <stdint.h>\n"
            "int keel_bc_abi(void) { return 0; }\n"
            "int keel_bc_call(int64_t nargs, void* a0) { return 0; }\n"
        )
        tampered = self.repo.source() + "\n# tampered\n"
        bundle = _bundle(
            [
                _ir_candidate("bad-ir", passes=["constant_fold", "magic-pass"]),
                {"id": "bad-c", "kind": "c-kernel", "summary": "unsafe C", "source": bad_c},
                {
                    "id": "bad-src",
                    "kind": "source",
                    "summary": "touch tests",
                    "transform": "local-annotation",
                    "changes": [
                        {"path": self.repo.script_rel, "content": tampered},
                        {"path": "tests/test_sample.py", "content": "tampered\n"},
                    ],
                },
                {
                    "id": "bad-path",
                    "kind": "source",
                    "summary": "write outside workspace",
                    "transform": "local-annotation",
                    "changes": [{"path": "../escape.py", "content": "x = 1\n"}],
                },
            ]
        )
        template = self.repo.write_template(bundle, "bad.json")
        completed, report, markdown, _out = self.repo.optimize(
            "bad", template=template, rounds=1
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(len(report["rejected"]), 4)
        reasons = {item["id"]: item["reason"] for item in report["rejected"]}
        self.assertIn("magic-pass", reasons["bad-ir"])
        self.assertTrue(
            "include" in reasons["bad-c"].lower()
            or "forbidden" in reasons["bad-c"].lower()
            or "whitelist" in reasons["bad-c"].lower()
        )
        self.assertIn("test", reasons["bad-src"].lower())
        low_path = reasons["bad-path"].lower()
        self.assertTrue(
            "workspace" in low_path or "outside" in low_path or "../" in reasons["bad-path"],
            reasons["bad-path"],
        )
        self.assertTrue(markdown)
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

    def test_empty_bundle_returns_one_and_keeps_report(self):
        template = self.repo.write_template(
            {"schema": "keel.m6.ai.v1", "summary": "empty", "candidates": []},
            "empty.json",
        )
        completed, report, markdown, _out = self.repo.optimize(
            "empty", template=template, rounds=1
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["exit_code"], 1)
        self.assertTrue(report["rejected"])
        self.assertIn("candidates", " ".join(
            str(item.get("reason")) for item in report["rejected"]
        ).lower())
        self.assertTrue(markdown)
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")

    @perf_gate
    def test_json_flag_emits_machine_readable_summary(self):
        template = self.repo.write_template(_bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl-json.json")
        completed, report, _markdown, _out = self.repo.optimize(
            "json", template=template, rounds=1, json_output=True
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        stdout = json.loads(completed.stdout)
        self.assertEqual(stdout["schema"], "keel.m7.optimize.v1")
        self.assertEqual(stdout["status"], "adopted")
        self.assertEqual(stdout["best"]["id"], "ir-fast")
        self.assertIsNotNone(report)


if __name__ == "__main__":
    unittest.main()
