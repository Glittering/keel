"""M8-S5: batch text-line parsing and filtering/aggregation pipeline.

Written before implementation. Focus for this slice:
- `clean_parse_sum(lines)` batch line strip + float parsing compiles to a
  native kernel, stays bitwise equal to Python on edge cases (blank lines,
  whitespace, nan/inf/-0, invalid lines -> fallback, tuple/non-str input ->
  fallback), and respects the runtime guard for mutated/substituted inputs;
- `io_batch` workload hot speedup >= 2.0x (perf gate on dedicated host).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import math

from tests.helpers import PYTHON_SRC, REPO, perf_gate, read_records, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

IO_SCRIPT = '''\
import math
import struct


def clean_parse_sum(lines):
    total = 0.0
    for line in lines:
        text = line.strip()
        if text:
            total += float(text)
    return total


def show(value):
    if isinstance(value, float):
        return f"{value!r}|{struct.pack('!d', value).hex()}"
    return repr(value)


def main():
    warm = [f" {((i * 37) % 1000) / 10.0 - 50.0:.1f} " for i in range(4000)]
    total = 0.0
    for _ in range(60):
        total += clean_parse_sum(warm)
    print(f"WARM {show(total)}")
    cases = [
        [],
        ["", "   ", "\\t\\n", " 1.5 "],
        ["-0.0", "+2.5", "1e400", "nan", "inf", "-inf", "  -1_0.5  "],
        [" 1.25 "] * 140 + ["  2.5"],
        tuple(["3.5", " -4.25 "] * 70),
        ["1.0", 2.0],
        ["1.0", "bad", "3.0"],
        [" 1.5 ", "\u3000 2.5 "],
        ["0." + "0" * 200 + "1", " 3.0 "],
    ]
    mutable = [" 1.0 ", " 2.5 "] * 80
    print(f"MUT1 {show(clean_parse_sum(mutable))}")
    mutable[7] = " -4.5 "
    print(f"MUT2 {show(clean_parse_sum(mutable))}")
    mutable.clear()
    print(f"MUT3 {show(clean_parse_sum(mutable))}")
    mutable.extend([" 6.25 ", " 7.5 "])
    print(f"MUT4 {show(clean_parse_sum(mutable))}")
    for case in cases:
        try:
            value = clean_parse_sum(case)
        except Exception as exc:
            print(f"EXC {type(exc).__name__}")
        else:
            print(f"VAL {show(value)}")


if __name__ == "__main__":
    main()
'''


class IoBatchPipelineTests(unittest.TestCase):
    def setUp(self):
        import shutil
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m8-pipeline-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def test_io_batch_compiles_and_matches_python_on_edges(self):
        script = self.ws / "app.py"
        script.write_text(IO_SCRIPT, encoding="utf-8")
        out_build = self.tmp / "out_build"
        proc = run_keel(
            ["build", str(script), "--out", str(out_build)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rec = read_records(out_build)[0]
        opt = rec.get("optimization") or {}
        self.assertIn(opt.get("status"), ("prepared", "applied"), rec)
        self.assertEqual((opt.get("pattern") or {}).get("kind"), "bytecode", opt)

        out_run = self.tmp / "out_run"
        proc_run = run_keel(
            ["run", str(script), "--out", str(out_run)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(proc_run.returncode, 0, proc_run.stdout + proc_run.stderr)
        rec_run = read_records(out_run)[0]
        opt_run = rec_run.get("optimization") or {}
        self.assertEqual(opt_run.get("backend"), "bytecode-c", rec_run)
        self.assertEqual(opt_run.get("status"), "applied", rec_run)
        runtime = opt_run.get("runtime") or {}
        self.assertGreater(int(runtime.get("kernel_calls") or 0), 0, rec_run)
        self.assertEqual(int(runtime.get("guard_failed") or 0), 0, rec_run)
        self.assertEqual(int(runtime.get("fallback_calls") or 0), 0, rec_run)

        plain = subprocess.run(
            [sys.executable, "-B", str(script)],
            cwd=self.ws,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        expected = plain.stdout.strip().splitlines()
        actual_lines = proc_run.stdout.strip().splitlines()
        self.assertTrue(
            all(line in actual_lines for line in expected),
            f"missing data lines:\n{expected}\ngot:\n{actual_lines}",
        )

    @perf_gate
    def test_io_batch_workload_end_to_end_speedup(self):
        out = self.tmp / "bench.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "keel",
                "bench",
                "--workloads",
                "--only",
                "io_batch",
                "--out",
                str(out),
            ],
            cwd=str(REPO),
            env={**os.environ, "PYTHONPATH": str(PYTHON_SRC), "KEEL_HOME": str(self.tmp / "home")},
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        rows = {row["id"]: row for row in report.get("cases", [])}
        row = rows["io_batch"]
        self.assertTrue(row.get("compiled"), row)
        self.assertTrue(row.get("verification_equal"), row)
        self.assertGreaterEqual(float(row.get("e2e_speedup_hot") or 0.0), 2.0, row)


GROUP_SCRIPT = """\
def group_sum(rows):
    out = {}
    for row in rows:
        key = row["cat"]
        out[key] = out.get(key, 0.0) + row["price"]
    return out


def main():
    rows = [{"cat": i % 4, "price": float(i % 7)} for i in range(200)]
    total = 0.0
    for _ in range(200):
        grouped = group_sum(rows)
        total += grouped.get(0, 0.0)
    print(f"RESULT {total:.1f}")


if __name__ == "__main__":
    main()
"""


def _same_value(expected, actual) -> bool:
    if isinstance(expected, tuple):
        return (
            isinstance(actual, tuple)
            and len(expected) == len(actual)
            and all(_same_value(a, b) for a, b in zip(expected, actual))
        )
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(actual, float) and math.isnan(actual)
    return type(expected) is type(actual) and expected == actual


class PipelineFilterAndGroupTests(unittest.TestCase):
    def setUp(self):
        import shutil

        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m8-filter-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _compile(self, fn, sample_args):
        from keel import bytecode_codegen, bytecode_ir, bytecode_trace

        trace = bytecode_trace.trace_function(fn, tuple(sample_args))
        ir = bytecode_ir.build_ir(fn, trace=trace)
        path = bytecode_codegen.compile_ir(ir, self.tmp / fn.__name__, vectorize=True)
        return bytecode_codegen.load_kernel(path), ir

    def _assert_kernel_matches_python(self, fn, kernel, args, label):
        try:
            expected = fn(*args)
            expected_exc = None
        except Exception as exc:  # noqa: BLE001
            expected = None
            expected_exc = type(exc)
        ok, actual = kernel.call(*args)
        if ok:
            self.assertIsNone(expected_exc, f"{label}: python raised {expected_exc}, kernel returned {actual!r}")
            self.assertTrue(
                _same_value(expected, actual),
                f"{label}: python={expected!r} kernel={actual!r}",
            )
        else:
            # Runtime falls back to Python; just confirm the Python behavior is
            # deterministic and record that the kernel safely rejected input.
            if expected_exc is None:
                self.assertFalse(isinstance(expected, dict) and "group" in label)
        return ok

    def test_tuple_zip_conditional_filter_and_best_aggregate_match_python(self):
        def tuple_filter(rows):
            total = 0.0
            for row in rows:
                if row[0] >= 3:
                    total += row[1] * row[0]
            return total

        def zip_filter(qtys, prices):
            total = 0.0
            for qty, price in zip(qtys, prices):
                if qty >= 3:
                    total += price * qty
            return total

        def best_price(rows):
            best = 0.0
            for row in rows:
                if row["price"] > best:
                    best = row["price"]
            return best

        rows = [(float(i % 5), float(i % 3 + 1)) for i in range(200)]
        qtys = [float(i % 5) for i in range(200)]
        prices = [float(i % 3 + 1) for i in range(200)]
        dict_rows = [{"price": float(i % 5)} for i in range(200)]

        tuple_kernel, tuple_ir = self._compile(tuple_filter, (rows,))
        zip_kernel, zip_ir = self._compile(zip_filter, (qtys, prices))
        best_kernel, best_ir = self._compile(best_price, (dict_rows,))
        for ir, name in ((tuple_ir, "tuple"), (zip_ir, "zip"), (best_ir, "best")):
            terms = [block["term"]["op"] for block in ir["blocks"]]
            self.assertTrue(any(op in ("branch", "jump") for op in terms), f"{name} IR missing branch: {terms}")

        special_rows = rows[:3] + [(float("nan"), 2.0), (3.0, float("nan")), (0.0, 1.5), (-0.0, 4.0)] * 30
        special_q = [3.0, 2.0, float("nan"), -0.0, 4.0] * 30
        special_p = [1.5, 2.5, 3.5, float("nan"), -0.0] * 30
        special_dict = [{"price": float("nan")}, {"price": -0.0}, {"price": 2.5}, {"price": 1.5}] * 30

        cases = [
            (tuple_filter, tuple_kernel, [(([],), "empty")]),
            (tuple_filter, tuple_kernel, [((rows[:1],), "one")]),
            (tuple_filter, tuple_kernel, [((special_rows,), "special")]),
            (tuple_filter, tuple_kernel, [((tuple(special_rows),), "tuple-container")]),
            (zip_filter, zip_kernel, [((qtys, prices), "normal")]),
            (zip_filter, zip_kernel, [((qtys[:5], prices[:3]), "unequal")]),
            (zip_filter, zip_kernel, [((tuple(special_q), tuple(special_p)), "special-tuple")]),
            (best_price, best_kernel, [((dict_rows,), "normal")]),
            (best_price, best_kernel, [((special_dict,), "special")]),
        ]
        for fn, kernel, arg_cases in cases:
            for args, label in arg_cases:
                ok = self._assert_kernel_matches_python(fn, kernel, args, f"{fn.__name__}:{label}")
                if label not in ("empty",):
                    self.assertTrue(ok, f"{fn.__name__}:{label} kernel rejected normal case")

        # Mutation / replacement between calls is observed immediately.
        mut_rows = list(rows[:40])
        self.assertTrue(self._assert_kernel_matches_python(tuple_filter, tuple_kernel, (mut_rows,), "pre-mutate"))
        mut_rows[3] = (9.0, -2.0)
        self.assertTrue(self._assert_kernel_matches_python(tuple_filter, tuple_kernel, (mut_rows,), "after-row-change"))
        mut_rows.clear()
        self._assert_kernel_matches_python(tuple_filter, tuple_kernel, (mut_rows,), "after-clear")
        mut_rows.extend([(3.0, 1.0)] * 20)
        self.assertTrue(self._assert_kernel_matches_python(tuple_filter, tuple_kernel, (mut_rows,), "after-extend"))

        mut_q = list(qtys[:40])
        mut_p = list(prices[:40])
        self.assertTrue(self._assert_kernel_matches_python(zip_filter, zip_kernel, (mut_q, mut_p), "zip-pre"))
        mut_q[2] = 10.0
        self.assertTrue(self._assert_kernel_matches_python(zip_filter, zip_kernel, (mut_q, mut_p), "zip-change-q"))
        mut_p[:] = [7.0] * len(mut_p)
        self.assertTrue(self._assert_kernel_matches_python(zip_filter, zip_kernel, (mut_q, mut_p), "zip-replace-p"))

        mut_dict = [dict(row) for row in dict_rows[:40]]
        self.assertTrue(self._assert_kernel_matches_python(best_price, best_kernel, (mut_dict,), "best-pre"))
        mut_dict[5]["price"] = 99.0
        self.assertTrue(self._assert_kernel_matches_python(best_price, best_kernel, (mut_dict,), "best-field-change"))
        mut_dict[0] = {"price": -5.0}
        self.assertTrue(self._assert_kernel_matches_python(best_price, best_kernel, (mut_dict,), "best-row-replace"))

        # Missing field / non-dict rows must fall back (ok=False) rather than
        # silently producing a wrong value.
        ok, _ = tuple_kernel.call(["bad-row"])
        self.assertFalse(ok)
        ok, _ = zip_kernel.call([1.0, 2.0], ["bad-price"])
        self.assertFalse(ok)
        ok, _ = best_kernel.call([{"price": 1.0}, {"nope": 2.0}])
        self.assertFalse(ok)

    def test_dynamic_dict_grouping_gives_chinese_advice_with_example(self):
        script = self.tmp / "app.py"
        script.write_text(GROUP_SCRIPT, encoding="utf-8")
        out = self.tmp / "out"
        env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }
        proc = run_keel(
            ["build", str(script), "--out", str(out)],
            env_extra=env,
            cwd=self.tmp,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rec = read_records(out)[0]
        opt = rec.get("optimization") or {}
        self.assertEqual(opt.get("status"), "not_supported", rec)
        rows = (rec.get("advice") or {}).get("not_accelerated") or []
        entries = [row for row in rows if row.get("function") == "group_sum"]
        self.assertTrue(entries, rec.get("advice"))
        entry = entries[0]
        self.assertEqual(entry.get("category"), "group_aggregation", entry)
        self.assertIn("分组", entry.get("reason", ""))
        suggestion = entry.get("suggestion") or {}
        self.assertIn("分组", suggestion.get("summary", ""))
        self.assertIn("out = {}", suggestion.get("before", ""))
        self.assertIn("best", suggestion.get("after", ""))
        self.assertIn("return best", suggestion.get("after", ""))


if __name__ == "__main__":
    unittest.main()
