"""M7-S5 tests: string/text character loops in the bytecode backend.

Written before the implementation:

* trace/IR recognizes exact `str` arguments, `for ch in text` iteration
  (`str_iter_next`), `len(text)` (`str_len`) and `text[i]` (`str_char`)
  as Unicode code points (no one-character Python objects);
* constant single-character comparisons are lowered to code-point compares;
* differential results are bit-exact for ASCII, Chinese, emoji/non-BMP,
  combining marks, empty, whitespace/tab/newline and very long strings;
* non-str / bytes / str-subclass and mixed calls fall back safely;
* unsupported string methods (split/replace) raise a clear NotCompilable
  reason and produce Chinese advice in `keel build`;
* string loops reach >=5x over CPython; the real `strings` case compiles;
  the `text_clean` workload compiles and reaches >=2x end-to-end.
"""

from __future__ import annotations

import json
import math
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
from tests.helpers import CI_SHARED_RUNNER, REPO, read_records, run_keel, perf_gate


class _StrSub(str):
    pass


def char_scan(text):
    total = 0.0
    for ch in text:
        if ch != " ":
            total += 1.0
    return total


def char_index_scan(text):
    n = len(text)
    total = 0.0
    for i in range(n):
        ch = text[i]
        if ch != " ":
            total += 1.0
    return total


def count_a(text):
    total = 0
    for ch in text:
        if ch == "a":
            total += 1
    return total


def count_ge_m(text):
    total = 0.0
    for ch in text:
        if ch >= "m":
            total += 1.0
    return total


def count_space_tab_newline(text):
    total = 0.0
    for ch in text:
        if ch == " ":
            total += 1.0
        if ch == "\t":
            total += 1.0
        if ch == "\n":
            total += 1.0
    return total


def split_score(text):
    total = 0.0
    for word in text.split():
        total += len(word)
    return total


def replace_scan(text):
    cleaned = text.replace("a", " ")
    total = 0.0
    for ch in cleaned:
        if ch != " ":
            total += 1.0
    return total


def _same(expected, actual) -> bool:
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(actual, float) and math.isnan(actual)
    return type(actual) is type(expected) and actual == expected


def _ir(fn, *args):
    return build_ir(fn, trace=trace_function(fn, args))


def _compile(fn, sample_args, tmp: Path):
    trace = trace_function(fn, tuple(sample_args))
    ir = build_ir(fn, trace=trace)
    path = compile_ir(ir, tmp / "build", vectorize=True)
    return path, load_kernel(path)


SAMPLE_STRINGS = [
    "",
    " ",
    "a",
    "alpha beta",
    " a\tb\nc ",
    "中文 测试",
    "😀 a 🚀",
    "e\u0301 a",
    "é" * 300,
    "中" * 300,
    "x" * 5000,
    " ".join(["word"] * 400),
]


class StringIRTracingTests(unittest.TestCase):
    def test_char_loop_lowers_to_str_iter_next(self):
        ir = _ir(char_scan, "a b")
        self.assertEqual(ir.get("schema"), "keel.m6.ir.v1")
        ops = [ins["op"] for block in ir["blocks"] for ins in block["instrs"]]
        terms = [block["term"]["op"] for block in ir["blocks"]]
        self.assertIn("str_iter_init", ops, ops)
        self.assertEqual(terms.count("str_iter_next"), 1, terms)
        self.assertNotIn("iter_next", terms)
        self.assertEqual((ir.get("vars") or {}).get("text"), "str")
        c_source = generate_c(ir)
        self.assertIn("keel_str_iter_next", c_source)
        optimized = bytecode_passes.optimize_ir(ir)
        self.assertEqual(optimized.get("schema"), "keel.m6.ir.v1")

    def test_index_loop_lowers_to_str_len_and_str_char(self):
        ir = _ir(char_index_scan, "a b")
        ops = [ins["op"] for block in ir["blocks"] for ins in block["instrs"]]
        self.assertIn("str_len", ops, ops)
        self.assertIn("str_char", ops, ops)
        c_source = generate_c(ir)
        self.assertIn("keel_str_len", c_source)
        self.assertIn("keel_str_char", c_source)
        optimized = bytecode_passes.optimize_ir(ir)
        self.assertEqual(optimized.get("schema"), "keel.m6.ir.v1")

    def test_unsupported_string_methods_raise_clear_reason(self):
        for fn, method in ((split_score, "split"), (replace_scan, "replace")):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(NotCompilable) as ctx:
                    _ir(fn, "alpha beta")
                msg = str(ctx.exception).lower()
                self.assertIn("unsupported string method", msg)
                self.assertIn(method, msg)


class StringDifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="keel-m7-str-diff-"))
        cls.kernels = {}
        for name, fn in (
            ("char_scan", char_scan),
            ("char_index_scan", char_index_scan),
            ("count_a", count_a),
            ("count_ge_m", count_ge_m),
            ("count_space_tab_newline", count_space_tab_newline),
        ):
            _path, kernel = _compile(fn, ("a b",), cls.tmp / name)
            cls.kernels[name] = kernel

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

    def test_string_loops_match_python_bit_exact(self):
        fns = (
            ("char_scan", char_scan),
            ("char_index_scan", char_index_scan),
            ("count_a", count_a),
            ("count_ge_m", count_ge_m),
            ("count_space_tab_newline", count_space_tab_newline),
        )
        for text in SAMPLE_STRINGS:
            for name, fn in fns:
                with self.subTest(name=name, text=repr(text[:30]), length=len(text)):
                    self.assertMatches(name, fn, text)

    def test_non_str_and_subclass_fallback(self):
        for name, fn in (
            ("char_scan", char_scan),
            ("char_index_scan", char_index_scan),
            ("count_a", count_a),
        ):
            kernel = self.kernels[name]
            for bad in (b"abc", ["a", "b"], None, 123, _StrSub("abc")):
                ok, _ = kernel.call(bad)
                self.assertFalse(ok, f"{name} accepted bad input {bad!r}")

    def test_content_is_read_live_across_calls(self):
        for name, fn in (
            ("char_scan", char_scan),
            ("char_index_scan", char_index_scan),
            ("count_a", count_a),
        ):
            kernel = self.kernels[name]
            for text in ("   ", "a b c", "中文😀", "", " aa "):
                ok, value = kernel.call(text)
                self.assertTrue(ok, name)
                self.assertTrue(_same(fn(text), value), (name, text, value))


class StringPerformanceTests(unittest.TestCase):
    @perf_gate
    def test_string_loop_reaches_5x_speedup(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-str-perf-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        _path, kernel = _compile(char_scan, ("a b",), tmp)
        text = "alpha beta gamma delta epsilon " * 6000
        ok, _ = kernel.call(text)
        self.assertTrue(ok)
        for _ in range(3):
            char_scan(text)
            kernel.call(text)
        best = 0.0
        detail = ""
        for _attempt in range(3):
            py_times = []
            k_times = []
            for rep in range(21):
                if rep % 2 == 0:
                    start = time.perf_counter()
                    char_scan(text)
                    py_times.append((time.perf_counter() - start) * 1000.0)
                    start = time.perf_counter()
                    kernel.call(text)
                    k_times.append((time.perf_counter() - start) * 1000.0)
                else:
                    start = time.perf_counter()
                    kernel.call(text)
                    k_times.append((time.perf_counter() - start) * 1000.0)
                    start = time.perf_counter()
                    char_scan(text)
                    py_times.append((time.perf_counter() - start) * 1000.0)
            py_med = statistics.median(py_times)
            k_med = statistics.median(k_times)
            speedup = py_med / k_med if k_med > 0 else 0.0
            detail = f"python {py_med:.3f}ms kernel {k_med:.3f}ms speedup {speedup:.2f}x"
            if speedup > best:
                best = speedup
            if speedup >= 5.0:
                break
        self.assertGreaterEqual(best, 5.0, detail)


class StringBuildAndWorkloadTests(unittest.TestCase):
    def test_build_compiles_string_scan_and_reports_split_advice(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-str-build-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        good = tmp / "good.py"
        good.write_text(
            "def char_scan(text):\n"
            "    total = 0.0\n"
            "    for ch in text:\n"
            "        if ch != \" \":\n"
            "            total += 1.0\n"
            "    return total\n\n"
            "TEXT = 'alpha beta gamma delta epsilon ' * 2000\n"
            "if __name__ == '__main__':\n"
            "    print(f'RESULT {char_scan(TEXT):.1f}')\n",
            encoding="utf-8",
        )
        out = tmp / "out"
        built = run_keel(["build", str(good), "--out", str(out)], cwd=tmp, timeout=120)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        record = read_records(out)[0]
        self.assertEqual(record["optimization"]["status"], "prepared", record["optimization"])
        self.assertEqual(record["optimization"]["backend"], "bytecode-c")
        warm = run_keel(["run", str(good), "--out", str(out)], cwd=tmp, timeout=120)
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        self.assertIn("char_scan", warm.stdout)
        warm_record = read_records(out)[-1]
        self.assertEqual(warm_record["optimization"]["status"], "applied")
        self.assertIn("RESULT", warm_record.get("output", "") + str(warm.stdout) + str(warm_record))

        bad = tmp / "bad.py"
        bad.write_text(
            "def split_score(text):\n"
            "    total = 0.0\n"
            "    for word in text.split():\n"
            "        total += len(word)\n"
            "    return total\n\n"
            "TEXT = 'alpha beta gamma delta epsilon ' * 2000\n"
            "if __name__ == '__main__':\n"
            "    print(split_score(TEXT))\n",
            encoding="utf-8",
        )
        bad_out = tmp / "bad_out"
        res = run_keel(["build", str(bad), "--out", str(bad_out)], cwd=tmp, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        entries = []
        for rec in read_records(bad_out):
            entries.extend((rec.get("advice") or {}).get("not_accelerated") or [])
        by_name = {e["function"]: e for e in entries}
        self.assertIn("split_score", by_name, entries)
        entry = by_name["split_score"]
        self.assertEqual(entry.get("category"), "unsupported_bytecode", entry)
        self.assertIn("unsupported string method", str(entry.get("internal_reason", "")).lower(), entry)
        summary = (entry.get("suggestion") or {}).get("summary", "")
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in summary), summary)

    def test_strings_bench_case_compiles_and_reaches_5x(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-str-bench-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "strings.json"
        result = run_keel(
            ["bench", "--only", "strings", "--out", str(out)], timeout=180.0
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        case = json.loads(out.read_text(encoding="utf-8"))["cases"][0]
        self.assertTrue(case["compiled"], case)
        self.assertEqual(case["status"], "ok", case)
        if not CI_SHARED_RUNNER:
            self.assertGreaterEqual(float(case["python_speedup"]), 5.0, case)
        self.assertEqual(case["fallback_calls"], 0, case)

    def test_text_clean_workload_compiles_and_reaches_2x(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m7-str-e2e-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "text_clean.json"
        last_case = None
        best = 0.0
        # Shared-machine noise can spike the 3-rep median; take the best of up
        # to 3 fresh reports (same rule as the S4 paired benchmark helper).
        for attempt in range(3):
            result = run_keel(
                ["bench", "--workloads", "--only", "text_clean", "--out", str(out)],
                timeout=300.0,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            case = json.loads(out.read_text(encoding="utf-8"))["cases"][0]
            last_case = case
            self.assertTrue(case["compiled"], case)
            self.assertEqual(case["status"], "ok", case)
            self.assertEqual(case["fallback_calls"], 0, case)
            best = max(best, float(case["e2e_speedup_hot"]))
            if CI_SHARED_RUNNER or best >= 2.0:
                break
        if not CI_SHARED_RUNNER:
            self.assertGreaterEqual(best, 2.0, last_case)


if __name__ == "__main__":
    unittest.main()
