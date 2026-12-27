"""M12-S2: Core-1 numeric array I/O boundary (red first).

Python glue parses CSV/JSON/log text into numbers and passes one line of
whitespace-separated values to Core-1; Core-1 returns/outputs numeric arrays
without putting strings into the core language.  Interpreter and C backend must
agree bit-for-bit, including deterministic input errors.
"""

from __future__ import annotations

import subprocess
import sys
import unittest


SOURCE = """\
def sum_i(xs: list[int]) -> int:
    s: int = 0
    for i in range(len(xs)):
        s += xs[i]
    return s


def sum_f(xs: list[float]) -> float:
    s: float = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def main() -> int:
    n: int = input_int()
    xs: list[int] = input_int_array(n)
    ys: list[float] = input_float_array(n)
    xs[0] = xs[0] + 100
    print_int(sum_i(xs))
    print_int_array(xs)
    print_float(sum_f(ys))
    print_float_array(ys)
    return 0
"""


def _interp(source: str, stdin_text: str):
    from keel.corelang import build_ir, interpret

    return interpret(build_ir(source), stdin_text=stdin_text)


class ArrayBoundaryTypeTests(unittest.TestCase):
    def _codes(self, source: str) -> list[str]:
        from keel.corelang import check_source

        return [d.code for d in check_source(source)]

    def test_input_array_only_allowed_in_main_and_requires_int_count(self):
        src = """\
def helper() -> int:
    xs: list[int] = input_int_array(1)
    return len(xs)


def main() -> int:
    ys: list[int] = input_int_array(True)
    return len(ys)
"""
        codes = self._codes(src)
        self.assertIn("core.effect.pure_function", codes)
        self.assertIn("core.type.arg_type", codes)

    def test_print_arrays_check_element_type_and_main_effect(self):
        good = """\
def main() -> int:
    xs: list[int] = [1, 2]
    ys: list[float] = [1.0, 2.5]
    print_int_array(xs)
    print_float_array(ys)
    return 0
"""
        self.assertEqual(self._codes(good), [])
        bad = """\
def helper(xs: list[float]) -> int:
    print_float_array(xs)
    return 0


def main() -> int:
    xs: list[int] = [1]
    print_int_array(xs)
    print_float_array(xs)
    return 0
"""
        codes = self._codes(bad)
        self.assertIn("core.effect.pure_function", codes)
        self.assertIn("core.type.builtin_arg", codes)


class ArrayBoundarySemanticsTests(unittest.TestCase):
    def test_interpreter_and_native_match_python_reference(self):
        from keel.corelang import compile_core, run_native

        stdin = "3\n1 2 3\n1.5 -2.0 4.25\n"
        ref = _interp(SOURCE, stdin)
        self.assertEqual(ref.output, ["106", "101 2 3", "3.75", "1.5 -2.0 4.25"])
        self.assertEqual(ref.value, 0)
        artifact = compile_core(SOURCE)
        native = run_native(artifact, input_text=stdin)
        self.assertIsNone(native.error_code, native.stderr)
        self.assertEqual(native.exit_code, 0, native.stderr)
        self.assertEqual(native.output, ref.output)
        self.assertEqual(native.value, ref.value)
        self.assertNotIn("Python.h", artifact.c_source)

    def test_zero_length_array_consumes_one_empty_line(self):
        from keel.corelang import compile_core, run_native

        src = """\
def main() -> int:
    xs: list[int] = input_int_array(0)
    print_int(len(xs))
    y: int = input_int()
    print_int(y)
    return 0
"""
        stdin = "\n42\n"
        ref = _interp(src, stdin)
        self.assertEqual(ref.output, ["0", "42"])
        native = run_native(compile_core(src), input_text=stdin)
        self.assertIsNone(native.error_code, native.stderr)
        self.assertEqual(native.output, ref.output)

    def test_input_errors_match_between_interpreter_and_native(self):
        from keel.corelang import CoreRuntimeError, compile_core, run_native

        artifact = compile_core(SOURCE)
        bad_inputs = [
            "3\n",  # EOF for first array line
            "3\n1 2\n1.0 2.0 3.0\n",  # wrong count
            "3\n1 2 3 4\n1.0 2.0 3.0\n",  # extra token
            "3\na b c\n1.0 2.0 3.0\n",  # malformed int
            "3\n1 2 999999999999999999999999\n1.0 2.0 3.0\n",  # int overflow
            "-1\n\n\n",  # negative count
            "2\n1 2\n1.0 nope\n",  # malformed float
        ]
        for stdin in bad_inputs:
            with self.subTest(stdin=stdin):
                with self.assertRaises(CoreRuntimeError) as cm:
                    _interp(SOURCE, stdin)
                self.assertEqual(cm.exception.code, "core.runtime.input_error")
                native = run_native(artifact, input_text=stdin)
                self.assertEqual(native.error_code, "core.runtime.input_error")
                self.assertNotEqual(native.exit_code, 0)


class ArrayPipelineScenarioTests(unittest.TestCase):
    def test_array_pipeline_matches_python_and_c_references(self):
        from pathlib import Path
        from keel.corelang import compile_core, run_native

        root = Path(__file__).resolve().parents[1]
        case = root / "bench" / "core1_scenarios" / "cases" / "array_pipeline"
        src = (case / "core1.py").read_text(encoding="utf-8")
        stdin = (case / "input.txt").read_text(encoding="utf-8")
        py_ref = subprocess.run(
            [sys.executable, str(case / "python_ref.py")],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(py_ref.returncode, 0, py_ref.stderr)
        ref = _interp(src, stdin)
        self.assertEqual("\n".join(ref.output) + "\n", py_ref.stdout)
        native = run_native(compile_core(src), input_text=stdin)
        self.assertIsNone(native.error_code, native.stderr)
        self.assertEqual("\n".join(native.output) + "\n", py_ref.stdout)
