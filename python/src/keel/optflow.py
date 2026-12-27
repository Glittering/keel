"""M2 orchestration: prepare/verify/cache cold kernels and apply warm plans.

Parent-side only: this module never imports or executes user code. The baseline
script and the verifier run in separate sandboxed child processes.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import cache
from . import record as _record

DEFAULT_THRESHOLD = 1.2
DEFAULT_REPS = 21
DEFAULT_SEED = 7


def cache_dir_for(workspace: Path) -> Path:
    override = os.environ.get("KEEL_CACHE_DIR")
    if override:
        return Path(override).expanduser()
    return workspace / ".keel" / "cache"


def environment() -> tuple[str, dict[str, str]]:
    """Return (hardware fingerprint, platform descriptor), both cheap/cached."""
    uname = os.uname()
    platform_info = {"system": sys.platform, "machine": uname.machine}
    override = os.environ.get("KEEL_HW_FINGERPRINT")
    if override:
        hardware = override
    else:
        hardware = f"{uname.sysname}:{uname.machine}:{uname.release}"
    return hardware, platform_info


def load_plans(
    cache_dir: Path, code_hash: str, hardware: str, platform_info: dict[str, str]
) -> list[dict[str, Any]]:
    try:
        return cache.load_plans(
            cache_dir,
            code_hash=code_hash,
            hardware=hardware,
            platform=platform_info,
        )
    except Exception:
        return []


def write_child_config(path: Path, plans: list[dict[str, Any]]) -> None:
    import json

    path.write_text(json.dumps({"plans": plans}, ensure_ascii=False), encoding="utf-8")


def _base(
    analysis: dict[str, Any] | None,
    *,
    status: str,
    reason: str | None,
    cache_info: dict[str, Any] | None = None,
    benchmark: dict[str, Any] | None = None,
    verification: dict[str, Any] | None = None,
    runtime: dict[str, Any] | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    analysis = analysis or {}
    return {
        "status": status,
        "function": analysis.get("function"),
        "line": analysis.get("line"),
        "backend": backend or cache.BACKEND,
        "reason": reason,
        "pattern": analysis.get("pattern"),
        "cache": cache_info or {"hit": False, "key": None, "path": None},
        "benchmark": benchmark,
        "verification": verification,
        "runtime": runtime,
    }


def skipped(record: dict[str, Any]) -> dict[str, Any]:
    return _base(
        None,
        status="skipped",
        reason=(
            "baseline run did not finish with status ok "
            f"(status `{record.get('status')}`); optimization skipped"
        ),
    )


def error_optimization(exc: BaseException) -> dict[str, Any]:
    return _base(
        None,
        status="error",
        reason=(
            f"optimizer error: {type(exc).__name__}: {exc}; "
            "user code ran interpreted"
        ),
    )


def warm_optimization(
    plans: list[dict[str, Any]],
    runtime: dict[str, Any] | None,
    cache_dir: Path,
) -> dict[str, Any]:
    primary = plans[0]
    key = primary.get("key")
    backend = primary.get("backend") or cache.BACKEND
    analysis = {
        "function": primary.get("function"),
        "line": primary.get("line"),
        "pattern": primary.get("pattern"),
    }
    cache_info = {
        "hit": True,
        "key": key,
        "path": str(cache_dir / key) if key else None,
    }
    benchmark = primary.get("benchmark")
    verification = primary.get("verification")
    if not isinstance(runtime, dict) or int(runtime.get("calls", 0)) == 0:
        return _base(
            analysis,
            status="not_supported",
            reason=(
                "cached kernel wrapper was not invoked (target function may not "
                "have been called); stays interpreted"
            ),
            cache_info=cache_info,
            benchmark=benchmark,
            verification=verification,
            runtime=runtime if isinstance(runtime, dict) else None,
            backend=backend,
        )

    calls = int(runtime.get("calls", 0))
    kernel_calls = int(runtime.get("kernel_calls", 0))
    fallback_calls = int(runtime.get("fallback_calls", 0))
    if fallback_calls > 0 and kernel_calls == 0:
        reasons = runtime.get("reasons") or {}
        if isinstance(reasons, dict):
            detail = "; ".join(sorted(str(key) for key in reasons))
        else:
            detail = "; ".join(str(key) for key in reasons)
        reason = "guard rejected input; Python fallback" + (f": {detail}" if detail else "")
        return _base(
            analysis,
            status="fallback",
            reason=reason,
            cache_info=cache_info,
            benchmark=benchmark,
            verification=verification,
            runtime=runtime,
            backend=backend,
        )

    reason = None
    if fallback_calls > 0:
        reason = (
            f"partial fallback: {kernel_calls}/{calls} calls used the native kernel"
        )
    return _base(
        analysis,
        status="applied",
        reason=reason,
        cache_info=cache_info,
        benchmark=benchmark,
        verification=verification,
        runtime=runtime,
        backend=backend,
    )


def cold_optimization(
    record: dict[str, Any],
    observation: dict[str, Any] | None,
    cache_dir: Path,
    hardware: str,
    platform_info: dict[str, str],
    entry_abs: Path,
    bytecode_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    numeric = _cold_numeric_optimization(
        record, observation, cache_dir, hardware, platform_info, entry_abs
    )
    if numeric.get("status") == "prepared":
        return numeric
    from . import bytecode_opt

    bytecode = bytecode_opt.cold_optimization(
        record, bytecode_traces, cache_dir, hardware, platform_info, entry_abs
    )
    if isinstance(bytecode, dict) and bytecode.get("attempted"):
        bc_opt = bytecode["optimization"]
        if bc_opt.get("status") == "prepared":
            return bc_opt
        if numeric.get("pattern") is not None:
            # Numeric reduction pattern matched. If the numeric failure is
            # about numpy dtype/shape eligibility, keep the numeric advice
            # (e.g. int accumulator / dtype fix); otherwise this hotspot is a
            # plain Python container loop and the bytecode backend is primary.
            numeric_reason = str(numeric.get("reason") or "").lower()
            if "dtype" in numeric_reason or "shape" in numeric_reason:
                return numeric
            return bc_opt
        reason_text = str(bc_opt.get("reason") or "").lower()
        if any(
            marker in reason_text
            for marker in (
                "unstable type",
                "truncated",
                "unsupported opcode",
                "unsupported generator expression",
                "unsupported constant type code",
                "unsupported call",
                "unsupported string method",
                "zip() expects",
            )
        ):
            return bc_opt
        return numeric
    return numeric


def _cold_numeric_optimization(
    record: dict[str, Any],
    observation: dict[str, Any] | None,
    cache_dir: Path,
    hardware: str,
    platform_info: dict[str, str],
    entry_abs: Path,
) -> dict[str, Any]:
    from . import codegen, _verify
    from . import optimizer as _optimizer

    analysis = _optimizer.analyze_record(record, workspace=Path(record["workspace"]))
    status = analysis.get("status")
    if status != "specializable":
        reason = analysis.get("reason")
        if status == "not_supported":
            if reason and "interpreted" not in reason.lower():
                reason = f"{reason}; stays interpreted"
            elif not reason:
                reason = "unsupported pattern; stays interpreted"
        return _base(analysis, status=status, reason=reason)

    function = analysis["function"]
    pattern = analysis["pattern"]
    observed = observation.get(function) if isinstance(observation, dict) else None
    if not isinstance(observed, dict):
        return _base(
            analysis,
            status="not_supported",
            reason=f"no observed call for `{function}` in the baseline run; stays interpreted",
        )
    signature = observed.get("signature")
    if not isinstance(signature, dict) or not signature.get("ok"):
        detail = (
            signature.get("reason")
            if isinstance(signature, dict)
            else "missing input signature"
        )
        return _base(
            analysis,
            status="not_supported",
            reason=f"observed inputs are not eligible ({detail}); stays interpreted",
        )
    shapes = signature.get("shapes")
    if (
        not isinstance(shapes, list)
        or len(shapes) != len(pattern.get("args", []))
        or not all(isinstance(shape, list) for shape in shapes)
    ):
        return _base(
            analysis,
            status="not_supported",
            reason="observed input shapes are incomplete; stays interpreted",
        )
    accs = pattern.get("accumulators") if isinstance(pattern.get("accumulators"), list) else []
    pattern_int = any(isinstance(acc, dict) and acc.get("kind") == "int" for acc in accs)
    expected_dtype = "int64" if pattern_int else "float64"
    dtypes = signature.get("dtypes")
    if isinstance(dtypes, list):
        for index, dtype in enumerate(dtypes):
            if dtype != expected_dtype:
                return _base(
                    analysis,
                    status="not_supported",
                    reason=(
                        f"observed inputs are not eligible (arg{index}: dtype {dtype} != "
                        f"{expected_dtype}); stays interpreted"
                    ),
                )
    if pattern.get("loop_kind") == "index" and len({tuple(shape) for shape in shapes}) > 1:
        return _base(
            analysis,
            status="not_supported",
            reason="index loop requires all inputs to have the same length; stays interpreted",
        )

    build_dir = Path(tempfile.mkdtemp(prefix="keel-opt-"))
    try:
        try:
            source_c = codegen.generate_c(pattern)
            kernel_path = codegen.compile_kernel(pattern, build_dir)
        except codegen.CompileError as exc:
            return _base(
                analysis,
                status="not_supported",
                reason=f"native compilation unavailable ({exc}); stays interpreted",
            )

        key = cache.make_key(
            code_hash=record["code_hash"],
            function=function,
            line=int(analysis["line"]),
            pattern=pattern,
            shapes=shapes,
            hardware=hardware,
            platform=platform_info,
        )
        pending_meta = {
            "schema": cache.SCHEMA,
            "backend": cache.BACKEND,
            "status": "pending",
            "key": key,
            "code_hash": record["code_hash"],
            "function": function,
            "line": int(analysis["line"]),
            "pattern": pattern,
            "shapes": shapes,
            "hardware": hardware,
            "platform": platform_info,
            "created_at": _record.utc_now_iso(),
        }
        # Stage the kernel at its final cache path and verify that exact file so
        # the first cached warm run does not pay macOS's one-time dlopen
        # validation for a brand-new library path (findings F008).
        entry = cache.store_entry(
            cache_dir,
            key=key,
            kernel_path=kernel_path,
            source_code=source_c,
            meta=pending_meta,
        )
        verified: dict[str, Any]
        try:
            verify_config = {
                "script": str(entry_abs),
                "function": function,
                "line": int(analysis["line"]),
                "kernel_path": str(entry / kernel_path.name),
                "shapes": shapes,
                "pattern": pattern,
                "threshold": DEFAULT_THRESHOLD,
                "reps": DEFAULT_REPS,
                "seed": DEFAULT_SEED,
            }
            try:
                verified = _verify.run_verification(verify_config)
            except Exception as exc:
                verified = {
                    "accepted": False,
                    "kind": "verifier_error",
                    "outputs_equal": False,
                    "cases": 0,
                    "reason": f"verifier failed: {type(exc).__name__}: {exc}",
                    "benchmark": None,
                }

            verification = {
                "cases": int(verified.get("cases") or 0),
                "outputs_equal": bool(verified.get("outputs_equal")),
                "kind": verified.get("kind"),
                "reason": verified.get("reason"),
            }
            benchmark = verified.get("benchmark")
            if (
                verified.get("accepted")
                and isinstance(benchmark, dict)
                and benchmark.get("accepted")
            ):
                cache.update_meta(
                    entry,
                    {
                        "status": "verified",
                        "benchmark": benchmark,
                        "verification": verification,
                    },
                )
                return _base(
                    analysis,
                    status="prepared",
                    reason=None,
                    cache_info={"hit": False, "key": key, "path": str(entry)},
                    benchmark=benchmark,
                    verification=verification,
                )

            # Not accepted: remove the pending cache entry before reporting.
            shutil.rmtree(entry, ignore_errors=True)
            if verified.get("kind") == "below_threshold" and verification["outputs_equal"]:
                reason = (
                    verified.get("reason")
                    or "speedup below threshold; kernel discarded"
                )
                return _base(
                    analysis,
                    status="discarded",
                    reason=reason,
                    benchmark=benchmark if isinstance(benchmark, dict) else None,
                    verification=verification,
                )

            reason = verified.get("reason") or (
                f"verification failed ({verified.get('kind')}); kernel discarded"
            )
            if "discard" not in reason.lower():
                reason = f"{reason}; kernel discarded"
            return _base(
                analysis,
                status="discarded",
                reason=reason,
                benchmark=benchmark if isinstance(benchmark, dict) else None,
                verification=verification,
            )
        except BaseException:
            shutil.rmtree(entry, ignore_errors=True)
            raise
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)
