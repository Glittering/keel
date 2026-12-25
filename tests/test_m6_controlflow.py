"""M6-S5 tests: control-flow expansion (while/break/continue/if-else/range/len/
indexing/enumerate/multi-return/tuple-return/nested loops) in IR + codegen.

Every function gets differential checks (including empty/tuple/edge inputs) and
at least one guard-failure check; every function's compiled kernel must also
beat CPython by >= 1.2x on a realistically sized input.
"""

from __future__ import annotations

import math
import statistics
import tempfile
import time
import unittest
from pathlib import Path

from keel.bytecode_codegen import compile_ir, load_kernel
from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function
from tests.helpers import CI_SHARED_RUNNER


def while_count(n):
    i = 0
    s = 0
    while i < n:
        s += i
        i += 1
    return s


def break_continue(xs):
    s = 0.0
    for x in xs:
        if x < 0.0:
            continue
        if x > 100.0:
            break
        s += x
    t = 1.0
    return s + t


def if_else(xs):
    pos = 0
    neg = 0
    for x in xs:
        if x >= 0.0:
            pos += 1
        else:
            neg += 1
    return pos - neg


def min_max_span(xs):
    lo = xs[0]
    hi = xs[0]
    for x in xs:
        if x < lo:
            lo = x
        if x > hi:
            hi = x
    return hi - lo


def index_loop(xs):
    s = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def while_index(xs):
    i = 0
    s = 0.0
    n = len(xs)
    while i < n:
        s += xs[i]
        i += 1
    return s


def range_sum(n):
    s = 0
    for i in range(n):
        s += i
    return s


def enum_weighted(xs):
    s = 0.0
    for i, x in enumerate(xs):
        s += x * i
    return s


def find_negative(xs):
    for x in xs:
        if x < 0.0:
            return -1.0
    return 0.0


def sum_and_prod(xs):
    s = 0.0
    p = 1.0
    for x in xs:
        s += x
        p *= x
    return s, p


def nested_sum(xs, ys):
    s = 0.0
    for x in xs:
        for y in ys:
            s += x * y
    return s


def with_bad_call(x):
    return abs(x)


def _ir(fn, *args):
    trace = trace_function(fn, args)
    return build_ir(fn, trace=trace)


def _make_kernel(testcase, fn, args):
    tmp = Path(tempfile.mkdtemp(prefix="keel-bc-s5-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    trace = trace_function(fn, args)
    ir = build_ir(fn, trace=trace)
    path = compile_ir(ir, tmp / "build")
    return load_kernel(path)


class ControlFlowIRTests(unittest.TestCase):
    def test_while_and_break_continue_ir(self):
        ir = _ir(while_count, 10)
        self.assertEqual(ir["schema"], "keel.m6.ir.v1")
        self.assertTrue(any(b["term"]["op"] == "branch" for b in ir["blocks"]))
        self.assertTrue(any(b["term"]["op"] == "jump" for b in ir["blocks"]))

        ir2 = _ir(break_continue, [1.0, -2.0, 3.0])
        self.assertTrue(any(b["term"]["op"] == "branch" for b in ir2["blocks"]))
        # continue jumps back to the for-loop header, break leaves the loop
        self.assertTrue(any(b["term"]["op"] == "iter_next" for b in ir2["blocks"]))

    def test_if_else_and_min_max_subscr_ir(self):
        _ir(if_else, [1.0, -2.0])
        ir = _ir(min_max_span, [3.0, -1.0, 5.0])
        subscrs = [
            ins
            for b in ir["blocks"]
            for ins in b["instrs"]
            if ins["op"] == "subscr"
        ]
        self.assertTrue(subscrs)
        self.assertTrue(all(ins["elem"] == "float" for ins in subscrs))
        self.assertEqual(ir.get("container_elem", {}).get("xs"), "float")

    def test_range_len_and_index_loop_ir(self):
        ir = _ir(index_loop, [1.0, 2.0, 3.0])
        ops = [ins["op"] for b in ir["blocks"] for ins in b["instrs"]]
        self.assertIn("len", ops)
        self.assertIn("range_init", ops)
        self.assertIn("subscr", ops)
        terms = {b["term"]["op"] for b in ir["blocks"]}
        self.assertIn("range_next", terms)

        ir2 = _ir(while_index, [1.0, 2.0, 3.0])
        ops2 = [ins["op"] for b in ir2["blocks"] for ins in b["instrs"]]
        self.assertIn("len", ops2)
        self.assertIn("subscr", ops2)

        ir3 = _ir(range_sum, 100)
        ops3 = [ins["op"] for b in ir3["blocks"] for ins in b["instrs"]]
        self.assertIn("range_init", ops3)

    def test_enumerate_ir(self):
        ir = _ir(enum_weighted, [1.0, 2.0, 3.0])
        ops = [ins["op"] for b in ir["blocks"] for ins in b["instrs"]]
        self.assertIn("enum_init", ops)
        terms = {b["term"]["op"] for b in ir["blocks"]}
        self.assertIn("enum_next", terms)

    def test_multi_return_and_tuple_return_ir(self):
        ir = _ir(find_negative, [1.0, -2.0])
        returns = [b["term"] for b in ir["blocks"] if b["term"]["op"] == "return"]
        self.assertGreaterEqual(len(returns), 2)

        ir2 = _ir(sum_and_prod, [1.0, 2.0])
        returns2 = [b["term"] for b in ir2["blocks"] if b["term"]["op"] == "return"]
        self.assertEqual(len(returns2), 1)
        self.assertIn("values", returns2[0])
        self.assertEqual(returns2[0].get("types"), ["float", "float"])

    def test_nested_loops_ir(self):
        ir = _ir(nested_sum, [1.0, 2.0], [3.0, 4.0])
        iter_next = [b["term"] for b in ir["blocks"] if b["term"]["op"] == "iter_next"]
        self.assertGreaterEqual(len(iter_next), 2)

    def test_non_whitelisted_call_still_rejected(self):
        with self.assertRaises(NotCompilable) as ctx:
            _ir(with_bad_call, 3)
        self.assertIn("CALL", str(ctx.exception))


class ControlFlowCodegenTests(unittest.TestCase):
    def assertSameOutput(self, expected, actual):
        if isinstance(expected, tuple):
            self.assertIsInstance(actual, tuple)
            self.assertEqual(len(expected), len(actual))
            for left, right in zip(expected, actual):
                self.assertSameOutput(left, right)
            return
        if isinstance(expected, float) and math.isnan(expected):
            self.assertTrue(isinstance(actual, float) and math.isnan(actual))
            return
        self.assertIs(type(actual), type(expected), f"{actual!r} vs {expected!r}")
        self.assertEqual(actual, expected)

    def assertMatches(self, kernel, fn, *args):
        ok, value = kernel.call(*args)
        self.assertTrue(ok, f"kernel unexpectedly deopted for {args!r}")
        self.assertSameOutput(fn(*args), value)

    def assertBench(self, fn, *args, min_speedup=1.2):
        kernel = _make_kernel(self, fn, args)
        ok, _ = kernel.call(*args)
        self.assertTrue(ok, "kernel rejected the benchmark input")
        fn(*args)
        kernel.call(*args)
        py_times = []
        k_times = []
        for rep in range(5):
            if rep % 2 == 0:
                start = time.perf_counter()
                fn(*args)
                py_times.append((time.perf_counter() - start) * 1000.0)
                start = time.perf_counter()
                kernel.call(*args)
                k_times.append((time.perf_counter() - start) * 1000.0)
            else:
                start = time.perf_counter()
                kernel.call(*args)
                k_times.append((time.perf_counter() - start) * 1000.0)
                start = time.perf_counter()
                fn(*args)
                py_times.append((time.perf_counter() - start) * 1000.0)
        py_med = statistics.median(py_times)
        k_med = statistics.median(k_times)
        speedup = py_med / k_med if k_med > 0 else 0.0
        if not CI_SHARED_RUNNER:
            self.assertGreaterEqual(
                speedup,
                min_speedup,
                f"{fn.__name__}: speedup {speedup:.2f}x < {min_speedup}x "
                f"(python {py_med:.3f}ms, kernel {k_med:.3f}ms)",
            )
        return kernel

    def test_while_count(self):
        kernel = self.assertBench(while_count, 200000)
        self.assertEqual(kernel.abi, "keel-bc-v1")
        for n in (0, 1, 2, 7, 5000):
            self.assertMatches(kernel, while_count, n)
        for bad in (3.5, "3", True, None):
            ok, _ = kernel.call(bad)
            self.assertFalse(ok)

    def test_break_continue(self):
        kernel = self.assertBench(break_continue, [1.0, -2.0, 3.0, 5.0] * 25000)
        for data in (
            [],
            [5.0],
            [-1.0, -2.5],
            [1.0, -2.0, 3.0, 101.0, 5.0],
            [100.0, 100.5, 2.0],
            [float("nan"), 1.0, 2.0],
        ):
            self.assertMatches(kernel, break_continue, data)
        self.assertMatches(kernel, break_continue, (1.0, -2.0, 200.0, 3.0))
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)
        ok, _ = kernel.call("abcdef")
        self.assertFalse(ok)

    def test_if_else(self):
        kernel = self.assertBench(if_else, [float(i % 7 - 3) for i in range(100000)])
        for data in ([], [0.0], [-1.0], [1.0], [-2.0, 0.0, 3.5, -0.1], [0.0] * 50):
            self.assertMatches(kernel, if_else, data)
        ok, _ = kernel.call([1.0, True])
        self.assertFalse(ok)

    def test_min_max_span(self):
        kernel = self.assertBench(min_max_span, [float(i % 97) for i in range(100000)])
        for data in ([1.0], [3.0, -1.0, 5.0, 5.0], [-5.0, -2.0], [0.0, 0.0], [1e150, -1e150]):
            self.assertMatches(kernel, min_max_span, data)
        self.assertMatches(kernel, min_max_span, (4.0, 2.0, 9.0))
        # empty list must fall back so Python raises IndexError
        ok, _ = kernel.call([])
        self.assertFalse(ok)
        with self.assertRaises(IndexError):
            min_max_span([])
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)

    def test_index_loop_and_while_index(self):
        data = [float(i) * 0.25 for i in range(100000)]
        kernel = self.assertBench(index_loop, data)
        for case in ([], [1.0], [1.0, -2.5, 3.25], [0.0] * 10, tuple(data[:100])):
            self.assertMatches(kernel, index_loop, case)
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)

        kernel2 = self.assertBench(while_index, data)
        for case in ([], [1.0], [1.0, -2.5, 3.25], tuple(data[:100])):
            self.assertMatches(kernel2, while_index, case)
        ok, _ = kernel2.call([1.0, 2])
        self.assertFalse(ok)

    def test_range_sum(self):
        kernel = self.assertBench(range_sum, 200000)
        for n in (0, 1, 2, -5, 10, 1000):
            self.assertMatches(kernel, range_sum, n)
        for bad in (3.0, "3", True, None):
            ok, _ = kernel.call(bad)
            self.assertFalse(ok)

    def test_enumerate(self):
        kernel = self.assertBench(enum_weighted, [float(i % 13) for i in range(100000)])
        for data in ([], [5.0], [1.0, 2.0, 3.0], (2.5, -1.5), [0.0] * 20):
            self.assertMatches(kernel, enum_weighted, data)
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)

    def test_multi_return(self):
        kernel = self.assertBench(find_negative, [float(i) for i in range(100000)])
        for data in ([], [0.0], [1.0, 2.0], [1.0, -0.5, 3.0], (5.0, -1.0)):
            self.assertMatches(kernel, find_negative, data)
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)
        ok, _ = kernel.call([-1.0])
        self.assertTrue(ok)
        self.assertEqual(kernel.call([-1.0]), (True, -1.0))

    def test_tuple_return(self):
        kernel = self.assertBench(sum_and_prod, [float(i % 11) * 0.5 for i in range(100000)])
        self.assertEqual(kernel.abi, "keel-bc-v2")
        for data in ([], [2.0], [1.0, 2.0, 3.0], [-1.5, 2.5], (0.5, 4.0)):
            self.assertMatches(kernel, sum_and_prod, data)
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)
        # mixed tuple element types still match Python
        self.assertMatches(kernel, sum_and_prod, [0.5, -2.0])
        ok, value = kernel.call([0.5, -2.0])
        self.assertTrue(ok)
        self.assertIsInstance(value, tuple)

    def test_nested_loops(self):
        xs = [float(i) * 0.1 for i in range(100)]
        ys = [float(i) * 0.2 for i in range(1000)]
        kernel = self.assertBench(nested_sum, xs, ys)
        for xs2, ys2 in (
            ([], [1.0]),
            ([1.0], []),
            ([1.5], [2.0, -1.0]),
            ([1.0, -2.0], [0.5, 3.0, 4.0]),
            (tuple(xs[:10]), tuple(ys[:50])),
        ):
            self.assertMatches(kernel, nested_sum, xs2, ys2)
        ok, _ = kernel.call([1.0, 2], [1.0, 2.0])
        self.assertFalse(ok)
        ok, _ = kernel.call("ab", [1.0])
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()