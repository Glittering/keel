"""M10-S2 tests: reproducible OSS benchmark harness for TheAlgorithms/Python."""

from __future__ import annotations

import ast
import importlib.util
import re
import unittest
from pathlib import Path

from tests.helpers import REPO

SCRIPT = REPO / "bench" / "oss_m10" / "run_oss_benchmark.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("keel_m10_oss_benchmark", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load benchmark script: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OssBenchmarkHarnessTests(unittest.TestCase):
    def test_pins_a_real_open_source_project_commit_and_function(self):
        runner = _load_runner()
        self.assertEqual(runner.PROJECT_NAME, "TheAlgorithms/Python")
        self.assertEqual(runner.REPO_URL, "https://github.com/TheAlgorithms/Python.git")
        self.assertRegex(runner.PINNED_COMMIT, r"^[0-9a-f]{40}$")
        self.assertEqual(runner.UPSTREAM_FILE_REL, "maths/next_prime_number.py")
        self.assertEqual(runner.TARGET_FUNCTION, "is_prime")

    def test_build_harness_removes_interactive_main_but_keeps_function_ast(self):
        runner = _load_runner()
        upstream = (
            '"""Fake upstream module."""\n'
            "\n"
            "def is_prime(number: int) -> bool:\n"
            "    if number < 2:\n"
            "        return False\n"
            "    return number > 1\n"
            "\n"
            "def helper() -> int:\n"
            "    return 2\n"
            "\n"
            'if __name__ == "__main__":\n'
            '    n = int(input("Enter an integer: "))\n'
            "    print(is_prime(n))\n"
        )
        before = runner.function_ast_sha256(upstream, "is_prime")
        driver = runner.build_benchmark_driver([101, 102], repeats=2)
        harness = runner.build_harness(upstream, "is_prime", driver)
        after = runner.function_ast_sha256(harness, "is_prime")

        self.assertEqual(before, after)
        self.assertNotIn("input(", harness)
        self.assertIn("def helper()", harness)
        self.assertIn("RESULT", harness)
        ast.parse(harness)
        self.assertTrue(driver.lstrip().startswith('if __name__ == "__main__":'))

    def test_build_harness_rejects_missing_target_or_non_trailing_main(self):
        runner = _load_runner()
        with self.assertRaises(ValueError):
            runner.build_harness("def other():\n    return 1\n", "is_prime", "pass\n")
        bad = (
            "def is_prime(n):\n"
            "    return n > 1\n"
            'if __name__ == "__main__":\n'
            "    print(is_prime(2))\n"
            "print('side effect after main')\n"
        )
        with self.assertRaises(ValueError):
            runner.build_harness(bad, "is_prime", "pass\n")

    def test_parse_benchmark_output_requires_result_expected_and_time(self):
        runner = _load_runner()
        parsed = runner.parse_benchmark_output(
            "keel build ...\nRESULT 100 EXPECTED 100 TIME 0.028149\n"
        )
        self.assertEqual(parsed, {"result": 100, "expected": 100, "time_s": 0.028149})
        with self.assertRaises(ValueError):
            runner.parse_benchmark_output("RESULT 99 EXPECTED 100 TIME 0.1\n")
        with self.assertRaises(ValueError):
            runner.parse_benchmark_output("no benchmark result here\n")
        with self.assertRaises(ValueError):
            runner.parse_benchmark_output("RESULT 1 EXPECTED 1 TIME -0.1\n")


if __name__ == "__main__":
    unittest.main()