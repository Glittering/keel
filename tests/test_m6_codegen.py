"""M6-S3 tests: typed IR -> native bytecode kernel (`bytecode_codegen.py`)."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from keel.bytecode_codegen import compile_ir, load_kernel
from keel.bytecode_ir import build_ir
from keel.bytecode_trace import trace_function


def sum_sq(xs):
    total = 0.0
    for x in xs:
        total += x * x
    return total


def count_pos(xs):
    n = 0
    for x in xs:
        if x > 0:
            n += 1
    return n


def while_count(n):
    i = 0
    s = 0.0
    while i < n:
        s += 1.5
        i += 1
    return s


def add_ints(xs):
    total = 0
    for x in xs:
        total += x
    return total


def divmod_loop(xs):
    total = 0
    for x in xs:
        total += x // 7 + x % 7
    return total


def fdiv_loop(xs):
    total = 0.0
    for x in xs:
        total += x // 1.5 + x % 1.5
    return total


def inv_sum(xs):
    total = 0.0
    for x in xs:
        total += 1.0 / x
    return total


def has_negative(xs):
    for x in xs:
        if x < 0:
            return True
    return False


def _make_kernel(testcase, fn, args):
    tmp = Path(tempfile.mkdtemp(prefix="keel-bc-codegen-"))
    testcase.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
    trace = trace_function(fn, args)
    ir = build_ir(fn, trace=trace)
    path = compile_ir(ir, tmp / "build")
    return load_kernel(path)


class BytecodeCodegenTests(unittest.TestCase):
    def assertMatches(self, kernel, fn, data):
        ok, value = kernel.call(data)
        self.assertTrue(ok, f"kernel unexpectedly deopted for {data!r}")
        expected = fn(data)
        if isinstance(expected, float) and math.isnan(expected):
            self.assertTrue(math.isnan(value))
        else:
            self.assertEqual(value, expected, f"mismatch for {data!r}")
        self.assertIs(type(value), type(expected))

    def test_sum_sq_kernel_matches_python(self):
        kernel = _make_kernel(self, sum_sq, ([1.0, 2.0, 3.0],))
        for data in ([], [1.0], [1.0, -2.5, 3.25], [0.0] * 10, [1e150, 1e150]):
            self.assertMatches(kernel, sum_sq, data)
        ok, value = kernel.call([float("nan"), 1.0])
        self.assertTrue(ok)
        self.assertTrue(math.isnan(value))

    def test_count_pos_kernel_with_branch(self):
        kernel = _make_kernel(self, count_pos, ([1, -2, 3],))
        for data in ([], [0], [1, 2, 3], [-1, -2], [5, 0, -5, 7], list(range(-20, 20))):
            self.assertMatches(kernel, count_pos, data)

    def test_while_count_kernel(self):
        kernel = _make_kernel(self, while_count, (4,))
        for n in (0, 1, 2, 7, 100):
            ok, value = kernel.call(n)
            self.assertTrue(ok)
            self.assertEqual(value, while_count(n))

    def test_tuple_container_is_supported_and_wrong_types_deopt(self):
        kernel = _make_kernel(self, sum_sq, ([1.0, 2.0],))
        ok, value = kernel.call((1.5, 2.5))
        self.assertTrue(ok)
        self.assertEqual(value, sum_sq((1.5, 2.5)))
        # wrong element type -> deopt, never a wrong answer
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)
        ok, _ = kernel.call("not a list")
        self.assertFalse(ok)
        ok, _ = kernel.call([1.0], [2.0])
        self.assertFalse(ok)

    def test_int_overflow_deopts(self):
        kernel = _make_kernel(self, add_ints, ([1, 2],))
        big = 2**62
        ok, value = kernel.call([1, 2, 3])
        self.assertTrue(ok)
        self.assertEqual(value, 6)
        ok, _ = kernel.call([big, big, big])
        self.assertFalse(ok)
        # Python fallback still produces the exact big integer
        self.assertEqual(add_ints([big, big, big]), 3 * big)

    def test_int_floordiv_and_mod_follow_python_semantics(self):
        kernel = _make_kernel(self, divmod_loop, ([-7, 7],))
        for data in ([-100, -7, -1, 0, 1, 7, 100], [2**40, -(2**40) - 1], []):
            self.assertMatches(kernel, divmod_loop, data)

    def test_float_floordiv_and_mod_follow_python_semantics(self):
        kernel = _make_kernel(self, fdiv_loop, ([1.0, -1.0, 2.5],))
        for data in ([], [1.0], [-1.0, 2.5, -2.5], [100.0, -100.0, 0.3]):
            self.assertMatches(kernel, fdiv_loop, data)

    def test_division_by_zero_deopts(self):
        kernel = _make_kernel(self, inv_sum, ([1.0, 2.0],))
        ok, value = kernel.call([1.0, 2.0, 4.0])
        self.assertTrue(ok)
        self.assertAlmostEqual(value, inv_sum([1.0, 2.0, 4.0]))
        ok, _ = kernel.call([1.0, 0.0])
        self.assertFalse(ok)
        with self.assertRaises(ZeroDivisionError):
            inv_sum([1.0, 0.0])

    def test_early_return_bool(self):
        kernel = _make_kernel(self, has_negative, ([1.0, -2.0],))
        for data in ([1.0, 2.0], [-1.0], [], [0.0, -0.5]):
            self.assertMatches(kernel, has_negative, data)

    def test_wrong_scalar_types_deopt(self):
        kernel = _make_kernel(self, while_count, (3,))
        for bad in (3.0, "3", True, None):
            ok, _ = kernel.call(bad)
            self.assertFalse(ok, f"unexpected ok for {bad!r}")

    def test_abi_is_self_describing(self):
        kernel = _make_kernel(self, sum_sq, ([1.0],))
        self.assertEqual(kernel.abi, "keel-bc-v1")


if __name__ == "__main__":
    unittest.main()