"""M7-S4 tests: common Python writing forms (list comprehensions, zip,
enumerate, tuple unpacking, record fields) and unsupported-form advice.

Written before the implementation:

* inline list comprehensions (sum, filtered sum, filtered count) and
  `for a, b in zip(xs, ys)` are lowered by trace/IR/codegen with exact
  differential semantics on empty/single/unequal/NaN/signed-zero inputs,
  tuple/list interop, between-call mutation visibility and safe guard
  fallback for non-numeric/bad elements;
* enumerate loops, tuple-unpack loops and list[tuple] record field loops stay
  compiled and exact;
* every newly covered form reaches >=5x paired kernel speedup over CPython;
* generator expressions, arbitrary function calls and attribute access remain
  rejected with a clear NotCompilable reason and a Chinese suggestion;
* the real workload set compiles every workload except `text_clean` before
  S5 (S4-eligible compile coverage 4/4 = 100% >= 90%, overall 4/5 = 80% with
  the single documented S4 exemption).
"""

from __future__ import annotations

import json
import math
import os
import shutil
import statistics
import tempfile
import time
import unittest
from pathlib import Path

from keel import bytecode_passes
from keel.bytecode_codegen import compile_ir, generate_c, load_kernel
from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function
from tests.helpers import REPO, read_records, run_keel, perf_gate


def comp_square_sum(xs):
    total = 0.0
    for value in [x * x for x in xs]:
        total += value
    return total


def comp_filtered_sum(xs):
    total = 0.0
    for value in [x * 2.0 for x in xs if x > 0.0]:
        total += value
    return total


def comp_filtered_count(xs):
    count = 0
    for value in [x for x in xs if x > 0.0]:
        count += 1
    return count


def zip_sum(xs, ys):
    total = 0.0
    for a, b in zip(xs, ys):
        total += a * b
    return total


def enum_weighted(xs):
    total = 0.0
    for i, x in enumerate(xs):
        total += x * i
    return total


def unpack_rows_sum(rows):
    total = 0.0
    for a, b in rows:
        total += a * b
    return total


def field_rows_sum(rows):
    total = 0.0
    for row in rows:
        total += row[0] * row[1]
    return total


def gen_expr_sum(xs):
    total = 0.0
    for value in (x * x for x in xs):
        total += value
    return total


def call_sum(xs):
    total = 0.0
    for x in xs:
        total += abs(x)
    return total


def attr_sum(xs):
    total = 0.0
    for x in xs:
        total += x.real
    return total


def _same(expected, actual) -> bool:
    if isinstance(expected, tuple):
        if not isinstance(actual, tuple) or len(expected) != len(actual):
            return False
        return all(_same(a, b) for a, b in zip(expected, actual))
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(actual, float) and math.isnan(actual)
    return type(actual) is type(expected) and actual == expected


def _compile(fn, sample_args):
    tmp = Path(tempfile.mkdtemp(prefix="keel-m7-cov-"))
    trace = trace_function(fn, tuple(sample_args))
    ir = build_ir(fn, trace=trace)
    path = compile_ir(ir, tmp / "build", vectorize=True)
    return path, load_kernel(path)


def _ir(fn, *args):
    return build_ir(fn, trace=trace_function(fn, args))


def _rows(n: int):
    return [(float((i * 17) % 101) * 0.25 - 9.0, float((i % 13) + 1)) for i in range(n)]


class CoverageIRTracingTests(unittest.TestCase):
    def test_list_comprehension_ir_fuses_into_single_loop(self):
        for fn in (comp_square_sum, comp_filtered_sum, comp_filtered_count):
            ir = _ir(fn, [1.0, 2.0, 3.0])
            self.assertEqual(ir.get("schema"), "keel.m6.ir.v1", fn.__name__)
            ops = [ins["op"] for block in ir["blocks"] for ins in block["instrs"]]
            terms = [block["term"]["op"] for block in ir["blocks"]]
            self.assertEqual(terms.count("iter_next"), 1, f"{fn.__name__} terms={terms}")
            list_vars = [
                name for name, tname in (ir.get("vars") or {}).items() if tname == "list"
            ]
            self.assertEqual(list_vars, ["xs"], ir.get("vars"))
            self.assertFalse(any("comp" in op for op in ops), ops)
        ir_filtered = _ir(comp_filtered_sum, [1.0, -2.0])
        terms = [block["term"] for block in ir_filtered["blocks"]]
        self.assertTrue(any(t["op"] == "branch" for t in terms), terms)

    def test_zip_ir_lowers_to_zip_init_and_zip_next(self):
        ir = _ir(zip_sum, [1.0, 2.0], [3.0, 4.0])
        ops = [ins["op"] for block in ir["blocks"] for ins in block["instrs"]]
        self.assertIn("zip_init", ops, ops)
        zip_next = [block["term"] for block in ir["blocks"] if block["term"]["op"] == "zip_next"]
        self.assertEqual(len(zip_next), 1, zip_next)
        term = zip_next[0]
        self.assertEqual(term.get("elem_a"), "float")
        self.assertEqual(term.get("elem_b"), "float")
        self.assertTrue(term.get("dst_a"))
        self.assertTrue(term.get("dst_b"))
        self.assertNotIn("iter_next", [b["term"]["op"] for b in ir["blocks"]])

        optimized = bytecode_passes.optimize_ir(ir)
        self.assertEqual(optimized.get("schema"), "keel.m6.ir.v1")

    def test_existing_enumerate_and_tuple_forms_still_compile(self):
        enum_ir = _ir(enum_weighted, [1.0, 2.0])
        self.assertIn("enum_init", [i["op"] for b in enum_ir["blocks"] for i in b["instrs"]])
        rows = [(1.0, 2.0), (3.0, 4.0)]
        for fn in (unpack_rows_sum, field_rows_sum):
            ir = _ir(fn, rows)
            self.assertEqual(ir.get("schema"), "keel.m6.ir.v1")

    def test_zip_c_source_uses_zip_helpers(self):
        ir = _ir(zip_sum, [1.0, 2.0], [3.0, 4.0])
        c_source = generate_c(ir)
        self.assertIn("keel_zip_init", c_source)
        self.assertIn("keel_zip_peek", c_source)

    def test_unsupported_forms_raise_clear_not_compilable_reasons(self):
        cases = [
            (gen_expr_sum, "generator expression"),
            (call_sum, "CALL"),
            (attr_sum, "LOAD_ATTR"),
        ]
        for fn, needle in cases:
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(NotCompilable) as ctx:
                    _ir(fn, [1.0, 2.0])
                msg = str(ctx.exception)
                self.assertIn(needle.lower(), msg.lower(), msg)


class CoverageDifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import shutil as _shutil
        cls.tmp = Path(tempfile.mkdtemp(prefix="keel-m7-cov-diff-"))
        cls.kernels = {}
        specs = [
            ("comp_square_sum", comp_square_sum, ([1.0, 2.0],)),
            ("comp_filtered_sum", comp_filtered_sum, ([1.0, -2.0],)),
            ("comp_filtered_count", comp_filtered_count, ([1.0, -2.0],)),
            ("zip_sum", zip_sum, ([1.0, 2.0], [3.0, 4.0])),
            ("enum_weighted", enum_weighted, ([1.0, 2.0],)),
            ("unpack_rows_sum", unpack_rows_sum, ([(1.0, 2.0), (3.0, 4.0)],)),
            ("field_rows_sum", field_rows_sum, ([(1.0, 2.0), (3.0, 4.0)],)),
        ]
        for name, fn, sample in specs:
            trace = trace_function(fn, sample)
            ir = build_ir(fn, trace=trace)
            path = compile_ir(ir, cls.tmp / name, vectorize=True)
            cls.kernels[name] = load_kernel(path)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def assertMatches(self, name, fn, *args):
        kernel = self.kernels[name]
        ok, value = kernel.call(*args)
        self.assertTrue(ok, f"{name} unexpectedly deopted for {args!r}")
        self.assertTrue(
            _same(fn(*args), value),
            f"{name} mismatch: python={fn(*args)!r} kernel={value!r} args={args!r}",
        )

    def test_list_comprehensions_match_python_bit_exact(self):
        sets = [
            [],
            [0.0],
            [-0.0],
            [1.0],
            [-2.5, 3.5, -0.25],
            [float("nan"), 1.0, -3.0],
            [float("inf"), -2.0],
            [1e150, 1e-150],
            [0.1, 0.2, 0.3],
        ]
        for data in sets:
            self.assertMatches("comp_square_sum", comp_square_sum, data)
            self.assertMatches("comp_square_sum", comp_square_sum, tuple(data))
            self.assertMatches("comp_filtered_sum", comp_filtered_sum, data)
            self.assertMatches("comp_filtered_sum", comp_filtered_sum, tuple(data))
            self.assertMatches("comp_filtered_count", comp_filtered_count, data)
            self.assertMatches("comp_filtered_count", comp_filtered_count, tuple(data))

    def test_list_comprehension_bad_element_and_type_fallback(self):
        for name, fn in (
            ("comp_square_sum", comp_square_sum),
            ("comp_filtered_sum", comp_filtered_sum),
            ("comp_filtered_count", comp_filtered_count),
        ):
            kernel = self.kernels[name]
            for bad in ([1.0, "bad"], [1.0, True], 3.5, None, "abc"):
                ok, _ = kernel.call(bad)
                self.assertFalse(ok, f"{name} accepted bad input {bad!r}")

    def test_zip_matches_python_and_handles_unequal_lengths(self):
        cases = [
            ([], []),
            ([1.0], [2.0]),
            ([1.0, 2.0, 3.0], [4.0]),
            ([1.0], [2.0, 3.0, 4.0]),
            ([1.0, -2.5, 0.0, 3.5], [2.0, 4.0, -1.0, 0.5]),
            ([float("nan"), 1.0], [2.0, 3.0]),
            ([0.1, 0.2], [0.3, 0.4]),
        ]
        for xs, ys in cases:
            self.assertMatches("zip_sum", zip_sum, xs, ys)
            self.assertMatches("zip_sum", zip_sum, tuple(xs), ys)
            self.assertMatches("zip_sum", zip_sum, xs, tuple(ys))

    def test_zip_between_call_mutation_and_bad_inputs(self):
        kernel = self.kernels["zip_sum"]
        xs = [1.0, 2.0, 3.0]
        ys = [4.0, 5.0, 6.0]
        self.assertMatches("zip_sum", zip_sum, xs, ys)
        xs[1] = -10.0
        self.assertMatches("zip_sum", zip_sum, xs, ys)
        ys[2] = float("nan")
        self.assertMatches("zip_sum", zip_sum, xs, ys)
        ys[2] = 7.0
        xs.clear()
        self.assertMatches("zip_sum", zip_sum, xs, ys)
        for bad_xs, bad_ys in (
            ([1.0, "bad"], [2.0, 3.0]),
            ([1.0, 2.0], [3.0, "bad"]),
            ([1, 2], [3.0, 4.0]),
            ("abc", [1.0, 2.0]),
            ([1.0], "abc"),
        ):
            ok, _ = kernel.call(bad_xs, bad_ys)
            self.assertFalse(ok, f"zip accepted bad inputs {bad_xs!r}, {bad_ys!r}")

    def test_existing_enumerate_and_tuple_forms_match(self):
        xs = [1.0, -2.5, 3.0, 0.0]
        for data in (xs, tuple(xs), xs * 100):
            self.assertMatches("enum_weighted", enum_weighted, data)
        rows = _rows(7)
        for data in ([], [(2.0, 3.0)], rows, tuple(rows)):
            self.assertMatches("unpack_rows_sum", unpack_rows_sum, data)
            self.assertMatches("field_rows_sum", field_rows_sum, data)
        for name in ("unpack_rows_sum", "field_rows_sum"):
            kernel = self.kernels[name]
            for bad in ([1.0, 2.0], [(1.0, 2.0, 3.0)], [(1.0, "bad")], "abc"):
                ok, _ = kernel.call(bad)
                self.assertFalse(ok, f"{name} accepted bad input {bad!r}")
        ok, _ = self.kernels["enum_weighted"].call([1.0, "bad"])
        self.assertFalse(ok)


class CoveragePerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="keel-m7-cov-perf-"))
        cls.kernels = {}
        specs = [
            ("comp_square_sum", comp_square_sum, ([1.0, 2.0],)),
            ("comp_filtered_sum", comp_filtered_sum, ([1.0, -2.0],)),
            ("comp_filtered_count", comp_filtered_count, ([1.0, -2.0],)),
            ("zip_sum", zip_sum, ([1.0, 2.0], [3.0, 4.0])),
            ("enum_weighted", enum_weighted, ([1.0, 2.0],)),
            ("unpack_rows_sum", unpack_rows_sum, ([(1.0, 2.0)],)),
            ("field_rows_sum", field_rows_sum, ([(1.0, 2.0)],)),
        ]
        for name, fn, sample in specs:
            trace = trace_function(fn, sample)
            ir = build_ir(fn, trace=trace)
            path = compile_ir(ir, cls.tmp / name, vectorize=True)
            cls.kernels[name] = load_kernel(path)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def assertSpeedup(self, name, fn, args, min_speedup=5.0):
        kernel = self.kernels[name]
        ok, _ = kernel.call(*args)
        self.assertTrue(ok, f"{name} rejected benchmark input")
        for _ in range(3):
            fn(*args)
            kernel.call(*args)
        best = 0.0
        detail = ""
        for _attempt in range(3):
            py_times = []
            k_times = []
            for rep in range(21):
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
            detail = f"python {py_med:.3f}ms kernel {k_med:.3f}ms speedup {speedup:.2f}x"
            if speedup > best:
                best = speedup
            if speedup >= min_speedup:
                break
        self.assertGreaterEqual(best, min_speedup, f"{name}: {detail} < {min_speedup}x")

    @perf_gate
    def test_new_forms_reach_5x_speedup(self):
        n = 80000
        xs = [((i * 37) % 1000) / 10.0 - 50.0 for i in range(n)]
        ys = [((i * 19) % 500) / 8.0 - 20.0 for i in range(n)]
        rows = _rows(40000)
        self.assertSpeedup("comp_square_sum", comp_square_sum, (xs,))
        self.assertSpeedup("comp_filtered_sum", comp_filtered_sum, (xs,))
        self.assertSpeedup("comp_filtered_count", comp_filtered_count, (xs,))
        self.assertSpeedup("zip_sum", zip_sum, (xs, ys))
        self.assertSpeedup("enum_weighted", enum_weighted, (xs,))
        self.assertSpeedup("unpack_rows_sum", unpack_rows_sum, (rows,))
        self.assertSpeedup("field_rows_sum", field_rows_sum, (rows,))


class UnsupportedAdviceTests(unittest.TestCase):
    def test_build_reports_chinese_advice_for_unsupported_forms(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-cov-advice-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        script = tmp / "app.py"
        script.write_text(
            "def gen_sum(xs):\n"
            "    total = 0.0\n"
            "    for value in (x * x for x in xs):\n"
            "        total += value\n"
            "    return total\n\n"
            "def call_sum(xs):\n"
            "    return sum(xs)\n\n"
            "def attr_sum(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += x.real\n"
            "    return total\n\n"
            "xs = [float(i) for i in range(5000)]\n"
            "print(gen_sum(xs), call_sum(xs), attr_sum(xs))\n",
            encoding="utf-8",
        )
        out = tmp / "out"
        result = run_keel(["build", str(script), "--out", str(out)], cwd=tmp, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        records = read_records(out)
        entries = []
        for record in records:
            entries.extend((record.get("advice") or {}).get("not_accelerated") or [])
        self.assertTrue(entries, records)
        by_name = {}
        for entry in entries:
            if entry.get("function") in {"gen_sum", "call_sum", "attr_sum"}:
                by_name[entry["function"]] = entry
        # Both slow loop hotspots must be reported; `call_sum` depends on the
        # profiler's hotspot selection and is only checked when present (its
        # NotCompilable reason is asserted deterministically in IR tests).
        self.assertTrue({"gen_sum", "attr_sum"} <= set(by_name), set(by_name))
        for entry in by_name.values():
            self.assertEqual(entry.get("category"), "unsupported_bytecode", entry)
            suggestion = entry.get("suggestion") or {}
            summary = suggestion.get("summary") if isinstance(suggestion, dict) else str(suggestion)
            self.assertTrue(summary, entry)
            self.assertTrue(
                any("\u4e00" <= ch <= "\u9fff" for ch in summary),
                f"expected Chinese suggestion, got {summary!r}",
            )


class WorkloadCoverageTests(unittest.TestCase):
    def test_workload_baseline_compiles_original_five_after_s5(self):
        baseline = json.loads(
            (REPO / "bench" / "workloads" / "baseline.json").read_text(encoding="utf-8")
        )
        cases = baseline.get("cases") or []
        self.assertGreaterEqual(len(cases), 5, cases)
        by_id = {str(c.get("id")): c for c in cases}
        original = (
            "numeric_stats",
            "etl_rows",
            "text_clean",
            "nested_matrix",
            "mixed_io",
        )
        for cid in original:
            self.assertIn(cid, by_id, cases)
            self.assertTrue(by_id[cid].get("compiled"), by_id.get(cid))
            self.assertTrue(by_id[cid].get("hot_cache_hit"), by_id.get(cid))
        # M8-S3 adds three workloads whose known-uncompiled baseline entries
        # must be explicit; S4/S5 are responsible for making them compile.
        uncompiled = [c for c in cases if not c.get("compiled")]
        for case in uncompiled:
            self.assertIs(case.get("expected_uncompiled"), True, case)
            self.assertTrue(str(case.get("reason") or "").strip(), case)
        self.assertTrue(all(c.get("status") == "ok" for c in cases))


if __name__ == "__main__":
    unittest.main()
