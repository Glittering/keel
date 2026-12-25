"""Runtime guard, fallback wrapper, observation and warm instrumentation (M2).

The guard is intentionally strict: only exact `numpy.ndarray` objects with
float64 dtype, 1-D shape matching the cached signature, and C-contiguous memory
are sent to the C ABI. Everything else (different dtype, shape, non-contiguous
arrays, lists, ndarray subclasses, keyword calls) falls back to the original
Python function and the reason is counted for the report.

Only the standard library is imported at module import time, so installing the
cached-kernel wrapper stays cheap on warm runs; ctypes and numpy are loaded
lazily only when a kernel call actually needs them.
"""

from __future__ import annotations

_NP = None
_KERNEL_CACHE: dict = {}
_CONFIG = None
_STATS = None
_OBSERVATION: dict = {}


def new_stats() -> dict:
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


def _record_reason(stats: dict, reason: str) -> None:
    reasons = stats.setdefault("reasons", {})
    reasons[reason] = int(reasons.get(reason, 0)) + 1


def _fallback(stats: dict, reason: str) -> None:
    stats["fallback_calls"] = int(stats.get("fallback_calls", 0)) + 1
    _record_reason(stats, reason)


def _numpy():
    global _NP
    if _NP is None:
        import numpy

        _NP = numpy
    return _NP


def guard_arrays(args: tuple, plan: dict):
    """Return (ok, reason) for sending `args` to the plan's C kernel."""
    expected_shapes = plan.get("shapes")
    nargs = len(args)
    if not isinstance(expected_shapes, list) or len(expected_shapes) != nargs:
        return False, (
            f"argument count {nargs} != expected "
            f"{len(expected_shapes) if isinstance(expected_shapes, list) else '?'}"
        )
    try:
        np = _numpy()
    except Exception as exc:  # only when numpy is absent
        return False, f"numpy unavailable for guard: {type(exc).__name__}: {exc}"

    expected_np = _expected_dtype(np, plan)
    expected_name = "int64" if expected_np is np.int64 else "float64"
    for index, (arg, expected) in enumerate(zip(args, expected_shapes)):
        if type(arg) is not np.ndarray:
            return False, f"arg{index}: type {type(arg).__name__} != numpy.ndarray"
        if arg.dtype != expected_np:
            return False, f"arg{index}: dtype {arg.dtype} != {expected_name}"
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


def _expected_dtype(np, plan: dict):
    """float64 for float kernels, int64 for integer kernels (M5-P1)."""
    pattern = plan.get("pattern") if isinstance(plan, dict) else None
    if isinstance(pattern, dict):
        accs = pattern.get("accumulators")
        if isinstance(accs, list) and any(
            isinstance(acc, dict) and acc.get("kind") == "int" for acc in accs
        ):
            return np.int64
    return np.float64


def _load_kernel(path: str, nargs: int):
    # Lazy import keeps warm startup cheap; codegen knows both the legacy and
    # the self-describing v2 kernel ABI.
    from . import codegen

    return codegen.load_kernel(path, nargs)


def _get_kernel(path: str, nargs: int):
    key = (path, nargs)
    kernel = _KERNEL_CACHE.get(key)
    if kernel is None:
        kernel = _load_kernel(path, nargs)
        _KERNEL_CACHE[key] = kernel
    return kernel


def _copy_metadata(wrapper, fn, name: str) -> None:
    wrapper.__name__ = getattr(fn, "__name__", name)
    wrapper.__qualname__ = getattr(fn, "__qualname__", getattr(fn, "__name__", name))
    wrapper.__doc__ = getattr(fn, "__doc__", None)
    wrapper.__module__ = getattr(fn, "__module__", None)
    wrapper.__wrapped__ = fn


def wrap_with_kernel(fn, name: str, plans: list, stats: dict):
    """Wrap `fn` with guarded dispatch to zero or more cached kernels."""
    plan_list = list(plans)

    def wrapper(*args, **kwargs):
        stats["calls"] = int(stats.get("calls", 0)) + 1
        if kwargs:
            _fallback(stats, "keyword arguments are not supported")
            return fn(*args, **kwargs)

        reasons = []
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

    _copy_metadata(wrapper, fn, name)
    return wrapper


def _describe_call(args: tuple, kwargs: dict) -> dict:
    if kwargs:
        return {
            "ok": False,
            "reason": "keyword arguments are not supported",
            "shapes": None,
            "args": [],
        }
    try:
        np = _numpy()
    except Exception:
        np = None

    described = []
    issues = []
    lengths = []
    for index, arg in enumerate(args):
        if np is not None and type(arg) is np.ndarray:
            dtype = str(arg.dtype)
            entry = {
                "type": "ndarray",
                "dtype": dtype,
                "shape": [int(dim) for dim in arg.shape],
                "ndim": int(arg.ndim),
                "c_contiguous": bool(arg.flags.c_contiguous),
            }
            if dtype not in ("float64", "int64"):
                issues.append(f"arg{index}: dtype {dtype} != float64/int64")
            elif arg.ndim != 1:
                issues.append(f"arg{index}: ndim {arg.ndim} != 1")
            elif not arg.flags.c_contiguous:
                issues.append(f"arg{index}: not contiguous")
            else:
                lengths.append(int(arg.shape[0]))
            described.append(entry)
        else:
            type_name = type(arg).__name__
            described.append({"type": type_name})
            issues.append(f"arg{index}: type {type_name} != numpy.ndarray")

    if not issues and len(set(lengths)) > 1:
        issues.append("arguments have different lengths (zip truncates); not supported")

    shapes = None
    dtypes = None
    if not issues:
        shapes = [entry["shape"] for entry in described]
        dtypes = [entry["dtype"] for entry in described]
    return {
        "ok": not issues,
        "reason": "; ".join(issues) if issues else None,
        "shapes": shapes,
        "dtypes": dtypes,
        "args": described,
    }


def observe(fn, name: str):
    """Wrap a candidate function to record its first-call input signature.

    Used by the cold baseline run so the optimizer can see real argument types,
    dtypes, shapes and contiguity before deciding whether a native kernel is
    applicable. The original function is always executed and its result/output
    is never changed.
    """
    observation = _OBSERVATION

    def wrapper(*args, **kwargs):
        info = observation.get(name)
        if info is None:
            info = {"calls": 0, "signature": _describe_call(args, kwargs)}
            observation[name] = info
        info["calls"] = int(info["calls"]) + 1
        return fn(*args, **kwargs)

    _copy_metadata(wrapper, fn, name)
    return wrapper


def _load_config() -> dict:
    global _CONFIG
    if _CONFIG is None:
        import json
        import os

        path = os.environ.get("KEEL_OPT_CONFIG")
        try:
            if not path:
                raise FileNotFoundError("KEEL_OPT_CONFIG not set")
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        _CONFIG = data
    return _CONFIG


def instrument(fn, name: str, line: int | None = None):
    """Wrap a cached-kernel target for a warm `keel run`."""
    global _STATS
    config = _load_config()
    raw_plans = config.get("plans") if isinstance(config, dict) else None
    plans = []
    if isinstance(raw_plans, list):
        for plan in raw_plans:
            if not isinstance(plan, dict) or plan.get("function") != name:
                continue
            if line is not None and plan.get("line") not in (None, line):
                continue
            plans.append(plan)
    if not plans:
        return fn
    if _STATS is None:
        _STATS = new_stats()
    return wrap_with_kernel(fn, name, plans, _STATS)


def get_observation() -> dict:
    return _OBSERVATION


def get_runtime_stats():
    return _STATS
