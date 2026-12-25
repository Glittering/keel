"""M6-S9 tests: AI bytecode optimization closed loop (`keel build --fix`).

Written before the implementation:

* prompt-only mode packs trace + IR + benchmark evidence into the prompt and
  never touches the workspace when no external agent is supplied;
* a stub external agent can return `keel.m6.ai.v1` candidates of three kinds
  (IR pass configuration, new C kernel, source rewrite); every kind only gets
  adopted after whitelist + differential + benchmark evidence gates;
* multiple kernel candidates are evaluated automatically and the fastest
  passing candidate is adopted;
* unsafe / invalid candidates are rejected with recorded reasons and audit
  events, and nothing is written to the cache or workspace;
* audit events cover the whole lifecycle (received, whitelist, evidence,
  selected/adopted/rejected, finished).
"""

from __future__ import annotations
from tests.helpers import perf_gate

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.agent_helpers import SAMPLE_TESTS
from tests.helpers import PYTHON_SRC, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

from keel import bytecode_passes  # noqa: E402

SCRIPT = '''"""Hot loop for bytecode-AI tests (plain Python list of floats)."""


def sum_list(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


def main():
    xs = [-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0] * 6000
    for _ in range(8):
        print(f"{sum_list(xs):.6f}")


if __name__ == "__main__":
    main()
'''


class BytecodeRepo:
    """Throwaway git repo with a bytecode-JIT friendly list-sum hotspot."""

    def __init__(self, prefix: str = "keel-m6-ai-"):
        self.root = Path(tempfile.mkdtemp(prefix=prefix))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "examples").mkdir()
        (self.repo / "examples" / "sum_list.py").write_text(SCRIPT, encoding="utf-8")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_sample.py").write_text(
            SAMPLE_TESTS, encoding="utf-8"
        )
        (self.repo / ".gitignore").write_text(
            ".keel/\n__pycache__/\n*.pyc\n", encoding="utf-8"
        )
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "initial")
        self.cache_dir = self.root / "cache"
        self.env = {
            "KEEL_HOME": str(self.root / "home"),
            "KEEL_CACHE_DIR": str(self.cache_dir),
        }

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", *args],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed: {result.stdout}\n{result.stderr}"
            )
        return result

    @property
    def script_rel(self) -> str:
        return "examples/sum_list.py"

    def status(self) -> str:
        return self._git("status", "--porcelain").stdout

    def current_branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def branches(self) -> list[str]:
        out = self._git("branch", "--format=%(refname:short)").stdout
        return [line.strip() for line in out.splitlines() if line.strip()]

    def source(self) -> str:
        return (self.repo / self.script_rel).read_text(encoding="utf-8")

    def write_template(self, payload: dict, name: str) -> Path:
        path = self.root / name
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def stub(self, name: str, template: Path) -> str:
        path = self.root / f"stub_{name}.py"
        path.write_text(
            "import os, pathlib, shutil\n"
            f"shutil.copyfile({str(template)!r}, os.environ['KEEL_FIX_OUT'])\n",
            encoding="utf-8",
        )
        return f'"{sys.executable}" "{path}"'

    def build_fix(
        self,
        out_name: str,
        *,
        template: Path | None = None,
        extra: list[str] | None = None,
        timeout: float = 120.0,
    ):
        out = self.root / "out" / out_name
        args = ["build", self.script_rel, "--out", str(out), "--tests", "tests", "--fix"]
        if template is not None:
            args += ["--agent-cmd", self.stub(out_name, template)]
        if extra:
            args += extra
        completed = run_keel(
            args, env_extra=self.env, timeout=timeout, cwd=self.repo
        )
        fix_path = out / "fix.json"
        fix = (
            json.loads(fix_path.read_text(encoding="utf-8"))
            if fix_path.is_file()
            else None
        )
        report = (
            (out / "report.md").read_text(encoding="utf-8")
            if (out / "report.md").is_file()
            else ""
        )
        return completed, fix, report, out

    def read_audit(self, agent_out: Path) -> list[dict]:
        path = agent_out / "audit.jsonl"
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def cache_entries(self) -> list[tuple[Path, dict]]:
        entries: list[tuple[Path, dict]] = []
        if not self.cache_dir.is_dir():
            return entries
        for entry in sorted(self.cache_dir.iterdir()):
            meta_path = entry / "meta.json"
            if not entry.is_dir() or not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict):
                entries.append((entry, meta))
        return entries

    def kernel_source(self) -> str:
        for entry, meta in self.cache_entries():
            if meta.get("backend") == "bytecode-c" and meta.get("function") == "sum_list":
                source = entry / "kernel.c"
                if source.is_file():
                    return source.read_text(encoding="utf-8")
        raise AssertionError("no generated bytecode kernel.c found in cache")

    def ai_entries(self) -> list[tuple[Path, dict]]:
        return [
            (entry, meta)
            for entry, meta in self.cache_entries()
            if isinstance(meta.get("ai_candidate"), dict)
        ]


def _bundle(candidates: list[dict]) -> dict:
    return {
        "schema": "keel.m6.ai.v1",
        "summary": "stub agent bytecode candidates",
        "candidates": candidates,
    }


def _ir_candidate(cid: str, *, vectorize: bool = True, parallel: bool = True,
                  passes: list[str] | None = None) -> dict:
    return {
        "id": cid,
        "kind": "ir-pass",
        "summary": f"IR passes for {cid}",
        "passes": list(bytecode_passes.PASS_NAMES) if passes is None else list(passes),
        "vectorize": vectorize,
        "parallel": parallel,
    }


class BytecodeAiPromptTests(unittest.TestCase):
    def setUp(self):
        self.repo = BytecodeRepo()
        self.addCleanup(self.repo.cleanup)

    def test_prompt_only_without_agent_packs_trace_ir_benchmark(self):
        completed, fix, report, out = self.repo.build_fix("prompt")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIsNotNone(fix)
        self.assertEqual(fix["schema"], "keel.m5.fix.v1")
        self.assertEqual(fix["status"], "prompt_ready")
        self.assertTrue(fix.get("bytecode_mode"), fix)
        self.assertEqual(fix["hotspot"]["function"], "sum_list")

        prompt = Path(fix["prompt"])
        self.assertTrue(prompt.is_file())
        text = prompt.read_text(encoding="utf-8")
        self.assertIn("keel.m6.ai.v1", text)
        self.assertIn("sum_list", text)
        # trace data
        self.assertIn('"loop"', text)
        self.assertIn('"arg_spec"', text)
        # optimized IR
        self.assertIn('"schema": "keel.m6.ir.v1"', text)
        # benchmark data from the baseline build (speedup or failure reason)
        self.assertIn("benchmark", text)
        self.assertIn("speedup", text)
        self.assertIn("KEEL_FIX_OUT", text)

        self.assertIn("## AI 建议（未执行）", report)
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertFalse((out / "agent" / "candidates.json").exists())


class BytecodeAiClosedLoopTests(unittest.TestCase):
    def setUp(self):
        self.repo = BytecodeRepo()
        self.addCleanup(self.repo.cleanup)

    def test_ir_pass_candidate_passes_evidence_and_is_adopted(self):
        template = self.repo.write_template(
            _bundle([_ir_candidate("ir-fast", parallel=False)]), "tpl_ir.json"
        )
        completed, fix, report, out = self.repo.build_fix(
            "ir", template=template
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIsNotNone(fix)
        self.assertTrue(fix.get("bytecode_mode"), fix)
        self.assertEqual(fix["status"], "adopted")
        self.assertEqual(fix["selected"]["id"], "ir-fast")
        self.assertEqual(fix["selected"]["kind"], "ir-pass")
        self.assertEqual(fix["evidence"]["verdict"], "pass")
        self.assertGreater(fix["selected"]["benchmark"]["speedup"], 1.2)

        candidates = {item["id"]: item for item in fix["candidates"]}
        self.assertEqual(candidates["ir-fast"]["status"], "adopted")
        self.assertEqual(candidates["ir-fast"]["verdict"], "pass")

        # workspace untouched (bytecode adoption lives in the cache)
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])

        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        _entry, meta = entries[0]
        self.assertEqual(meta["status"], "verified")
        self.assertEqual(meta["schema"], "keel.m6.cache.v2")
        self.assertEqual(meta["backend"], "bytecode-c")
        self.assertEqual(meta["function"], "sum_list")
        self.assertEqual(meta["ai_candidate"]["id"], "ir-fast")
        self.assertEqual(meta["ai_candidate"]["kind"], "ir-pass")
        self.assertEqual(meta["benchmark"]["accepted"], True)

        audit = self.repo.read_audit(out / "agent")
        events = [item["event"] for item in audit]
        for name in (
            "agent_started",
            "candidate_received",
            "whitelist_checked",
            "evidence_built",
            "candidate_selected",
            "candidate_adopted",
            "agent_finished",
        ):
            self.assertIn(name, events)
        self.assertIn("## AI 建议（已通过证据）", report)
        self.assertIn("ir-fast", report)

    @perf_gate
    def test_multiple_kernel_candidates_pick_fastest(self):
        slow = _ir_candidate("ir-slow", vectorize=False, parallel=False)
        fast = _ir_candidate("ir-fast", vectorize=True, parallel=False)
        template = self.repo.write_template(
            _bundle([slow, fast]), "tpl_multi.json"
        )
        completed, fix, _report, out = self.repo.build_fix(
            "multi", template=template
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "adopted")
        self.assertEqual(fix["selected"]["id"], "ir-fast")

        candidates = {item["id"]: item for item in fix["candidates"]}
        self.assertEqual(candidates["ir-fast"]["status"], "adopted")
        self.assertEqual(candidates["ir-fast"]["verdict"], "pass")
        self.assertEqual(candidates["ir-slow"]["status"], "not_selected")
        self.assertEqual(candidates["ir-slow"]["verdict"], "pass")
        self.assertIn("slower", candidates["ir-slow"]["reason"].lower())
        self.assertGreater(
            candidates["ir-fast"]["benchmark"]["speedup"],
            candidates["ir-slow"]["benchmark"]["speedup"],
        )

        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0][1]["ai_candidate"]["id"], "ir-fast")
        audit = self.repo.read_audit(out / "agent")
        events = [item["event"] for item in audit]
        self.assertIn("candidate_not_selected", events)
        self.assertIn("candidate_adopted", events)

    @perf_gate
    def test_c_kernel_candidate_compiles_verifies_and_is_adopted(self):
        # First build cold to obtain a known-good generated C kernel source.
        prompt_completed, _fix, _report, _out = self.repo.build_fix("prep")
        self.assertEqual(
            prompt_completed.returncode, 0, prompt_completed.stdout + prompt_completed.stderr
        )
        c_source = self.repo.kernel_source()
        template = self.repo.write_template(
            _bundle(
                [
                    {
                        "id": "c-kernel-1",
                        "kind": "c-kernel",
                        "summary": "simulated AI-generated C kernel",
                        "source": c_source,
                    }
                ]
            ),
            "tpl_c.json",
        )
        completed, fix, report, out = self.repo.build_fix("c", template=template)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "adopted")
        self.assertEqual(fix["selected"]["id"], "c-kernel-1")
        self.assertEqual(fix["selected"]["kind"], "c-kernel")
        self.assertEqual(fix["evidence"]["verdict"], "pass")
        self.assertGreater(fix["selected"]["benchmark"]["speedup"], 1.2)

        entries = self.repo.ai_entries()
        self.assertEqual(len(entries), 1)
        meta = entries[0][1]
        self.assertEqual(meta["ai_candidate"]["kind"], "c-kernel")
        self.assertEqual(meta["ai_candidate"]["id"], "c-kernel-1")
        self.assertEqual(self.repo.status(), "")
        self.assertEqual(self.repo.branches(), ["main"])
        audit = self.repo.read_audit(out / "agent")
        self.assertIn("candidate_adopted", [item["event"] for item in audit])
        self.assertIn("## AI 建议（已通过证据）", report)

    def test_unsafe_and_invalid_candidates_rejected_with_reasons(self):
        bad_c = (
            '#include "evil.h"\n'
            "#include <stdint.h>\n"
            "int keel_bc_abi(void) { return 0; }\n"
            "int keel_bc_call(int64_t nargs, void* a0) {\n"
            '  return system("echo pwned");\n'
            "}\n"
        )
        template = self.repo.write_template(
            _bundle(
                [
                    _ir_candidate("bad-ir", passes=["constant_fold", "magic-pass"]),
                    {
                        "id": "bad-c",
                        "kind": "c-kernel",
                        "summary": "unsafe C",
                        "source": bad_c,
                    },
                    {
                        "id": "bad-kind",
                        "kind": "teleport",
                        "summary": "unknown kind",
                    },
                ]
            ),
            "tpl_bad.json",
        )
        completed, fix, report, out = self.repo.build_fix("bad", template=template)
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "rejected")
        self.assertFalse(fix["selected"])
        candidates = {item["id"]: item for item in fix["candidates"]}
        self.assertEqual(candidates["bad-ir"]["status"], "rejected")
        self.assertIn("magic-pass", candidates["bad-ir"]["reason"])
        self.assertEqual(candidates["bad-c"]["status"], "rejected")
        low = candidates["bad-c"]["reason"].lower()
        self.assertTrue(
            "include" in low or "system" in low or "forbidden" in low,
            candidates["bad-c"]["reason"],
        )
        self.assertEqual(candidates["bad-kind"]["status"], "rejected")
        self.assertIn("teleport", candidates["bad-kind"]["reason"])

        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")
        audit = self.repo.read_audit(out / "agent")
        rejected = [item for item in audit if item["event"] == "candidate_rejected"]
        self.assertEqual(len(rejected), 3)
        self.assertTrue(all(item.get("reason") for item in rejected))
        whitelist = [item for item in audit if item["event"] == "whitelist_checked"]
        self.assertTrue(whitelist)
        self.assertTrue(any(item.get("eligible") is False for item in whitelist))
        self.assertIn("## AI 建议（被拒绝：原因）", report)

    def test_malformed_bundle_is_rejected(self):
        template = self.repo.write_template(
            {"schema": "keel.m6.ai.v1", "candidates": []}, "tpl_empty.json"
        )
        completed, fix, report, _out = self.repo.build_fix(
            "empty", template=template
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "rejected")
        self.assertTrue(fix["reasons"])
        self.assertIn("## AI 建议（被拒绝：原因）", report)
        self.assertEqual(self.repo.ai_entries(), [])
        self.assertEqual(self.repo.status(), "")

    def test_source_candidate_routes_through_agent_evidence(self):
        annotated = self.repo.source().replace(
            "    total = 0.0\n", "    total: float = 0.0\n", 1
        )
        template = self.repo.write_template(
            _bundle(
                [
                    {
                        "id": "src-1",
                        "kind": "source",
                        "summary": "annotate sum_list accumulator",
                        "transform": "local-annotation",
                        "changes": [
                            {"path": self.repo.script_rel, "content": annotated}
                        ],
                    }
                ]
            ),
            "tpl_src.json",
        )
        completed, fix, report, out = self.repo.build_fix(
            "src", template=template, extra=["--auto"]
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(fix["status"], "merged")
        self.assertTrue(fix["merged"])
        self.assertEqual(fix["selected"]["id"], "src-1")
        self.assertEqual(fix["selected"]["kind"], "source")
        self.assertEqual(fix["changed_files"], [self.repo.script_rel])
        self.assertIn("total: float = 0.0", self.repo.source())
        self.assertEqual(self.repo.status(), "")

        audit = self.repo.read_audit(out / "agent")
        events = [item["event"] for item in audit]
        self.assertIn("candidate_received", events)
        self.assertIn("candidate_adopted", events)
        # nested agent pipeline audit also present for the source candidate
        nested_audits = list((out / "agent").glob("source-*/audit.jsonl"))
        self.assertTrue(nested_audits, list((out / "agent").glob("*")))
        nested_events = [
            json.loads(line)["event"]
            for line in nested_audits[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertIn("evidence_built", nested_events)
        self.assertIn("auto_merged", nested_events)
        self.assertIn("## AI 建议（已通过证据）", report)



class PatchEvidenceArgSpecTests(unittest.TestCase):
    """Patch evidence can run on plain Python inputs without numpy."""

    SCRIPT = """def sum_list(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


def sum_pair(xs):
    total = 0.0
    for x in xs:
        total += x
    return (total, len(xs))
"""

    def _evaluate(self, candidate_text: str, function: str, line: int) -> dict:
        from unittest import mock

        from keel import _evidence_child

        root = Path(tempfile.mkdtemp(prefix="keel-ai-argspec-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / "script.py").write_text(self.SCRIPT, encoding="utf-8")
        (root / "candidate.py").write_text(candidate_text, encoding="utf-8")
        config = {
            "script": str(root / "script.py"),
            "candidate": str(root / "candidate.py"),
            "function": function,
            "line": line,
            "arg_spec": [{"type": "list", "len": 7, "elem": "float"}],
            "seed": 7,
        }
        with mock.patch.dict(sys.modules, {"numpy": None}):
            return _evidence_child._evaluate_patch(config)

    def test_patch_evidence_uses_arg_spec_without_numpy(self):
        candidate = self.SCRIPT.replace(
            "    total = 0.0\n", "    total: float = 0.0\n"
        )
        result = self._evaluate(candidate, "sum_list", 1)
        self.assertEqual(result["differential"]["status"], "pass")
        self.assertGreaterEqual(result["differential"]["cases"], 3)
        self.assertEqual(result["fuzz"]["status"], "pass")
        self.assertEqual(result["fuzz"]["mismatches"], 0)
        self.assertEqual(result["fuzz"]["crashes"], 0)

        pair_line = self.SCRIPT.splitlines().index("def sum_pair(xs):") + 1
        pair_result = self._evaluate(candidate, "sum_pair", pair_line)
        self.assertEqual(pair_result["differential"]["status"], "pass")
        self.assertEqual(pair_result["fuzz"]["status"], "pass")

        broken = self.SCRIPT.replace("        total += x\n", "        total += x + 1\n")
        broken_result = self._evaluate(broken, "sum_list", 1)
        self.assertEqual(broken_result["differential"]["status"], "fail")
        self.assertTrue(broken_result["differential"]["details"])


if __name__ == "__main__":
    unittest.main()
