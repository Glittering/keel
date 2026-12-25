"""M2 integration tests: observe -> prepare -> verify/benchmark -> cache -> apply/fallback."""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from keel import _verify, codegen
from tests.helpers import CI_SHARED_RUNNER, EXAMPLES, FIXTURES, read_records, run_keel


class M2IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.home),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def _run(self, script, out, extra_env=None, timeout=30.0):
        env = {**self.env, **(extra_env or {})}
        return run_keel(
            ["run", script, "--out", str(out)],
            env_extra=env,
            timeout=timeout,
        )

    def _record(self, out):
        records = read_records(out)
        self.assertEqual(len(records), 1, records)
        return records[0]

    def _cache_entries(self):
        if not self.cache.exists():
            return []
        return sorted(self.cache.glob("*/meta.json"))

    def test_hello_hotloop_prepares_then_applies_cached_kernel(self):
        # Acceptance #1: stable >=3x loop speedup, identical output.
        out1 = self.tmp / "out1"
        r1 = self._run("examples/hello_hotloop.py", out1)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertEqual(r1.stdout.count("dot=150000.000000"), 1, r1.stdout)
        rec1 = self._record(out1)
        self.assertEqual(rec1["status"], "ok")
        self.assertEqual(rec1["profile"]["top"][0]["func"], "dot")
        opt1 = rec1["optimization"]
        self.assertEqual(opt1["status"], "prepared", opt1)
        self.assertEqual(opt1["function"], "dot")
        self.assertEqual(opt1["line"], 19)
        self.assertEqual(opt1["backend"], "clang-llvm")
        self.assertIsNone(opt1["reason"])
        self.assertFalse(opt1["cache"]["hit"])
        key = opt1["cache"]["key"]
        self.assertTrue(key)
        cache_path = Path(opt1["cache"]["path"])
        self.assertTrue(cache_path.is_dir(), cache_path)
        self.assertTrue((cache_path / "meta.json").is_file())
        self.assertTrue((cache_path / "kernel.c").is_file())
        self.assertEqual(len(list(cache_path.glob("kernel.*"))), 2)
        self.assertIsNone(opt1.get("runtime"))
        bench = opt1["benchmark"]
        self.assertTrue(bench["same_machine"])
        self.assertTrue(bench["accepted"])
        if not CI_SHARED_RUNNER:
            # Shared CI runners are virtualized and timing ratios swing
            # (D048/D056); dedicated hosts still enforce the 3x target.
            self.assertGreaterEqual(bench["speedup"], 3.0, bench)
            self.assertLess(bench["kernel_median_ms"], bench["baseline_median_ms"])
        self.assertEqual(bench["threshold"], 1.2)
        self.assertEqual(opt1["verification"]["cases"], 3)
        self.assertTrue(opt1["verification"]["outputs_equal"])

        report1 = (out1 / "report.md").read_text(encoding="utf-8")
        self.assertIn("Optimization", report1)
        self.assertIn("prepared", report1)
        self.assertIn("speedup", report1.lower())
        self.assertIn("clang-llvm", report1)

        out2 = self.tmp / "out2"
        r2 = self._run("examples/hello_hotloop.py", out2)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(r2.stdout.count("dot=150000.000000"), 1, r2.stdout)
        rec2 = self._record(out2)
        self.assertEqual(rec2["status"], "ok")
        opt2 = rec2["optimization"]
        self.assertEqual(opt2["status"], "applied", opt2)
        self.assertEqual(opt2["function"], "dot")
        self.assertTrue(opt2["cache"]["hit"])
        self.assertEqual(opt2["cache"]["key"], key)
        runtime = opt2["runtime"]
        self.assertEqual(runtime["calls"], 1)
        self.assertEqual(runtime["kernel_calls"], 1)
        self.assertEqual(runtime["fallback_calls"], 0)
        self.assertGreaterEqual(runtime["guard_passed"], 1)
        self.assertEqual(runtime["guard_failed"], 0)
        self.assertEqual(opt2["benchmark"]["speedup"], bench["speedup"])
        self.assertTrue(opt2["verification"]["outputs_equal"])

        report2 = (out2 / "report.md").read_text(encoding="utf-8")
        self.assertIn("Optimization", report2)
        self.assertIn("applied", report2)
        self.assertIn("1/1", report2)

    def test_overall_warm_run_not_slower_than_baseline(self):
        # Acceptance #5: compile/benchmark cost is paid once while preparing
        # the cache; cached runs execute the script once and do not cost more
        # than the baseline run.
        samples = 7
        baseline_cpu = []
        warm_cpu = []
        paired_diffs = []

        # Prepare one cache entry, then interleave fresh-cache baseline runs
        # with warm cached runs. F013: wall time on a shared/loaded machine can
        # spike 3-4x from scheduler noise on either side, while child CPU time
        # (rusage, recorded in the same RunRecord) is stable and directly
        # measures the executed work this acceptance criterion is about.
        # F015/D021: under sustained background load CPU time can still drift
        # by ~2x across a run; compare adjacent pairs (alternating which side
        # goes first) and require the median paired difference to be <= 0 so
        # slow drift cancels instead of flipping the two independent medians.
        warm_setup = self._run("examples/hello_hotloop.py", self.tmp / "warm-setup")
        self.assertEqual(warm_setup.returncode, 0, warm_setup.stdout + warm_setup.stderr)
        for index in range(samples):
            base_out = self.tmp / f"base-{index}"
            base_env = {"KEEL_CACHE_DIR": str(self.tmp / f"base-cache-{index}")}
            warm_out = self.tmp / f"warm-{index}"

            def run_baseline():
                result = self._run("examples/hello_hotloop.py", base_out, extra_env=base_env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rec = self._record(base_out)
                self.assertEqual(rec["optimization"]["status"], "prepared")
                baseline_cpu.append(rec["quota_used"]["cpu_ms"])

            def run_warm():
                result = self._run("examples/hello_hotloop.py", warm_out)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rec = self._record(warm_out)
                self.assertEqual(rec["optimization"]["status"], "applied")
                warm_cpu.append(rec["quota_used"]["cpu_ms"])

            if index % 2 == 0:
                run_baseline()
                run_warm()
            else:
                run_warm()
                run_baseline()
            paired_diffs.append(warm_cpu[-1] - baseline_cpu[-1])

        diff_median = statistics.median(paired_diffs)
        self.assertLessEqual(
            diff_median,
            0.0,
            f"median warm-baseline cpu diff {diff_median:.2f}ms > 0 "
            f"(baseline={baseline_cpu}, warm={warm_cpu}, diffs={paired_diffs})",
        )

    def test_guard_falls_back_for_dtype_shape_noncontiguous_and_list(self):
        # Acceptance #2: guard failure -> Python fallback with correct output.
        prep = self._run(
            "tests/fixtures/guarded_dot.py", self.tmp / "prep"
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)
        prep_rec = self._record(self.tmp / "prep")
        self.assertEqual(prep_rec["optimization"]["status"], "prepared")
        key = prep_rec["optimization"]["cache"]["key"]

        cases = [
            ("dtype", "dot=150000.000000", ("dtype", "float32")),
            ("shape", "dot=75000.000000", ("shape",)),
            ("noncontiguous", "dot=150000.000000", ("contiguous",)),
            ("list", "dot=150000.000000", ("type", "ndarray")),
        ]
        for case, expected_line, needles in cases:
            with self.subTest(case=case):
                out = self.tmp / f"out-{case}"
                result = self._run(
                    "tests/fixtures/guarded_dot.py",
                    out,
                    extra_env={"KEEL_TEST_CASE": case},
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_line, result.stdout)
                rec = self._record(out)
                self.assertEqual(rec["status"], "ok")
                opt = rec["optimization"]
                self.assertEqual(opt["status"], "fallback", opt)
                self.assertTrue(opt["cache"]["hit"])
                self.assertEqual(opt["cache"]["key"], key)
                runtime = opt["runtime"]
                self.assertEqual(runtime["calls"], 1)
                self.assertEqual(runtime["kernel_calls"], 0)
                self.assertEqual(runtime["fallback_calls"], 1)
                self.assertGreaterEqual(runtime["guard_failed"], 1)
                reason_text = " ".join(runtime["reasons"]).lower()
                for needle in needles:
                    self.assertIn(needle, reason_text, runtime["reasons"])
                self.assertIn("fallback", result.stdout.lower())
                report = (out / "report.md").read_text(encoding="utf-8")
                self.assertIn("fallback", report.lower())
                for needle in needles:
                    self.assertIn(needle, report.lower())

    def test_cache_deletion_and_hardware_fingerprint_change_rebuild(self):
        # Acceptance #3: deleting the cache or changing hardware fingerprint
        # triggers an automatic rebuild on the next run.
        env_a = {"KEEL_HW_FINGERPRINT": "hw-A"}
        out1 = self.tmp / "hw-a-1"
        r1 = self._run("examples/hello_hotloop.py", out1, extra_env=env_a)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        opt1 = self._record(out1)["optimization"]
        self.assertEqual(opt1["status"], "prepared")
        self.assertFalse(opt1["cache"]["hit"])
        key_a = opt1["cache"]["key"]
        path_a = Path(opt1["cache"]["path"])
        meta_a = json.loads((path_a / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_a["hardware"], "hw-A")
        self.assertEqual(meta_a["key"], key_a)

        out2 = self.tmp / "hw-a-2"
        r2 = self._run("examples/hello_hotloop.py", out2, extra_env=env_a)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        opt2 = self._record(out2)["optimization"]
        self.assertEqual(opt2["status"], "applied")
        self.assertTrue(opt2["cache"]["hit"])
        self.assertEqual(opt2["cache"]["key"], key_a)

        # Delete the cache directory: next run rebuilds the same key.
        shutil.rmtree(self.cache)
        self.assertFalse(self.cache.exists())
        out3 = self.tmp / "deleted"
        r3 = self._run("examples/hello_hotloop.py", out3, extra_env=env_a)
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        opt3 = self._record(out3)["optimization"]
        self.assertEqual(opt3["status"], "prepared", opt3)
        self.assertFalse(opt3["cache"]["hit"])
        self.assertEqual(opt3["cache"]["key"], key_a)
        self.assertTrue((Path(opt3["cache"]["path"]) / "meta.json").is_file())

        out4 = self.tmp / "deleted-warm"
        r4 = self._run("examples/hello_hotloop.py", out4, extra_env=env_a)
        self.assertEqual(r4.returncode, 0, r4.stdout + r4.stderr)
        self.assertEqual(self._record(out4)["optimization"]["status"], "applied")

        # Simulate a different hardware fingerprint: key changes and cache is
        # rebuilt automatically even though the old entry still exists.
        env_b = {"KEEL_HW_FRINT": "ignored", "KEEL_HW_FINGERPRINT": "hw-B"}
        out5 = self.tmp / "hw-b-1"
        r5 = self._run("examples/hello_hotloop.py", out5, extra_env=env_b)
        self.assertEqual(r5.returncode, 0, r5.stdout + r5.stderr)
        opt5 = self._record(out5)["optimization"]
        self.assertEqual(opt5["status"], "prepared", opt5)
        self.assertFalse(opt5["cache"]["hit"])
        key_b = opt5["cache"]["key"]
        self.assertNotEqual(key_b, key_a)
        meta_b = json.loads(
            (Path(opt5["cache"]["path"]) / "meta.json").read_text(encoding="utf-8")
        )
        self.assertEqual(meta_b["hardware"], "hw-B")
        self.assertTrue(path_a.exists())

        out6 = self.tmp / "hw-b-2"
        r6 = self._run("examples/hello_hotloop.py", out6, extra_env=env_b)
        self.assertEqual(r6.returncode, 0, r6.stdout + r6.stderr)
        opt6 = self._record(out6)["optimization"]
        self.assertEqual(opt6["status"], "applied")
        self.assertTrue(opt6["cache"]["hit"])
        self.assertEqual(opt6["cache"]["key"], key_b)

    def test_speedup_below_threshold_is_discarded(self):
        out = self.tmp / "tiny"
        result = self._run("tests/fixtures/tiny_dot.py", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("dot=0.750000", result.stdout)
        rec = self._record(out)
        self.assertEqual(rec["status"], "ok")
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "discarded", opt)
        self.assertIn("threshold", opt["reason"].lower())
        self.assertFalse(opt["benchmark"]["accepted"])
        self.assertLess(opt["benchmark"]["speedup"], 1.2)
        self.assertTrue(opt["verification"]["outputs_equal"])
        self.assertEqual(self._cache_entries(), [])
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("discarded", report)
        self.assertIn("threshold", report.lower())

    def test_dynamic_attribute_stays_interpreted_with_reason(self):
        # Acceptance #4: unsupported code remains interpreted, report explains why.
        out1 = self.tmp / "dyn1"
        r1 = self._run("tests/fixtures/dynamic_attr.py", out1)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn("total=600000.000000", r1.stdout)
        rec1 = self._record(out1)
        opt1 = rec1["optimization"]
        self.assertEqual(opt1["status"], "not_supported", opt1)
        self.assertEqual(opt1["function"], "total")
        self.assertIn("attribute", opt1["reason"].lower())
        self.assertEqual(self._cache_entries(), [])
        self.assertIn("interpreted", opt1["reason"].lower())
        report = (out1 / "report.md").read_text(encoding="utf-8")
        self.assertIn("Optimization", report)
        self.assertIn("not_supported", report)
        self.assertIn("attribute", report.lower())

        out2 = self.tmp / "dyn2"
        r2 = self._run("tests/fixtures/dynamic_attr.py", out2)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(self._record(out2)["optimization"]["status"], "not_supported")
        self.assertEqual(self._cache_entries(), [])

    def test_verifier_detects_kernel_output_mismatch(self):
        cc = codegen.find_compiler()
        if not cc:
            self.skipTest("no C compiler available")
        wrong_c = self.tmp / "wrong.c"
        wrong_c.write_text(
            "#include <stdint.h>\n"
            "double keel_kernel(const double* a0, const double* a1, int64_t n) {\n"
            "    return 42.0;\n"
            "}\n",
            encoding="utf-8",
        )
        ext = "dylib" if sys.platform == "darwin" else "so"
        wrong_lib = self.tmp / f"wrong.{ext}"
        flags = ["-O2", "-fPIC", "-dynamiclib" if sys.platform == "darwin" else "-shared"]
        compiled = subprocess.run(
            [cc, *flags, "-o", str(wrong_lib), str(wrong_c)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        result = _verify.run_verification(
            {
                "script": str(EXAMPLES / "hello_hotloop.py"),
                "function": "dot",
                "line": 19,
                "kernel_path": str(wrong_lib),
                "shapes": [[200_000], [200_000]],
                "threshold": 1.2,
                "reps": 3,
                "seed": 7,
            }
        )
        self.assertFalse(result["accepted"], result)
        self.assertEqual(result["kind"], "output_mismatch")
        self.assertFalse(result["outputs_equal"])
        self.assertIn("mismatch", result["reason"].lower())
        self.assertIsNone(result.get("benchmark"))


if __name__ == "__main__":
    unittest.main()
