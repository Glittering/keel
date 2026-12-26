"""M9-S4: Core-1 C backend, native executable, differential and performance tests.

Written before implementation (red first):
- generate_c emits self-contained C11 with no Python C API;
- compile_core compiles real native executables with clang/cc -O3 -std=c11;
- run_native matches the reference interpreter bit-for-bit on values/output;
- deterministic Core-1 runtime errors map to the same error codes in C;
- three-way differential (interpreter / C / pure Python) has zero mismatches;
- compiler-missing / compile-failure errors are explicit Chinese errors with
  the C source path preserved for diagnosis;
- ASan/UBSan fixture runs clean (when the host compiler supports sanitizers);
- five Core-1 benchmarks meet vs-C >=0.85x and vs-CPython >=10x geometric gates.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import perf_gate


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


def reference_run(source: str) -> dict:
    from keel.corelang import CoreRuntimeError, build_ir, interpret

    try:
        result = interpret(build_ir(source))
    except CoreRuntimeError as exc:
        return {"value": None, "output": [], "error_code": exc.code}
    return {"value": result.value, "output": list(result.output), "error_code": None}


def python_run(source: str) -> dict:
    ns: dict = {}
    buf = io.StringIO()
    error_code = None
    value = None
    try:
        with contextlib.redirect_stdout(buf):
            exec(compile(source, "<core1-native-py-ref>", "exec"), ns, ns)
            value = ns["main"]()
    except ZeroDivisionError:
        error_code = "core.runtime.div_zero"
    except IndexError:
        error_code = "core.runtime.index_oob"
    except ValueError as exc:
        if "range() arg 3" in str(exc):
            error_code = "core.runtime.range_step_zero"
        else:
            raise
    return {
        "value": value,
        "output": buf.getvalue().splitlines(),
        "error_code": error_code,
    }


def native_run(source: str, **compile_kwargs) -> dict:
    from keel.corelang import compile_core, run_native

    artifact = compile_core(source, **compile_kwargs)
    res = run_native(artifact)
    return {
        "value": res.value,
        "output": list(res.output),
        "error_code": res.error_code,
        "exit_code": res.exit_code,
        "stderr": res.stderr,
        "artifact": artifact,
    }


def literal_list(values) -> str:
    return "[" + ", ".join(str(v) for v in values) + "]"


class CoreNativeCodegenTests(unittest.TestCase):
    def test_generate_c_is_self_contained_c11_without_python_c_api(self):
        from keel.corelang import CoreModule, build_ir, compile_core, generate_c, interpret, optimize_ir, run_native

        source = """\
def total(xs: list[float]) -> float:
    s: float = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> float:
    ys: list[float] = [1.0, 2.0, 3.5]
    print(len(ys))
    print(total(ys))
    return total(ys) * 2.0
"""
        c_source = generate_c(build_ir(source))
        self.assertIsInstance(c_source, str)
        self.assertIn("#include <stdint.h>", c_source)
        self.assertIn("int main(", c_source)
        self.assertNotIn("Python.h", c_source)
        self.assertNotIn("Py_", c_source)

        module = build_ir(source)
        optimized = optimize_ir(module)
        self.assertIsInstance(optimized, CoreModule)
        expected = interpret(module)
        artifact = compile_core(source)
        self.assertTrue(Path(artifact.c_path).is_file())
        self.assertTrue(Path(artifact.exe_path).is_file())
        self.assertEqual(artifact.c_source, generate_c(optimized))
        res = run_native(artifact)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.output, expected.output)
        self.assertTrue(same_value(res.value, expected.value), (res.value, expected.value))

    def test_scalars_arithmetic_conditions_and_print(self):
        source = """\
def main() -> int:
    a: int = 7
    b: int = -3
    q: int = a // b
    r: int = a % b
    f: float = float(a) / 2.0
    ok: bool = (q == -3) and (r == -2) and (f > 3.0)
    flag: bool = not ok or (a < b)
    if flag:
        x: int = 1
    elif a == 7:
        x: int = 2
    else:
        x: int = 3
    y: int = x if ok else 99
    print(a)
    print(q)
    print(r)
    print(f)
    print(ok)
    print(flag)
    return y * 100 + q * 10 + r
"""
        ref = reference_run(source)
        native = native_run(source)
        self.assertIsNone(ref["error_code"])
        self.assertIsNone(native["error_code"])
        self.assertEqual(native["exit_code"], 0, native["stderr"])
        self.assertEqual(native["output"], ref["output"])
        self.assertTrue(same_value(native["value"], ref["value"]), (native["value"], ref["value"]))

    def test_loops_break_continue_and_range_forms(self):
        source = """\
def main() -> int:
    total: int = 0
    for i in range(10):
        if i % 2 == 0:
            continue
        if i > 7:
            break
        total += i * 2
    j: int = 0
    while j < 4:
        j += 1
        if j == 2:
            continue
        total += j
    for k in range(5, 0, -2):
        total += k
    for m in range(1, 4):
        total += m
    return total
"""
        ref = reference_run(source)
        native = native_run(source)
        self.assertEqual(native["output"], ref["output"])
        self.assertEqual(native["error_code"], ref["error_code"])
        self.assertTrue(same_value(native["value"], ref["value"]), (native["value"], ref["value"]))

    def test_functions_recursion_and_list_mutation(self):
        source = """\
def fib(n: int) -> int:
    if n < 2:
        return n
    return fib(n - 1) + fib(n - 2)


def make(n: int) -> list[int]:
    out: list[int] = []
    i: int = 0
    while i < n:
        out = out
        i += 1
    return out


def fill_and_sum(seed: int) -> int:
    xs: list[int] = [seed, seed + 1, seed + 2]
    xs[1] = 10
    xs[-1] = xs[0] + xs[1]
    ys: list[float] = [0.5, 1.5]
    ys[0] = ys[1] * 2.0
    bs: list[bool] = [True, False]
    bs[1] = not bs[0]
    s: int = 0
    for i in range(len(xs)):
        s += xs[i]
    if ys[0] == 3.0 and bs[1]:
        s += 1
    return s


def main() -> int:
    empty: list[int] = make(0)
    print(len(empty))
    print(fib(10))
    print(fill_and_sum(3))
    return fib(15) + fill_and_sum(5)
"""
        ref = reference_run(source)
        native = native_run(source)
        self.assertIsNone(ref["error_code"], ref)
        self.assertIsNone(native["error_code"], native)
        self.assertEqual(native["exit_code"], 0, native["stderr"])
        self.assertEqual(native["output"], ref["output"])
        self.assertTrue(same_value(native["value"], ref["value"]), (native["value"], ref["value"]))

    def test_runtime_error_parity_interpreter_vs_native(self):
        cases = {
            "overflow": [
                "def main() -> int:\n    return 9223372036854775807 + 1\n",
                "def main() -> int:\n    return -9223372036854775808 - 1\n",
                "def main() -> int:\n    return 9223372036854775807 * 2\n",
                "def main() -> int:\n    return -(-9223372036854775808)\n",
                "def main() -> int:\n    return abs(-9223372036854775808)\n",
                "def main() -> int:\n    return -9223372036854775808 // -1\n",
            ],
            "div_zero": [
                "def main() -> int:\n    x: float = 1 / 0\n    return int(x)\n",
                "def main() -> int:\n    x: int = 1 // 0\n    return x\n",
                "def main() -> int:\n    x: int = 1 % 0\n    return x\n",
                "def main() -> int:\n    x: float = 1.0 / 0.0\n    return int(x)\n",
                "def main() -> int:\n    x: float = 1.0 / -0.0\n    return int(x)\n",
                "def main() -> int:\n    x: float = 1.0 // 0.0\n    return int(x)\n",
                "def main() -> int:\n    x: float = 1.0 % 0.0\n    return int(x)\n",
            ],
            "index_oob": [
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    return xs[2]\n",
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    return xs[-3]\n",
                "def main() -> int:\n    xs: list[int] = [1, 2]\n    xs[2] = 5\n    return 0\n",
            ],
            "range_step_zero": [
                "def main() -> int:\n    s: int = 0\n    for i in range(0, 5, 0):\n        s += i\n    return s\n",
            ],
            "invalid_cast": [
                "def main() -> int:\n    x: int = int(1e30)\n    return x\n",
            ],
        }
        for expected_code, sources in cases.items():
            full_code = f"core.runtime.{expected_code}"
            for idx, source in enumerate(sources):
                with self.subTest(code=full_code, idx=idx):
                    ref = reference_run(source)
                    self.assertEqual(ref["error_code"], full_code)
                    native = native_run(source)
                    self.assertNotEqual(native["exit_code"], 0)
                    self.assertEqual(native["error_code"], full_code, native["stderr"])
                    self.assertIn(full_code, native["stderr"])

        normal = "def main() -> int:\n    return -9223372036854775808 % -1\n"
        ref = reference_run(normal)
        native = native_run(normal)
        self.assertEqual(native["error_code"], None)
        self.assertTrue(same_value(native["value"], ref["value"]), (native["value"], ref["value"]))

    def test_three_way_differential_interpreter_native_and_python(self):
        corpus = {
            "int_loop": """\
def main() -> int:
    s: int = 0
    for i in range(1, 30):
        if i % 3 == 0:
            s += i * 2
        else:
            s -= i
    return s
""",
            "float_edges": """\
def main() -> int:
    a: float = 1.0
    b: float = 0.1
    c: float = a / b
    big: float = 1e308 * 10.0
    nan_v: float = big - big
    neg_zero: float = -0.0
    print(c)
    print(1.0)
    print(1e16)
    print(0.1 + 0.2)
    print(neg_zero)
    print(big)
    print(nan_v)
    checks: int = 0
    if neg_zero == 0.0:
        checks += 1
    if not (nan_v == nan_v):
        checks += 1
    if nan_v != nan_v:
        checks += 1
    if bool(nan_v):
        checks += 1
    if abs(nan_v) != abs(nan_v):
        checks += 1
    return checks
""",
            "bool_logic": """\
def main() -> int:
    a: bool = True
    b: bool = False
    c: bool = (a and not b) or (b and a)
    d: bool = c if a else b
    if d and (int(a) == 1):
        return 7
    return 3
""",
            "arrays": """\
def main() -> int:
    xs: list[int] = [5, -2, 9, 4]
    bs: list[bool] = [False, True, False]
    fs: list[float] = [1.5, -2.0]
    xs[1] = xs[-1] * 2
    bs[0] = not bs[2]
    fs[1] = fs[0] / 4.0
    total: int = 0
    for i in range(len(xs)):
        total += xs[i]
    if bs[0] and not bs[1]:
        total += 100
    if fs[1] == 0.375:
        total += 1000
    return total
""",
            "recursion": """\
def fact(n: int) -> int:
    if n <= 1:
        return 1
    return n * fact(n - 1)


def main() -> int:
    return fact(12)
""",
            "div_zero": "def main() -> int:\n    x: float = 7.0 / 0.0\n    return int(x)\n",
            "index_oob": "def main() -> int:\n    xs: list[int] = [1]\n    return xs[2]\n",
            "range_step_zero": "def main() -> int:\n    s: int = 0\n    for i in range(3, 9, 0):\n        s += i\n    return s\n",
        }
        for name, source in corpus.items():
            with self.subTest(case=name):
                ref = reference_run(source)
                py = python_run(source)
                native = native_run(source)
                self.assertEqual(ref["error_code"], py["error_code"], (ref, py))
                self.assertEqual(native["error_code"], ref["error_code"], (native, ref))
                self.assertEqual(native["output"], ref["output"], (native, ref))
                self.assertEqual(py["output"], ref["output"], (py, ref))
                if ref["error_code"] is None:
                    self.assertEqual(native["exit_code"], 0, native["stderr"])
                    self.assertTrue(same_value(native["value"], ref["value"]), (name, native["value"], ref["value"]))
                    self.assertTrue(same_value(py["value"], ref["value"]), (name, py["value"], ref["value"]))
                else:
                    self.assertNotEqual(native["exit_code"], 0)

    def test_compiler_unavailable_and_compile_failure_are_explicit(self):
        from keel.corelang import NativeCompileError, compile_core

        source = "def main() -> int:\n    return 42\n"
        with self.assertRaises(NativeCompileError) as ctx:
            compile_core(source, cc="definitely-not-a-real-keel-compiler-xyz")
        err = ctx.exception
        self.assertIn("C 编译器", err.message)
        self.assertTrue(Path(err.c_path).is_file())
        self.assertIn("core_fn_main", Path(err.c_path).read_text(encoding="utf-8"))

        with self.assertRaises(NativeCompileError) as ctx2:
            compile_core(source, cc="false")
        err2 = ctx2.exception
        self.assertIn("编译失败", err2.message)
        self.assertTrue(Path(err2.c_path).is_file())
        self.assertFalse(Path(err2.c_path).read_text(encoding="utf-8").strip() == "")

    def test_asan_ubsan_fixture_runs_clean(self):
        from keel.corelang import NativeCompileError, compile_core, run_native

        source = """\
def fact(n: int) -> int:
    if n <= 1:
        return 1
    return n * fact(n - 1)


def main() -> int:
    xs: list[int] = [1, 2, 3, 4, 5]
    total: int = 0
    for i in range(len(xs)):
        xs[i] = xs[i] * 2
        total += xs[-1 - i]
    print(total)
    return total + fact(6)
"""
        try:
            artifact = compile_core(source, sanitize=True)
        except NativeCompileError as exc:
            if "sanitiz" in (exc.stderr or "").lower() or "no such file" in (exc.stderr or "").lower():
                self.skipTest(f"host compiler does not support ASan/UBSan: {exc.stderr}")
            raise
        res = run_native(artifact)
        self.assertEqual(res.exit_code, 0, res.stderr)
        self.assertEqual(res.output, ["21"])
        self.assertEqual(res.value, 741)
        combined = res.stderr.lower()
        self.assertNotIn("addresssanitizer", combined)
        self.assertNotIn("undefinedbehaviorsanitizer", combined)
        self.assertNotIn("runtime error:", combined)

        bad = "def main() -> int:\n    x: int = 1 // 0\n    return x\n"
        bad_artifact = compile_core(bad, sanitize=True)
        bad_res = run_native(bad_artifact)
        self.assertNotEqual(bad_res.exit_code, 0)
        self.assertEqual(bad_res.error_code, "core.runtime.div_zero")
        combined_bad = bad_res.stderr.lower()
        self.assertNotIn("addresssanitizer", combined_bad)
        self.assertNotIn("runtime error:", combined_bad)


class CoreNativeRangeAnalysisTests(unittest.TestCase):
    def _filter_accumulator_add_flags(self, source: str) -> tuple[object, dict]:
        from keel.corelang import build_ir, optimize_ir
        from keel.corelang.ir_range import analyze_safety

        module = optimize_ir(build_ir(source))
        flags = analyze_safety(module)
        fn = module.functions["main"]
        defs = {inst.dst: inst for block in fn.blocks for inst in block.insts if inst.dst is not None}
        adds = []
        for block in fn.blocks:
            for inst in block.insts:
                if inst.op != "copy" or len(inst.args) != 1:
                    continue
                src = defs.get(inst.args[0])
                if src is None or src.op != "binop" or src.value != "add":
                    continue
                if inst.dst not in src.args:
                    continue
                # The filter accumulator adds an indexed element: a[i].
                if any(defs.get(arg) is not None and defs[arg].op == "index" for arg in src.args):
                    adds.append(src)
        return module, flags, adds

    def test_range_analysis_proves_bounded_filter_accumulator_overflow_safe(self):
        values = literal_list([(i * 53 + 7) % 101 - 50 for i in range(64)])
        source = f"""\
def main() -> int:
    a: list[int] = {values}
    s: int = 0
    for rep in range(30):
        for i in range(len(a)):
            if a[i] % 3 == 0:
                s += a[i]
    return s
"""
        module, flags, adds = self._filter_accumulator_add_flags(source)
        self.assertTrue(adds, "expected to locate the filter accumulator add")
        for add in adds:
            self.assertIn("no_overflow", flags.get(id(add), set()), f"unproven accumulator add: {add}")

    def test_checked_add_remains_when_bounded_loop_can_still_overflow(self):
        values = literal_list([9223372036854775807] * 2)
        source = f"""\
def main() -> int:
    a: list[int] = {values}
    s: int = 0
    for i in range(2):
        s += a[i]
    return s
"""
        module, flags, adds = self._filter_accumulator_add_flags(source)
        self.assertTrue(adds)
        for add in adds:
            self.assertNotIn("no_overflow", flags.get(id(add), set()))
        res = native_run(source)
        self.assertNotEqual(res["exit_code"], 0)
        self.assertEqual(res["error_code"], "core.runtime.overflow")


@unittest.skipIf(shutil.which("clang") is None and shutil.which("cc") is None, "no C compiler for native benchmark")
class CoreNativePerformanceTests(unittest.TestCase):
    @perf_gate
    def test_five_core1_benchmarks_vs_clang_c_and_cpython(self):
        from keel.corelang import compile_core, find_c_compiler

        data1024 = literal_list([(i * 37 + 11) % 97 for i in range(1024)])
        data2048 = literal_list([(i * 53 + 7) % 101 - 50 for i in range(2048)])
        cases = [
            (
                "arithmetic_loop",
                """\
def main() -> int:
    s: int = 0
    for i in range(8000000):
        s = (s + i * 3) % 1000003
    return s
""",
                """\
#include <stdint.h>
#include <stdio.h>
int main(void) {
    int64_t s = 0;
    for (int64_t i = 0; i < 8000000; i++) {
        s = (s + i * 3) % 1000003;
    }
    printf("%lld\\n", (long long)s);
    return 0;
}
""",
            ),
            (
                "array_reduction",
                f"""\
def main() -> int:
    a: list[int] = {data1024}
    s: int = 0
    k: int = 0
    while k < 6000:
        for i in range(len(a)):
            s = (s + a[i]) % 1000003
        k += 1
    return s
""",
                """\
#include <stdint.h>
#include <stdio.h>
static const int64_t a[1024] = { %s };
int main(void) {
    int64_t s = 0;
    for (int64_t k = 0; k < 6000; k++) {
        for (int64_t i = 0; i < 1024; i++) {
            s = (s + a[i]) %% 1000003;
        }
    }
    printf("%%%%lld\\n", (long long)s);
    return 0;
}
"""
                % ", ".join(str(v) for v in [(i * 37 + 11) % 97 for i in range(1024)]),
            ),
            (
                "matrix_2d",
                f"""\
def main() -> int:
    size: int = 32
    m: list[int] = {literal_list([0] * 1024)}
    for i in range(size):
        for j in range(size):
            m[i * size + j] = (i * 32 + j) % 13
    s: int = 0
    for rep in range(6000):
        for i in range(size):
            for j in range(size):
                s = (s + m[i * size + j] * (j + 1)) % 1000003
    return s
""",
                """\
#include <stdint.h>
#include <stdio.h>
int main(void) {
    int64_t m[1024] = {0};
    for (int64_t i = 0; i < 32; i++) {
        for (int64_t j = 0; j < 32; j++) {
            m[i * 32 + j] = (i * 32 + j) % 13;
        }
    }
    int64_t s = 0;
    for (int64_t rep = 0; rep < 6000; rep++) {
        for (int64_t i = 0; i < 32; i++) {
            for (int64_t j = 0; j < 32; j++) {
                s = (s + m[i * 32 + j] * (j + 1)) % 1000003;
            }
        }
    }
    printf("%lld\\n", (long long)s);
    return 0;
}
""",
            ),
            (
                "filter_aggregate",
                f"""\
def main() -> int:
    a: list[int] = {data2048}
    s: int = 0
    for rep in range(3000):
        for i in range(len(a)):
            if a[i] % 3 == 0:
                s += a[i]
    return s
""",
                """\
#include <stdint.h>
#include <stdio.h>
static const int64_t a[2048] = { %s };
int main(void) {
    int64_t s = 0;
    for (int64_t rep = 0; rep < 3000; rep++) {
        for (int64_t i = 0; i < 2048; i++) {
            if (a[i] %% 3 == 0) {
                s += a[i];
            }
        }
    }
    printf("%%lld\\n", (long long)s);
    return 0;
}
"""
                % ", ".join(str(v) for v in [(i * 53 + 7) % 101 - 50 for i in range(2048)]),
            ),
            (
                "recursive_function",
                """\
def rec(n: int, acc: int) -> int:
    if n <= 0:
        return acc
    s: int = 0
    for i in range(8000):
        s = (s + n + i) % 1000003
    return rec(n - 1, acc + s)


def main() -> int:
    return rec(500, 0)
""",
                """\
#include <stdint.h>
#include <stdio.h>
static int64_t rec(int64_t n, int64_t acc) {
    if (n <= 0) {
        return acc;
    }
    int64_t s = 0;
    for (int64_t i = 0; i < 8000; i++) {
        s = (s + n + i) % 1000003;
    }
    return rec(n - 1, acc + s);
}
int main(void) {
    printf("%lld\\n", (long long)rec(500, 0));
    return 0;
}
""",
            ),
        ]

        cc = find_c_compiler()
        workdir = tempfile.mkdtemp(prefix="keel-m9-s4-bench-")
        noop_c = Path(workdir) / "noop.c"
        noop_exe = Path(workdir) / "noop"
        noop_c.write_text("int main(void){return 0;}\n", encoding="utf-8")
        subprocess.run([cc, "-std=c11", "-O3", str(noop_c), "-o", str(noop_exe)], check=True, capture_output=True, text=True)

        def time_cmd(cmd, repeats=3, warmup=1, env=None):
            full_env = os.environ.copy()
            if env:
                full_env.update(env)
            for _ in range(warmup):
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, env=full_env)
            times = []
            for _ in range(repeats):
                import time

                w0 = time.perf_counter()
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, env=full_env)
                times.append(time.perf_counter() - w0)
            return statistics.median(times)

        c_startup = time_cmd([str(noop_exe)], repeats=5)
        py_startup = time_cmd([sys.executable, "-c", "pass"], repeats=5)

        raw = {"cc": cc, "c_startup_s": c_startup, "python_startup_s": py_startup, "cases": []}
        ratios_c = []
        ratios_py = []
        for name, core_src, c_ref in cases:
            artifact = compile_core(core_src)
            ref_c = Path(workdir) / f"{name}_ref.c"
            ref_exe = Path(workdir) / f"{name}_ref"
            ref_c.write_text(c_ref, encoding="utf-8")
            subprocess.run(
                [cc, "-std=c11", "-O3", "-ffp-contract=off", str(ref_c), "-o", str(ref_exe), "-lm"],
                check=True,
                capture_output=True,
                text=True,
            )
            native_wall = time_cmd([str(artifact.exe_path)])
            ref_wall = time_cmd([str(ref_exe)])
            py_wall = time_cmd([sys.executable, "-c", core_src + "\nmain()\n"])
            native_compute = max(native_wall - c_startup, 1e-6)
            ref_compute = max(ref_wall - c_startup, 1e-6)
            py_compute = max(py_wall - py_startup, 1e-6)
            ratio_c = ref_compute / native_compute
            ratio_py = py_compute / native_compute
            ratios_c.append(ratio_c)
            ratios_py.append(ratio_py)
            raw["cases"].append(
                {
                    "name": name,
                    "native_wall_s": native_wall,
                    "ref_c_wall_s": ref_wall,
                    "python_wall_s": py_wall,
                    "native_compute_s": native_compute,
                    "ref_c_compute_s": ref_compute,
                    "python_compute_s": py_compute,
                    "speedup_vs_c": ratio_c,
                    "speedup_vs_python": ratio_py,
                }
            )
        geo_c = math.exp(sum(math.log(r) for r in ratios_c) / len(ratios_c))
        geo_py = math.exp(sum(math.log(r) for r in ratios_py) / len(ratios_py))
        raw["geomean_vs_c"] = geo_c
        raw["geomean_vs_python"] = geo_py
        out_path = Path("/tmp/keel_m9_s4_bench.json")
        out_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertGreaterEqual(geo_c, 0.85, json.dumps(raw, ensure_ascii=False))
        self.assertGreaterEqual(geo_py, 10.0, json.dumps(raw, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
