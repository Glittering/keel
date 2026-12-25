"""M5-P1 tests: wider native patterns + profile-free warm runs."""

from __future__ import annotations

import ast
import math
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import codegen, optimizer, runtime_opt
from tests.helpers import EXAMPLES, read_records, run_keel


def _pattern(source: str, name: str) -> dict:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return optimizer.extract_pattern(node).to_dict()
    raise AssertionError(f"def {name} not found")


def _load_fn(source: str, name: str):
    namespace: dict = {}
    exec(compile(source, "<test>", "exec"), namespace)
    return namespace[name]


class PatternKernelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m5-pat-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _compile_and_load(self, source: str, name: str, nargs: int):
        pattern = _pattern(source, name)
        path = codegen.compile_kernel(pattern, self.tmp / name)
        return codegen.load_kernel(path, nargs), pattern

    def test_index_loop_both_bound_forms_match_python(self):
        import numpy as np

        sources = {
            "idx_len": '''
def dot(a, b):
    total = 0.0
    for i in range(len(a)):
        total += a[i] * b[i]
    return total
''',
            "idx_n": '''
def dot(a, b):
    total = 0.0
    n = len(a)
    for i in range(n):
        total += a[i] * b[i]
    return total
''',
        }
        rng = np.random.default_rng(11)
        for key, source in sources.items():
            kernel, pattern = self._compile_and_load(source, "dot", 2)
            self.assertEqual(pattern["loop_kind"], "index")
            fn = _load_fn(source, "dot")
            for n in (0, 1, 17, 4096):
                a = rng.uniform(-3.0, 3.0, size=n).astype(np.float64)
                b = rng.uniform(-2.0, 2.0, size=n).astype(np.float64)
                self.assertEqual(kernel([a, b]), fn(a, b), (key, n))

    def test_multiple_accumulators_return_tuple(self):
        import numpy as np

        source = '''
def stats(a):
    s = 0.0
    sq = 0.0
    for x in a:
        s += x
        sq += x * x
    return s, sq
'''
        kernel, pattern = self._compile_and_load(source, "stats", 1)
        self.assertEqual(len(pattern["returns"]), 2)
        fn = _load_fn(source, "stats")
        rng = np.random.default_rng(5)
        for n in (0, 3, 5000):
            a = rng.uniform(-4.0, 4.0, size=n).astype(np.float64)
            got = kernel([a])
            want = fn(a)
            self.assertIsInstance(got, tuple)
            self.assertEqual(len(got), 2)
            for g, w in zip(got, want):
                self.assertEqual(g, float(w))

    def test_abs_max_and_ifexp_expressions_match_python(self):
        import numpy as np

        source = '''
def score(a):
    acc = 0.0
    for x in a:
        acc += abs(x) + max(x, 0.0) + (x if x > 0 else 0.0)
    return acc
'''
        kernel, _ = self._compile_and_load(source, "score", 1)
        fn = _load_fn(source, "score")
        rng = np.random.default_rng(3)
        for n in (0, 1, 13, 5000):
            a = rng.uniform(-5.0, 5.0, size=n).astype(np.float64)
            self.assertEqual(kernel([a]), fn(a), n)
        # NaN behaves like Python: comparisons are false, abs(NaN)=NaN
        a = np.array([1.0, float("nan"), -2.0], dtype=np.float64)
        got, want = kernel([a]), fn(a)
        self.assertTrue(math.isnan(got) and math.isnan(float(want)))

    def test_min_max_reductions_match_python(self):
        import numpy as np

        sources = {
            "max_if": '''
def peak(a):
    m = -1.0
    for x in a:
        if x > m:
            m = x
    return m
''',
            "min_call": '''
def trough(a):
    m = 1.0e9
    for x in a:
        m = min(m, x)
    return m
''',
            "max_call_index": '''
def peak_i(a):
    m = -5.0
    for i in range(len(a)):
        m = max(m, a[i])
    return m
''',
        }
        rng = np.random.default_rng(9)
        for key, source in sources.items():
            name = {"max_if": "peak", "min_call": "trough", "max_call_index": "peak_i"}[key]
            kernel, pattern = self._compile_and_load(source, name, 1)
            acc = pattern["accumulators"][0]
            self.assertIn(acc["op"], ("max", "min"))
            fn = _load_fn(source, name)
            for n in (0, 1, 31, 2000):
                a = rng.uniform(-4.0, 4.0, size=n).astype(np.float64)
                self.assertEqual(kernel([a]), fn(a), (key, n))
                self.assertEqual(kernel([a]), kernel([a]))

    def test_integer_kernel_matches_python_and_overflow_falls_back(self):
        import numpy as np

        source = '''
def isum(a, b):
    total = 0
    for x, y in zip(a, b):
        total += x * y
    return total
'''
        kernel, pattern = self._compile_and_load(source, "isum", 2)
        self.assertEqual(pattern["accumulators"][0]["kind"], "int")
        fn = _load_fn(source, "isum")
        rng = np.random.default_rng(13)
        for n in (0, 5, 2000):
            a = rng.integers(-50, 50, size=n).astype(np.int64)
            b = rng.integers(-50, 50, size=n).astype(np.int64)
            self.assertEqual(int(kernel([a, b])), int(fn(a, b)))

        # Overflow: kernel aborts and the guarded wrapper returns Python's value.
        big = np.full(5, 2**62, dtype=np.int64)
        two = np.full(5, 2, dtype=np.int64)
        with self.assertRaises(codegen.KernelAborted):
            kernel([big, two])

        plan = {
            "key": "k",
            "line": 1,
            "kernel_path": str(codegen.compile_kernel(pattern, self.tmp / "wrap")),
            "shapes": [[5], [5]],
            "pattern": pattern,
        }
        stats = runtime_opt.new_stats()
        wrapped = runtime_opt.wrap_with_kernel(fn, "isum", [plan], stats)
        self.assertEqual(wrapped(big, two), fn(big, two))
        self.assertEqual(stats["kernel_calls"], 0)
        self.assertEqual(stats["fallback_calls"], 1)
        self.assertTrue(
            any("overflow" in key.lower() for key in stats["reasons"]),
            stats["reasons"],
        )

    def test_guard_checks_dtype_from_pattern(self):
        import numpy as np

        pattern = _pattern('''
def isum(a):
    total = 0
    for x in a:
        total += x
    return total
''', "isum")
        plan = {"shapes": [[10]], "pattern": pattern}
        ok, reason = runtime_opt.guard_arrays((np.zeros(10, dtype=np.float64),), plan)
        self.assertFalse(ok)
        self.assertIn("int64", reason)
        ok, reason = runtime_opt.guard_arrays((np.zeros(10, dtype=np.int64),), plan)
        self.assertTrue(ok, reason)

        float_plan = {"shapes": [[10]]}
        ok, reason = runtime_opt.guard_arrays((np.zeros(10, dtype=np.int64),), float_plan)
        self.assertFalse(ok)
        self.assertIn("float64", reason)


class PatternIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m5-pat-it-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.out = self.tmp / "out"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }

    def _write(self, name: str, text: str) -> Path:
        path = self.ws / name
        path.write_text(text, encoding="utf-8")
        return path

    def _keel(self, *args: str):
        return run_keel(list(args), env_extra=self.env, cwd=self.ws, timeout=180)

    def test_optimize_me_example_accelerates_index_loop_and_explains_two(self):
        self._write("optimize_me.py", (EXAMPLES / "optimize_me.py").read_text(encoding="utf-8"))
        result = self._keel("build", "optimize_me.py", "--out", str(self.out))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已加速 1 个", result.stdout)
        self.assertIn("没加速 2 个", result.stdout)
        rec = read_records(self.out)[0]
        advice = rec["advice"]
        self.assertEqual(
            [item["function"] for item in advice["accelerated"]], ["dot_index"]
        )
        self.assertGreater(float(advice["accelerated"][0]["speedup"]), 1.2)
        by_name = {e["function"]: e for e in advice["not_accelerated"]}
        self.assertEqual(by_name["dot_int"]["category"], "int_accumulator")
        self.assertEqual(by_name["total_price"]["category"], "field_access_in_loop")
        for entry in advice["not_accelerated"]:
            self.assertIsNotNone(entry["suggestion"])
            ast.parse(entry["suggestion"]["after"])

    def test_warm_run_hits_cached_plan_without_profile(self):
        self._write("hot.py", (EXAMPLES / "hello_hotloop.py").read_text(encoding="utf-8"))
        first = self._keel("build", "hot.py", "--out", str(self.out))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        warm = self._keel("run", "hot.py", "--out", str(self.out))
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        self.assertIn("加速：`dot`", warm.stdout)

        recs = read_records(self.out)
        cold_rec, warm_rec = recs[-2], recs[-1]
        self.assertFalse(cold_rec["profile"].get("skipped"))
        self.assertTrue(cold_rec["profile"].get("available"))
        self.assertEqual(cold_rec["optimization"]["status"], "prepared")
        self.assertTrue(warm_rec["profile"].get("skipped"))
        self.assertFalse(warm_rec["profile"].get("available"))
        self.assertEqual(warm_rec["hotspot_source"], "cached plan")
        self.assertEqual(warm_rec["optimization"]["status"], "applied")
        adv = warm_rec["advice"]
        self.assertTrue(adv["available"])
        self.assertEqual(adv["accelerated"][0]["function"], "dot")
        self.assertEqual(adv["accelerated"][0]["cache"], "hit")
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("Hotspot source", report)
        self.assertIn("cached plan", report)

    def test_int64_kernel_end_to_end(self):
        script = '''\
import numpy as np


def isum(a, b):
    total = 0
    for x, y in zip(a, b):
        total += x * y
    return total


n = 200000
a = np.arange(n, dtype=np.int64) % 7
b = np.arange(n, dtype=np.int64) % 5
print(int(isum(a, b)))
'''
        self._write("isum.py", script)
        result = self._keel("build", "isum.py", "--out", str(self.out))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已加速 1 个", result.stdout)
        rec = read_records(self.out)[0]
        self.assertEqual(rec["optimization"]["status"], "prepared")
        self.assertGreater(float(rec["advice"]["accelerated"][0]["speedup"]), 1.2)


if __name__ == "__main__":
    unittest.main()
