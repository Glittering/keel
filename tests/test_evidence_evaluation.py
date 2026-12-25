"""M3 S3 tests: sandboxed differential, fuzz, guard and manual benchmark evaluation."""

from __future__ import annotations

import ast
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from keel import codegen, evidence, optimizer
from tests.helpers import EXAMPLES, REPO


def _compile_c(source: str, directory: Path, name: str) -> Path:
    cc = codegen.find_compiler()
    if not cc:
        raise unittest.SkipTest("no C compiler available")
    directory.mkdir(parents=True, exist_ok=True)
    source_path = directory / f"{name}.c"
    source_path.write_text(source, encoding="utf-8")
    ext = "dylib" if sys.platform == "darwin" else "so"
    library = directory / f"{name}.{ext}"
    flags = ["-O2", "-ffp-contract=off", "-fPIC"]
    flags.append("-dynamiclib" if sys.platform == "darwin" else "-shared")
    subprocess.run(
        [cc, *flags, "-o", str(library), str(source_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return library


WRONG_42_C = """#include <stdint.h>

double keel_kernel(const double* a0, const double* a1, int64_t n) {
    (void)a0;
    (void)a1;
    (void)n;
    return 42.0;
}
"""

BOUNDARY_ONLY_C = """#include <stdint.h>

double keel_kernel(const double* a0, const double* a1, int64_t n) {
    if (n == 0) {
        return 1.0;
    }
    double total = 0.0;
    for (int64_t i = 0; i < n; i++) {
        total += a0[i] * a1[i];
    }
    return total;
}
"""

BASE_DOT = """def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total
"""

WRONG_DOT = """def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y + 1.0
    return total
"""


class EvidenceEvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not codegen.find_compiler():
            raise unittest.SkipTest("no C compiler available")
        cls.tmp = Path(tempfile.mkdtemp(prefix="keel-evidence-eval-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        hello = EXAMPLES / "hello_hotloop.py"
        source = hello.read_text(encoding="utf-8")
        tree = ast.parse(source)
        node = next(
            item
            for item in tree.body
            if isinstance(item, ast.FunctionDef) and item.name == "dot"
        )
        pattern = optimizer.extract_pattern(node).to_dict()
        cls.good_lib = codegen.compile_kernel(pattern, cls.tmp / "good")
        cls.wrong42_lib = _compile_c(WRONG_42_C, cls.tmp / "wrong42", "wrong42")
        cls.boundary_lib = _compile_c(BOUNDARY_ONLY_C, cls.tmp / "boundary", "boundary")

    def _kernel_config(self, library: Path, **overrides):
        config = {
            "script": str(EXAMPLES / "hello_hotloop.py"),
            "function": "dot",
            "line": 19,
            "kernel_path": str(library),
            "shapes": [[200_000], [200_000]],
            "workspace": str(REPO),
            "seed": 7,
            "bench_reps": 7,
            "manual_reps": 9,
            "threshold": 1.2,
            "tolerance_pct": 15.0,
        }
        config.update(overrides)
        return config

    def test_good_kernel_passes_differential_fuzz_guard_and_benchmark(self):
        result = evidence.run_kernel_evaluation(
            self._kernel_config(self.good_lib)
        )
        self.assertNotIn("error", result, result)

        diff = result["differential"]
        self.assertEqual(diff["oracle"], "interpreted_python_vs_kernel")
        self.assertEqual(diff["status"], "pass", diff)
        self.assertEqual(diff["cases"], 3)
        self.assertEqual(diff["mismatches"], 0)
        self.assertEqual(diff["details"], [])

        fuzz = result["fuzz"]
        self.assertEqual(fuzz["status"], "pass", fuzz)
        self.assertEqual(fuzz["cases"], 12)
        self.assertEqual(fuzz["mismatches"], 0)
        self.assertEqual(fuzz["crashes"], 0)
        self.assertGreaterEqual(fuzz["guard_cases"], 4)
        self.assertGreaterEqual(fuzz["guard_rejections"], 3)
        self.assertEqual(fuzz["guard_failures"], 0)
        self.assertEqual(fuzz["details"], [])

        fallback = result["fallback"]
        self.assertEqual(fallback["triggered"], fuzz["guard_rejections"])
        reason_text = " ".join(fallback["reasons"]).lower()
        for needle in ("float32", "shape", "contiguous", "list"):
            self.assertIn(needle, reason_text, fallback["reasons"])

        bench = result["bench"]
        self.assertEqual(bench["status"], "pass", bench)
        self.assertEqual(bench["unit"], "median_ms")
        self.assertTrue(bench["same_machine"])
        self.assertTrue(bench["accepted"])
        self.assertGreaterEqual(bench["speedup"], 3.0, bench)
        self.assertLess(bench["candidate"], bench["baseline"])
        self.assertEqual(bench["threshold"], 1.2)
        manual = bench["manual"]
        self.assertTrue(manual["within_tolerance"], manual)
        self.assertLessEqual(manual["relative_error_pct"], 15.0, manual)
        self.assertTrue(manual["speedup"] > 0)

        # Acceptance #4: independently time the reported speedup in this
        # process and require it to agree with the bundle's manual check.
        independent = self._independent_speedup()
        reported = bench["speedup"]
        error_pct = abs(reported - independent) / independent * 100.0
        self.assertLessEqual(
            error_pct,
            15.0,
            f"reported {reported}x vs independent {independent}x ({error_pct:.2f}%)",
        )

    def _independent_speedup(self) -> float:
        import runpy

        import numpy as np

        namespace = runpy.run_path(
            str(EXAMPLES / "hello_hotloop.py"), run_name="keel_evidence_manual"
        )
        fn = namespace["dot"]
        kernel = codegen.load_kernel(self.good_lib, 2)
        rng = np.random.default_rng(505)
        arrays = [
            np.ascontiguousarray(rng.uniform(-2.0, 2.0, size=(200_000,)), dtype=np.float64)
            for _ in range(2)
        ]
        fn(*arrays)
        kernel(arrays)
        base_times: list[float] = []
        cand_times: list[float] = []
        for rep in range(9):
            if rep % 2 == 0:
                started = time.perf_counter_ns()
                fn(*arrays)
                base_times.append((time.perf_counter_ns() - started) / 1e6)
                started = time.perf_counter_ns()
                for _ in range(4):
                    kernel(arrays)
                cand_times.append((time.perf_counter_ns() - started) / 1e6 / 4)
            else:
                started = time.perf_counter_ns()
                for _ in range(4):
                    kernel(arrays)
                cand_times.append((time.perf_counter_ns() - started) / 1e6 / 4)
                started = time.perf_counter_ns()
                fn(*arrays)
                base_times.append((time.perf_counter_ns() - started) / 1e6)
        return statistics.median(base_times) / statistics.median(cand_times)

    def test_wrong_kernel_is_caught_by_differential(self):
        result = evidence.run_kernel_evaluation(
            self._kernel_config(self.wrong42_lib, bench_reps=3, manual_reps=3)
        )
        self.assertNotIn("error", result, result)
        diff = result["differential"]
        self.assertEqual(diff["status"], "fail", diff)
        self.assertEqual(diff["cases"], 3)
        self.assertEqual(diff["mismatches"], 3)
        self.assertTrue(diff["details"])
        reason = str(diff["details"][0]["reason"])
        self.assertIn("mismatch", reason)
        self.assertIn("42.0", reason)
        self.assertEqual(result["fuzz"]["status"], "fail", result["fuzz"])
        bench = result["bench"]
        self.assertEqual(bench["status"], "fail", bench)
        self.assertFalse(bench["accepted"])

    def test_fuzz_catches_boundary_only_wrong_kernel(self):
        result = evidence.run_kernel_evaluation(
            self._kernel_config(self.boundary_lib, bench_reps=3, manual_reps=3)
        )
        self.assertNotIn("error", result, result)
        self.assertEqual(result["differential"]["status"], "pass", result["differential"])
        fuzz = result["fuzz"]
        self.assertEqual(fuzz["status"], "fail", fuzz)
        self.assertGreaterEqual(fuzz["mismatches"], 1)
        self.assertTrue(any("1.0" in str(item.get("reason")) for item in fuzz["details"]))
        self.assertEqual(result["bench"]["status"], "fail")

    def test_patch_candidate_differential_vs_baseline(self):
        base = self.tmp / "patch_base.py"
        good = self.tmp / "patch_good.py"
        bad = self.tmp / "patch_bad.py"
        base.write_text(BASE_DOT, encoding="utf-8")
        good.write_text(BASE_DOT, encoding="utf-8")
        bad.write_text(WRONG_DOT, encoding="utf-8")
        config = {
            "script": str(base),
            "function": "dot",
            "line": 1,
            "shapes": [[64], [64]],
            "workspace": str(REPO),
            "seed": 11,
        }

        passed = evidence.run_patch_evaluation(
            {**config, "candidate": str(good)}
        )
        self.assertNotIn("error", passed, passed)
        self.assertEqual(passed["differential"]["oracle"], "baseline_vs_candidate")
        self.assertEqual(passed["differential"]["status"], "pass", passed["differential"])
        self.assertEqual(passed["differential"]["cases"], 3)
        self.assertEqual(passed["differential"]["mismatches"], 0)
        self.assertEqual(passed["fuzz"]["status"], "pass", passed["fuzz"])
        self.assertEqual(passed["fuzz"]["cases"], 12)
        self.assertEqual(passed["bench"]["status"], "not_applicable")
        self.assertEqual(passed["fallback"], {"triggered": 0, "reasons": {}})

        failed = evidence.run_patch_evaluation(
            {**config, "candidate": str(bad)}
        )
        self.assertNotIn("error", failed, failed)
        self.assertEqual(failed["differential"]["status"], "fail", failed["differential"])
        self.assertGreaterEqual(failed["differential"]["mismatches"], 1)
        self.assertEqual(failed["fuzz"]["status"], "fail", failed["fuzz"])
        self.assertGreaterEqual(failed["fuzz"]["mismatches"], 1)


if __name__ == "__main__":
    unittest.main()
