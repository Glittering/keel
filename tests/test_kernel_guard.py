"""M2 S2 tests: clang/LLVM AOT kernel generation, guards and Python fallback."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from keel import codegen, runtime_opt
from keel.optimizer import analyze_record
from tests.helpers import EXAMPLES, REPO


def _dot_pattern() -> dict:
    entry = EXAMPLES / "hello_hotloop.py"
    rec = {
        "entry": str(entry),
        "workspace": str(REPO),
        "profile": {
            "available": True,
            "top": [
                {
                    "func": "dot",
                    "file": str(entry),
                    "line": 19,
                    "calls": 1,
                    "self_ms": 13.0,
                    "cum_ms": 13.0,
                    "share": 0.9,
                }
            ],
        },
    }
    analysis = analyze_record(rec, workspace=REPO)
    assert analysis["status"] == "specializable", analysis
    return analysis["pattern"]


class KernelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_generated_c_kernel_matches_python_dot(self):
        import numpy as np

        pattern = _dot_pattern()
        source = codegen.generate_c(pattern)
        self.assertIn("double keel_kernel", source)
        self.assertIn("const double* a0", source)
        self.assertIn("const double* a1", source)
        self.assertIn("total += (x * y)", source)

        path = codegen.compile_kernel(pattern, self.tmp)
        self.assertTrue(path.is_file())
        kernel = codegen.load_kernel(path, nargs=2)

        n = 200_000
        a = np.full(n, 1.5, dtype=np.float64)
        b = np.full(n, 0.5, dtype=np.float64)
        self.assertEqual(kernel([a, b]), 150000.0)

        rng = np.random.default_rng(7)
        x = rng.uniform(-3.0, 3.0, size=4097)
        y = rng.uniform(-2.0, 2.0, size=4097)
        total = 0.0
        for p, q in zip(x, y):
            total += p * q
        self.assertEqual(kernel([x, y]), total)
        self.assertEqual(kernel([x[:0], y[:0]]), 0.0)

    def test_single_argument_expression_with_constants_and_unary(self):
        import numpy as np

        pattern = {
            "function": "affine",
            "args": ["a"],
            "accumulator": "total",
            "init_value": 0.5,
            "loop_kind": "iter",
            "loop_vars": ["x"],
            "iter_args": ["a"],
            "expression": "x * 2.0 - -1.5",
        }
        source = codegen.generate_c(pattern)
        self.assertIn("const double* a0", source)
        self.assertIn("int64_t n", source)
        path = codegen.compile_kernel(pattern, self.tmp)
        kernel = codegen.load_kernel(path, nargs=1)

        a = np.array([1.0, -2.0, 3.5], dtype=np.float64)
        expected = 0.5
        for x in a:
            expected += x * 2.0 - -1.5
        self.assertEqual(kernel([a]), expected)

    def test_missing_compiler_raises_compile_error(self):
        pattern = _dot_pattern()
        with self.assertRaises(codegen.CompileError) as ctx:
            codegen.compile_kernel(pattern, self.tmp, cc="/nonexistent/keel-cc")
        self.assertIn("compiler", str(ctx.exception).lower())

    def test_compile_failure_reports_stderr(self):
        pattern = _dot_pattern()
        wrapper = self.tmp / "bad-cc.sh"
        wrapper.write_text("#!/bin/sh\necho 'synthetic compiler error' >&2\nexit 1\n")
        wrapper.chmod(0o755)
        with self.assertRaises(codegen.CompileError) as ctx:
            codegen.compile_kernel(pattern, self.tmp, cc=str(wrapper))
        self.assertIn("synthetic compiler error", str(ctx.exception))


class GuardFallbackTests(unittest.TestCase):
    def setUp(self):
        import numpy as np

        self.np = np
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.n = 200_000
        self.pattern = _dot_pattern()
        self.kernel_path = codegen.compile_kernel(self.pattern, self.tmp)
        self.plan = {
            "key": "test-key",
            "line": 19,
            "kernel_path": str(self.kernel_path),
            "shapes": [[self.n], [self.n]],
        }

    def _stats(self) -> dict:
        return runtime_opt.new_stats()

    def test_guard_accepts_float64_contiguous_equal_shape_arrays(self):
        np = self.np
        a = np.full(self.n, 1.5, dtype=np.float64)
        b = np.full(self.n, 0.5, dtype=np.float64)
        ok, reason = runtime_opt.guard_arrays((a, b), self.plan)
        self.assertTrue(ok, reason)
        self.assertIsNone(reason)

    def test_guard_reasons_for_dtype_shape_contiguity_and_lists(self):
        np = self.np
        a = np.full(self.n, 1.5, dtype=np.float64)
        b = np.full(self.n, 0.5, dtype=np.float64)
        base_a = np.empty(self.n * 2, dtype=np.float64)
        base_a[::2] = 1.5
        noncontig_a = base_a[::2]

        cases = [
            (
                (np.full(self.n, 1.5, dtype=np.float32), np.full(self.n, 0.5, dtype=np.float32)),
                ("dtype", "float32"),
            ),
            ((a[: self.n // 2], b[: self.n // 2]), ("shape",)),
            ((noncontig_a, b), ("contiguous",)),
            (([1.5] * 10, [0.5] * 10), ("type", "ndarray")),
            ((a.reshape(2, -1), b.reshape(2, -1)), ("ndim",)),
        ]
        for args, needles in cases:
            ok, reason = runtime_opt.guard_arrays(args, self.plan)
            self.assertFalse(ok, f"unexpected guard pass for {type(args[0])} {getattr(args[0], 'dtype', '')}")
            self.assertIsNotNone(reason)
            for needle in needles:
                self.assertIn(needle, reason, (needle, reason))

    def test_guard_rejects_ndarray_subclass_exact_type(self):
        np = self.np

        class MyArray(np.ndarray):
            pass

        base = np.full(self.n, 1.5, dtype=np.float64)
        sub = base.view(MyArray)
        a = np.full(self.n, 0.5, dtype=np.float64)
        ok, reason = runtime_opt.guard_arrays((sub, a), self.plan)
        self.assertFalse(ok)
        self.assertIn("type", reason)

    def test_wrapper_uses_kernel_and_matches_baseline(self):
        np = self.np

        def dot(a, b):
            total = 0.0
            for x, y in zip(a, b):
                total += x * y
            return total

        stats = self._stats()
        wrapped = runtime_opt.wrap_with_kernel(dot, "dot", [self.plan], stats)
        a = np.full(self.n, 1.5, dtype=np.float64)
        b = np.full(self.n, 0.5, dtype=np.float64)

        self.assertEqual(wrapped(a, b), dot(a, b))
        self.assertEqual(stats["calls"], 1)
        self.assertEqual(stats["kernel_calls"], 1)
        self.assertEqual(stats["fallback_calls"], 0)
        self.assertGreaterEqual(stats["guard_checks"], 1)
        self.assertEqual(stats["guard_passed"], 1)
        self.assertEqual(stats["guard_failed"], 0)

    def test_wrapper_falls_back_on_guard_failure_and_counts_reason(self):
        np = self.np

        def dot(a, b):
            total = 0.0
            for x, y in zip(a, b):
                total += x * y
            return total

        stats = self._stats()
        wrapped = runtime_opt.wrap_with_kernel(dot, "dot", [self.plan], stats)

        a32 = np.full(100, 1.5, dtype=np.float32)
        b32 = np.full(100, 0.5, dtype=np.float32)
        self.assertEqual(wrapped(a32, b32), dot(a32, b32))
        self.assertEqual(stats["kernel_calls"], 0)
        self.assertEqual(stats["fallback_calls"], 1)
        self.assertGreaterEqual(stats["guard_failed"], 1)
        self.assertTrue(any("dtype" in key for key in stats["reasons"]), stats["reasons"])

        # Keyword calls are also never sent to the C ABI.
        a = np.full(5, 1.5, dtype=np.float64)
        b = np.full(5, 0.5, dtype=np.float64)
        self.assertEqual(wrapped(a, b=b), dot(a, b))
        self.assertEqual(stats["fallback_calls"], 2)
        self.assertIn("keyword", " ".join(stats["reasons"]).lower())
        self.assertEqual(stats["kernel_calls"], 0)

    def test_kernel_load_or_call_error_falls_back_instead_of_crashing(self):
        import numpy as np

        def dot(a, b):
            total = 0.0
            for x, y in zip(a, b):
                total += x * y
            return total

        bad_plan = {
            **self.plan,
            "kernel_path": str(self.tmp / "missing.so"),
            "shapes": [[10], [10]],
        }
        stats = self._stats()
        wrapped = runtime_opt.wrap_with_kernel(dot, "dot", [bad_plan], stats)
        a = np.full(10, 1.5, dtype=np.float64)
        b = np.full(10, 0.5, dtype=np.float64)
        self.assertEqual(wrapped(a, b), dot(a, b))
        self.assertEqual(stats["kernel_calls"], 0)
        self.assertEqual(stats["fallback_calls"], 1)
        self.assertIn("kernel", " ".join(stats["reasons"]).lower())


if __name__ == "__main__":
    unittest.main()
