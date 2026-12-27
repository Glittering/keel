"""M2 kernel verifier and benchmark.

The parent (`run_verification`) only prepares a config and launches a separate
sandboxed child interpreter. User code is loaded and benchmarked inside that
child, never in the parent runtime process.

Child result contract (JSON):
- accepted True, kind "verified": outputs matched and speedup >= threshold;
- accepted False, kind "below_threshold": outputs matched but speedup too low;
- accepted False, kind "output_mismatch": outputs differed (no benchmark);
- accepted False, kind "verifier_error": load/compile/run error.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

_VERIFY_TIMEOUT_S = 25.0


def _timed_ms(callable_obj) -> float:
    # Measure process CPU time so shared-host scheduling pauses do not inflate
    # the native kernel vs Python baseline comparison.
    started = time.process_time_ns()
    callable_obj()
    return (time.process_time_ns() - started) / 1e6


def _same_output(python_value, kernel_value) -> bool:
    if python_value is None or kernel_value is None:
        return python_value is None and kernel_value is None
    if isinstance(python_value, dict) or isinstance(kernel_value, dict):
        if not isinstance(python_value, dict) or not isinstance(kernel_value, dict):
            return False
        if set(python_value.keys()) != set(kernel_value.keys()):
            return False
        return all(
            _same_output(python_value[key], kernel_value[key])
            for key in python_value
        )
    if isinstance(python_value, (tuple, list)) or isinstance(kernel_value, (tuple, list)):
        if not isinstance(python_value, (tuple, list)) or not isinstance(kernel_value, (tuple, list)):
            return False
        if len(python_value) != len(kernel_value):
            return False
        return all(_same_output(a, b) for a, b in zip(python_value, kernel_value))
    if isinstance(python_value, str) or isinstance(kernel_value, str):
        return isinstance(python_value, str) and isinstance(kernel_value, str) and python_value == kernel_value
    if isinstance(python_value, (int, bool)) or isinstance(kernel_value, (int, bool)):
        try:
            return int(python_value) == int(kernel_value)
        except (TypeError, ValueError):
            return False
    try:
        left = float(python_value)
        right = float(kernel_value)
    except (TypeError, ValueError):
        return False
    if math.isnan(left) and math.isnan(right):
        return True
    return left == right


def _pattern_int_mode(pattern) -> bool:
    if not isinstance(pattern, dict):
        return False
    accs = pattern.get("accumulators")
    if not isinstance(accs, list):
        return False
    return any(isinstance(acc, dict) and acc.get("kind") == "int" for acc in accs)


def _verification_cases(shapes: list[list[int]], seed: int, int_mode: bool = False):
    import numpy as np

    cases = []
    if int_mode:
        for offset, (low, high) in enumerate(((-5, 6), (-50, 51), (0, 10))):
            rng = np.random.default_rng(seed + offset)
            arrays = [
                np.ascontiguousarray(
                    rng.integers(low, high, size=tuple(int(dim) for dim in shape)),
                    dtype=np.int64,
                )
                for shape in shapes
            ]
            cases.append(arrays)
        return cases
    for offset, (low, high) in enumerate(((-2.0, 2.0), (-6.0, 6.0), (-1.0, 1.0))):
        rng = np.random.default_rng(seed + offset)
        arrays = [
            np.ascontiguousarray(
                rng.uniform(low, high, size=tuple(int(dim) for dim in shape)),
                dtype=np.float64,
            )
            for shape in shapes
        ]
        cases.append(arrays)
    return cases


def _load_function(script: str, function: str, line: int | None):
    import runpy

    namespace = runpy.run_path(script, run_name="keel_verify_module")
    if function not in namespace:
        raise ValueError(f"function `{function}` not found in entry script")
    fn = namespace[function]
    if not callable(fn):
        raise ValueError(f"`{function}` is not callable")
    code = getattr(fn, "__code__", None)
    if code is None:
        raise ValueError(f"`{function}` has no Python code object")
    try:
        same_file = Path(code.co_filename).resolve() == Path(script).resolve()
    except OSError:
        same_file = os.path.abspath(code.co_filename) == os.path.abspath(script)
    if not same_file:
        raise ValueError(
            f"`{function}` is defined in {code.co_filename!r}, not the entry script"
        )
    if line is not None and int(code.co_firstlineno) != int(line):
        raise ValueError(
            f"`{function}` starts at line {code.co_firstlineno}, expected {line}"
        )
    return fn


def _verify_child(config: dict) -> dict:
    script = str(config["script"])
    function = str(config["function"])
    line = config.get("line")
    kernel_path = str(config["kernel_path"])
    shapes = [[int(dim) for dim in shape] for shape in config["shapes"]]
    threshold = float(config.get("threshold", 1.2))
    reps = max(1, int(config.get("reps", 5)))
    seed = int(config.get("seed", 7))

    from keel import codegen

    fn = _load_function(script, function, line)
    kernel = codegen.load_kernel(kernel_path, len(shapes))
    int_mode = _pattern_int_mode(config.get("pattern"))

    cases = _verification_cases(shapes, seed, int_mode=int_mode)
    for index, arrays in enumerate(cases):
        python_value = fn(*arrays)
        kernel_value = kernel(arrays)
        if not _same_output(python_value, kernel_value):
            return {
                "accepted": False,
                "kind": "output_mismatch",
                "outputs_equal": False,
                "cases": len(cases),
                "reason": (
                    f"output mismatch in verification case {index + 1} for "
                    f"`{function}`: python={python_value!r} kernel={kernel_value!r}"
                ),
                "benchmark": None,
                "shapes": shapes,
            }

    arrays = cases[0]
    # Warm both paths so one-time setup does not distort the comparison.
    fn(*arrays)
    kernel(arrays)

    baseline_times: list[float] = []
    kernel_times: list[float] = []
    for rep in range(reps):
        if rep % 2 == 0:
            baseline_times.append(_timed_ms(lambda: fn(*arrays)))
            kernel_times.append(_timed_ms(lambda: kernel(arrays)))
        else:
            kernel_times.append(_timed_ms(lambda: kernel(arrays)))
            baseline_times.append(_timed_ms(lambda: fn(*arrays)))

    baseline_median = statistics.median(baseline_times)
    kernel_median = statistics.median(kernel_times)
    speedup = baseline_median / kernel_median if kernel_median > 0 else 0.0
    accepted = bool(speedup >= threshold)
    benchmark = {
        "same_machine": True,
        "speedup": round(speedup, 4),
        "baseline_median_ms": round(baseline_median, 6),
        "kernel_median_ms": round(kernel_median, 6),
        "threshold": threshold,
        "accepted": accepted,
        "reps": reps,
    }
    if not accepted:
        return {
            "accepted": False,
            "kind": "below_threshold",
            "outputs_equal": True,
            "cases": len(cases),
            "reason": (
                f"speedup {speedup:.3f}x below threshold {threshold}x; "
                "kernel discarded"
            ),
            "benchmark": benchmark,
            "shapes": shapes,
        }
    return {
        "accepted": True,
        "kind": "verified",
        "outputs_equal": True,
        "cases": len(cases),
        "reason": None,
        "benchmark": benchmark,
        "shapes": shapes,
    }


def _child_main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("keel verify: expected <config.json> <result.json>", file=sys.stderr)
        return 2
    config_path, result_path = argv
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        result = _verify_child(config)
    except Exception as exc:  # verification never crashes the parent
        result = {
            "accepted": False,
            "kind": "verifier_error",
            "outputs_equal": False,
            "cases": 0,
            "reason": f"verifier error: {type(exc).__name__}: {exc}",
            "benchmark": None,
            "shapes": None,
        }
    try:
        Path(result_path).write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        return 1
    return 0


def _error_result(reason: str, shapes) -> dict:
    return {
        "accepted": False,
        "kind": "verifier_error",
        "outputs_equal": False,
        "cases": 0,
        "reason": reason,
        "benchmark": None,
        "shapes": shapes,
    }


def run_verification(config: dict) -> dict:
    """Run output comparison + same-machine benchmark in a sandboxed child."""
    from .sandbox import build_sandbox

    shapes = config.get("shapes")
    work = Path(tempfile.mkdtemp(prefix="keel-verify-")).resolve()
    try:
        config_path = work / "verify_config.json"
        result_path = work / "verify_result.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        command = [
            sys.executable,
            "-B",
            "-m",
            "keel._verify",
            str(config_path),
            str(result_path),
        ]
        workspace = Path.cwd().resolve()
        sandbox = build_sandbox(command, workspace=workspace, writable_dir=work)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = str(work)
        env["TEMP"] = str(work)
        env["TMP"] = str(work)
        try:
            try:
                proc = subprocess.Popen(
                    list(sandbox.argv),
                    cwd=str(workspace),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    pass_fds=sandbox.pass_fds,
                )
            finally:
                sandbox.close()
        except OSError as exc:
            return _error_result(
                f"verifier could not start: {type(exc).__name__}: {exc}", shapes
            )
        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=_VERIFY_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if isinstance(result, dict):
                    return result
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                pass
        if timed_out:
            return _error_result("verifier timed out", shapes)
        detail = (stderr or stdout or "").strip()
        if len(detail) > 500:
            detail = detail[-500:]
        return _error_result(
            f"verifier produced no result (exit {proc.returncode}): {detail or 'no output'}",
            shapes,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv[1:]))
