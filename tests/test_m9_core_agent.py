"""M9-S7: Agent Core-1 gate, old-Python hot-function migration and optimize guidance.

Written before implementation (red first):
- `agent_gate.validate_agent_output` accepts only Core-1 sources that pass
  `keel core check` + IR build and rejects everything else with structured
  Chinese reasons/hints, without writing the workspace;
- `keel core migrate FILE --function NAME` translates a provable pure-function
  subset (scalar loop, array loop, condition/aggregation, recursion, record
  construction/field aggregation) into a compilable Core-1 program whose output
  matches the original Python, interpreter and C native results;
- unsupported Python constructs are reported item-by-item in Chinese, never
  faked as success, and never modify the source file by default;
- `--out` writes only the candidate; `--apply` keeps M4 proposal validation,
  git-clean protection, backup/diff/check and is atomic on failure;
- `keel optimize` prompts/reports include Core-1 migration guidance and
  `skills/keel/SKILL.md` documents the Core-1 check gate;
- an `--out` migrated script runs via `keel build/run` with backend
  `core1-native` and identical output.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel

ROOT = Path(__file__).resolve().parents[1]


def _has_chinese(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


VALID_GATE_SOURCE = """\
class Point:
    x: int
    y: int


def add_point(p: Point, bonus: int) -> int:
    return p.x + p.y + bonus


def main() -> int:
    p: Point = Point(3, 4)
    total: int = add_point(p, 5)
    print_int(total)
    return total
"""

INVALID_GATE_SOURCE = """\
def bad(x: int = 1) -> int:
    d: dict = {}
    s: str = "no"
    return d[1] + x


def main() -> int:
    return bad()
"""

SCALAR_LOOP_SOURCE = """\
def sum_squares(n: int) -> int:
    total: int = 0
    for i in range(n):
        total += i * i
    return total
"""

ARRAY_LOOP_SOURCE = """\
def sum_list(xs: list[int]) -> int:
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    return total
"""

COND_AGG_SOURCE = """\
def count_even(xs: list[int]) -> int:
    count: int = 0
    for i in range(len(xs)):
        if xs[i] % 2 == 0:
            count += 1
    return count
"""

RECURSIVE_SOURCE = """\
def fib(n: int) -> int:
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""

RECORD_CLASS = """\
from dataclasses import dataclass


@dataclass
class Box:
    w: int
    h: int
"""

RECORD_PARAM_SOURCE = RECORD_CLASS + '''

def area_sum(b: Box, extra: int) -> int:
    total: int = b.w * b.h + extra
    return total
'''

RECORD_CONSTRUCT_SOURCE = RECORD_CLASS + '''

def manhattan(a: int, b: int) -> int:
    b0: Box = Box(a, b)
    return b0.w * b0.h
'''

UNSUPPORTED_SOURCES = {
    "dict": """\
def uses_dict(x: int) -> int:
    d = {1: 2}
    return d[1] + x
""",
    "nested": """\
def nested(x: int) -> int:
    def inner(y: int) -> int:
        return y + 1
    return inner(x)
""",
    "try": """\
def tryer(x: int) -> int:
    try:
        return x
    except Exception:
        return 0
""",
    "method": """\
def method(xs: list[int]) -> int:
    xs.append(1)
    return len(xs)
""",
    "yield": """\
def gen(xs: list[int]) -> int:
    for v in xs:
        yield v
    return 0
""",
    "default": """\
def defaults(x: int = 1) -> int:
    return x
""",
    "string": """\
def strings(x: int) -> int:
    s: str = "hi"
    return x
""",
    "forlist": """\
def forlist(xs: list[int]) -> int:
    for v in xs:
        return v
    return 0
""",
    "unknown": """\
def unknown(x: int) -> int:
    return mystery(x)
""",
}


class _AgentBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.home = self.root / "home"
        self.cache = self.root / "cache"
        self.aot = self.root / "aot"
        self.env = {
            "KEEL_HOME": str(self.home),
            "KEEL_CACHE_DIR": str(self.cache),
            "KEEL_AOT_DIR": str(self.aot),
            "KEEL_CC": "",
            "CC": "",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def keel(self, args: list[str], *, cwd: Path | None = None, timeout: float = 120.0):
        return run_keel(args, env_extra=self.env, cwd=cwd or self.ws, timeout=timeout)

    def write(self, name: str, source: str, directory: Path | None = None) -> Path:
        path = (directory or self.ws) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path


class AgentGateTests(unittest.TestCase):
    def test_gate_accepts_valid_core1_and_marks_compilable(self):
        from keel.corelang.agent_gate import validate_agent_output

        result = validate_agent_output(VALID_GATE_SOURCE)
        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("schema"), "keel.m9.agent_gate.v1")
        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("compilable"), result)
        self.assertEqual(result.get("diagnostics"), [])
        self.assertEqual(result.get("ir_schema"), "keel.m9.coreir.v1")

    def test_gate_rejects_invalid_source_with_structured_chinese_reasons(self):
        from keel.corelang.agent_gate import validate_agent_output

        result = validate_agent_output(INVALID_GATE_SOURCE)
        self.assertFalse(result.get("ok"), result)
        self.assertFalse(result.get("compilable"), result)
        diags = result.get("diagnostics") or []
        self.assertTrue(diags, result)
        for diag in diags:
            self.assertTrue(str(diag.get("code") or "").startswith("core."), diag)
            self.assertTrue(_has_chinese(str(diag.get("reason") or "")), diag)
            self.assertTrue(str(diag.get("hint") or "").strip(), diag)

    def test_prompt_template_requires_core1_check_and_shows_subset(self):
        from keel.corelang.agent_gate import PROMPT_SUMMARY, render_prompt

        prompt = render_prompt(function="sum_squares", source=SCALAR_LOOP_SOURCE)
        for needle in (
            "Core-1",
            "keel core check",
            "class Point",
            "match",
            "只输出",
            "keel core migrate",
            "sum_squares",
        ):
            self.assertIn(needle, prompt)
        for needle in ("keel core check", "keel core migrate", "Core-1"):
            self.assertIn(needle, PROMPT_SUMMARY)


class MigrationTests(_AgentBase):
    CASES = [
        ("sum_squares", SCALAR_LOOP_SOURCE, "sum_squares", "30"),
        ("sum_list", ARRAY_LOOP_SOURCE, "sum_list", "10"),
        ("count_even", COND_AGG_SOURCE, "count_even", "2"),
        ("fib", RECURSIVE_SOURCE, "fib", "5"),
        ("area_sum", RECORD_PARAM_SOURCE, "area_sum", "11"),
        ("manhattan", RECORD_CONSTRUCT_SOURCE, "manhattan", "25"),
    ]

    def test_five_categories_migrate_and_match_python_interp_native(self):
        from keel.corelang import compile_core, interpret, run_native
        from keel.corelang.migrate import migrate_source
        from keel.corelang.validate import check_source

        for name, source, function, expected in self.CASES:
            with self.subTest(case=name):
                result = migrate_source(source, function, filename=f"{name}.py")
                self.assertTrue(result.get("ok"), result.get("unsupported") or result)
                candidate = result.get("candidate")
                self.assertIsInstance(candidate, str)
                self.assertEqual(check_source(candidate), [])
                # Original Python reference using the same sample arguments the
                # migration generator chose for main().
                ns: dict[str, object] = {}
                exec(compile(source, f"<{name}>", "exec"), ns, ns)
                fn = ns[function]
                if name == "sum_squares":
                    py_value = fn(5)
                elif name == "sum_list":
                    py_value = fn([1, 2, 3, 4])
                elif name == "count_even":
                    py_value = fn([1, 2, 3, 4])
                elif name == "fib":
                    py_value = fn(5)
                elif name == "area_sum":
                    py_value = fn(ns["Box"](2, 3), 5)
                else:
                    py_value = fn(5, 5)
                self.assertEqual([str(py_value)], [expected])

                interp = interpret(__import__("keel.corelang", fromlist=["build_ir"]).build_ir(candidate))
                self.assertEqual(interp.output, [expected])
                self.assertEqual(interp.value, 0)

                artifact = compile_core(candidate)
                native = run_native(artifact)
                self.assertEqual(native.exit_code, 0, native.stderr)
                self.assertEqual(native.value, 0)
                self.assertEqual(native.output, [expected])

    def test_unsupported_constructs_reported_in_chinese_without_touching_source(self):
        for name, source in UNSUPPORTED_SOURCES.items():
            with self.subTest(case=name):
                script = self.write(f"bad_{name}.py", source)
                before = script.read_bytes()
                listing_before = sorted(p.name for p in self.ws.iterdir())
                proc = self.keel(["core", "migrate", str(script), "--function", name, "--json"])
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertFalse(payload.get("ok"), payload)
                self.assertIsNone(payload.get("candidate"))
                unsupported = payload.get("unsupported") or []
                self.assertTrue(unsupported, payload)
                for item in unsupported:
                    self.assertTrue(_has_chinese(str(item.get("reason") or "")), item)
                    self.assertTrue(str(item.get("hint") or "").strip(), item)
                self.assertEqual(script.read_bytes(), before)
                self.assertEqual(sorted(p.name for p in self.ws.iterdir()), listing_before)

    def test_migrate_cli_json_default_and_out_dir(self):
        script = self.write("loops.py", SCALAR_LOOP_SOURCE)
        original = script.read_text(encoding="utf-8")
        proc = self.keel(["core", "migrate", str(script), "--function", "sum_squares", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload.get("schema"), "keel.m9.coremigrate.v1")
        self.assertTrue(payload.get("ok"), payload)
        self.assertIn("def main() -> int:", payload.get("candidate", ""))
        self.assertIn("print_int", payload.get("candidate", ""))
        self.assertEqual(script.read_text(encoding="utf-8"), original)

        out = self.ws / "migrated"
        proc2 = self.keel(
            ["core", "migrate", str(script), "--function", "sum_squares", "--out", str(out), "--json"]
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        payload2 = json.loads(proc2.stdout)
        out_path = Path(payload2.get("output") or "")
        self.assertTrue(out_path.is_file(), payload2)
        self.assertEqual(out_path.parent, out.resolve())
        self.assertEqual(out_path.read_text(encoding="utf-8"), payload2.get("candidate"))
        self.assertEqual(script.read_text(encoding="utf-8"), original)

        # The migrated candidate passes core check and keel build/run uses Core-1 native.
        checked = self.keel(["core", "check", str(out_path), "--json"])
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        out_build = self.root / "out-build"
        built = self.keel(["build", str(out_path), "--out", str(out_build)])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        recs = read_records(out_build)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].get("execution_backend"), "core1-native")
        self.assertEqual(recs[0].get("status"), "ok")
        ran = self.keel(["run", str(out_path), "--out", str(self.root / "out-run")])
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("30", ran.stdout)

    def _git_repo(self, source: str) -> tuple[Path, Path]:
        repo = Path(tempfile.mkdtemp(prefix="repo-", dir=self.root))
        script = self.write("hot.py", source, repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        subprocess.run(["git", "add", "hot.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        return repo, script

    def test_apply_requires_clean_git_and_writes_backup_diff_atomically(self):
        source = SCALAR_LOOP_SOURCE
        repo, script = self._git_repo(source)
        original = script.read_text(encoding="utf-8")
        proc = self.keel(
            ["core", "migrate", str(script), "--function", "sum_squares", "--apply", "--json"],
            cwd=repo,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload.get("ok"), payload)
        self.assertTrue(payload.get("applied"), payload)
        self.assertIn("def main() -> int:", script.read_text(encoding="utf-8"))
        backup = Path(payload.get("backup") or "")
        diff_path = Path(payload.get("diff_path") or "")
        self.assertTrue(backup.is_file(), payload)
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        self.assertTrue(diff_path.is_file(), payload)
        self.assertIn("sum_squares", diff_path.read_text(encoding="utf-8"))
        self.assertEqual(self.keel(["core", "check", str(script), "--json"], cwd=repo).returncode, 0)

        # Dirty tracked file: refuse and leave the file byte-identical.
        repo2, script2 = self._git_repo(ARRAY_LOOP_SOURCE)
        dirty = script2.read_text(encoding="utf-8") + "\n# local edit\n"
        script2.write_text(dirty, encoding="utf-8")
        proc2 = self.keel(
            ["core", "migrate", str(script2), "--function", "sum_list", "--apply", "--json"],
            cwd=repo2,
        )
        self.assertEqual(proc2.returncode, 1, proc2.stdout + proc2.stderr)
        payload2 = json.loads(proc2.stdout)
        self.assertFalse(payload2.get("ok"), payload2)
        self.assertTrue(payload2.get("reasons"), payload2)
        self.assertTrue(any(_has_chinese(str(r)) for r in payload2.get("reasons", [])), payload2)
        self.assertEqual(script2.read_text(encoding="utf-8"), dirty)

        # Non-git directory: refuse and leave the file untouched.
        nongit = self.root / "nongit"
        nongit.mkdir()
        script3 = self.write("plain.py", SCALAR_LOOP_SOURCE, nongit)
        before3 = script3.read_text(encoding="utf-8")
        proc3 = self.keel(
            ["core", "migrate", str(script3), "--function", "sum_squares", "--apply", "--json"],
            cwd=nongit,
        )
        self.assertEqual(proc3.returncode, 1, proc3.stdout + proc3.stderr)
        self.assertFalse(json.loads(proc3.stdout).get("ok"))
        self.assertEqual(script3.read_text(encoding="utf-8"), before3)


class OptimizeGuidanceTests(_AgentBase):
    def test_optimize_prompt_and_report_include_core1_migration_guidance(self):
        script = self.write(
            "hot_loop.py",
            """\
def sum_list(xs: list[int]) -> int:
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    return total


def main() -> None:
    print(sum_list([1, 2, 3, 4]))
""",
        )
        out = self.root / "opt-out"
        proc = self.keel(["optimize", str(script), "--out", str(out), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report.get("status"), "prompt_ready", report)
        prompt = (out / "optimize" / "prompt.md").read_text(encoding="utf-8")
        for needle in ("Core-1", "keel core check", "keel core migrate", "Result[T, E]"):
            self.assertIn(needle, prompt)
        core1 = report.get("core1") or {}
        self.assertEqual(core1.get("schema"), "keel.m9.optimize_core1.v1")
        self.assertIn("keel core check", core1.get("check_command", ""))
        self.assertIn("keel core migrate", core1.get("migrate_command", ""))
        self.assertIn("Core-1", (out / "optimize.md").read_text(encoding="utf-8"))


class SkillDocTests(unittest.TestCase):
    def test_skill_documents_core1_agent_gate_and_migration(self):
        text = (ROOT / "skills" / "keel" / "SKILL.md").read_text(encoding="utf-8")
        for needle in ("Core-1", "keel core check", "keel core migrate", "不得进入编译/合并"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
