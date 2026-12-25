"""M6-S7 tests: container specialization and data layout.

Covers:
- type feedback records container layouts and dict field names/types;
- numeric list[float]/list[int] direct iteration remains zero-copy;
- list[dict] field access (`r["price"] * r["qty"]`) lowers to columnar shadow
  SoA iteration + field_get and runs >=3x faster than CPython without changing
  the user source;
- list[tuple] unpacking (`for price, qty in pairs`) uses the same shadow layout;
- mixed/unstable shapes are rejected with a reason, runtime guards fall back on
  wrong/missing fields, and in-place mutations between calls are re-read
  (repacked) or safely fall back;
- bytecode_opt arg specs and the verifier understand dict/tuple-row layouts and
  the end-to-end `keel build` / warm `keel run` pipeline accelerates business
  code unchanged.
"""

from __future__ import annotations

import copy
import math
import shutil
import statistics
import tempfile
import time
import unittest
from pathlib import Path

from keel import bytecode_opt
from keel import _bc_verify
from keel.bytecode_codegen import compile_ir, generate_c, load_kernel
from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function
from tests.helpers import CI_SHARED_RUNNER, read_records, run_keel


def sum_floats(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


def sum_ints(xs):
    total = 0
    for x in xs:
        total += x
    return total


def total_price(rows):
    total = 0.0
    for r in rows:
        total += r["price"] * r["qty"]
    return total


def weighted_pairs(pairs):
    total = 0.0
    for price, qty in pairs:
        total += price * qty
    return total


def discounted_total(rows):
    total = 0.0
    count = 0
    for r in rows:
        if r["qty"] > 1.0:
            total += r["price"] * r["qty"]
            count += 1
    return total, count


def active_total(rows):
    total = 0.0
    for r in rows:
        if r["active"]:
            total += r["price"]
    return total


def int_qty_total(rows):
    total = 0
    for r in rows:
        total += r["qty"]
    return total


def _ir(fn, *args):
    trace = trace_function(fn, args)
    return build_ir(fn, trace=trace)


def _make_kernel(testcase, fn, args):
    tmp = Path(tempfile.mkdtemp(prefix="keel-bc-s7-"))
    testcase.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    trace = trace_function(fn, args)
    ir = build_ir(fn, trace=trace)
    path = compile_ir(ir, tmp / "build")
    return load_kernel(path)


def _rows(n=100000):
    return [
        {"price": float(i % 23) * 0.5, "qty": float(i % 7)}
        for i in range(n)
    ]


def _pairs(n=100000):
    return [(float(i % 23) * 0.5, float(i % 7)) for i in range(n)]


class LayoutIRTests(unittest.TestCase):
    def test_trace_records_numeric_dict_tuple_layouts(self):
        xs_trace = trace_function(sum_floats, ([1.0, 2.0],))
        self.assertEqual(
            xs_trace.get("container_layouts", {}).get("xs"),
            {"container": "list", "elem": "float"},
        )
        ints_trace = trace_function(sum_ints, ([1, 2],))
        self.assertEqual(
            ints_trace.get("container_layouts", {}).get("xs"),
            {"container": "list", "elem": "int"},
        )
        rows_trace = trace_function(
            total_price, ([{"price": 1.0, "qty": 2.0}],)
        )
        self.assertEqual(
            rows_trace.get("container_layouts", {}).get("rows"),
            {
                "container": "list",
                "elem": "dict",
                "fields": {"price": "float", "qty": "float"},
            },
        )
        pairs_trace = trace_function(weighted_pairs, ([(1.0, 2.0)],))
        self.assertEqual(
            pairs_trace.get("container_layouts", {}).get("pairs"),
            {
                "container": "list",
                "elem": "tuple",
                "fields": ["float", "float"],
            },
        )

    def test_dict_list_ir_uses_field_get_and_record_layout(self):
        ir = _ir(total_price, [{"price": 1.0, "qty": 2.0}])
        self.assertEqual(ir["schema"], "keel.m6.ir.v1")
        layout = ir.get("container_layouts", {}).get("rows")
        self.assertEqual(layout.get("elem"), "dict")
        self.assertEqual(layout.get("fields"), {"price": "float", "qty": "float"})
        self.assertTrue(str(ir["vars"].get("r", "")).startswith("record<"))
        self.assertIn("price:float", ir["vars"]["r"])
        self.assertIn("qty:float", ir["vars"]["r"])

        instrs = [ins for b in ir["blocks"] for ins in b["instrs"]]
        field_gets = [ins for ins in instrs if ins.get("op") == "field_get"]
        self.assertEqual({ins.get("field") for ins in field_gets}, {"price", "qty"})
        self.assertTrue(all(ins.get("type") == "float" for ins in field_gets))
        self.assertTrue(all("slot" in ins for ins in field_gets))
        self.assertFalse(any(ins.get("op") == "subscr" for ins in instrs))
        iter_inits = [ins for ins in instrs if ins.get("op") == "iter_init"]
        self.assertEqual(len(iter_inits), 1)
        self.assertEqual(iter_inits[0].get("layout", {}).get("kind"), "dict")
        self.assertEqual(
            [f["name"] for f in iter_inits[0]["layout"]["fields"]],
            ["price", "qty"],
        )
        terms = [b["term"] for b in ir["blocks"]]
        iter_next = [t for t in terms if t.get("op") == "iter_next"]
        self.assertEqual(len(iter_next), 1)
        self.assertTrue(str(iter_next[0].get("elem", "")).startswith("record<"))

    def test_tuple_list_ir_uses_unpacked_field_get(self):
        ir = _ir(weighted_pairs, [(1.0, 2.0)])
        layout = ir.get("container_layouts", {}).get("pairs")
        self.assertEqual(layout.get("elem"), "tuple")
        self.assertEqual(layout.get("fields"), ["float", "float"])
        self.assertEqual(ir["vars"].get("price"), "float")
        self.assertEqual(ir["vars"].get("qty"), "float")

        instrs = [ins for b in ir["blocks"] for ins in b["instrs"]]
        field_gets = [ins for ins in instrs if ins.get("op") == "field_get"]
        self.assertEqual({ins.get("field") for ins in field_gets}, {"0", "1"})
        self.assertEqual({ins.get("slot") for ins in field_gets}, {0, 1})
        self.assertTrue(all(ins.get("type") == "float" for ins in field_gets))
        self.assertFalse(any(ins.get("op") == "subscr" for ins in instrs))
        iter_inits = [ins for ins in instrs if ins.get("op") == "iter_init"]
        self.assertEqual(len(iter_inits), 1)
        self.assertEqual(iter_inits[0].get("layout", {}).get("kind"), "tuple")
        self.assertEqual(
            [f["type"] for f in iter_inits[0]["layout"]["fields"]],
            ["float", "float"],
        )
        terms = [b["term"] for b in ir["blocks"]]
        self.assertTrue(
            any(
                t.get("op") == "iter_next"
                and str(t.get("elem", "")).startswith("record<")
                for t in terms
            )
        )

    def test_numeric_list_codegen_stays_zero_copy(self):
        floats_c = generate_c(_ir(sum_floats, [1.0, 2.0]))
        self.assertIn("keel_iter_next_f", floats_c)
        floats_body = floats_c.split("int keel_bc_call", 1)[1]
        self.assertNotIn("keel_shadow_get", floats_body)
        ints_c = generate_c(_ir(sum_ints, [1, 2]))
        self.assertIn("keel_iter_next_i", ints_c)
        ints_body = ints_c.split("int keel_bc_call", 1)[1]
        self.assertNotIn("keel_shadow_get", ints_body)

        kernel = _make_kernel(self, sum_floats, ([1.0, 2.0],))
        for data in ([], [1.5], [1.0, -2.5, 3.25], (2.0, 4.0)):
            ok, value = kernel.call(data)
            self.assertTrue(ok)
            self.assertEqual(value, sum_floats(data))
        ok, _ = kernel.call([1.0, 2])
        self.assertFalse(ok)

        int_kernel = _make_kernel(self, sum_ints, ([1, 2],))
        for data in ([], [1], [3, -2, 10], (5, 7)):
            ok, value = int_kernel.call(data)
            self.assertTrue(ok)
            self.assertIs(type(value), int)
            self.assertEqual(value, sum_ints(data))
        ok, _ = int_kernel.call([1, 2.0])
        self.assertFalse(ok)

    def test_mixed_or_unstable_shapes_are_rejected_with_reason(self):
        base_rows = trace_function(total_price, ([{"price": 1.0, "qty": 2.0}],))
        mixed_rows = copy.deepcopy(base_rows)
        mixed_rows["container_layouts"]["rows"]["fields"]["price"] = "mixed"
        with self.assertRaises(NotCompilable) as ctx:
            build_ir(total_price, trace=mixed_rows)
        self.assertIn("field", str(ctx.exception).lower())

        mixed_elems = copy.deepcopy(base_rows)
        mixed_elems["container_layouts"]["rows"] = {
            "container": "list",
            "elem": "mixed",
        }
        with self.assertRaises(NotCompilable) as ctx2:
            build_ir(total_price, trace=mixed_elems)
        self.assertIn("container", str(ctx2.exception).lower())

        base_pairs = trace_function(weighted_pairs, ([(1.0, 2.0)],))
        mixed_pairs = copy.deepcopy(base_pairs)
        mixed_pairs["container_layouts"]["pairs"]["fields"] = ["mixed", "float"]
        with self.assertRaises(NotCompilable) as ctx3:
            build_ir(weighted_pairs, trace=mixed_pairs)
        self.assertIn("container", str(ctx3.exception).lower())


class LayoutCodegenTests(unittest.TestCase):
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

    def assertBench(self, fn, *args, min_speedup=1.2, reps=5):
        kernel = _make_kernel(self, fn, args)
        ok, _ = kernel.call(*args)
        self.assertTrue(ok, "kernel rejected the benchmark input")
        fn(*args)
        kernel.call(*args)
        py_times = []
        k_times = []
        for rep in range(reps):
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

    def test_dict_list_field_sum_differential_and_speed(self):
        sample = [{"price": 1.5, "qty": 2.0}]
        c_source = generate_c(_ir(total_price, sample))
        self.assertIn("keel_shadow_get", c_source)
        self.assertIn("keel_record_get_f", c_source)
        data = _rows(120000)
        kernel = self.assertBench(total_price, data, min_speedup=3.0)

        cases = [
            [],
            [{"price": 2.0, "qty": 3.0}],
            [
                {"price": 1.5, "qty": 2.0},
                {"price": -0.5, "qty": 4.0},
                {"price": 0.0, "qty": 9.0},
            ],
            [
                {"price": 1.25, "qty": 2.0, "note": "extra"},
                {"price": 3.0, "qty": 1.5, "note": "ignored"},
            ],
            [
                {"price": float("nan"), "qty": 2.0},
                {"price": 1.0, "qty": 3.0},
            ],
        ]
        for case in cases:
            self.assertMatches(kernel, total_price, case)
        self.assertMatches(kernel, total_price, tuple(cases[3]))

        with self.assertRaises(KeyError):
            total_price([{"price": 1.0}])
        for bad in (
            [{"price": 1.0}],
            [{"price": 1, "qty": 2.0}],
            [{"price": 1.0, "qty": 2}],
            [{"price": 1.0, "qty": 2.0}, "bad"],
            "not-a-list",
            [1.0, 2.0],
        ):
            ok, _ = kernel.call(bad)
            self.assertFalse(ok, f"kernel must fall back for {bad!r}")
        # Python fallback still returns the exact value for an int field.
        fallback_rows = [{"price": 1, "qty": 2.0}]
        self.assertEqual(total_price(fallback_rows), 2.0)

    def test_dict_list_condition_multi_return_and_int_bool_fields(self):
        rows = [
            {"price": 1.5, "qty": 2.0},
            {"price": 4.0, "qty": 0.5},
            {"price": 2.0, "qty": 3.5},
        ]
        kernel = _make_kernel(self, discounted_total, (rows,))
        self.assertEqual(kernel.abi, "keel-bc-v2")
        for case in (
            [],
            rows,
            [{"price": 1.0, "qty": 1.0}],
            [{"price": 2.0, "qty": 5.0}, {"price": -1.0, "qty": 3.0}],
        ):
            self.assertMatches(kernel, discounted_total, case)
        ok, _ = kernel.call([{"price": 1.0}])
        self.assertFalse(ok)

        active_rows = [
            {"price": 1.5, "active": True},
            {"price": 2.0, "active": False},
            {"price": 3.0, "active": True},
        ]
        active_kernel = _make_kernel(self, active_total, (active_rows,))
        for case in (
            [],
            active_rows,
            [{"price": 2.0, "active": False}],
            [{"price": 1.0, "active": True}, {"price": 3.0, "active": True}],
        ):
            self.assertMatches(active_kernel, active_total, case)
        ok, _ = active_kernel.call([{"price": 1.0, "active": 1}])
        self.assertFalse(ok)

        int_rows = [{"qty": 2}, {"qty": 3}, {"qty": -1}]
        int_kernel = _make_kernel(self, int_qty_total, (int_rows,))
        for case in ([], int_rows, [{"qty": 10}], [{"qty": 2**40}, {"qty": 3}]):
            self.assertMatches(int_kernel, int_qty_total, case)
        ok, _ = int_kernel.call([{"qty": 2.0}])
        self.assertFalse(ok)
        ok, _ = int_kernel.call([{"qty": 2**70}])
        self.assertFalse(ok)

    def test_tuple_list_unpack_differential_and_speed(self):
        sample = [(1.5, 2.0)]
        c_source = generate_c(_ir(weighted_pairs, sample))
        self.assertIn("keel_shadow_get", c_source)
        self.assertIn("keel_record_get_f", c_source)
        data = _pairs(120000)
        kernel = self.assertBench(weighted_pairs, data, min_speedup=3.0)

        cases = [
            [],
            [(2.0, 3.0)],
            [(1.5, 2.0), (-0.5, 4.0), (0.0, 9.0)],
            [(1.25, 2.0), (3.0, 1.5)],
            [(float("nan"), 2.0), (1.0, 3.0)],
        ]
        for case in cases:
            self.assertMatches(kernel, weighted_pairs, case)
        self.assertMatches(kernel, weighted_pairs, tuple(cases[2]))

        for bad in (
            [(1.0, 2.0, 3.0)],
            [(1.0, 2)],
            [(1, 2.0)],
            [(1.0, "x")],
            [[1.0, 2.0]],
            ["ab"],
            "not-a-list",
        ):
            ok, _ = kernel.call(bad)
            self.assertFalse(ok, f"kernel must fall back for {bad!r}")

    def test_mutations_between_calls_repack_or_fallback(self):
        rows = [
            {"price": 1.0, "qty": 2.0},
            {"price": 3.0, "qty": 4.0},
        ]
        kernel = _make_kernel(self, total_price, (rows,))
        self.assertMatches(kernel, total_price, rows)
        # Same-type in-place mutation must be observed on the next call (the
        # shadow SoA is rebuilt from the live container, never stale).
        rows[0]["price"] = 10.0
        self.assertMatches(kernel, total_price, rows)
        self.assertEqual(total_price(rows), 32.0)
        rows.append({"price": 5.0, "qty": 1.0})
        self.assertMatches(kernel, total_price, rows)
        # Invalid field type triggers a safe fallback; Python still computes.
        rows[1]["qty"] = 2
        ok, _ = kernel.call(rows)
        self.assertFalse(ok)
        self.assertEqual(total_price(rows), 10.0 * 2.0 + 3.0 * 2 + 5.0 * 1.0)
        rows[1]["qty"] = 4.0
        self.assertMatches(kernel, total_price, rows)
        # Replacing the list contents also just rebuilds the shadow.
        rows[:] = [{"price": 7.0, "qty": 2.0}]
        self.assertMatches(kernel, total_price, rows)

        pairs = [(1.0, 2.0), (3.0, 4.0)]
        pair_kernel = _make_kernel(self, weighted_pairs, (pairs,))
        self.assertMatches(pair_kernel, weighted_pairs, pairs)
        pairs[0] = (10.0, 2.0)
        self.assertMatches(pair_kernel, weighted_pairs, pairs)
        pairs.append((5.0, 1.0))
        self.assertMatches(pair_kernel, weighted_pairs, pairs)
        pairs[1] = (3.0, 2)
        ok, _ = pair_kernel.call(pairs)
        self.assertFalse(ok)
        self.assertEqual(weighted_pairs(pairs), 10.0 * 2.0 + 3.0 * 2 + 5.0 * 1.0)
        pairs[1] = (3.0, 4.0)
        self.assertMatches(pair_kernel, weighted_pairs, pairs)

    def test_arg_spec_and_verifier_support_dict_and_tuple_rows(self):
        rows = [{"price": 1.0, "qty": 2.0}, {"price": 3.0, "qty": 4.0}]
        rows_spec = bytecode_opt.describe_args((rows,))
        self.assertEqual(rows_spec[0]["type"], "list")
        self.assertEqual(rows_spec[0]["elem"], "dict")
        self.assertEqual(rows_spec[0]["fields"], {"price": "float", "qty": "float"})
        self.assertEqual(rows_spec[0]["len"], 2)
        self.assertIsNone(bytecode_opt._arg_spec_issue(rows_spec))

        pairs = [(1.0, 2.0), (3.0, 4.0)]
        pairs_spec = bytecode_opt.describe_args((pairs,))
        self.assertEqual(pairs_spec[0]["type"], "list")
        self.assertEqual(pairs_spec[0]["elem"], "tuple")
        self.assertEqual(pairs_spec[0]["fields"], ["float", "float"])
        self.assertIsNone(bytecode_opt._arg_spec_issue(pairs_spec))

        mixed_spec = bytecode_opt.describe_args(([{"price": 1.0}, {"price": "x"}],))
        self.assertNotEqual(mixed_spec[0]["elem"], "dict")
        self.assertIsNotNone(bytecode_opt._arg_spec_issue(mixed_spec))

        for case_index, expected_len in ((0, 0), (1, 1), (2, 7)):
            args = _bc_verify._make_args(rows_spec, case_index, 7)
            self.assertEqual(len(args[0]), expected_len)
            for row in args[0]:
                self.assertIs(type(row), dict)
                self.assertEqual(set(row), {"price", "qty"})
                self.assertIs(type(row["price"]), float)
                self.assertIs(type(row["qty"]), float)
            pair_args = _bc_verify._make_args(pairs_spec, case_index, 7)
            self.assertEqual(len(pair_args[0]), expected_len)
            for row in pair_args[0]:
                self.assertIs(type(row), tuple)
                self.assertEqual(len(row), 2)
                self.assertTrue(all(type(v) is float for v in row))


class LayoutBuildTests(unittest.TestCase):
    SCRIPT = '''\
def total_price(rows):
    total = 0.0
    for r in rows:
        total += r["price"] * r["qty"]
    return total


n = 100000
rows = [{"price": float(i % 23) * 0.5, "qty": float(i % 7)} for i in range(n)]
print(round(total_price(rows), 3))
'''

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m6-layout-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.cache),
        }
        (self.ws / "app.py").write_text(self.SCRIPT, encoding="utf-8")

    def test_build_and_warm_run_accelerate_list_dict_business_code(self):
        out_build = self.tmp / "out-build"
        build = run_keel(
            ["build", "app.py", "--out", str(out_build)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn("已加速 1 个", build.stdout)
        self.assertIn("total_price", build.stdout)
        rec = read_records(out_build)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "prepared", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertEqual(opt["function"], "total_price")
        self.assertTrue(opt["benchmark"]["accepted"])
        adv = rec["advice"]
        self.assertEqual(adv["not_accelerated"], [])
        self.assertEqual(adv["accelerated"][0]["function"], "total_price")
        if not CI_SHARED_RUNNER:
            # Shared CI runners are virtualized and timing ratios swing
            # (D048/D056); dedicated hosts still enforce the 3x target.
            self.assertGreaterEqual(opt["benchmark"]["speedup"], 3.0, opt["benchmark"])
            self.assertGreaterEqual(adv["accelerated"][0]["speedup"], 3.0)

        out_run = self.tmp / "out-run"
        run = run_keel(
            ["run", "app.py", "--out", str(out_run)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(
            run.stdout.splitlines()[0].strip(),
            build.stdout.splitlines()[0].strip(),
        )
        rec_run = read_records(out_run)[0]
        opt_run = rec_run["optimization"]
        self.assertEqual(opt_run["status"], "applied", opt_run)
        self.assertTrue(opt_run["cache"]["hit"])
        self.assertGreaterEqual(opt_run["runtime"]["kernel_calls"], 1)
        self.assertEqual(opt_run["runtime"]["fallback_calls"], 0)
        self.assertEqual(rec_run["advice"]["accelerated"][0]["function"], "total_price")


if __name__ == "__main__":
    unittest.main()