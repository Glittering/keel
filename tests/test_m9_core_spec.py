"""M9-S1: Core-1 specification and `keel core check` syntax gate.

Written before implementation:
- docs/CORE1_SPEC.md is the single contract (allowed core syntax, types,
  errors/effects boundary, forbidden dynamic features, CLI usage);
- `keel core check FILE [--json]` validates Core-1 syntax without executing
  user code or writing cache/workspace;
- legal corpus parses cleanly, illegal corpus is rejected with structured
  diagnostics (code/line/col/Chinese reason/rewrite hint), exit 1;
- --json emits schema keel.m9.corecheck.v1 with ok/file/diagnostics.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO, run_keel

SPEC = REPO / "docs" / "CORE1_SPEC.md"


VALID_EXAMPLES: dict[str, str] = {
    "scalar_control": """\
def add(a: int, b: int) -> int:
    return a + b


def main() -> int:
    x: int = add(1, 2)
    if x > 2:
        while x < 10:
            x += 1
    else:
        x = 0
    for i in range(5):
        x = x + i
    return x
""",
    "arrays_and_len": """\
def total(xs: list[float]) -> float:
    s: float = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> float:
    ys: list[float] = [1.0, 2.0, 3.5]
    ys[0] = 4.0
    return total(ys)
""",
    "break_continue_bool": """\
def main() -> int:
    total: int = 0
    for i in range(10):
        if i % 2 == 0:
            continue
        if i > 7:
            break
        total += i
    ok: bool = total > 0 and not (total < 0)
    return total if ok else 0
""",
    "recursion": """\
def fact(n: int) -> int:
    if n <= 1:
        return 1
    return n * fact(n - 1)


def main() -> int:
    return fact(5)
""",
    "float_ops": """\
def mix(a: float, b: float) -> float:
    c: float = (a + b) * 2.0 / 4.0 - b % 1.0
    d: float = -a if a < b else b
    return c + d


def main() -> float:
    return mix(1.5, 2.5)
""",
    "print_builtin": """\
def main() -> int:
    print(42)
    return 0
""",
    "int_conv_builtins": """\
def main() -> int:
    a: int = int(3.9)
    b: float = float(a)
    c: bool = bool(a)
    d: int = abs(-7)
    return a + d
""",
    "top_level_helpers": """\
def inc(x: int) -> int:
    return x + 1


def twice(x: int) -> int:
    return inc(inc(x))


def main() -> int:
    return twice(1)
""",
    "unary_not": """\
def main() -> bool:
    flag: bool = True
    return not flag
""",
    "numeric_literals": """\
def main() -> float:
    x: float = 1e3 + 0.5
    y: int = 0
    return x + y
""",
}


INVALID_EXAMPLES: list[tuple[str, str, str]] = [
    ("import", "import os\n\ndef main() -> int:\n    return 0\n", "core.syntax.import"),
    ("from_import", "from math import sqrt\n\ndef main() -> int:\n    return 0\n", "core.syntax.import"),
    ("class_def", "class A:\n    pass\n\ndef main() -> int:\n    return 0\n", "core.syntax.class"),
    ("lambda", "def main() -> int:\n    f = lambda x: x\n    return 0\n", "core.syntax.lambda"),
    ("list_comprehension", "def main() -> int:\n    xs: list[int] = [i for i in range(3)]\n    return 0\n", "core.syntax.comprehension"),
    ("generator_expression", "def main() -> int:\n    xs = (i for i in range(3))\n    return 0\n", "core.syntax.comprehension"),
    ("yield", "def gen() -> int:\n    yield 1\n", "core.syntax.yield"),
    ("default_arg", "def f(x: int = 1) -> int:\n    return x\n", "core.syntax.function_signature"),
    ("varargs", "def f(*xs: int) -> int:\n    return 0\n", "core.syntax.function_signature"),
    ("kwargs", "def f(**kw: int) -> int:\n    return 0\n", "core.syntax.function_signature"),
    ("nested_def", "def main() -> int:\n    def inner() -> int:\n        return 1\n    return inner()\n", "core.syntax.function_nested"),
    ("decorator", "@staticmethod\ndef f() -> int:\n    return 1\n", "core.syntax.decorator"),
    ("try", "def main() -> int:\n    try:\n        return 1\n    except ValueError:\n        return 0\n", "core.syntax.try"),
    ("with", "def main() -> int:\n    with x:\n        return 1\n", "core.syntax.with"),
    ("raise", "def main() -> int:\n    raise ValueError(1)\n", "core.syntax.raise"),
    ("assert", "def main() -> int:\n    assert True\n    return 0\n", "core.syntax.assert"),
    ("async_def", "async def main() -> int:\n    return 0\n", "core.syntax.async"),
    ("await", "async def f() -> int:\n    x = await g()\n    return 0\n", "core.syntax.async"),
    ("dict_literal", "def main() -> int:\n    d = {1: 2}\n    return 0\n", "core.syntax.dict_set"),
    ("set_literal", "def main() -> int:\n    s = {1, 2}\n    return 0\n", "core.syntax.dict_set"),
    ("tuple_literal", "def main() -> int:\n    t = (1, 2)\n    return 0\n", "core.syntax.tuple"),
    ("string_literal", "def main() -> int:\n    s: str = \"x\"\n    return 0\n", "core.syntax.literal"),
    ("none_literal", "def main() -> int:\n    x: int = None\n    return 0\n", "core.syntax.literal"),
    ("attribute_access", "def main() -> int:\n    x = 1 .bit_length()\n    return x\n", "core.syntax.attribute"),
    ("banned_name_eval", "def main() -> int:\n    return eval(\"1\")\n", "core.syntax.banned_name"),
    ("banned_name_open", "def main() -> int:\n    x = open(\"a\")\n    return 0\n", "core.syntax.banned_name"),
    ("global_stmt", "X: int = 1\n\ndef main() -> int:\n    global X\n    return X\n", "core.syntax.global_nonlocal"),
    ("nonlocal_stmt", "def outer() -> int:\n    x: int = 1\n    def inner() -> int:\n        nonlocal x\n        return x\n    return 0\n", "core.syntax.function_nested"),
    ("del_stmt", "def main() -> int:\n    x: int = 1\n    del x\n    return 0\n", "core.syntax.delete"),
    ("slice", "def main() -> int:\n    xs: list[int] = [1, 2]\n    return xs[0:1][0]\n", "core.syntax.slice"),
    ("power_operator", "def main() -> int:\n    return 2 ** 3\n", "core.syntax.operator"),
    ("bitwise_operator", "def main() -> int:\n    return 1 & 2\n", "core.syntax.operator"),
    ("membership_compare", "def main() -> int:\n    return 1 in [1, 2]\n", "core.syntax.operator"),
    ("keyword_call", "def f(x: int) -> int:\n    return x\n\ndef main() -> int:\n    return f(x=1)\n", "core.syntax.call"),
    ("for_non_range", "def main() -> int:\n    xs: list[int] = [1, 2]\n    for x in xs:\n        print(x)\n    return 0\n", "core.syntax.for_iter"),
    ("while_else", "def main() -> int:\n    while False:\n        pass\n    else:\n        return 1\n", "core.syntax.else_clause"),
    ("top_level_expr", "print(1)\n", "core.syntax.top_level"),
    ("walrus", "def main() -> int:\n    if (x := 1) > 0:\n        return x\n    return 0\n", "core.syntax.named_expr"),
    ("match_stmt", "def main() -> int:\n    match 1:\n        case 1:\n            return 1\n    return 0\n", "core.syntax.match"),
]


class CoreSpecTests(unittest.TestCase):
    def test_spec_document_exists_and_covers_contract(self):
        self.assertTrue(SPEC.is_file(), f"missing Core-1 spec: {SPEC}")
        text = SPEC.read_text(encoding="utf-8")
        for needle in (
            "Core-1",
            "keel core check",
            "keel.m9.corecheck.v1",
            "int64",
            "float64",
            "list[int",
            "extern",
            "禁止",
            "纯函数",
        ):
            self.assertIn(needle, text, f"CORE1_SPEC.md missing {needle!r}")

        from keel.corelang import SYNTAX_RULE_CODES

        self.assertGreaterEqual(len(SYNTAX_RULE_CODES), 20)
        for code in SYNTAX_RULE_CODES:
            self.assertIn(code, text, f"CORE1_SPEC.md missing rule code {code}")

    def test_valid_corpus_passes_without_executing_user_code(self):
        from keel.corelang import SYNTAX_RULE_CODES  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="keel-m9-core-valid-") as tmp:
            root = Path(tmp)
            for name, source in VALID_EXAMPLES.items():
                path = root / f"{name}.py"
                path.write_text(source, encoding="utf-8")
                before = sorted(p.name for p in root.iterdir())
                completed = run_keel(
                    ["core", "check", str(path), "--json"],
                    env_extra={"KEEL_CACHE_DIR": str(root / "cache")},
                    cwd=root,
                    timeout=30.0,
                )
                self.assertEqual(
                    completed.returncode,
                    0,
                    f"{name}: {completed.stdout}\n{completed.stderr}",
                )
                data = json.loads(completed.stdout)
                self.assertEqual(data.get("schema"), "keel.m9.corecheck.v1", data)
                self.assertIs(data.get("ok"), True, data)
                self.assertEqual(data.get("core_version"), 1, data)
                self.assertEqual(data.get("diagnostics"), [], data)
                self.assertEqual(sorted(p.name for p in root.iterdir()), before)
                self.assertFalse((root / "cache").exists())

    def test_valid_script_is_never_executed(self):
        from keel.corelang import SYNTAX_RULE_CODES  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="keel-m9-core-norun-") as tmp:
            root = Path(tmp)
            path = root / "side_effect.py"
            path.write_text(
                "def main() -> int:\n"
                "    print(424242)\n"
                "    return 0\n",
                encoding="utf-8",
            )
            # Semantically valid main() with print: if check executed the file,
            # 424242 would appear on stdout. Static check must only inspect AST.
            completed = run_keel(["core", "check", str(path)], cwd=root, timeout=30.0)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(completed.stdout.strip(), f"Core-1 检查通过：{path}")
            self.assertNotIn("424242", completed.stdout + completed.stderr)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["side_effect.py"])

    def test_illegal_corpus_rejected_with_structured_chinese_diagnostics(self):
        from keel.corelang import SYNTAX_RULE_CODES  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="keel-m9-core-invalid-") as tmp:
            root = Path(tmp)
            for name, source, expected_code in INVALID_EXAMPLES:
                with self.subTest(case=name):
                    path = root / f"{name}.py"
                    path.write_text(source, encoding="utf-8")
                    completed = run_keel(
                        ["core", "check", str(path), "--json"],
                        cwd=root,
                        timeout=30.0,
                    )
                    self.assertNotEqual(completed.returncode, 0, name)
                    data = json.loads(completed.stdout)
                    self.assertEqual(data.get("schema"), "keel.m9.corecheck.v1", data)
                    self.assertIs(data.get("ok"), False, data)
                    diagnostics = data.get("diagnostics") or []
                    self.assertTrue(diagnostics, f"{name}: no diagnostics")
                    codes = [d.get("code") for d in diagnostics]
                    self.assertIn(expected_code, codes, f"{name}: {codes}")
                    diag = next(d for d in diagnostics if d.get("code") == expected_code)
                    self.assertIsInstance(diag.get("line"), int, diag)
                    self.assertGreaterEqual(diag["line"], 1, diag)
                    self.assertIsInstance(diag.get("col"), int, diag)
                    self.assertGreaterEqual(diag["col"], 1, diag)
                    reason = str(diag.get("reason") or "")
                    self.assertTrue(
                        any("\u4e00" <= ch <= "\u9fff" for ch in reason),
                        f"{name}: reason must be Chinese: {reason!r}",
                    )
                    self.assertTrue(str(diag.get("hint") or "").strip(), f"{name}: missing hint")

    def test_human_output_and_cli_errors(self):
        from keel.corelang import SYNTAX_RULE_CODES  # noqa: F401

        with tempfile.TemporaryDirectory(prefix="keel-m9-core-human-") as tmp:
            root = Path(tmp)
            bad = root / "bad.py"
            bad.write_text("import os\n", encoding="utf-8")
            completed = run_keel(["core", "check", str(bad)], cwd=root, timeout=30.0)
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("core.syntax.import", completed.stdout + completed.stderr)
            self.assertIn("导入", completed.stdout + completed.stderr)

            missing = run_keel(
                ["core", "check", str(root / "missing.py")], cwd=root, timeout=30.0
            )
            self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)
            self.assertIn("不存在", missing.stderr + missing.stdout)

            # Python SyntaxError itself is also a structured Core-1 diagnostic.
            broken = root / "broken.py"
            broken.write_text("def main( -> int:\n    return 0\n", encoding="utf-8")
            syntax = run_keel(
                ["core", "check", str(broken), "--json"], cwd=root, timeout=30.0
            )
            self.assertNotEqual(syntax.returncode, 0)
            payload = json.loads(syntax.stdout)
            self.assertIs(payload.get("ok"), False)
            self.assertEqual(payload["diagnostics"][0].get("code"), "core.syntax.python_syntax")

    def test_existing_cli_surface_is_unchanged(self):
        from keel.corelang import SYNTAX_RULE_CODES  # noqa: F401

        completed = run_keel(["--help"], timeout=30.0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        for command in ("run", "build", "optimize", "bench", "doctor", "core"):
            self.assertIn(command, completed.stdout)


if __name__ == "__main__":
    unittest.main()