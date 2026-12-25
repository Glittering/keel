"""Sandboxed evidence child: differential, fuzz, guard checks and benchmark.

The parent (`keel.evidence`) never loads user code; it launches this module
inside the default sandbox and reads back a JSON evaluation result.

Modes:
- `kernel`: interpreted Python function vs compiled native kernel. Runs 3
  deterministic differential cases, 12 fuzz cases (boundary lengths and value
  patterns), guard rejection checks, and a same-machine benchmark with an
  independent manual cross-check.
- `patch`: baseline Python function vs candidate Python function on the same
  differential/fuzz cases (no benchmark).
"""

from __future__ import annotations

import json
import math
import os
import runpy
import statistics
import sys
import time
from pathlib import Path


def _same_output(left, right) -> bool:
    if isinstance(left, (tuple, list)) or isinstance(right, (tuple, list)):
        if type(left) is not type(right) or len(left) != len(right):
            return False
        return all(_same_output(a, b) for a, b in zip(left, right))
    try:
        a = float(left)
        b = float(right)
    except (TypeError, ValueError):
        return False
    if math.isnan(a) and math.isnan(b):
        return True
    return a == b


def _shape_of(args) -> list[list[int]]:
    shapes: list[list[int]] = []
    for arg in args:
        shape = getattr(arg, "shape", None)
        if shape is not None:
            shapes.append([int(dim) for dim in shape])
        elif isinstance(arg, (list, tuple)):
            shapes.append([len(arg)])
        else:
            shapes.append([])
    return shapes


def _py_scalar(kind: str, rng, pattern: float | None = None):
    if pattern is not None:
        if kind == "bool":
            return bool(int(pattern) % 2)
        if kind == "int":
            return int(pattern)
        return float(pattern)
    if kind == "bool":
        return bool(rng.getrandbits(1))
    if kind == "int":
        return rng.randint(-3, 3)
    return rng.uniform(-10.0, 10.0)


def _py_value(spec: dict, rng, *, length: int | None = None, pattern=None):
    kind = spec.get("type")
    if kind in ("float", "int", "bool"):
        return _py_scalar(kind, rng, pattern(0, 0) if pattern else None)
    if kind not in ("list", "tuple"):
        raise ValueError(f"arg_spec: unsupported argument type {kind!r}")
    elem = spec.get("elem")
    n = int(spec.get("len", 0)) if length is None else int(length)
    values = []
    if elem == "str":
        for index in range(n):
            values.append(f" {rng.uniform(-10.0, 10.0):.3f} ")
        return values if kind == "list" else tuple(values)
    if elem in ("float", "int", "bool"):
        for index in range(n):
            values.append(
                _py_scalar(elem, rng, pattern(index, 0) if pattern else None)
            )
    elif elem == "dict":
        fields = spec.get("fields") or {}
        keys = sorted(fields)
        for index in range(n):
            values.append(
                {
                    name: _py_scalar(
                        fields[name],
                        rng,
                        pattern(index, position) if pattern else None,
                    )
                    for position, name in enumerate(keys)
                }
            )
    elif elem == "tuple":
        fields = list(spec.get("fields") or [])
        for index in range(n):
            values.append(
                tuple(
                    _py_scalar(
                        field_type,
                        rng,
                        pattern(index, position) if pattern else None,
                    )
                    for position, field_type in enumerate(fields)
                )
            )
    else:
        raise ValueError(f"arg_spec: unsupported container elem {elem!r}")
    return values if kind == "list" else tuple(values)


def _py_arg_spec_cases(arg_spec: list, seed: int):
    import random

    def make_args(rng, *, length=None, pattern=None):
        args = []
        for spec in arg_spec:
            if spec.get("type") in ("list", "tuple"):
                args.append(_py_value(spec, rng, length=length, pattern=pattern))
            else:
                args.append(
                    _py_scalar(
                        spec.get("type"),
                        rng,
                        pattern(0, 0) if pattern else None,
                    )
                )
        return args

    diff_cases = []
    ranges = ((-2.0, 2.0), (-6.0, 6.0), (-1.0, 1.0))
    for offset, (low, high) in enumerate(ranges):
        rng = random.Random(seed + offset)

        def bounded(index, position, low=low, high=high):
            # Deterministic in-range values scaled by element/field position.
            return low + ((index * 7 + position * 3) % 11) / 10.0 * (high - low)

        diff_cases.append(make_args(rng, pattern=bounded))

    fuzz_cases = []
    for index, length in enumerate((0, 1, 2, 3, 7, 31)):
        rng = random.Random(seed + 100 + index)
        fuzz_cases.append(make_args(rng, length=length))
    patterns = (
        lambda i, p: 0.0,
        lambda i, p: 1.0,
        lambda i, p: -1.0,
        lambda i, p: 1.0 if i % 2 == 0 else -1.0,
        lambda i, p: 0.5 * (i + 1) + 0.25 * p,
        lambda i, p: 1e6,
    )
    for position, pattern in enumerate(patterns):
        rng = random.Random(seed + 200 + position)
        fuzz_cases.append(make_args(rng, length=5, pattern=pattern))
    return diff_cases, fuzz_cases


def _arg_spec_usable(arg_spec) -> bool:
    if not isinstance(arg_spec, list) or not arg_spec:
        return False
    for spec in arg_spec:
        if not isinstance(spec, dict):
            return False
        kind = spec.get("type")
        if kind in ("float", "int", "bool"):
            continue
        if kind not in ("list", "tuple"):
            return False
        if spec.get("elem") in ("float", "int", "bool", "str"):
            continue
        if spec.get("elem") == "dict" and isinstance(spec.get("fields"), dict) and spec["fields"]:
            if all(v in ("float", "int", "bool") for v in spec["fields"].values()):
                continue
        if spec.get("elem") == "tuple" and isinstance(spec.get("fields"), list) and spec["fields"]:
            if all(v in ("float", "int", "bool") for v in spec["fields"]):
                continue
        return False
    return True


def _load_function(
    path: str, function: str, line: int | None, run_name: str
):
    namespace = runpy.run_path(str(path), run_name=run_name)
    if function not in namespace:
        raise ValueError(f"function `{function}` not found in {path}")
    fn = namespace[function]
    if not callable(fn):
        raise ValueError(f"`{function}` is not callable")
    code = getattr(fn, "__code__", None)
    if code is None:
        raise ValueError(f"`{function}` has no Python code object")
    try:
        same_file = Path(code.co_filename).resolve() == Path(path).resolve()
    except OSError:
        same_file = os.path.abspath(code.co_filename) == os.path.abspath(path)
    if not same_file:
        raise ValueError(
            f"`{function}` is defined in {code.co_filename!r}, not {path!r}"
        )
    if line is not None and int(code.co_firstlineno) != int(line):
        raise ValueError(
            f"`{function}` starts at line {code.co_firstlineno}, expected {line}"
        )
    return fn


def _differential_cases(shapes: list[list[int]], seed: int):
    import numpy as np

    cases = []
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


def _fuzz_cases(shapes: list[list[int]], seed: int):
    import numpy as np

    if any(len(shape) != 1 for shape in shapes):
        raise ValueError("fuzz/evaluation currently supports 1-D shapes only")
    cases = []
    for index, length in enumerate((0, 1, 2, 3, 7, 31)):
        rng = np.random.default_rng(seed + 100 + index)
        arrays = [
            np.ascontiguousarray(
                rng.uniform(-10.0, 10.0, size=(length,)), dtype=np.float64
            )
            for _ in shapes
        ]
        cases.append(arrays)
    n = 5
    unit = np.arange(n, dtype=np.float64)
    patterns = [
        np.zeros(n, dtype=np.float64),
        np.ones(n, dtype=np.float64),
        np.full(n, -1.0, dtype=np.float64),
        np.where(np.arange(n) % 2 == 0, 1.0, -1.0).astype(np.float64),
        unit * 0.5 + 1.0,
        np.full(n, 1e6, dtype=np.float64),
    ]
    for base in patterns:
        arrays = [
            np.ascontiguousarray(base * (index + 1) + 0.25 * index, dtype=np.float64)
            for index in range(len(shapes))
        ]
        cases.append(arrays)
    return cases


def _compare_pair(left_fn, right_fn, arrays, right_label: str):
    try:
        expected = left_fn(*arrays)
    except Exception as exc:  # noqa: BLE001 - record every failure as evidence
        return False, f"baseline error: {type(exc).__name__}: {exc}", True
    try:
        actual = right_fn(arrays)
    except Exception as exc:  # noqa: BLE001
        return False, f"{right_label} error: {type(exc).__name__}: {exc}", True
    if not _same_output(expected, actual):
        return (
            False,
            f"mismatch: python={expected!r} {right_label}={actual!r}",
            False,
        )
    return True, None, False


def _run_cases(
    left_fn,
    right_fn,
    cases,
    *,
    suite: str,
    right_label: str,
    shape_of,
):
    mismatches = 0
    crashes = 0
    details: list[dict] = []
    for index, arrays in enumerate(cases):
        ok, problem, crashed = _compare_pair(
            left_fn, right_fn, arrays, right_label
        )
        if ok:
            continue
        if crashed:
            crashes += 1
        else:
            mismatches += 1
        if problem and len(details) < 5:
            details.append(
                {
                    "suite": suite,
                    "case": index,
                    "shape": shape_of(arrays),
                    "reason": problem,
                }
            )
    return mismatches, crashes, details


def _guard_checks(shapes: list[list[int]]) -> dict:
    import numpy as np

    from . import runtime_opt

    details: list[dict] = []
    reasons: dict[str, int] = {}
    cases = 0
    rejections = 0
    failures = 0

    def run_guard(label: str, arrays, expect_ok: bool) -> None:
        nonlocal cases, rejections, failures
        cases += 1
        try:
            ok, reason = runtime_opt.guard_arrays(tuple(arrays), {"shapes": shapes})
        except Exception as exc:  # noqa: BLE001
            failures += 1
            if len(details) < 5:
                details.append(
                    {
                        "suite": "guard",
                        "case": label,
                        "shape": shapes,
                        "reason": f"guard raised {type(exc).__name__}: {exc}",
                    }
                )
            return
        if expect_ok:
            if not ok:
                failures += 1
                if len(details) < 5:
                    details.append(
                        {
                            "suite": "guard",
                            "case": label,
                            "shape": shapes,
                            "reason": f"guard rejected valid input: {reason}",
                        }
                    )
            return
        if ok:
            failures += 1
            if len(details) < 5:
                details.append(
                    {
                        "suite": "guard",
                        "case": label,
                        "shape": shapes,
                        "reason": "guard accepted invalid input",
                    }
                )
            return
        rejections += 1
        key = str(reason or "rejected")
        reasons[key] = reasons.get(key, 0) + 1

    valid = [np.ones(int(shape[0]), dtype=np.float64) for shape in shapes]
    run_guard("valid_float64", valid, True)
    run_guard(
        "dtype_float32",
        [np.ones(int(shape[0]), dtype=np.float32) for shape in shapes],
        False,
    )
    run_guard(
        "shape_mismatch",
        [
            np.ones(int(shape[0]) - 1 if int(shape[0]) > 0 else 1, dtype=np.float64)
            for shape in shapes
        ],
        False,
    )
    if all(int(shape[0]) >= 2 for shape in shapes):
        run_guard(
            "noncontiguous",
            [
                np.ones(int(shape[0]) * 2, dtype=np.float64)[::2]
                for shape in shapes
            ],
            False,
        )
    run_guard(
        "list_input",
        [[0.0] * int(shape[0]) for shape in shapes],
        False,
    )
    return {
        "guard_cases": cases,
        "guard_rejections": rejections,
        "guard_failures": failures,
        "reasons": reasons,
        "details": details,
    }


def _timed_ms(call, batch: int = 1) -> float:
    started = time.perf_counter_ns()
    for _ in range(batch):
        call()
    return (time.perf_counter_ns() - started) / 1e6 / batch


def _benchmark(
    fn,
    kernel,
    shapes: list[list[int]],
    seed: int,
    *,
    reps: int,
    manual_reps: int,
    threshold: float,
    tolerance_pct: float,
) -> dict:
    import numpy as np

    rng = np.random.default_rng(seed + 7)
    arrays = [
        np.ascontiguousarray(
            rng.uniform(-2.0, 2.0, size=tuple(int(dim) for dim in shape)),
            dtype=np.float64,
        )
        for shape in shapes
    ]

    def baseline_call():
        return fn(*arrays)

    def kernel_call():
        return kernel(arrays)

    fn(*arrays)
    kernel(arrays)
    fn(*arrays)
    kernel(arrays)

    # Independent manual cross-check: fresh input arrays and separate reps/order.
    manual_rng = np.random.default_rng(seed + 500)
    manual_arrays = [
        np.ascontiguousarray(
            manual_rng.uniform(-3.0, 3.0, size=tuple(int(dim) for dim in shape)),
            dtype=np.float64,
        )
        for shape in shapes
    ]

    def manual_baseline():
        return fn(*manual_arrays)

    def manual_kernel():
        return kernel(manual_arrays)

    fn(*manual_arrays)
    kernel(manual_arrays)

    base_times: list[float] = []
    cand_times: list[float] = []
    manual_base_times: list[float] = []
    manual_cand_times: list[float] = []

    def measure_main(rep: int) -> None:
        if rep % 2 == 0:
            base_times.append(_timed_ms(baseline_call, 1))
            cand_times.append(_timed_ms(kernel_call, 4))
        else:
            cand_times.append(_timed_ms(kernel_call, 4))
            base_times.append(_timed_ms(baseline_call, 1))

    def measure_manual(rep: int) -> None:
        if rep % 2 == 0:
            manual_base_times.append(_timed_ms(manual_baseline, 1))
            manual_cand_times.append(_timed_ms(manual_kernel, 8))
        else:
            manual_cand_times.append(_timed_ms(manual_kernel, 8))
            manual_base_times.append(_timed_ms(manual_baseline, 1))

    # F015/D021: interleave both channels round by round (and alternate which
    # channel goes first) so ambient load drift affects both speedup estimates
    # similarly. Two separate phases could drift >15% apart on a busy shared
    # machine and falsely fail a valid kernel; both channels keep independent
    # arrays, batch sizes and sample counts.
    for rep in range(max(reps, manual_reps)):
        main_due = rep < reps
        manual_due = rep < manual_reps
        if rep % 2 == 0:
            if main_due:
                measure_main(rep)
            if manual_due:
                measure_manual(rep)
        else:
            if manual_due:
                measure_manual(rep)
            if main_due:
                measure_main(rep)

    baseline_median = statistics.median(base_times)
    candidate_median = statistics.median(cand_times)
    speedup = (
        baseline_median / candidate_median if candidate_median > 0 else 0.0
    )
    accepted = bool(speedup >= threshold)

    manual_base_median = statistics.median(manual_base_times)
    manual_cand_median = statistics.median(manual_cand_times)
    manual_speedup = (
        manual_base_median / manual_cand_median if manual_cand_median > 0 else 0.0
    )
    if manual_speedup > 0:
        relative_error = abs(speedup - manual_speedup) / manual_speedup * 100.0
        within_tolerance = bool(relative_error <= tolerance_pct)
    else:
        relative_error = 100.0
        within_tolerance = False

    manual = {
        "reps": manual_reps,
        "baseline": round(manual_base_median, 6),
        "candidate": round(manual_cand_median, 6),
        "speedup": round(manual_speedup, 4),
        "relative_error_pct": round(relative_error, 3),
        "tolerance_pct": tolerance_pct,
        "within_tolerance": within_tolerance,
    }
    status = "pass" if (accepted and within_tolerance) else "fail"
    return {
        "unit": "median_ms",
        "same_machine": True,
        "reps": reps,
        "baseline": round(baseline_median, 6),
        "candidate": round(candidate_median, 6),
        "speedup": round(speedup, 4),
        "threshold": threshold,
        "accepted": accepted,
        "manual": manual,
        "status": status,
    }


def _evaluate_kernel(config: dict) -> dict:
    from . import codegen

    script = str(config["script"])
    function = str(config["function"])
    line = config.get("line")
    kernel_path = str(config["kernel_path"])
    shapes = [[int(dim) for dim in shape] for shape in config["shapes"]]
    seed = int(config.get("seed", 7))
    reps = max(3, int(config.get("bench_reps", 7)))
    manual_reps = max(3, int(config.get("manual_reps", 9)))
    threshold = float(config.get("threshold", 1.2))
    tolerance_pct = float(config.get("tolerance_pct", 15.0))

    fn = _load_function(script, function, line, "keel_evidence_baseline")
    kernel = codegen.load_kernel(kernel_path, len(shapes))

    diff_cases = _differential_cases(shapes, seed)
    diff_mismatches, diff_crashes, diff_details = _run_cases(
        fn,
        kernel,
        diff_cases,
        suite="differential",
        right_label="kernel",
        shape_of=lambda arrays: [
            [int(dim) for dim in arr.shape] for arr in arrays
        ],
    )
    # Differential reports exceptions/crashes as mismatches too.
    diff_mismatches += diff_crashes
    differential = {
        "oracle": "interpreted_python_vs_kernel",
        "cases": len(diff_cases),
        "mismatches": diff_mismatches,
        "status": "pass" if diff_mismatches == 0 else "fail",
        "details": diff_details,
    }

    fuzz_cases = _fuzz_cases(shapes, seed)
    fuzz_mismatches, fuzz_crashes, fuzz_details = _run_cases(
        fn,
        kernel,
        fuzz_cases,
        suite="fuzz",
        right_label="kernel",
        shape_of=lambda arrays: [
            [int(dim) for dim in arr.shape] for arr in arrays
        ],
    )
    guard = _guard_checks(shapes)
    fuzz_details_all = (fuzz_details + guard["details"])[:5]
    fuzz_ok = (
        fuzz_mismatches == 0
        and fuzz_crashes == 0
        and guard["guard_failures"] == 0
    )
    fuzz = {
        "cases": len(fuzz_cases),
        "mismatches": fuzz_mismatches,
        "crashes": fuzz_crashes,
        "guard_cases": guard["guard_cases"],
        "guard_rejections": guard["guard_rejections"],
        "guard_failures": guard["guard_failures"],
        "status": "pass" if fuzz_ok else "fail",
        "details": fuzz_details_all,
    }
    fallback = {
        "triggered": guard["guard_rejections"],
        "reasons": guard["reasons"],
    }

    if differential["status"] == "pass" and fuzz["status"] == "pass":
        bench = _benchmark(
            fn,
            kernel,
            shapes,
            seed,
            reps=reps,
            manual_reps=manual_reps,
            threshold=threshold,
            tolerance_pct=tolerance_pct,
        )
    else:
        bench = {
            "unit": "median_ms",
            "same_machine": True,
            "reps": 0,
            "baseline": None,
            "candidate": None,
            "speedup": 0.0,
            "threshold": threshold,
            "accepted": False,
            "manual": None,
            "status": "fail",
            "detail": "benchmark skipped because output or guard checks failed",
        }
    return {
        "differential": differential,
        "fuzz": fuzz,
        "bench": bench,
        "fallback": fallback,
    }


def _evaluate_patch(config: dict) -> dict:
    script = str(config["script"])
    candidate = str(config["candidate"])
    function = str(config["function"])
    line = config.get("line")
    arg_spec = config.get("arg_spec")
    shapes = (
        [[int(dim) for dim in shape] for shape in config.get("shapes") or []]
        or None
    )
    seed = int(config.get("seed", 7))
    threshold = float(config.get("threshold", 1.2))
    use_arg_spec = _arg_spec_usable(arg_spec)
    if not use_arg_spec and shapes is None:
        raise ValueError(
            "patch evidence requires either a supported arg_spec or shapes"
        )

    baseline_fn = _load_function(script, function, line, "keel_evidence_baseline")
    candidate_fn = _load_function(candidate, function, None, "keel_evidence_candidate")

    def candidate_call(arrays):
        return candidate_fn(*arrays)

    if use_arg_spec:
        diff_cases, fuzz_cases = _py_arg_spec_cases(arg_spec, seed)
    else:
        diff_cases = _differential_cases(shapes, seed)
        fuzz_cases = _fuzz_cases(shapes, seed)

    diff_mismatches, diff_crashes, diff_details = _run_cases(
        baseline_fn,
        candidate_call,
        diff_cases,
        suite="differential",
        right_label="candidate",
        shape_of=_shape_of,
    )
    diff_mismatches += diff_crashes
    differential = {
        "oracle": "baseline_vs_candidate",
        "cases": len(diff_cases),
        "mismatches": diff_mismatches,
        "status": "pass" if diff_mismatches == 0 else "fail",
        "details": diff_details,
    }

    fuzz_mismatches, fuzz_crashes, fuzz_details = _run_cases(
        baseline_fn,
        candidate_call,
        fuzz_cases,
        suite="fuzz",
        right_label="candidate",
        shape_of=_shape_of,
    )
    fuzz_ok = fuzz_mismatches == 0 and fuzz_crashes == 0
    fuzz = {
        "cases": len(fuzz_cases),
        "mismatches": fuzz_mismatches,
        "crashes": fuzz_crashes,
        "guard_cases": 0,
        "guard_rejections": 0,
        "guard_failures": 0,
        "status": "pass" if fuzz_ok else "fail",
        "details": fuzz_details,
    }
    bench = {
        "unit": "median_ms",
        "same_machine": True,
        "reps": 0,
        "baseline": None,
        "candidate": None,
        "speedup": 0.0,
        "threshold": threshold,
        "accepted": False,
        "manual": None,
        "status": "not_applicable",
    }
    return {
        "differential": differential,
        "fuzz": fuzz,
        "bench": bench,
        "fallback": {"triggered": 0, "reasons": {}},
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("keel evidence child: expected <config.json> <result.json>", file=sys.stderr)
        return 2
    config_path, result_path = args
    try:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        mode = config.get("mode", "kernel")
        if mode == "kernel":
            result = _evaluate_kernel(config)
        elif mode == "patch":
            result = _evaluate_patch(config)
        else:
            raise ValueError(f"unknown evaluation mode {mode!r}")
    except Exception as exc:  # noqa: BLE001 - child always reports JSON
        result = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        Path(result_path).write_text(
            json.dumps(result, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
