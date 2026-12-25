"""M6-S8 tests: vectorization, loop fusion and multi-core reductions.

The suite is written before the implementation:

* `VectorAnalysisTests` asserts the vector-loop analyzer recognizes the
  canonical reduction loops (sum/dot/max/min/conditional count, list[dict] and
  list[tuple] records), rejects unsupported shapes and fuses adjacent loops;
* `VectorCodegenTests` checks generated C contains SIMD/thread-pool/aligned
  `restrict` structures, small inputs stay bit-exact, large inputs stay within
  the documented float-reduction tolerance, numeric caches rebuild on list
  mutation and bad element types safely deopt;
* `VectorParallelTests` covers thread-creation failure / parallel-disabled
  fallback, record mutation, NaN/signed-zero semantics and random differential;
* `VectorBenchmarkTests` benchmarks dot/sum/max/conditional-count against a
  `clang -O3` single-thread C reference (single-thread geomean >= 1.0x,
  multi-core geomean >= 2.0x).
"""

from __future__ import annotations
from tests.helpers import perf_gate

import ctypes
import math
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from keel import bytecode_passes
from keel.bytecode_codegen import compile_ir, generate_c, load_kernel
from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function


def sum_values(xs):
    s = 0.0
    for x in xs:
        s += x
    return s


def sum_squares(xs):
    s = 0.0
    for x in xs:
        s += x * x
    return s


def dot_values(a, b):
    s = 0.0
    for i in range(len(a)):
        s += a[i] * b[i]
    return s


def max_value(xs):
    m = xs[0]
    for x in xs:
        if x > m:
            m = x
    return m


def min_value(xs):
    m = xs[0]
    for x in xs:
        if x < m:
            m = x
    return m


def count_positive(xs):
    n = 0
    for x in xs:
        if x > 0.0:
            n += 1
    return n


def total_price(rows):
    total = 0.0
    for r in rows:
        total += r["price"] * r["qty"]
    return total


def weighted_pairs(pairs):
    s = 0.0
    for price, qty in pairs:
        s += price * qty
    return s


def sum_and_squares(xs):
    s = 0.0
    q = 0.0
    for x in xs:
        s += x
    for x in xs:
        q += x * x
    return s, q


def sum_and_prod(xs):
    s = 0.0
    p = 1.0
    for x in xs:
        s += x
        p *= x
    return s, p


def _ir(fn, *args):
    return build_ir(fn, trace=trace_function(fn, args))


def _make_kernel(case, fn, *sample_args, vectorize=True, parallel=True):
    tmp = Path(tempfile.mkdtemp(prefix="keel-m6-vector-"))
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    trace = trace_function(fn, sample_args)
    ir = build_ir(fn, trace=trace)
    path = compile_ir(
        ir,
        tmp / "build",
        vectorize=vectorize,
        parallel=parallel,
    )
    return load_kernel(path), (tmp / "build" / "bytecode_kernel.c").read_text(
        encoding="utf-8"
    )


class VectorAnalysisTests(unittest.TestCase):
    def _analysis(self, fn, args):
        ir = bytecode_passes.optimize_ir(_ir(fn, *args))
        return bytecode_passes.analyze_vector_loops(ir)

    def test_analyzer_recognizes_sum_count_max_dot_record_and_fusion(self):
        analyzer = getattr(bytecode_passes, "analyze_vector_loops", None)
        self.assertIsNotNone(analyzer, "analyze_vector_loops is not implemented")

        descs = self._analysis(sum_values, ([1.0, 2.0],))
        self.assertEqual(len(descs), 1)
        self.assertEqual(descs[0]["mode"], "sum")
        self.assertEqual(descs[0]["kind"], "foreach")
        self.assertEqual(descs[0]["source"], "xs")
        self.assertEqual([acc["var"] for acc in descs[0]["accs"]], ["s"])

        descs = self._analysis(sum_squares, ([1.0, 2.0],))
        self.assertEqual(descs[0]["mode"], "sum")
        self.assertIn("mul", repr(descs[0]["accs"][0]["expr"]))

        descs = self._analysis(count_positive, ([1.0, -2.0],))
        self.assertEqual(descs[0]["mode"], "count")
        self.assertEqual(descs[0]["count_var"], "n")
        self.assertEqual(descs[0]["cond"]["cmp"], ">")

        for fn, mode in ((max_value, "max"), (min_value, "min")):
            descs = self._analysis(fn, ([1.0, 2.0],))
            self.assertEqual(len(descs), 1)
            self.assertEqual(descs[0]["mode"], mode)
            self.assertEqual(descs[0]["acc_var"], "m")

        descs = self._analysis(dot_values, ([1.0, 2.0], [3.0, 4.0]))
        self.assertEqual(len(descs), 1)
        self.assertEqual(descs[0]["kind"], "range")
        self.assertEqual(descs[0]["containers"], ["a", "b"])
        self.assertEqual([acc["var"] for acc in descs[0]["accs"]], ["s"])

        descs = self._analysis(
            total_price, ([{"price": 1.0, "qty": 2.0}],)
        )
        self.assertEqual(len(descs), 1)
        self.assertEqual(descs[0]["kind"], "record")
        self.assertEqual(descs[0]["mode"], "sum")
        self.assertIn("field", repr(descs[0]["accs"][0]["expr"]))

        descs = self._analysis(
            weighted_pairs, ([(1.0, 2.0), (3.0, 4.0)],)
        )
        self.assertEqual(len(descs), 1)
        self.assertEqual(descs[0]["kind"], "record")
        self.assertEqual(descs[0]["mode"], "sum")

        descs = self._analysis(sum_and_squares, ([1.0, 2.0],))
        self.assertEqual(len(descs), 1, "two adjacent sum loops should fuse")
        self.assertEqual(len(descs[0].get("fused_headers", [])), 2)
        self.assertEqual(
            sorted(acc["var"] for acc in descs[0]["accs"]), ["q", "s"]
        )

        # A loop with a non-additive second accumulator must not be claimed.
        descs = self._analysis(sum_and_prod, ([1.0, 2.0],))
        self.assertEqual(descs, [])

    def test_generated_c_contains_vector_parallel_aligned_and_restrict(self):
        c_source = generate_c(
            _ir(sum_squares, [1.0, 2.0]), vectorize=True
        )
        self.assertIn("#pragma clang loop vectorize(enable)", c_source)
        self.assertIn("#pragma omp simd", c_source)
        self.assertIn("#ifdef _OPENMP", c_source)
        self.assertIn("restrict", c_source)
        self.assertIn("__builtin_assume_aligned", c_source)
        self.assertIn("keel_pool_dispatch", c_source)
        self.assertIn("keel_fast", c_source)

        c_dot = generate_c(
            _ir(dot_values, [1.0, 2.0], [3.0, 4.0]), vectorize=True
        )
        self.assertIn("keel_fast", c_dot)
        self.assertIn("restrict", c_dot)

        c_record = generate_c(
            _ir(total_price, [{"price": 1.0, "qty": 2.0}]), vectorize=True
        )
        self.assertIn("keel_shadow_get", c_record)
        self.assertIn("fcols", c_record)
        self.assertIn("keel_fast", c_record)

        c_fused = generate_c(
            _ir(sum_and_squares, [1.0, 2.0]), vectorize=True
        )
        self.assertIn("keel fused loops", c_fused)
        self.assertEqual(c_fused.count("static void keel_fast_"), 1)

        # Default codegen must stay unchanged/compatible (no fast loops in the
        # generated kernel body; the runtime prelude is shared).
        c_default = generate_c(_ir(sum_squares, [1.0, 2.0]))
        c_default_body = c_default.split("keel_bc_abi", 1)[1]
        self.assertNotIn("keel_pool_dispatch", c_default_body)
        self.assertNotIn("#pragma clang loop vectorize(enable)", c_default_body)

    def test_unsafe_or_unsupported_loops_are_not_analyzed(self):
        # Loops with side-effecting / unsupported calls are already rejected by
        # IR construction; loops with non-additive reductions are left alone.
        ir = bytecode_passes.optimize_ir(_ir(sum_and_prod, [1.0, 2.0]))
        self.assertEqual(bytecode_passes.analyze_vector_loops(ir), [])
        with self.assertRaises(NotCompilable):
            _ir(lambda xs: [x for x in xs], [1.0])


class VectorCodegenTests(unittest.TestCase):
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

    def assertCloseOutput(self, expected, actual, rel=1e-9, abs_tol=1e-9):
        if isinstance(expected, tuple):
            self.assertIsInstance(actual, tuple)
            self.assertEqual(len(expected), len(actual))
            for left, right in zip(expected, actual):
                self.assertCloseOutput(left, right, rel=rel, abs_tol=abs_tol)
            return
        if isinstance(expected, float) and math.isnan(expected):
            self.assertTrue(isinstance(actual, float) and math.isnan(actual))
            return
        self.assertIs(type(actual), type(expected), f"{actual!r} vs {expected!r}")
        if isinstance(expected, float) and expected in (float("inf"), float("-inf")):
            self.assertEqual(actual, expected)
            return
        if isinstance(expected, float):
            self.assertTrue(
                math.isclose(actual, expected, rel_tol=rel, abs_tol=abs_tol),
                f"{actual!r} !~ {expected!r}",
            )
            return
        self.assertEqual(actual, expected)

    def assertMatches(self, kernel, fn, *args):
        ok, value = kernel.call(*args)
        self.assertTrue(ok, f"kernel unexpectedly deopted for {args!r}")
        self.assertSameOutput(fn(*args), value)

    def test_small_inputs_stay_bit_exact(self):
        cases = [
            [],
            [2.5],
            [-1.5, 0.0, 3.25],
            [float("nan"), 1.0],
            (1.0, -2.0, 0.5),
            [1e10, -1e10, 1.0],
        ]
        for fn in (sum_values, sum_squares, count_positive):
            kernel, _ = _make_kernel(self, fn, [1.0, 2.0])
            for data in cases:
                if fn in (sum_values, sum_squares):
                    ok, value = kernel.call(data)
                    self.assertTrue(ok)
                    expected = fn(data)
                    if isinstance(expected, float) and math.isnan(expected):
                        self.assertTrue(math.isnan(value))
                    else:
                        self.assertSameOutput(expected, value)
                else:
                    self.assertMatches(kernel, fn, data)

        max_kernel, _ = _make_kernel(self, max_value, [1.0, 2.0])
        min_kernel, _ = _make_kernel(self, min_value, [1.0, 2.0])
        for fn, kernel in ((max_value, max_kernel), (min_value, min_kernel)):
            for data in (
                [2.0],
                [4.0, 2.0, 9.0],
                [-3.5, -2.0, -8.25],
                (1.0, 5.0, 3.0),
                [float("nan"), 2.0, 5.0],
                [2.0, float("nan"), 5.0],
            ):
                self.assertMatches(kernel, fn, data)

        dot_kernel, _ = _make_kernel(self, dot_values, [1.0, 2.0], [3.0, 4.0])
        for a, b in (
            ([], []),
            ([2.5], [4.0]),
            ([-1.5, 2.0, 0.5], [3.0, -2.0, 4.0]),
            ((1.0, 2.0), (3.0, 4.0)),
            ([1.0, 2.0], (3.0, 4.0, 5.0)),
        ):
            self.assertMatches(dot_kernel, dot_values, a, b)
        for bad in (([1.0, 2.0], [3.0]), ([1.0, "x"], [3.0, 4.0])):
            ok, _ = dot_kernel.call(*bad)
            self.assertFalse(ok, f"dot kernel must fall back for {bad!r}")

        rows_kernel, _ = _make_kernel(
            self, total_price, [{"price": 1.0, "qty": 2.0}]
        )
        for rows in (
            [],
            [{"price": 1.5, "qty": 2.0}],
            [
                {"price": 1.5, "qty": 2.0},
                {"price": -0.5, "qty": 4.0},
                {"price": 0.0, "qty": 9.0},
            ],
            tuple([{"price": 1.0, "qty": 2.0}, {"price": 3.0, "qty": 4.0}]),
        ):
            self.assertMatches(rows_kernel, total_price, rows)
        ok, _ = rows_kernel.call([{"price": 1.0}])
        self.assertFalse(ok)

        pairs_kernel, _ = _make_kernel(
            self, weighted_pairs, [(1.0, 2.0), (3.0, 4.0)]
        )
        for pairs in (
            [],
            [(1.5, 2.0)],
            [(1.0, 2.0), (3.0, 4.0)],
            ((1.0, 2.0), (3.0, 4.0), (5.0, 6.0)),
        ):
            self.assertMatches(pairs_kernel, weighted_pairs, pairs)
        ok, _ = pairs_kernel.call([(1.0,)])
        self.assertFalse(ok)

        fused_kernel, _ = _make_kernel(self, sum_and_squares, [1.0, 2.0])
        for data in ([], [2.5], [-1.5, 0.0, 3.25], (1.0, -2.0, 0.5)):
            self.assertMatches(fused_kernel, sum_and_squares, data)

    def test_default_compile_without_vectorize_remains_exact(self):
        kernel, _ = _make_kernel(
            self, sum_squares, [1.0, 2.0], vectorize=False
        )
        for data in ([], [1.5], [-1.0, 2.0, 3.5]):
            self.assertMatches(kernel, sum_squares, data)


class VectorParallelTests(unittest.TestCase):
    def _data(self, n=120000):
        return [((i * 37) % 101 - 50) * 0.25 for i in range(n)]

    def _rows(self, n=100000):
        return [
            {"price": float(i % 23) * 0.5, "qty": float(i % 7)}
            for i in range(n)
        ]

    def _close(self, expected, actual, rel=1e-9, abs_tol=1e-9):
        if isinstance(expected, tuple):
            self.assertEqual(len(expected), len(actual))
            for left, right in zip(expected, actual):
                self._close(left, right, rel=rel, abs_tol=abs_tol)
            return
        if isinstance(expected, float):
            if math.isnan(expected):
                self.assertTrue(math.isnan(actual))
                return
            self.assertTrue(
                math.isclose(actual, expected, rel_tol=rel, abs_tol=abs_tol),
                f"{actual!r} !~ {expected!r}",
            )
            return
        self.assertEqual(actual, expected)

    def test_large_reductions_parallel_match_within_policy(self):
        xs = self._data()
        ys = [((i * 13) % 89 - 40) * 0.125 for i in range(len(xs))]
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KEEL_PARALLEL", None)
            os.environ.pop("KEEL_PARALLEL_FAIL", None)
            os.environ.pop("KEEL_PARALLEL_SHARDS", None)

            kernel, _ = _make_kernel(self, sum_values, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self._close(sum_values(xs), value)

            kernel, _ = _make_kernel(self, dot_values, [1.0, 2.0], [3.0, 4.0])
            ok, value = kernel.call(xs, ys)
            self.assertTrue(ok)
            self._close(dot_values(xs, ys), value)

            kernel, _ = _make_kernel(self, sum_and_squares, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self._close(sum_and_squares(xs), value)

            kernel, _ = _make_kernel(self, max_value, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self.assertEqual(value, max_value(xs))

            kernel, _ = _make_kernel(self, min_value, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self.assertEqual(value, min_value(xs))

            kernel, _ = _make_kernel(self, count_positive, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self.assertEqual(value, count_positive(xs))

            rows = self._rows()
            kernel, _ = _make_kernel(
                self, total_price, [{"price": 1.0, "qty": 2.0}]
            )
            ok, value = kernel.call(rows)
            self.assertTrue(ok)
            self._close(total_price(rows), value)

    def test_parallel_failure_and_disabled_env_fall_back_safely(self):
        xs = self._data(90000)
        expected = sum_values(xs)
        for env in (
            {"KEEL_PARALLEL": "0"},
            {"KEEL_PARALLEL_FAIL": "1"},
            {"KEEL_PARALLEL_SHARDS": "1"},
            {"KEEL_PARALLEL_SHARDS": "4"},
        ):
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env, clear=False):
                    kernel, _ = _make_kernel(self, sum_values, [1.0, 2.0])
                    ok, value = kernel.call(xs)
                    self.assertTrue(ok)
                    self._close(expected, value)

    def test_numeric_cache_rebuilds_after_mutation_and_rejects_types(self):
        xs = self._data(80000)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KEEL_PARALLEL", None)
            os.environ.pop("KEEL_PARALLEL_FAIL", None)
            kernel, _ = _make_kernel(self, sum_values, [1.0, 2.0])
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self._close(sum_values(xs), value)

            xs[0] = 1234.5
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self._close(sum_values(xs), value)

            xs.append(7.25)
            ok, value = kernel.call(xs)
            self.assertTrue(ok)
            self._close(sum_values(xs), value)

            xs[1] = "bad"
            ok, _ = kernel.call(xs)
            self.assertFalse(ok, "wrong element type must deopt, not miscompute")

    def test_record_loop_parallel_and_mutation(self):
        rows = self._rows(90000)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KEEL_PARALLEL", None)
            os.environ.pop("KEEL_PARALLEL_FAIL", None)
            kernel, _ = _make_kernel(
                self, total_price, [{"price": 1.0, "qty": 2.0}]
            )
            ok, value = kernel.call(rows)
            self.assertTrue(ok)
            self._close(total_price(rows), value)
            rows[0]["price"] = 1000.0
            ok, value = kernel.call(rows)
            self.assertTrue(ok)
            self._close(total_price(rows), value)
            del rows[1]["qty"]
            ok, _ = kernel.call(rows)
            self.assertFalse(ok)

    def test_max_nan_and_signed_zero_semantics_are_preserved(self):
        nan = float("nan")
        cases = [
            [nan, 1.0, 5.0],
            [1.0, nan, 5.0],
            [5.0, 1.0, nan],
            [-0.0, 0.0],
            [0.0, -0.0],
            [-0.0, -5.0, 0.0],
        ]
        max_kernel, _ = _make_kernel(self, max_value, [1.0, 2.0])
        min_kernel, _ = _make_kernel(self, min_value, [1.0, 2.0])
        for data in cases:
            for fn, kernel in ((max_value, max_kernel), (min_value, min_kernel)):
                ok, value = kernel.call(data)
                self.assertTrue(ok)
                expected = fn(data)
                if math.isnan(expected):
                    self.assertTrue(math.isnan(value))
                else:
                    self.assertEqual(value, expected)
                    if expected == 0.0:
                        self.assertEqual(
                            math.copysign(1.0, value),
                            math.copysign(1.0, expected),
                        )

        big = [1.0] * 70000
        big[0] = nan
        ok, value = max_kernel.call(big)
        self.assertTrue(ok)
        self.assertTrue(math.isnan(value))
        big[0] = -0.0
        big[10] = 5.0
        big[20] = -0.0
        ok, value = max_kernel.call(big)
        self.assertTrue(ok)
        self.assertEqual(value, 5.0)

    def test_random_differential(self):
        rng = random.Random(20261225)
        for n in (40000, 70000):
            xs = [rng.uniform(-100.0, 100.0) for _ in range(n)]
            ys = [rng.uniform(-10.0, 10.0) for _ in range(n)]
            for fn, args, exact in (
                (sum_values, (xs,), False),
                (sum_squares, (xs,), False),
                (dot_values, (xs, ys), False),
                (max_value, (xs,), True),
                (min_value, (xs,), True),
                (count_positive, (xs,), True),
                (sum_and_squares, (xs,), False),
            ):
                if len(args) == 1:
                    kernel, _ = _make_kernel(self, fn, list(args[0][:2]))
                else:
                    kernel, _ = _make_kernel(self, fn, [1.0, 2.0], [3.0, 4.0])
                ok, value = kernel.call(*args)
                self.assertTrue(ok, fn.__name__)
                expected = fn(*args)
                if exact:
                    self.assertEqual(value, expected)
                else:
                    self._close(expected, value)


def _build_c_reference(tmp: Path) -> Path:
    from keel import codegen as keel_codegen

    compiler = keel_codegen.find_compiler()
    if not compiler:
        raise RuntimeError("no C compiler for reference benchmark")
    source = tmp / "ref.c"
    source.write_text(
        r"""
#include <stdint.h>
#include <stddef.h>
double ref_sum(const double* restrict xs, long n) {
    double s = 0.0;
    for (long i = 0; i < n; i++) s += xs[i];
    return s;
}
double ref_dot(const double* restrict a, const double* restrict b, long n) {
    double s = 0.0;
    for (long i = 0; i < n; i++) s += a[i] * b[i];
    return s;
}
double ref_max(const double* restrict xs, long n) {
    double m = xs[0];
    for (long i = 0; i < n; i++) if (xs[i] > m) m = xs[i];
    return m;
}
long ref_count_positive(const double* restrict xs, long n) {
    long c = 0;
    for (long i = 0; i < n; i++) if (xs[i] > 0.0) c++;
    return c;
}
""",
        encoding="utf-8",
    )
    ext = "dylib" if sys.platform == "darwin" else "so"
    library = tmp / f"ref.{ext}"
    flags = ["-O3", "-ffp-contract=off", "-fPIC"]
    flags.extend(
        ["-dynamiclib", "-undefined", "dynamic_lookup"]
        if sys.platform == "darwin"
        else ["-shared"]
    )
    completed = subprocess.run(
        [compiler, *flags, "-o", str(library), str(source)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr or completed.stdout)
    return library


class VectorBenchmarkTests(unittest.TestCase):
    def _time_median(self, fn, reps=31):
        fn()
        samples = []
        for _ in range(reps):
            start = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - start) * 1000.0)
        return statistics.median(samples)

    def _paired_medians(self, kernel_call, reference_call, reps=61):
        for _ in range(3):
            kernel_call()
            reference_call()
        kernel_times = []
        ref_times = []
        for rep in range(reps):
            if rep % 2 == 0:
                start = time.perf_counter()
                kernel_call()
                kernel_times.append((time.perf_counter() - start) * 1000.0)
                start = time.perf_counter()
                reference_call()
                ref_times.append((time.perf_counter() - start) * 1000.0)
            else:
                start = time.perf_counter()
                reference_call()
                ref_times.append((time.perf_counter() - start) * 1000.0)
                start = time.perf_counter()
                kernel_call()
                kernel_times.append((time.perf_counter() - start) * 1000.0)
        return statistics.median(kernel_times), statistics.median(ref_times)

    @perf_gate
    def test_benchmark_suite_vs_clang_o3(self):
        n = 200000
        rng = random.Random(7)
        xs = [rng.uniform(-5.0, 5.0) for _ in range(n)]
        ys = [rng.uniform(-5.0, 5.0) for _ in range(n)]
        tmp = Path(tempfile.mkdtemp(prefix="keel-m6-vector-bench-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ref_path = _build_c_reference(tmp)
        ref = ctypes.CDLL(str(ref_path))
        ref.ref_sum.restype = ctypes.c_double
        ref.ref_sum.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_long]
        ref.ref_dot.restype = ctypes.c_double
        ref.ref_dot.argtypes = [
            ctypes.POINTER(ctypes.c_double),
            ctypes.POINTER(ctypes.c_double),
            ctypes.c_long,
        ]
        ref.ref_max.restype = ctypes.c_double
        ref.ref_max.argtypes = [ctypes.POINTER(ctypes.c_double), ctypes.c_long]
        ref.ref_count_positive.restype = ctypes.c_long
        ref.ref_count_positive.argtypes = [
            ctypes.POINTER(ctypes.c_double),
            ctypes.c_long,
        ]
        arr_x = (ctypes.c_double * n)(*xs)
        arr_y = (ctypes.c_double * n)(*ys)

        specs = [
            (
                "sum",
                sum_values,
                lambda k: k.call(xs),
                lambda: ref.ref_sum(arr_x, n),
            ),
            (
                "dot",
                dot_values,
                lambda k: k.call(xs, ys),
                lambda: ref.ref_dot(arr_x, arr_y, n),
            ),
            (
                "max",
                max_value,
                lambda k: k.call(xs),
                lambda: ref.ref_max(arr_x, n),
            ),
            (
                "count",
                count_positive,
                lambda k: k.call(xs),
                lambda: ref.ref_count_positive(arr_x, n),
            ),
        ]

        def run_mode(env_overrides):
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key
                not in (
                    "KEEL_PARALLEL",
                    "KEEL_PARALLEL_FAIL",
                    "KEEL_PARALLEL_SHARDS",
                )
            }
            clean_env.update(env_overrides)
            with mock.patch.dict(os.environ, clean_env, clear=True):
                ratios = {}
                for name, fn, make_call, ref_call in specs:
                    if name == "dot":
                        kernel, _ = _make_kernel(
                            self, fn, [1.0, 2.0], [3.0, 4.0]
                        )
                    else:
                        kernel, _ = _make_kernel(self, fn, [1.0, 2.0])
                    k_ms, r_ms = self._paired_medians(
                        lambda: make_call(kernel), ref_call, reps=61
                    )
                    ratios[name] = r_ms / k_ms if k_ms > 0 else 0.0
                return ratios

        single = run_mode({"KEEL_PARALLEL": "0"})
        multi = run_mode({})
        geomean = lambda ratios: math.exp(
            sum(math.log(max(r, 1e-9)) for r in ratios.values()) / len(ratios)
        )
        single_geo = geomean(single)
        multi_geo = geomean(multi)
        detail = (
            f"single-thread ratios={single} geomean={single_geo:.3f}; "
            f"multi-core ratios={multi} geomean={multi_geo:.3f}"
        )
        self.assertGreaterEqual(
            single_geo, 1.0, f"single-thread geomean must be >= 1.0x vs clang -O3 C ({detail})"
        )
        self.assertGreaterEqual(
            multi_geo, 2.0, f"multi-core geomean must be >= 2.0x vs clang -O3 C ({detail})"
        )


if __name__ == "__main__":
    unittest.main()
