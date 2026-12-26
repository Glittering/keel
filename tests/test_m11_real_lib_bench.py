"""M11 tests: real-library (textdistance/jieba) gap benchmark harness helpers."""

from __future__ import annotations

import importlib.util
import unittest

from tests.helpers import REPO

SCRIPT = REPO / "bench" / "oss_m11" / "run_real_lib_bench.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("keel_m11_real_lib_bench", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load benchmark script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RealLibBenchmarkHarnessTests(unittest.TestCase):
    def test_pins_target_libraries_and_versions(self):
        runner = _load_runner()
        self.assertEqual(runner.SCHEMA, "keel.m11.reallibbench.v1")
        self.assertEqual(runner.PACKAGE_VERSIONS["textdistance"], "4.6.3")
        self.assertEqual(runner.PACKAGE_VERSIONS["jieba"], "0.42.1")

    def test_drivers_are_deterministic_and_cover_both_libraries(self):
        runner = _load_runner()
        td = runner.textdistance_driver_source()
        jb = runner.jieba_driver_source()
        self.assertEqual(td, runner.textdistance_driver_source())
        self.assertEqual(jb, runner.jieba_driver_source())
        self.assertIn("from textdistance import Levenshtein", td)
        self.assertIn("RESULT", td)
        self.assertIn("import jieba", jb)
        self.assertIn("RESULT", jb)
        self.assertIn("EXPECTED", jb)

    def test_parse_benchmark_output_rejects_mismatch_and_missing_time(self):
        runner = _load_runner()
        parsed = runner.parse_benchmark_output("noise\nRESULT 12 EXPECTED 12 TIME 0.125\n")
        self.assertEqual(parsed, {"result": 12, "expected": 12, "time_s": 0.125})
        with self.assertRaises(ValueError):
            runner.parse_benchmark_output("RESULT 11 EXPECTED 12 TIME 0.1\n")
        with self.assertRaises(ValueError):
            runner.parse_benchmark_output("nothing\n")

    def test_trace_summary_keeps_unsupported_ops_and_drops_events(self):
        runner = _load_runner()
        summary = runner.summarize_trace(
            {
                "unsupported_ops": ["LOAD_ATTR", "STORE_SUBSCR"],
                "truncated": True,
                "loop": {"ops": ["FOR_ITER", "STORE_SUBSCR"], "iterations": 7},
                "events": [{"offset": 0}] * 100,
            }
        )
        self.assertEqual(
            summary,
            {
                "unsupported_ops": ["LOAD_ATTR", "STORE_SUBSCR"],
                "truncated": True,
                "loop_ops": ["FOR_ITER", "STORE_SUBSCR"],
                "loop_iterations": 7,
            },
        )


if __name__ == "__main__":
    unittest.main()