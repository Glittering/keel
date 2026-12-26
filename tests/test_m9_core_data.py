"""M9-S6: Core-1 v0 data extensions and basic external boundary.

Written before implementation:
- fixed-layout records with value semantics, nested records, field read/write;
- tagged enums with exhaustive match and runtime unknown-tag rejection;
- Result[T, E] / Option[T] construction and exhaustive branching;
- print_int/print_float/print_bool + input_int/input_float extern boundary,
  optimizer must not remove/reorder extern side effects;
- interpreter, native C backend, and hand-written Python reference agree;
- record/enum perf benchmark >= 0.85x vs single-thread clang -O3 C reference.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import perf_gate


def same_value(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True
        if a == 0.0 and b == 0.0:
            return math.copysign(1.0, a) == math.copysign(1.0, b)
        return a == b
    return type(a) is type(b) and a == b


def diag_codes(source: str) -> list[str]:
    from keel.corelang import check_source

    return [d.code for d in check_source(source)]


def interp_run(source: str, stdin_text: str = ""):
    from keel.corelang import build_ir, interpret

    module = build_ir(source)
    return interpret(module, stdin_text=stdin_text)


def native_run(source: str, input_text: str | None = None):
    from keel.corelang import compile_core, run_native

    artifact = compile_core(source)
    return artifact, run_native(artifact, input_text=input_text)


RECORD_SOURCE = """\
class Inner:
    a: int
    b: float


class Pair:
    left: Inner
    right: Inner
    flag: bool


def make_pair(x: int) -> Pair:
    inner: Inner = Inner(x, float(x) / 2.0)
    return Pair(inner, Inner(x + 1, 0.5), True)


def bump(p: Pair) -> Pair:
    p.left.a += 10
    p.right.b = p.right.b + 1.5
    return p


def main() -> int:
    p: Pair = make_pair(3)
    q: Pair = p
    q.left.a = 99
    r: Pair = bump(p)
    print_int(p.left.a)
    print_float(r.left.b)
    print_bool(r.flag)
    print_int(r.right.a)
    return p.left.a + r.left.a * 1000
"""


def record_python_reference() -> dict:
    # Hand-written Python reference: value semantics via explicit copies.
    def make_pair(x: int) -> dict:
        return {
            "left": {"a": x, "b": float(x) / 2.0},
            "right": {"a": x + 1, "b": 0.5},
            "flag": True,
        }

    def copy_pair(p: dict) -> dict:
        return {
            "left": dict(p["left"]),
            "right": dict(p["right"]),
            "flag": p["flag"],
        }

    p = make_pair(3)
    q = copy_pair(p)
    q["left"]["a"] = 99
    r = copy_pair(p)
    r["left"]["a"] += 10
    r["right"]["b"] = r["right"]["b"] + 1.5
    output = [
        str(p["left"]["a"]),
        "1.5",
        "True" if r["flag"] else "False",
        str(r["right"]["a"]),
    ]
    value = p["left"]["a"] + r["left"]["a"] * 1000
    return {"output": output, "value": value}


ENUM_RESULT_SOURCE = """\
class Shape:
    class Circle:
        radius: float
    class Rect:
        width: float
        height: float
    class Origin:
        pass


def area(s: Shape) -> float:
    match s:
        case Shape.Circle(r):
            return 3.0 * r * r
        case Shape.Rect(w, h):
            return w * h
        case Shape.Origin():
            return 0.0


def classify(x: int) -> Result[int, float]:
    if x < 0:
        return Err(-1.0 * float(x))
    return Ok(x * 2)


def maybe(x: int) -> Option[int]:
    if x % 2 == 0:
        return Some(x * 3)
    return Nothing()


def handle(r: Result[int, float]) -> int:
    match r:
        case Ok(v):
            return v
        case Err(e):
            return -int(e)


def opt(o: Option[int]) -> int:
    match o:
        case Some(v):
            return v
        case Nothing():
            return -1


def main() -> int:
    s1: Shape = Shape.Circle(2.0)
    s2: Shape = Shape.Rect(3.0, 4.0)
    s3: Shape = Shape.Origin()
    print_float(area(s1))
    print_float(area(s2))
    print_float(area(s3))
    print_int(handle(classify(5)))
    print_int(handle(classify(-3)))
    print_int(opt(maybe(4)))
    print_int(opt(maybe(5)))
    return handle(classify(7)) + opt(maybe(6))
"""


def enum_result_python_reference() -> dict:
    def area(shape: tuple[str, tuple]) -> float:
        tag, payload = shape
        if tag == "Circle":
            r = payload[0]
            return 3.0 * r * r
        if tag == "Rect":
            w, h = payload
            return w * h
        if tag == "Origin":
            return 0.0
        raise AssertionError(tag)

    def classify(x: int):
        if x < 0:
            return ("Err", (-1.0 * float(x),))
        return ("Ok", (x * 2,))

    def maybe(x: int):
        if x % 2 == 0:
            return ("Some", (x * 3,))
        return ("Nothing", ())

    def handle(r) -> int:
        if r[0] == "Ok":
            return r[1][0]
        if r[0] == "Err":
            return -int(r[1][0])
        raise AssertionError(r)

    def opt(o) -> int:
        if o[0] == "Some":
            return o[1][0]
        if o[0] == "Nothing":
            return -1
        raise AssertionError(o)

    s1 = ("Circle", (2.0,))
    s2 = ("Rect", (3.0, 4.0))
    s3 = ("Origin", ())
    output = [
        "12.0",
        "12.0",
        "0.0",
        str(handle(classify(5))),
        str(handle(classify(-3))),
        str(opt(maybe(4))),
        str(opt(maybe(5))),
    ]
    return {"output": output, "value": handle(classify(7)) + opt(maybe(6))}


BOUNDARY_SOURCE = """\
def main() -> int:
    a: int = input_int()
    b: float = input_float()
    print_int(a + 2)
    print_float(b * 2.0)
    print_bool(a > 0)
    return a
"""


class CoreDataTests(unittest.TestCase):
    def test_record_value_semantics_nested_fields_three_way(self):
        ref = record_python_reference()
        interp = interp_run(RECORD_SOURCE)
        artifact, native = native_run(RECORD_SOURCE)
        self.assertEqual(interp.output, ref["output"])
        self.assertTrue(same_value(interp.value, ref["value"]), (interp.value, ref["value"]))
        self.assertEqual(native.exit_code, 0, native.stderr)
        self.assertEqual(native.output, ref["output"])
        self.assertTrue(same_value(native.value, ref["value"]), (native.value, ref["value"]))
        self.assertIn("core_fn_main", artifact.c_source)
        self.assertNotIn("Python.h", artifact.c_source)

    def test_record_invalid_declarations_and_type_errors_have_chinese_diagnostics(self):
        cases = [
            (
                "cycle",
                """\
class A:
    b: B


class B:
    a: A


def main() -> int:
    return 0
""",
                "core.type.record_cycle",
            ),
            (
                "list_field",
                """\
class Bad:
    xs: list[int]


def main() -> int:
    return 0
""",
                "core.type.record_field_type",
            ),
            (
                "list_of_records",
                """\
class Point:
    x: int
    y: int


def main() -> int:
    ps: list[Point] = []
    return 0
""",
                "core.type.list_element",
            ),
            (
                "record_arity",
                """\
class Point:
    x: int
    y: int


def main() -> int:
    p: Point = Point(1)
    return p.x
""",
                "core.type.record_arity",
            ),
            (
                "record_field_missing",
                """\
class Point:
    x: int
    y: int


def main() -> int:
    p: Point = Point(1, 2)
    return p.z
""",
                "core.type.record_field",
            ),
            (
                "record_field_assign_type",
                """\
class Point:
    x: int
    y: int


def main() -> int:
    p: Point = Point(1, 2)
    p.x = 1.5
    return p.x
""",
                "core.type.assign_type",
            ),
        ]
        from keel.corelang import check_source

        for name, source, expected in cases:
            with self.subTest(case=name):
                diagnostics = check_source(source)
                codes = [d.code for d in diagnostics]
                self.assertIn(expected, codes, diagnostics)
                for d in diagnostics:
                    self.assertTrue(d.reason)
                    self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in d.reason), d.reason)
                    self.assertTrue(d.hint)

    def test_plain_class_still_rejected_by_syntax_gate(self):
        source = "class A:\n    pass\n\ndef main() -> int:\n    return 0\n"
        self.assertIn("core.syntax.class", diag_codes(source))

    def test_enum_match_exhaustive_and_result_option_three_way(self):
        ref = enum_result_python_reference()
        interp = interp_run(ENUM_RESULT_SOURCE)
        artifact, native = native_run(ENUM_RESULT_SOURCE)
        self.assertEqual(interp.output, ref["output"])
        self.assertTrue(same_value(interp.value, ref["value"]), (interp.value, ref["value"]))
        self.assertEqual(native.exit_code, 0, native.stderr)
        self.assertEqual(native.output, ref["output"])
        self.assertTrue(same_value(native.value, ref["value"]), (native.value, ref["value"]))
        self.assertIn("core.runtime.invalid_tag", artifact.c_source)

    def test_match_and_result_option_invalid_programs_rejected(self):
        base = "class Shape:\n    class Circle:\n        radius: float\n    class Rect:\n        width: float\n\n\n"
        cases = [
            (
                "missing_branch",
                base
                + """\
def f(s: Shape) -> int:
    match s:
        case Shape.Circle(r):
            return 1
    return 0


def main() -> int:
    return f(Shape.Circle(1.0))
""",
                "core.type.match_exhaustive",
            ),
            (
                "duplicate_branch",
                base
                + """\
def f(s: Shape) -> int:
    match s:
        case Shape.Circle(r):
            return 1
        case Shape.Circle(r2):
            return 2
        case Shape.Rect(w, h):
            return 3


def main() -> int:
    return f(Shape.Circle(1.0))
""",
                "core.type.match_duplicate",
            ),
            (
                "unknown_variant",
                base
                + """\
def f(s: Shape) -> int:
    match s:
        case Shape.Tri(x):
            return 1
        case Shape.Circle(r):
            return 2
        case Shape.Rect(w, h):
            return 3


def main() -> int:
    return f(Shape.Circle(1.0))
""",
                "core.type.enum_variant",
            ),
            (
                "payload_arity",
                base
                + """\
def f(s: Shape) -> int:
    match s:
        case Shape.Circle(r, extra):
            return 1
        case Shape.Rect(w, h):
            return 3


def main() -> int:
    return f(Shape.Circle(1.0))
""",
                "core.type.match_pattern",
            ),
            (
                "match_subject_literal",
                "def main() -> int:\n    match 1:\n        case 1:\n            return 1\n    return 0\n",
                "core.syntax.match",
            ),
            (
                "untyped_ok",
                """\
def main() -> int:
    r = Ok(1)
    return 0
""",
                "core.type.untyped_result",
            ),
            (
                "untyped_nothing",
                """\
def main() -> int:
    o = Nothing()
    return 0
""",
                "core.type.untyped_option",
            ),
            (
                "result_missing_branch",
                """\
def f(r: Result[int, int]) -> int:
    match r:
        case Ok(v):
            return v
    return 0


def main() -> int:
    return f(Ok(1))
""",
                "core.type.match_exhaustive",
            ),
        ]
        from keel.corelang import check_source

        for name, source, expected in cases:
            with self.subTest(case=name):
                diagnostics = check_source(source)
                codes = [d.code for d in diagnostics]
                self.assertIn(expected, codes, diagnostics)

    def test_unknown_enum_tag_runtime_rejected_by_interpreter(self):
        from keel.corelang import CoreRuntimeError, build_ir, interpret

        from dataclasses import replace

        module = build_ir(ENUM_RESULT_SOURCE)
        changed = False
        for fn in module.functions.values():
            for block in fn.blocks:
                for idx, inst in enumerate(block.insts):
                    if inst.op == "variant_new" and inst.value == "Circle":
                        # IR instructions are immutable value objects; rebuild
                        # the corrupted instruction instead of mutating it.
                        block.insts[idx] = replace(inst, value="NoSuchVariant")
                        changed = True
                        break
                if changed:
                    break
            if changed:
                break
        self.assertTrue(changed)
        with self.assertRaises(CoreRuntimeError) as ctx:
            interpret(module)
        self.assertEqual(ctx.exception.code, "core.runtime.invalid_tag")

    def test_pure_function_cannot_call_io_extern(self):
        source = """\
def noisy(x: int) -> int:
    print_int(x)
    return x


def main() -> int:
    return noisy(1)
"""
        self.assertIn("core.effect.pure_function", diag_codes(source))

    def test_print_and_input_boundary_interpreter_and_native(self):
        interp = interp_run(BOUNDARY_SOURCE, stdin_text="41\n1.25\n")
        artifact, native = native_run(BOUNDARY_SOURCE, input_text="41\n1.25\n")
        expected_output = ["43", "2.5", "True"]
        self.assertEqual(interp.output, expected_output)
        self.assertEqual(interp.value, 41)
        self.assertEqual(native.exit_code, 0, native.stderr)
        self.assertEqual(native.output, expected_output)
        self.assertEqual(native.value, 41)
        self.assertIn("core_input_i", artifact.c_source)
        self.assertIn("core_input_f", artifact.c_source)

    def test_input_errors_are_deterministic_runtime_errors(self):
        from keel.corelang import CoreRuntimeError

        bad_inputs = [
            ("empty", ""),
            ("bad_int", "abc\n1.0\n"),
            ("overflow_int", "9223372036854775808\n1.0\n"),
            ("bad_float", "1\nabc\n"),
        ]
        for name, text in bad_inputs:
            with self.subTest(case=name):
                with self.assertRaises(CoreRuntimeError) as ctx:
                    interp_run(BOUNDARY_SOURCE, stdin_text=text)
                self.assertEqual(ctx.exception.code, "core.runtime.input_error")
                _artifact, native = native_run(BOUNDARY_SOURCE, input_text=text)
                self.assertNotEqual(native.exit_code, 0)
                self.assertEqual(native.error_code, "core.runtime.input_error", native.stderr)
                self.assertIn("core.runtime.input_error", native.stderr)

    def test_optimizer_keeps_extern_order_and_side_effects(self):
        from keel.corelang import build_ir, optimize_ir

        source = """\
def main() -> int:
    a: int = input_int()
    b: int = input_int()
    print_int(a * 10 + b)
    return 0
"""
        module = build_ir(source)
        optimized = optimize_ir(module)

        def extern_values(mod):
            out = []
            for block in mod.functions["main"].blocks:
                for inst in block.insts:
                    if inst.op == "extern":
                        out.append(inst.value)
            return out

        self.assertEqual(extern_values(module), ["input_int", "input_int", "print_int"])
        self.assertEqual(extern_values(optimized), extern_values(module))
        interp = interp_run(source, stdin_text="7\n5\n")
        self.assertEqual(interp.output, ["75"])
        artifact, native = native_run(source, input_text="7\n5\n")
        self.assertEqual(native.exit_code, 0, native.stderr)
        self.assertEqual(native.output, ["75"])
        self.assertEqual(native.value, 0)

    def test_runtime_error_codes_and_spec_document_are_synchronized(self):
        from keel.corelang import RUNTIME_ERROR_CODES

        spec = (Path(__file__).resolve().parents[1] / "docs" / "CORE1_SPEC.md").read_text(encoding="utf-8")
        self.assertIn("core.runtime.invalid_tag", RUNTIME_ERROR_CODES)
        self.assertIn("core.runtime.input_error", RUNTIME_ERROR_CODES)
        for code in RUNTIME_ERROR_CODES:
            self.assertIn(code, spec, f"CORE1_SPEC.md missing runtime code {code}")
        for needle in (
            "class Point",
            "class Shape",
            "Result[T, E]",
            "Option[T]",
            "print_int",
            "input_int",
            "match",
            "core.type.match_exhaustive",
            "core.type.record_cycle",
        ):
            self.assertIn(needle, spec, f"CORE1_SPEC.md missing {needle!r}")


@unittest.skipIf(shutil.which("clang") is None and shutil.which("cc") is None, "no C compiler for native benchmark")
class CoreDataPerformanceTests(unittest.TestCase):
    @perf_gate
    def test_record_enum_structured_benchmark_vs_clang_c(self):
        from keel.corelang import compile_core, find_c_compiler

        n = 6000000
        source = f"""\
class Row:
    key: int
    value: int
    active: bool


def score(r: Row) -> int:
    if r.active:
        return r.key * 3 + r.value
    return r.value - r.key


def main() -> int:
    total: int = 0
    for i in range({n}):
        r: Row = Row(i, i * 7 % 13, (i % 3) != 0)
        if r.key % 2 == 0:
            total = (total + score(r) + r.value) % 1000003
        else:
            total = (total + r.value - r.key) % 1000003
    return total
"""
        c_ref = f"""\
#include <stdint.h>
#include <stdio.h>
typedef struct {{ int64_t key; int64_t value; uint8_t active; }} Row;
static inline int64_t floor_mod(int64_t a, int64_t b) {{
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) r += b;
    return r;
}}
static inline int64_t score(Row r) {{
    if (r.active) return r.key * 3 + r.value;
    return r.value - r.key;
}}
int main(void) {{
    int64_t total = 0;
    for (int64_t i = 0; i < {n}; i++) {{
        Row r = {{ i, (i * 7) % 13, (uint8_t)((i % 3) != 0) }};
        if (r.key % 2 == 0) {{
            total = floor_mod(total + score(r) + r.value, 1000003);
        }} else {{
            total = floor_mod(total + r.value - r.key, 1000003);
        }}
    }}
    printf("%lld\\n", (long long)total);
    return 0;
}}
"""
        artifact = compile_core(source)
        workdir = Path(tempfile.mkdtemp(prefix="keel-m9-s6-bench-"))
        cc = find_c_compiler()
        ref_c = workdir / "ref.c"
        ref_exe = workdir / "ref"
        ref_c.write_text(c_ref, encoding="utf-8")
        subprocess.run([cc, "-std=c11", "-O3", str(ref_c), "-o", str(ref_exe)], check=True, capture_output=True, text=True)

        def run_value(cmd, env=None):
            full_env = os.environ.copy()
            if env:
                full_env.update(env)
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, env=full_env)
            return proc.returncode

        result_file = workdir / "result.txt"
        env = {"KEEL_CORE1_RESULT_FILE": str(result_file)}
        # Deterministic result check first (native result file + C reference stdout).
        proc = subprocess.run([ref_exe], capture_output=True, text=True, check=True)
        c_value = int(proc.stdout.strip())
        native_proc = subprocess.run([artifact.exe_path], capture_output=True, text=True, env={**os.environ, **env}, check=True)
        native_value = int(result_file.read_text().strip())
        self.assertEqual(native_value, c_value)
        self.assertEqual(native_proc.returncode, 0)

        def best_time(cmd, repeats=3, extra_env=None):
            import time

            full_env = os.environ.copy()
            if extra_env:
                full_env.update(extra_env)
            run_value(cmd, full_env)
            samples = []
            for _ in range(repeats):
                t0 = time.perf_counter()
                run_value(cmd, full_env)
                samples.append(time.perf_counter() - t0)
            return min(samples)

        c_time = best_time([str(ref_exe)])
        k_time = best_time([artifact.exe_path], extra_env=env)
        ratio = c_time / k_time
        self.assertGreaterEqual(
            ratio,
            0.85,
            f"record/enum benchmark ratio {ratio:.4f}x < 0.85x (C={c_time:.4f}s, Core-1={k_time:.4f}s, value={c_value})",
        )


if __name__ == "__main__":
    unittest.main()