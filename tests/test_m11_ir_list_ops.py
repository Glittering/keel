"""M11-S3 tests: numeric list IR ops, min/int, multi-arg range, and a
Levenshtein DP entry-script benchmark that exercises them together."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from keel.bytecode_codegen import compile_ir, load_kernel
from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function


def levenshtein_dp(s1, s2):
    rows = len(s1) + 1
    cols = len(s2) + 1
    prev = None
    cur = range(cols)
    for r in range(1, rows):
        prev, cur = cur, [r] + [0] * (cols - 1)
        for c in range(1, cols):
            deletion = prev[c] + 1
            insertion = cur[c - 1] + 1
            dist = s1[r - 1] == s2[c - 1]
            edit = prev[c - 1] + (not dist)
            cur[c] = min(edit, deletion, insertion)
    return int(cur[-1])


def build_and_mutate(n):
    out = [0] * n
    out[0] = 7
    acc = []
    for i in range(n):
        acc.append(i * 2)
    return len(acc) + out[0]


def _ir(fn, *args):
    trace = trace_function(fn, args)
    return build_ir(fn, trace=trace)


def _kernel(testcase, fn, *args):
    tmp = Path(tempfile.mkdtemp(prefix="keel-bc-m11-s3-"))
    testcase.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
    ir = _ir(fn, *args)
    path = compile_ir(ir, tmp / "build")
    return load_kernel(path), ir


class NumericListIRTests(unittest.TestCase):
    def test_levenshtein_dp_ir_uses_numeric_list_ops(self):
        ir = _ir(levenshtein_dp, "kitten", "sitting")
        instrs = [ins for b in ir["blocks"] for ins in b["instrs"]]
        ops = {ins["op"] for ins in instrs}
        self.assertIn("vec_lit", ops)
        self.assertIn("vec_repeat", ops)
        self.assertIn("vec_concat", ops)
        self.assertIn("vec_get", ops)
        self.assertIn("vec_set", ops)
        self.assertIn("min", ops)
        self.assertEqual(ir["vars"]["prev"], "intvec")
        self.assertEqual(ir["vars"]["cur"], "intvec")

    def test_levenshtein_dp_kernel_matches_python_and_deopts_bad_args(self):
        kernel, _ = _kernel(self, levenshtein_dp, "kitten", "sitting")
        cases = [
            ("kitten", "sitting"),
            ("", ""),
            ("", "abc"),
            ("abc", ""),
            ("same", "same"),
            ("flaw", "lawn"),
            ("intention", "execution"),
            ("éclair", "eclair"),
            ("a" * 40, "b" * 40),
        ]
        for s1, s2 in cases:
            ok, value = kernel.call(s1, s2)
            self.assertTrue(ok, (s1, s2))
            self.assertEqual(value, levenshtein_dp(s1, s2), (s1, s2))
        ok, _ = kernel.call("abc", 123)
        self.assertFalse(ok)

    def test_local_list_append_and_subscript_write(self):
        kernel, ir = _kernel(self, build_and_mutate, 5)
        self.assertEqual(ir["vars"]["out"], "intvec")
        self.assertEqual(ir["vars"]["acc"], "intvec")
        for n in (1, 2, 5, 12):
            ok, value = kernel.call(n)
            self.assertTrue(ok)
            self.assertEqual(value, build_and_mutate(n))
        ok, _ = kernel.call(True)
        self.assertFalse(ok)  # exact-int guard deopts bool; Python fallback runs

    def test_none_initialized_list_negative_index_and_bounds(self):
        self.assertEqual(levenshtein_dp("abc", "xyz"), 3)
        kernel, _ = _kernel(self, levenshtein_dp, "a", "b")
        ok, value = kernel.call("a" * 5, "a" * 5)
        self.assertTrue(ok)
        self.assertEqual(value, 0)
        ok, _ = kernel.call(["not", "str"], "x")
        self.assertFalse(ok)

    def test_trace_no_longer_marks_list_ops_unsupported(self):
        trace = trace_function(levenshtein_dp, ("kitten", "sitting"))
        self.assertFalse(trace.get("unsupported"))
        trace2 = trace_function(build_and_mutate, (5,))
        self.assertFalse(trace2.get("unsupported"))

    def test_unsupported_local_list_of_strings_rejected(self):
        def strings():
            xs = ["a", "b"]
            return len(xs)

        with self.assertRaises(NotCompilable):
            _ir(strings)


if __name__ == "__main__":
    unittest.main()
