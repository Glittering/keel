"""Runtime guard and fallback wrapper for M2 native kernels.

The guard is intentionally strict: only exact `numpy.ndarray` objects with
float64 dtype, 1-D shape matching the cached signature, and C-contiguous memory
are sent to the C ABI. Everything else (different dtype, shape, non-contiguous
arrays, lists, ndarray subclasses, keyword calls) falls back to the original
Python function and the reason is counted for the report.
"""

from __future__ import annotations

import functools
from typing import Any, Callable

from . import codegen

_KERNEL_CACHE: dict[tuple[str, int], Any] = {}


def new_stats() -> dict[str, Any]:
    return {
        "calls": 0,
        "kernel_calls": 0,
        "fallback_calls": 0,
        "guard_checks": 0,
        "guard_passed": 0,
        "guard_failed": 0,
        "kernel_errors": 0,
        "reasons": {},
    }


def _record_reason(stats: dict[str, Any], reason: str) -> None:
    reasons = stats.setdefault("reasons", {})
    reasons[reason] = int(reasons.get(reason, 0)) + 1


def _fallback(stats: dict[str, Any], reason: str) -> None:
    stats["fallback_calls"] = int(stats.get("fallback_calls", 0)) + 1
    _record_reason(stats, reason)


def guard_arrays(args: tuple[Any, ...], plan: dict[str, Any]) -> tuple[bool, str | None]:
    """Return (ok, reason) for sending `args` to the plan's C kernel."""
    expected_shapes = plan.get("shapes")
    nargs = len(args)
    if not isinstance(expected_shapes, list) or len(expected_shapes) != nargs:
        return False, f"argument count {nargs} != expected {len(expected_shapes) if isinstance(expected_shapes, list) else '?'}"
    try:
        import numpy as np
    except Exception as exc:  # pragma: no cover - only when numpy is absent
        return False, f"numpy unavailable for guard: {type(exc).__name__}: {exc}"

    for index, (arg, expected) in enumerate(zip(args, expected_shapes)):
        if type(arg) is not np.ndarray:
            return False, f"arg{index}: type {type(arg).__name__} != numpy.ndarray"
        if arg.dtype != np.float64:
            return False, f"arg{index}: dtype {arg.dtype} != float64"
        if arg.ndim != 1:
            return False, f"arg{index}: ndim {arg.ndim} != 1"
        try:
            expected_tuple = tuple(int(dim) for dim in expected)
        except (TypeError, ValueError):
            return False, f"arg{index}: invalid cached shape {expected!r}"
        if arg.shape != expected_tuple:
            return False, f"arg{index}: shape {tuple(arg.shape)} != {expected_tuple}"
        if not arg.flags.c_contiguous:
            return False, f"arg{index}: not contiguous"
    return True, None


def _get_kernel(path: str, nargs: int) -> Any:
    key = (path, nargs)
    kernel = _KERNEL_CACHE.get(key)
    if kernel is None:
        kernel = codegen.load_kernel(path, nargs)
        _KERNEL_CACHE[key] = kernel
    return kernel


def wrap_with_kernel(
    fn: Callable[..., Any],
    name: str,
    plans: list[dict[str, Any]],
    stats: dict[str, Any],
) -> Callable[..., Any]:
    """Wrap `fn` with guarded dispatch to zero or more cached kernels."""
    plan_list = list(plans)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        stats["calls"] = int(stats.get("calls", 0)) + 1
        if kwargs:
            _fallback(stats, "keyword arguments are not supported")
            return fn(*args, **kwargs)

        reasons: list[str] = []
        for plan in plan_list:
            stats["guard_checks"] = int(stats.get("guard_checks", 0)) + 1
            ok, reason = guard_arrays(args, plan)
            if not ok:
                stats["guard_failed"] = int(stats.get("guard_failed", 0)) + 1
                reasons.append(reason or "guard failed")
                continue
            stats["guard_passed"] = int(stats.get("guard_passed", 0)) + 1
            try:
                kernel = _get_kernel(plan["kernel_path"], len(args))
                result = kernel(args)
            except Exception as exc:
                stats["kernel_errors"] = int(stats.get("kernel_errors", 0)) + 1
                reason = f"kernel error: {type(exc).__name__}: {exc}"
                reasons.append(reason)
                continue
            stats["kernel_calls"] = int(stats.get("kernel_calls", 0)) + 1
            return result

        reason = "; ".join(reasons) if reasons else "no cached kernel matched"
        _fallback(stats, reason)
        return fn(*args, **kwargs)

    wrapper.__name__ = getattr(fn, "__name__", name)
    return wrapper
