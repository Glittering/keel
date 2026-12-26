"""M9-S3: Core-1 typed IR, reference interpreter, differential fuzz, IR opts.

Written before implementation (red first):
- build_ir validates Core-1 and lowers AST to typed CFG IR with stable JSON;
- interpret executes IR with explicit int64 overflow / div-zero / bounds errors;
- reference results are bit-exact with pure Python on Core-1 scalar/types;
- 100 deterministic random programs match Python;
- constant folding / DCE / LICM are visible in IR and preserve results.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import random
import struct
import tempfile
import unittest
from pathlib import Path

from tests.helpers import run_keel


def same_value(actual, expected) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, float):
        if math.isnan(expected):
            return math.isnan(actual)
        if math.isinf(expected):
            return math.isinf(actual) and math.copysign(1.0, actual) == math.copysign(1.0, expected)
        return struct.pack(">d", actual) == struct.pack(">d", expected)
    return actual == expected


def python_main(source: str):
    namespace: dict = {}
    exec(compile(source, "<core1>", "exec"), namespace)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        value = namespace["main"]()
    return value, out.getvalue().splitlines()


class CoreIrBuildTests(unittest.TestCase):
    def test_build_ir_validates_and_has_stable_json_roundtrip(self):
        from keel.corelang import CoreCompileError, CoreModule, build_ir, interpret

        invalid = "def main() -> int:\n    return missing\n"
        with self.assertRaises(CoreCompileError) as ctx:
            build_ir(invalid)
        codes = [d.code for d in ctx.exception.diagnostics]
        self.assertIn("core.type.unbound_var", codes, codes)

        bad_syntax = "import os\ndef main() -> int:\n    return 0\n"
        with self.assertRaises(CoreCompileError) as ctx2:
            build_ir(bad_syntax)
        self.assertIn("core.syntax.import", [d.code for d in ctx2.exception.diagnostics])

        source = """\
def total(xs: list[float]) -> float:
    s: float = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> float:
    ys: list[float] = [1.0, 2.0, 3.5]
    return total(ys)
"""
        module = build_ir(source, filename="sum.py")
        self.assertIn("total", module.functions)
        self.assertIn("main", module.functions)
        self.assertEqual(module.entry, "main")
        for fn in module.functions.values():
            self.assertTrue(fn.blocks, fn.name)
            block_ids = [b.id for b in fn.blocks]
            self.assertEqual(len(block_ids), len(set(block_ids)), fn.name)
            self.assertIn(fn.entry, block_ids)
            self.assertTrue(all(b.term is not None for b in fn.blocks))
            self.assertTrue(set(fn.reg_types) <= {"int", "float", "bool", "list[int]", "list[float]", "list[bool]"}, fn.reg_types)
            self.assertGreaterEqual(len(fn.reg_types), len(fn.params) + 1)
        ops = [inst.op for fn in module.functions.values() for b in fn.blocks for inst in b.insts]
        self.assertIn("list", ops)
        self.assertIn("index", ops)
        self.assertIn("binop", ops)
        self.assertIn("call", ops)
        self.assertIn("list[float]", module.functions["total"].reg_types)
        self.assertEqual(module.functions["total"].ret_type, "float")

        payload = module.to_dict()
        self.assertEqual(payload.get("schema"), "keel.m9.coreir.v1")
        self.assertEqual(payload.get("core_version"), 1)
        dumped = module.to_json()
        parsed = json.loads(dumped)
        self.assertEqual(parsed, payload)
        restored = CoreModule.from_json(dumped)
        self.assertEqual(restored.to_dict(), payload)
        result = interpret(restored)
        self.assertTrue(same_value(result.value, 6.5), result)

    def test_typed_empty_array_literal_and_bare_empty_rejected(self):
        from keel.corelang import build_ir, check_source, interpret

        good = """\
def size(xs: list[int]) -> int:
    return len(xs)


def make() -> list[int]:
    return []


def main() -> int:
    empty: list[int] = []
    from_helper: list[int] = make()
    return size(empty) * 10 + size(from_helper) + size([])
"""
        self.assertEqual(check_source(good), [])
        self.assertEqual(interpret(build_ir(good)).value, 0)

        bare = "def main() -> int:\n    xs = []\n    return 0\n"
        diags = check_source(bare)
        self.assertIn("core.type.untyped_list", [d.code for d in diags], diags)


class CoreInterpreterTests(unittest.TestCase):
    def _run(self, source: str):
        from keel.corelang import build_ir, interpret

        return interpret(build_ir(source))

    def test_scalar_control_flow_recursion_and_array_semantics(self):
        cases = {
            "floor_mod_signs": (
                """\
def main() -> int:
    a: int = -7 // 3
    b: int = -7 % 3
    c: int = 7 // -3
    d: int = 7 % -3
    return a * 1000 + b * 100 + c * 10 + d
""",
                -2832,
            ),
            "break_continue_while": (
                """\
def main() -> int:
    total: int = 0
    for i in range(10):
        if i % 2 == 0:
            continue
        if i > 7:
            break
        total += i
    j: int = 0
    while j < 3:
        total += 10
        j += 1
    return total
""",
                46,
            ),
            "range_forms_and_negative_step": (
                """\
def main() -> int:
    s: int = 0
    for i in range(5, 0, -2):
        s += i
    for i in range(2, 5):
        s += i
    for i in range(4):
        s += i
    return s
""",
                9 + 9 + 6,
            ),
            "recursion": (
                """\
def fact(n: int) -> int:
    if n <= 1:
        return 1
    return n * fact(n - 1)


def main() -> int:
    return fact(10)
""",
                3628800,
            ),
            "bool_conditional": (
                """\
def sign(x: int) -> int:
    return -1 if x < 0 else (1 if x > 0 else 0)


def main() -> bool:
    return sign(-3) == -1 and not (1.0 < 0.5) and (2 < 2.5)
""",
                True,
            ),
            "conversions_abs_bool": (
                """\
def main() -> int:
    a: int = int(3.9)
    b: int = int(-3.9)
    c: int = int(True)
    d: float = float(False)
    e: bool = bool(-0.0)
    f: float = abs(-2.5)
    return a + b + c + int(d) + int(e) + int(f)
""",
                3,
            ),
            "array_alias_write_fresh_return_negative_index": (
                """\
def make(n: int) -> list[int]:
    xs: list[int] = [0, 0, 0]
    for i in range(len(xs)):
        xs[i] = n + i
    return xs


def total(xs: list[int]) -> int:
    s: int = 0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> int:
    ys: list[int] = make(2)
    zs = ys
    zs[1] = 10
    return total(ys) + ys[-1]
""",
                20,
            ),
            "int64_min_valid": (
                "def main() -> int:\n"
                "    lo: int = -9223372036854775808\n"
                "    hi: int = 9223372036854775807\n"
                "    return lo if hi > lo else 0\n",
                -9223372036854775808,
            ),
            "int64_min_mod_minus_one": (
                "def main() -> int:\n"
                "    return -9223372036854775808 % -1\n",
                0,
            ),
            "nested_loops_array": (
                """\
def main() -> int:
    grid: list[int] = [0, 0, 0, 0]
    for i in range(2):
        for j in range(2):
            grid[i * 2 + j] = i * 10 + j
    return grid[0] + grid[1] + grid[2] + grid[3]
""",
                22,
            ),
        }
        for name, (source, expected) in cases.items():
            with self.subTest(case=name):
                result = self._run(source)
                self.assertTrue(same_value(result.value, expected), f"{name}: {result}")
                self.assertEqual(result.output, [])

    def test_print_effect_is_captured_in_order(self):
        result = self._run(
            "def main() -> int:\n"
            "    print(42)\n"
            "    print(True)\n"
            "    print(1.5)\n"
            "    return 0\n"
        )
        self.assertEqual(result.value, 0)
        self.assertEqual(result.output, ["42", "True", "1.5"])

    def test_float_ieee_special_values_and_python_differential(self):
        sources = {
            "neg_zero_sign": ("def main() -> float:\n    return -0.0\n", -0.0),
            "eq_zero": ("def main() -> bool:\n    return 0.0 == -0.0\n", True),
            "inf_mul": ("def main() -> float:\n    return 1e308 * 10.0\n", float("inf")),
            "nan_eq": (
                """\
def main() -> bool:
    inf: float = 1e308 * 10.0
    nan: float = inf - inf
    return nan == nan
""",
                False,
            ),
            "nan_ne": (
                """\
def main() -> bool:
    inf: float = 1e308 * 10.0
    nan: float = inf - inf
    return nan != nan
""",
                True,
            ),
            "nan_lt": (
                """\
def main() -> bool:
    inf: float = 1e308 * 10.0
    nan: float = inf - inf
    return nan < 0.0
""",
                False,
            ),
            "nan_bool_true": (
                """\
def main() -> bool:
    inf: float = 1e308 * 10.0
    nan: float = inf - inf
    return bool(nan)
""",
                True,
            ),
        }
        for name, (source, expected) in sources.items():
            with self.subTest(case=name):
                result = self._run(source)
                self.assertTrue(same_value(result.value, expected), f"{name}: {result!r}")
                py_value, py_out = python_main(source)
                self.assertTrue(same_value(result.value, py_value), f"{name}: core={result.value!r} py={py_value!r}")
                self.assertEqual(result.output, py_out)

    def test_runtime_errors_int64_overflow_divzero_oob_range_step_cast_step_limit(self):
        from keel.corelang import CoreRuntimeError

        cases: list[tuple[str, str, str]] = [
            ("add_overflow", "def main() -> int:\n    return 9223372036854775807 + 1\n", "core.runtime.overflow"),
            ("sub_overflow", "def main() -> int:\n    return -9223372036854775808 - 1\n", "core.runtime.overflow"),
            ("mul_overflow", "def main() -> int:\n    return 9223372036854775807 * 2\n", "core.runtime.overflow"),
            ("neg_overflow", "def main() -> int:\n    return -(-9223372036854775808)\n", "core.runtime.overflow"),
            ("abs_overflow", "def main() -> int:\n    return abs(-9223372036854775808)\n", "core.runtime.overflow"),
            ("floordiv_overflow", "def main() -> int:\n    return -9223372036854775808 // -1\n", "core.runtime.overflow"),
            ("div_zero_int", "def main() -> float:\n    return 1 / 0\n", "core.runtime.div_zero"),
            ("floordiv_zero_int", "def main() -> int:\n    return 1 // 0\n", "core.runtime.div_zero"),
            ("mod_zero_int", "def main() -> int:\n    return 1 % 0\n", "core.runtime.div_zero"),
            ("div_zero_float", "def main() -> float:\n    return 1.0 / 0.0\n", "core.runtime.div_zero"),
            ("div_zero_neg_zero", "def main() -> float:\n    return 1.0 / -0.0\n", "core.runtime.div_zero"),
            ("floordiv_zero_float", "def main() -> float:\n    return 1.0 // 0.0\n", "core.runtime.div_zero"),
            ("mod_zero_float", "def main() -> float:\n    return 1.0 % 0.0\n", "core.runtime.div_zero"),
            (
                "index_oob_high",
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    return xs[2]\n",
                "core.runtime.index_oob",
            ),
            (
                "index_oob_low",
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    return xs[-3]\n",
                "core.runtime.index_oob",
            ),
            (
                "index_store_oob",
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    xs[2] = 3\n    return 0\n",
                "core.runtime.index_oob",
            ),
            (
                "range_step_zero",
                "def main() -> int:\n    for i in range(0, 5, 0):\n        print(i)\n    return 0\n",
                "core.runtime.range_step_zero",
            ),
            ("invalid_cast_nan_like_overflow", "def main() -> int:\n    return int(1e30)\n", "core.runtime.invalid_cast"),
        ]
        for name, source, expected_code in cases:
            with self.subTest(case=name):
                from keel.corelang import build_ir, interpret

                module = build_ir(source)
                with self.assertRaises(CoreRuntimeError) as ctx:
                    interpret(module)
                self.assertEqual(ctx.exception.code, expected_code, f"{name}: {ctx.exception}")

        from keel.corelang import build_ir, interpret

        loop = "def main() -> int:\n    i: int = 0\n    while i < 100:\n        i += 1\n    return i\n"
        with self.assertRaises(CoreRuntimeError) as ctx:
            interpret(build_ir(loop), step_limit=5)
        self.assertEqual(ctx.exception.code, "core.runtime.step_limit")

    def test_int_literal_out_of_range_is_compile_error(self):
        from keel.corelang import CoreCompileError, build_ir, check_source

        for source in (
            "def main() -> int:\n    return 9223372036854775808\n",
            "def main() -> int:\n    return -9223372036854775809\n",
        ):
            diags = check_source(source)
            self.assertIn("core.type.int_literal_range", [d.code for d in diags], diags)
            with self.assertRaises(CoreCompileError):
                build_ir(source)

    def test_runtime_error_codes_documented_in_spec(self):
        from keel.corelang import RUNTIME_ERROR_CODES
        from tests.helpers import REPO

        text = (REPO / "docs" / "CORE1_SPEC.md").read_text(encoding="utf-8")
        self.assertGreaterEqual(len(RUNTIME_ERROR_CODES), 5)
        for code in RUNTIME_ERROR_CODES:
            self.assertIn(code, text, f"CORE1_SPEC.md missing runtime code {code}")


class CoreFuzzDifferentialTests(unittest.TestCase):
    def test_100_random_programs_match_python_exactly(self):
        from keel.corelang import build_ir, interpret

        rng = random.Random(20261226)

        def gen_program(idx: int) -> str:
            a = rng.randint(-7, 7)
            b = rng.randint(-7, 7)
            c = rng.randint(1, 5)
            d = rng.choice([-3, -2, 2, 3])
            n = rng.randint(0, 5)
            k = rng.randint(-3, 3)
            arr = [rng.randint(-5, 5) for _ in range(rng.randint(1, 4))]
            arr_src = ", ".join(str(v) for v in arr)
            op = rng.choice(["+", "-", "*"])
            style = idx % 10
            if style == 7:
                return (
                    f"def main() -> float:\n"
                    f"    a: int = {a}\n"
                    f"    d: int = {d}\n"
                    f"    return float(a) / float(d)\n"
                )
            if style == 8:
                return (
                    f"def main() -> bool:\n"
                    f"    a: int = {a}\n"
                    f"    b: int = {b}\n"
                    f"    xs: list[int] = [{arr_src}]\n"
                    f"    return (a // {d} + a % {d}) > b and xs[0] != a\n"
                )
            return (
                f"def main() -> int:\n"
                f"    a: int = {a}\n"
                f"    b: int = {b}\n"
                f"    xs: list[int] = [{arr_src}]\n"
                f"    for i in range(len(xs)):\n"
                f"        xs[i] = xs[i] {op} (a + i * {c})\n"
                f"    total: int = 0\n"
                f"    while total < {n}:\n"
                f"        total += 1\n"
                f"    for j in range({n}):\n"
                f"        if j % 2 == 0:\n"
                f"            total += j * b + {k}\n"
                f"        else:\n"
                f"            total += j // 2\n"
                f"    if total > a:\n"
                f"        total = total + xs[0] + (a // {d}) + (a % {d})\n"
                f"    else:\n"
                f"        total = total - xs[-1] + (a // {d})\n"
                f"    return total\n"
            )

        for idx in range(100):
            source = gen_program(idx)
            with self.subTest(index=idx):
                core_value = interpret(build_ir(source, filename=f"fuzz_{idx}.py")).value
                py_value, _ = python_main(source)
                self.assertTrue(
                    same_value(core_value, py_value),
                    f"fuzz #{idx}: core={core_value!r} py={py_value!r}\n{source}",
                )


class CoreIrOptimizationTests(unittest.TestCase):
    @staticmethod
    def _all_insts(module):
        return [inst for fn in module.functions.values() for b in fn.blocks for inst in b.insts]

    @staticmethod
    def _cyclic_blocks(fn) -> set[str]:
        graph = {}
        for b in fn.blocks:
            term = b.term
            if term.op == "jump":
                graph[b.id] = [term.target]
            elif term.op == "branch":
                graph[b.id] = list(term.targets)
            else:
                graph[b.id] = []
        cyclic: set[str] = set()
        for start in graph:
            seen: set[str] = set()
            stack = list(graph[start])
            while stack:
                cur = stack.pop()
                if cur == start:
                    cyclic.add(start)
                    break
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(graph.get(cur, []))
        return cyclic

    def test_constant_folding_visible_and_preserves_value(self):
        from keel.corelang import build_ir, interpret, optimize_ir

        source = "def main() -> int:\n    x: int = 1 + 2 * 3\n    return x\n"
        module = build_ir(source)
        optimized = optimize_ir(module)
        insts = [i for b in optimized.functions["main"].blocks for i in b.insts]
        self.assertEqual([i for i in insts if i.op == "binop"], [], insts)
        self.assertTrue(any(i.op == "const" and i.value == 7 for i in insts), insts)
        self.assertEqual(interpret(optimized).value, 7)
        self.assertEqual(interpret(module).value, 7)

    def test_dead_code_elimination_removes_unused_defs_and_preserves_value(self):
        from keel.corelang import build_ir, interpret, optimize_ir

        source = (
            "def main() -> int:\n"
            "    dead: int = 12345\n"
            "    live: int = 40 + 2\n"
            "    return live\n"
        )
        module = build_ir(source)
        optimized = optimize_ir(module)
        insts = [i for b in optimized.functions["main"].blocks for i in b.insts]
        self.assertFalse(any(i.op == "const" and i.value == 12345 for i in insts), insts)
        self.assertEqual(interpret(optimized).value, 42)
        self.assertEqual(interpret(module).value, 42)

    def test_loop_invariant_code_motion_moves_ops_out_of_loop(self):
        from keel.corelang import build_ir, interpret, optimize_ir

        source = """\
def main() -> float:
    a: float = 1.5
    total: float = 0.0
    for i in range(5):
        base: float = a * 2.0 + 1.0
        total += base + float(i)
    return total
"""
        module = build_ir(source)
        optimized = optimize_ir(module)
        fn_before = module.functions["main"]
        fn_after = optimized.functions["main"]
        cyc_before = self._cyclic_blocks(fn_before)
        cyc_after = self._cyclic_blocks(fn_after)
        self.assertTrue(cyc_before)
        self.assertEqual(cyc_before, cyc_after)
        before_loop_binops = sum(
            1 for b in fn_before.blocks if b.id in cyc_before for i in b.insts if i.op == "binop"
        )
        after_loop_binops = sum(
            1 for b in fn_after.blocks if b.id in cyc_after for i in b.insts if i.op == "binop"
        )
        self.assertLess(after_loop_binops, before_loop_binops)
        outside_after = sum(
            1 for b in fn_after.blocks if b.id not in cyc_after for i in b.insts if i.op == "binop"
        )
        self.assertGreaterEqual(outside_after, 2)

        before = interpret(module).value
        after = interpret(optimized).value
        py_value, _ = python_main(source)
        self.assertTrue(same_value(before, py_value), (before, py_value))
        self.assertTrue(same_value(after, py_value), (after, py_value))


class CoreIrCliCompatibilityTests(unittest.TestCase):
    def test_core_check_still_passes_valid_and_rejects_invalid(self):
        with tempfile.TemporaryDirectory(prefix="keel-m9-s3-cli-") as tmp:
            root = Path(tmp)
            good = root / "good.py"
            good.write_text(
                "def main() -> int:\n"
                "    xs: list[int] = []\n"
                "    return len(xs)\n",
                encoding="utf-8",
            )
            ok = run_keel(["core", "check", str(good), "--json"], cwd=root, timeout=30.0)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            bad = root / "bad.py"
            bad.write_text("def main() -> int:\n    return 9223372036854775808\n", encoding="utf-8")
            failed = run_keel(["core", "check", str(bad), "--json"], cwd=root, timeout=30.0)
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            payload = json.loads(failed.stdout)
            self.assertIn("core.type.int_literal_range", [d["code"] for d in payload["diagnostics"]])


if __name__ == "__main__":
    unittest.main()