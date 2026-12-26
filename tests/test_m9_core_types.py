"""M9-S2: Core-1 type / shape / alias / effect semantic checks.

Written before implementation (red first): `keel core check` must reject
semantically invalid Core-1 programs with structured diagnostics, while all
S1 valid corpus and new valid S2 corpus still pass.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import run_keel
from tests.test_m9_core_spec import VALID_EXAMPLES


VALID_S2_EXAMPLES: dict[str, str] = {
    "local_array_write_and_param_read": """\
def bump(xs: list[int]) -> int:
    ys: list[int] = [0, 0, 0]
    for i in range(len(xs)):
        ys[i] = xs[i] + 1
    return ys[0]


def main() -> int:
    a: list[int] = [1, 2, 3]
    a[0] = 5
    return bump(a)
""",
    "numeric_promotion_and_compare": """\
def mix(a: int, b: float) -> float:
    return a + b * 2


def main() -> bool:
    x: float = mix(2, 1.5)
    return 1 < x
""",
    "print_in_main": """\
def main() -> int:
    print(3.5)
    return 0
""",
    "conversions_and_abs": """\
def main() -> int:
    a: float = float(2)
    b: int = int(a)
    c: bool = bool(b)
    d: int = abs(-4)
    e: float = abs(-1.5)
    return b + d
""",
    "readonly_alias_read_ok": """\
def first(xs: list[int]) -> int:
    ys = xs
    return ys[0]


def main() -> int:
    a: list[int] = [7]
    return first(a)
""",
    "fresh_list_return": """\
def make() -> list[int]:
    xs: list[int] = [1, 2]
    return xs


def main() -> int:
    ys: list[int] = make()
    ys[0] = 3
    return ys[0]
""",
    "local_alias_write_ok": """\
def main() -> int:
    a: list[int] = [1, 2]
    b = a
    b[0] = 5
    return a[0]
""",
    "branch_merge_assigned": """\
def main() -> int:
    if True:
        x: int = 1
    else:
        x: int = 2
    return x
""",
    "nested_scopes_names": """\
def f(a: int, b: int) -> int:
    c: int = a + b
    while c > 0:
        c -= 1
        if c == 3:
            continue
        if c == 1:
            break
    return c


def main() -> int:
    return f(1, 2)
""",
}


INVALID_S2_EXAMPLES: list[tuple[str, str, str]] = [
    ("missing_param_annotation", "def f(x) -> int:\n    return x\ndef main() -> int:\n    return f(1)\n", "core.type.missing_annotation"),
    ("missing_return_annotation", "def f(x: int):\n    return x\ndef main() -> int:\n    return f(1)\n", "core.type.missing_annotation"),
    ("return_type_mismatch", "def f(x: int) -> int:\n    return 1.0\ndef main() -> int:\n    return f(1)\n", "core.type.return_type"),
    ("arg_type_mismatch", "def f(x: int) -> int:\n    return x\ndef main() -> int:\n    return f(1.0)\n", "core.type.arg_type"),
    ("arity_mismatch", "def f(x: int) -> int:\n    return x\ndef main() -> int:\n    return f(1, 2)\n", "core.type.arity"),
    ("unknown_annotation", "def f(x: str) -> int:\n    return 0\ndef main() -> int:\n    return f(1)\n", "core.syntax.type_annotation"),
    ("mixed_list_literal", "def main() -> int:\n    xs: list[float] = [1, 2.0]\n    return 0\n", "core.type.mixed_list"),
    ("unbound_variable", "def main() -> int:\n    return x\n", "core.type.unbound_var"),
    ("duplicate_function", "def f() -> int:\n    return 1\ndef f() -> int:\n    return 2\ndef main() -> int:\n    return f()\n", "core.type.duplicate_def"),
    ("duplicate_param", "def f(x: int, x: int) -> int:\n    return x\ndef main() -> int:\n    return f(1, 2)\n", "core.type.duplicate_def"),
    ("duplicate_annotation", "def main() -> int:\n    x: int = 1\n    x: float = 2.0\n    return 0\n", "core.type.duplicate_def"),
    ("unreachable_after_return", "def f() -> int:\n    return 1\n    return 2\ndef main() -> int:\n    return f()\n", "core.type.unreachable"),
    ("missing_return", "def f(x: int) -> int:\n    if x > 0:\n        return 1\ndef main() -> int:\n    return f(1)\n", "core.type.missing_return"),
    ("range_float_arg", "def main() -> int:\n    for i in range(1.5):\n        print(i)\n    return 0\n", "core.type.range_arg"),
    ("range_float_second_arg", "def main() -> int:\n    for i in range(0, 1.0):\n        print(i)\n    return 0\n", "core.type.range_arg"),
    ("len_on_int", "def main() -> int:\n    return len(1)\n", "core.type.builtin_arg"),
    ("index_non_list", "def main() -> int:\n    x: int = 1\n    return x[0]\n", "core.type.not_indexable"),
    ("index_non_int", "def main() -> int:\n    xs: list[int] = [1]\n    return xs[1.0]\n", "core.type.index_type"),
    ("param_array_write", "def f(xs: list[int]) -> int:\n    xs[0] = 1\n    return 0\ndef main() -> int:\n    a: list[int] = [1]\n    return f(a)\n", "core.alias.param_write"),
    ("param_array_aug_write", "def f(xs: list[int]) -> int:\n    xs[0] += 1\n    return 0\ndef main() -> int:\n    a: list[int] = [1]\n    return f(a)\n", "core.alias.param_write"),
    ("alias_param_write", "def f(xs: list[int]) -> int:\n    ys = xs\n    ys[0] = 1\n    return 0\ndef main() -> int:\n    a: list[int] = [1]\n    return f(a)\n", "core.alias.readonly_write"),
    ("return_param_array", "def f(xs: list[int]) -> list[int]:\n    return xs\ndef main() -> int:\n    a: list[int] = [1]\n    b: list[int] = f(a)\n    return b[0]\n", "core.alias.escape_return"),
    ("print_in_pure_helper", "def helper() -> int:\n    print(1)\n    return 0\ndef main() -> int:\n    return helper()\n", "core.effect.pure_function"),
    ("unknown_function_call", "def main() -> int:\n    return foo()\n", "core.effect.unknown_call"),
    ("list_arg_type_mismatch", "def f(xs: list[int]) -> int:\n    return 0\ndef main() -> int:\n    ys: list[float] = [1.0]\n    return f(ys)\n", "core.type.arg_type"),
    ("bool_arith", "def main() -> int:\n    x: int = 1\n    y: bool = True\n    return x + y\n", "core.type.arith_types"),
    ("if_condition_non_bool", "def main() -> int:\n    if 1:\n        return 0\n    return 0\n", "core.type.condition_type"),
    ("while_condition_non_bool", "def main() -> int:\n    while 1:\n        return 0\n    return 0\n", "core.type.condition_type"),
    ("not_non_bool", "def main() -> bool:\n    return not 1\n", "core.type.bool_operand"),
    ("and_non_bool", "def main() -> bool:\n    x: bool = True and 1\n    return x\n", "core.type.bool_operand"),
    ("compare_bool_order", "def main() -> bool:\n    return True < False\n", "core.type.compare_types"),
    ("conditional_branch_mismatch", "def main() -> float:\n    return 1 if True else 2.0\n", "core.type.ifexp_types"),
    ("retype_unannotated", "def main() -> int:\n    x = 1\n    x = 2.0\n    return 0\n", "core.type.retype"),
    ("assign_type_mismatch", "def main() -> int:\n    x: float = 1\n    return 0\n", "core.type.assign_type"),
    ("aug_assign_type_mismatch", "def main() -> int:\n    x: int = 1\n    x += 0.5\n    return x\n", "core.type.assign_type"),
    ("list_element_assign_mismatch", "def main() -> int:\n    xs: list[int] = [1]\n    xs[0] = 1.0\n    return 0\n", "core.type.assign_type"),
    ("range_as_value", "def main() -> int:\n    x = range(3)\n    return 0\n", "core.type.builtin_call"),
    ("missing_main", "def f() -> int:\n    return 1\n", "core.type.missing_main"),
    ("main_with_params", "def main(x: int) -> int:\n    return x\n", "core.type.main_signature"),
    ("main_returns_list", "def main() -> list[int]:\n    return [1]\n", "core.type.main_signature"),
    ("maybe_assigned_after_if", "def main() -> int:\n    if True:\n        x: int = 1\n    return x\n", "core.type.unbound_var"),
    ("loop_var_after_for", "def main() -> int:\n    for i in range(3):\n        print(i)\n    return i\n", "core.type.unbound_var"),
    ("assign_to_constant_builtin", "def main() -> int:\n    len = 1\n    return len\n", "core.type.builtin_redefined"),
]


class CoreTypeTests(unittest.TestCase):
    def _check(self, root: Path, name: str, source: str) -> tuple[int, dict]:
        path = root / f"{name}.py"
        path.write_text(source, encoding="utf-8")
        completed = run_keel(
            ["core", "check", str(path), "--json"],
            env_extra={"KEEL_CACHE_DIR": str(root / "cache")},
            cwd=root,
            timeout=30.0,
        )
        try:
            payload = json.loads(completed.stdout)
        except Exception as exc:  # pragma: no cover - diagnostic aid
            self.fail(f"{name}: invalid JSON stdout: {completed.stdout!r} stderr={completed.stderr!r}: {exc}")
        return completed.returncode, payload

    def test_all_s1_valid_examples_still_pass(self):
        with tempfile.TemporaryDirectory(prefix="keel-m9-s2-s1valid-") as tmp:
            root = Path(tmp)
            for name, source in VALID_EXAMPLES.items():
                with self.subTest(case=name):
                    rc, payload = self._check(root, name, source)
                    self.assertEqual(rc, 0, f"{name}: {payload}")
                    self.assertIs(payload.get("ok"), True, payload)
                    self.assertEqual(payload.get("diagnostics"), [], payload)

    def test_valid_s2_examples_pass(self):
        with tempfile.TemporaryDirectory(prefix="keel-m9-s2-valid-") as tmp:
            root = Path(tmp)
            for name, source in VALID_S2_EXAMPLES.items():
                with self.subTest(case=name):
                    rc, payload = self._check(root, name, source)
                    self.assertEqual(rc, 0, f"{name}: {json.dumps(payload, ensure_ascii=False)}")
                    self.assertEqual(payload.get("diagnostics"), [], payload)

    def test_invalid_s2_examples_rejected_with_chinese_diagnostics(self):
        with tempfile.TemporaryDirectory(prefix="keel-m9-s2-invalid-") as tmp:
            root = Path(tmp)
            for name, source, expected_code in INVALID_S2_EXAMPLES:
                with self.subTest(case=name):
                    rc, payload = self._check(root, name, source)
                    self.assertEqual(rc, 1, f"{name}: {json.dumps(payload, ensure_ascii=False)}")
                    self.assertIs(payload.get("ok"), False, payload)
                    self.assertEqual(payload.get("schema"), "keel.m9.corecheck.v1", payload)
                    diagnostics = payload.get("diagnostics") or []
                    codes = [d.get("code") for d in diagnostics]
                    self.assertIn(expected_code, codes, f"{name}: got {codes} / {diagnostics}")
                    diag = next(d for d in diagnostics if d.get("code") == expected_code)
                    self.assertIsInstance(diag.get("line"), int, diag)
                    self.assertGreaterEqual(diag["line"], 1, diag)
                    self.assertIsInstance(diag.get("col"), int, diag)
                    self.assertGreaterEqual(diag["col"], 1, diag)
                    reason = str(diag.get("reason") or "")
                    self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in reason), reason)
                    self.assertTrue(str(diag.get("hint") or "").strip(), diag)

    def test_error_diagnostics_do_not_write_cache_or_execute(self):
        with tempfile.TemporaryDirectory(prefix="keel-m9-s2-noside-") as tmp:
            root = Path(tmp)
            rc, payload = self._check(
                root,
                "side",
                "def main() -> int:\n    if 1:\n        return 0\n    return 0\n",
            )
            self.assertEqual(rc, 1, payload)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["side.py"])

    def test_spec_document_mentions_semantic_rules(self):
        from keel.corelang import SEMANTIC_RULE_CODES
        from tests.helpers import REPO

        text = (REPO / "docs" / "CORE1_SPEC.md").read_text(encoding="utf-8")
        for needle in (
            "core.type.",
            "core.alias.param_write",
            "core.effect.pure_function",
            "参数数组只读",
            "float64",
        ):
            self.assertIn(needle, text, needle)
        for code in SEMANTIC_RULE_CODES:
            self.assertIn(code, text, f"CORE1_SPEC.md missing semantic code {code}")


if __name__ == "__main__":
    unittest.main()