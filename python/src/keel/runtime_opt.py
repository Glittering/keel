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

import os

_NP = None
_KERNEL_CACHE: dict = {}
_CONFIG = None
_STATS = None
_OBSERVATION: dict = {}
_BC_TRACES: list = []
_BC_TRACED: set = set()
_MAX_BC_TRACES = 6


def _max_bc_traces() -> int:
    raw = os.environ.get("KEEL_BC_TRACE_MAX")
    if raw:
        try:
            value = int(raw)
            if value >= 1:
                return value
        except ValueError:
            pass
    return _MAX_BC_TRACES


# Small inputs are faster in pure Python than through the guarded kernel
# dispatch (ctypes call + arg/shape guards dominate empty/tiny loops). Plans
# whose observed sequence arguments are all below this length skip the kernel
# wrapper entirely; larger plans also bypass per-call for small runtime
# arguments while counting `bypass_calls`.
SMALL_INPUT_BYPASS_LEN = 128


def new_stats() -> dict:
    return {
        "calls": 0,
        "kernel_calls": 0,
        "fallback_calls": 0,
        "bypass_calls": 0,
        "bypass_plans": 0,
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


def _get_bytecode_kernel(path: str):
    key = ("bc", path)
    kernel = _KERNEL_CACHE.get(key)
    if kernel is None:
        from . import bytecode_codegen

        kernel = bytecode_codegen.load_kernel(path)
        _KERNEL_CACHE[key] = kernel
    return kernel


def _bytecode_guard(fn, args: tuple, plan: dict, fp_cache: dict | None = None):
    expected = plan.get("nargs")
    if not isinstance(expected, int) or len(args) != expected:
        return False, (
            f"argument count {len(args)} != expected "
            f"{expected if isinstance(expected, int) else '?'}"
        )
    library_plan = plan.get("scope") == "library" or isinstance(plan.get("self_spec"), dict)
    if not library_plan:
        return True, None
    from .bytecode_trace import code_fingerprint

    cache = fp_cache if isinstance(fp_cache, dict) else {}

    def _code_sha(code) -> str | None:
        if code is None:
            return None
        cached = cache.get(id(code))
        if cached is not None and cached[0] is code:
            return cached[1]
        actual = code_fingerprint(code)
        cache[id(code)] = (code, actual)
        return actual

    expected_code_sha = plan.get("method_code_sha")
    if isinstance(expected_code_sha, str) and expected_code_sha:
        actual = _code_sha(getattr(fn, "__code__", None))
        if actual != expected_code_sha:
            return False, "library method code fingerprint mismatch"
    self_spec = plan.get("self_spec")
    if not isinstance(self_spec, dict) or not args:
        return False, "library plan missing self metadata"
    instance = args[0]
    cls = type(instance)
    if cls.__name__ != self_spec.get("class") or cls.__module__ != self_spec.get("module"):
        return False, (
            f"self type mismatch: {cls.__module__}.{cls.__name__} != "
            f"{self_spec.get('module')}.{self_spec.get('class')}"
        )
    attrs = self_spec.get("attrs")
    if isinstance(attrs, dict):
        for attr_name, expected_attr in attrs.items():
            if not isinstance(expected_attr, dict):
                return False, f"malformed self attr plan {attr_name!r}"
            value = getattr(instance, attr_name, None)
            original = value
            seen: set[int] = set()
            while (
                original is not None
                and id(original) not in seen
                and getattr(original, "__wrapped__", None) is not None
            ):
                seen.add(id(original))
                original = getattr(original, "__wrapped__", None)
            func_obj = getattr(original, "__func__", original)
            code = getattr(func_obj, "__code__", None)
            if code is None:
                return False, f"self.{attr_name} is not a Python callable"
            actual = _code_sha(code)
            if actual != expected_attr.get("code_sha"):
                return False, f"self.{attr_name} code fingerprint mismatch"
    attr_types = self_spec.get("attr_types")
    if isinstance(attr_types, dict):
        for attr_name, expected_type in attr_types.items():
            value = getattr(instance, attr_name, None)
            if expected_type == "dict":
                if type(value) is not dict:
                    return False, f"self.{attr_name} is no longer a dict"
                inst_dict = getattr(instance, "__dict__", None)
                if not isinstance(inst_dict, dict) or inst_dict.get(attr_name) is not value:
                    return False, f"self.{attr_name} is not a plain instance dict attribute"
            else:
                return False, f"unsupported self attr type guard {expected_type!r}"
    guards = plan.get("global_guards")
    if isinstance(guards, list) and guards:
        globals_ = getattr(fn, "__globals__", None)
        if not isinstance(globals_, dict):
            return False, "function globals unavailable for library guard"
        for guard in guards:
            if not isinstance(guard, dict):
                return False, "malformed global guard"
            name = guard.get("name")
            if not isinstance(name, str) or not name:
                return False, "malformed global guard name"
            if guard.get("kind") == "none" and globals_.get(name) is not None:
                return False, f"library global {name!r} is no longer None"
            if guard.get("kind") == "builtin":
                import builtins

                builtin_name = guard.get("builtin")
                target = getattr(builtins, builtin_name, None) if isinstance(builtin_name, str) else None
                if target is None or globals_.get(name, target) is not target:
                    return False, f"library global {name!r} is no longer builtins.{builtin_name}"
    return True, None


def _inlined_helpers_ok(fn, plan: dict, fp_cache: dict):
    helpers = plan.get("inlined_helpers")
    if not helpers:
        return True, None
    if not isinstance(helpers, list):
        return False, "inlined helper metadata is malformed"
    globals_ = getattr(fn, "__globals__", None)
    if not isinstance(globals_, dict):
        return False, "function globals unavailable for inlined helper guard"
    from .bytecode_trace import code_fingerprint

    for item in helpers:
        if not isinstance(item, dict):
            return False, "inlined helper metadata is malformed"
        name = item.get("name")
        expected = item.get("code_sha")
        if not isinstance(name, str) or not isinstance(expected, str):
            return False, "inlined helper metadata is malformed"
        current = globals_.get(name)
        current_code = getattr(current, "__code__", None)
        if current_code is None:
            return False, (
                f"内联辅助函数 `{name}` 已被重新定义或缺失（找不到函数代码）"
            )
        cache_key = id(current_code)
        cached = fp_cache.get(cache_key)
        if cached is not None and cached[0] is current_code:
            actual = cached[1]
        else:
            actual = code_fingerprint(current_code)
            fp_cache[cache_key] = (current_code, actual)
        if actual != expected:
            return False, (
                f"内联辅助函数 `{name}` 已被重新定义/替换（源码指纹不一致）"
            )
    return True, None


def _copy_metadata(wrapper, fn, name: str) -> None:
    wrapper.__name__ = getattr(fn, "__name__", name)
    wrapper.__qualname__ = getattr(fn, "__qualname__", getattr(fn, "__name__", name))
    wrapper.__doc__ = getattr(fn, "__doc__", None)
    wrapper.__module__ = getattr(fn, "__module__", None)
    wrapper.__wrapped__ = fn


def _is_bytecode_plan(plan) -> bool:
    return isinstance(plan, dict) and (
        plan.get("plan_kind") == "bytecode"
        or plan.get("backend") == "bytecode-c"
    )


def _plan_seq_positions(plan) -> list[int]:
    """Argument positions that are list/tuple sequences in a bytecode plan."""
    positions: list[int] = []
    spec = plan.get("arg_spec") if isinstance(plan, dict) else None
    if not isinstance(spec, list):
        return positions
    for index, entry in enumerate(spec):
        if isinstance(entry, dict) and entry.get("type") in ("list", "tuple"):
            positions.append(index)
    return positions


def _plan_observed_small(plan) -> bool:
    """True when a bytecode plan was traced on small sequence inputs only."""
    positions = _plan_seq_positions(plan)
    if not positions:
        return False
    spec = plan.get("arg_spec") if isinstance(plan, dict) else None
    if not isinstance(spec, list) or len(spec) != plan.get("nargs", len(spec)):
        return False
    for index in positions:
        expected_len = spec[index].get("len")
        if not isinstance(expected_len, int) or expected_len >= SMALL_INPUT_BYPASS_LEN:
            return False
    return True


def wrap_with_kernel(fn, name: str, plans: list, stats: dict):
    """Wrap `fn` with guarded dispatch to zero or more cached kernels."""
    plan_list = [p for p in plans if isinstance(p, dict)]
    if plan_list and all(_is_bytecode_plan(p) for p in plan_list) and all(
        _plan_observed_small(p) for p in plan_list
    ):
        # Hotspot compiled on tiny inputs: keep the original Python callable so
        # warm calls have zero kernel-dispatch overhead.
        stats["bypass_plans"] = int(stats.get("bypass_plans", 0)) + len(plan_list)
        return fn

    single_plan = plan_list[0] if len(plan_list) == 1 and _is_bytecode_plan(plan_list[0]) else None
    single_positions = _plan_seq_positions(single_plan) if single_plan is not None else []
    single_nargs = single_plan.get("nargs") if single_plan is not None else None

    helper_fp_cache: dict = {}

    def wrapper(*args, **kwargs):
        stats["calls"] = int(stats.get("calls", 0)) + 1
        if kwargs:
            _fallback(stats, "keyword arguments are not supported")
            return fn(*args, **kwargs)
        if single_positions and (single_nargs is None or len(args) == single_nargs):
            small = True
            for _pos in single_positions:
                _arg = args[_pos]
                if (
                    type(_arg) is not list
                    and type(_arg) is not tuple
                ) or len(_arg) >= SMALL_INPUT_BYPASS_LEN:
                    small = False
                    break
            if small:
                stats["bypass_calls"] = int(stats.get("bypass_calls", 0)) + 1
                return fn(*args)

        reasons = []
        for plan in plan_list:
            stats["guard_checks"] = int(stats.get("guard_checks", 0)) + 1
            is_bytecode = (
                plan.get("plan_kind") == "bytecode"
                or plan.get("backend") == "bytecode-c"
            )
            if is_bytecode:
                ok, reason = _bytecode_guard(fn, args, plan, helper_fp_cache)
                if ok:
                    ok, reason = _inlined_helpers_ok(fn, plan, helper_fp_cache)
            else:
                ok, reason = guard_arrays(args, plan)
            if not ok:
                stats["guard_failed"] = int(stats.get("guard_failed", 0)) + 1
                reasons.append(reason or "guard failed")
                continue
            stats["guard_passed"] = int(stats.get("guard_passed", 0)) + 1
            try:
                if is_bytecode:
                    kernel = _get_bytecode_kernel(plan["kernel_path"])
                    kernel_ok, result = kernel.call(*args)
                    if not kernel_ok:
                        stats["guard_failed"] = int(stats.get("guard_failed", 0)) + 1
                        reasons.append(
                            "bytecode kernel rejected input "
                            "(type/overflow/domain mismatch)"
                        )
                        continue
                else:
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


def _bytecode_traceable(fn) -> bool:
    code = getattr(fn, "__code__", None)
    if code is None:
        return False
    # Skip varargs / keyword-only / defaults / generator / coroutine functions;
    # the bytecode backend only specializes plain positional `def f(a, b)`.
    if code.co_kwonlyargcount:
        return False
    if getattr(fn, "__defaults__", None):
        return False
    if code.co_flags & (0x04 | 0x08 | 0x20 | 0x80 | 0x100):
        return False
    return True


def observe(fn, name: str, line: int | None = None, *, scope: str = "entry"):
    """Wrap a function to record first-call signature and (cold runs) one trace.

    Used by the cold baseline run so the optimizer can see real argument types,
    dtypes, shapes and contiguity before deciding whether a native kernel is
    applicable, and so the bytecode JIT gets one bounded trace per top-level
    function. The original function is executed exactly once per call and its
    result/output is never changed.
    """
    observation = _OBSERVATION
    if line is None:
        code = getattr(fn, "__code__", None)
        line = getattr(code, "co_firstlineno", 0) if code is not None else 0
    trace_key = (name, int(line))
    state = {
        "tracing": False,
        "traced": False,
        "untraceable": not _bytecode_traceable(fn),
    }

    def wrapper(*args, **kwargs):
        if state["traced"] or state.get("skip"):
            return fn(*args, **kwargs)
        info = observation.get(name)
        if info is None:
            info = {"calls": 0, "signature": _describe_call(args, kwargs)}
            observation[name] = info
        info["calls"] = int(info["calls"]) + 1
        if state.get("untraceable"):
            # Signature is all the numeric optimizer needs from an untraceable
            # helper; avoid per-call bookkeeping on hot library helpers.
            state["skip"] = True
            return fn(*args, **kwargs)
        if (
            not state["traced"]
            and not state["tracing"]
            and not kwargs
            and os.environ.get("KEEL_BC_TRACE") == "1"
            and len(_BC_TRACES) < _max_bc_traces()
            and trace_key not in _BC_TRACED
            and not state.get("untraceable")
        ):
            state["tracing"] = True
            try:
                from . import bytecode_opt

                result, job = bytecode_opt.trace_call(
                    fn, name, int(line), args, None, scope=scope
                )
            finally:
                state["tracing"] = False
                state["traced"] = True
                _BC_TRACED.add(trace_key)
            if isinstance(job, dict):
                _BC_TRACES.append(job)
            return result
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


def get_bytecode_traces() -> list:
    return list(_BC_TRACES)
