"""M6-S10: benchmark suite, metrics and performance regression gate.

`keel bench` runs every sample under `bench/cases` through a cold `keel build`
(cache write + verification + micro-benchmark) and a warm `keel run` (cache
hit), then reports:

* geometric-mean speedup vs CPython and vs `clang -O3 -ffp-contract=off` C;
* compile coverage (compiled cases / total cases);
* runtime fallback rate (fallback calls / kernel calls);
* cold/hot startup wall time;
* cache write / hit / invalidation flags.

`evaluate_gate(report, baseline)` is the CI gate: it fails on speed regressions
beyond the recorded threshold, compile-coverage/fallback regressions, failed
verification, or cache invalidation. It is deterministic and does not run any
code itself.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA = "keel.m6.bench.v1"

# Sample descriptors (paths are relative to the bench suite directory).
CASES: list[dict[str, Any]] = [
    {
        "id": "numeric_sum",
        "category": "numeric",
        "script": "cases/numeric_sum.py",
        "function": "sum_list",
        "c_reference": "numeric_sum",
        "description": "纯数值 float list 求和（字节码 JIT：向量化/并行）",
    },
    {
        "id": "business_rows",
        "category": "business_rows",
        "script": "cases/business_rows.py",
        "function": "total_price",
        "c_reference": "business_rows",
        "description": "业务 list[dict] 字段求和（列式影子 SoA）",
    },
    {
        "id": "strings",
        "category": "strings",
        "script": "cases/strings.py",
        "function": "word_score",
        "c_reference": "strings",
        "description": "字符串逐字符扫描（S5 字符串循环：ASCII 快路径 + 通用码点回退）",
    },
    {
        "id": "nested_loops",
        "category": "nested",
        "script": "cases/nested_loops.py",
        "function": "nested_sum",
        "c_reference": "nested_loops",
        "description": "双层嵌套循环归约",
    },
    {
        "id": "io_mix",
        "category": "io_mix",
        "script": "cases/io_mix.py",
        "function": "sum_parsed",
        "c_reference": "numeric_sum",
        "description": "文件 I/O + 浮点解析 + 编译求和热循环",
    },
]

DEFAULT_GATE: dict[str, Any] = {
    "max_geomean_regression_pct": 40.0,
    "max_vs_c_regression_pct": 40.0,
    "min_compile_coverage": 0.6,
    "max_fallback_rate": 0.0,
    "require_cache_hit": True,
    "require_cache_written": True,
    "require_verification": True,
    "require_status_ok": True,
}


def repo_root() -> Path:
    # <repo>/python/src/keel/bench.py -> <repo>
    return Path(__file__).resolve().parents[3]


def default_suite_dir() -> Path | None:
    override = os.environ.get("KEEL_BENCH_DIR")
    if override:
        path = Path(override).expanduser()
        return path if path.is_dir() else None
    candidates = [repo_root() / "bench", Path.cwd() / "bench"]
    for path in candidates:
        if path.is_dir():
            return path
    return None


def _geomean(values: Iterable[float]) -> float:
    items = [float(v) for v in values if isinstance(v, (int, float)) and v > 0]
    if not items:
        return 0.0
    return math.exp(sum(math.log(v) for v in items) / len(items))


def _median(values: Iterable[float]) -> float:
    items = [float(v) for v in values if isinstance(v, (int, float))]
    return float(statistics.median(items)) if items else 0.0


def _round(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


@contextlib.contextmanager
def _temp_env(updates: Mapping[str, str]):
    saved = {key: os.environ.get(key) for key in updates}
    try:
        os.environ.update({key: str(value) for key, value in updates.items()})
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _measure_python_median(script_path: Path, function: str, reps: int = 7) -> float:
    """Median per-call ms of the case function in plain CPython (no Keel)."""
    name = f"_keel_bench_case_{script_path.stem}"
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load benchmark case: {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    fn = getattr(module, function)
    args = getattr(module, "DATA")
    if not isinstance(args, (list, tuple)):
        args = [args]
    for _ in range(3):
        fn(*args)
    times: list[float] = []
    for _ in range(reps):
        started = time.perf_counter()
        fn(*args)
        times.append((time.perf_counter() - started) * 1000.0)
    return float(statistics.median(times))


def _find_compiler() -> str | None:
    for name in (
        os.environ.get("KEEL_BENCH_CC"),
        "clang",
        "cc",
    ):
        if not name:
            continue
        found = shutil.which(name)
        if found:
            return found
    return None


def _c_reference(
    suite_dir: Path,
    name: str,
    build_dir: Path,
    compiler: str | None,
) -> dict[str, Any]:
    source = suite_dir / "c_reference" / f"{name}.c"
    if not compiler:
        return {"available": False, "reason": "no C compiler found (clang/cc)"}
    if not source.is_file():
        return {"available": False, "reason": f"C reference missing: {source}"}
    binary = build_dir / f"bench_{name}"
    try:
        compiled = subprocess.run(
            [compiler, "-O3", "-ffp-contract=off", str(source), "-o", str(binary), "-lm"],
            capture_output=True,
            text=True,
            timeout=60.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "reason": f"C compile failed: {type(exc).__name__}: {exc}"}
    if compiled.returncode != 0 or not binary.is_file():
        detail = (compiled.stderr or compiled.stdout or "").strip()[-400:]
        return {"available": False, "reason": f"C compile failed: {detail or compiled.returncode}"}
    try:
        ran = subprocess.run(
            [str(binary)],
            capture_output=True,
            text=True,
            timeout=30.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "reason": f"C run failed: {type(exc).__name__}: {exc}"}
    if ran.returncode != 0:
        return {"available": False, "reason": f"C reference exit {ran.returncode}"}
    line = (ran.stdout or "").strip().splitlines()[-1] if (ran.stdout or "").strip() else ""
    try:
        payload = json.loads(line)
        median_ms = float(payload["median_ms"])
    except (ValueError, KeyError, TypeError, IndexError):
        return {"available": False, "reason": f"C reference bad output: {line[:200]!r}"}
    return {
        "available": True,
        "median_ms": median_ms,
        "reps": payload.get("reps"),
        "checksum": payload.get("checksum"),
    }


def _reason_for_uncompiled(cold_record: Mapping[str, Any], function: str) -> str:
    optimization = cold_record.get("optimization") or {}
    reason = optimization.get("reason") if isinstance(optimization, Mapping) else None
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    advice = cold_record.get("advice") or {}
    rows = []
    if isinstance(advice, Mapping):
        rows = list(advice.get("not_accelerated") or [])
    for row in rows:
        if isinstance(row, Mapping) and row.get("function") == function:
            text = row.get("reason") or row.get("summary")
            if isinstance(text, str) and text.strip():
                return text.strip()
    for row in rows:
        if isinstance(row, Mapping):
            text = row.get("reason") or row.get("summary")
            if isinstance(text, str) and text.strip():
                return text.strip()
    return "not compiled by the bytecode JIT"


def _run_case(
    suite_dir: Path,
    descriptor: Mapping[str, Any],
    work_dir: Path,
    c_cache: dict[str, dict[str, Any]],
    compiler: str | None,
) -> dict[str, Any]:
    from . import runner

    case_id = str(descriptor["id"])
    script_path = suite_dir / str(descriptor["script"])
    function = str(descriptor["function"])
    cold_out = work_dir / case_id / "cold"
    hot_out = work_dir / case_id / "hot"
    cold_out.mkdir(parents=True, exist_ok=True)
    hot_out.mkdir(parents=True, exist_ok=True)

    cold = runner.run_script(
        script_path, out_dir=cold_out, force_profile=True, quiet=True
    )
    hot = runner.run_script(
        script_path, out_dir=hot_out, force_profile=False, quiet=True
    )
    cold_rec = cold.record
    hot_rec = hot.record
    cold_opt = cold_rec.get("optimization") if isinstance(cold_rec.get("optimization"), Mapping) else {}
    hot_opt = hot_rec.get("optimization") if isinstance(hot_rec.get("optimization"), Mapping) else {}
    benchmark = cold_opt.get("benchmark") if isinstance(cold_opt.get("benchmark"), Mapping) else None
    compiled = bool(
        cold_opt.get("status") in ("prepared", "applied")
        and isinstance(benchmark, Mapping)
        and benchmark.get("accepted")
    )

    cold_cache = cold_opt.get("cache") if isinstance(cold_opt.get("cache"), Mapping) else {}
    hot_cache = hot_opt.get("cache") if isinstance(hot_opt.get("cache"), Mapping) else {}
    cache_path = cold_cache.get("path")
    cache_written = bool(
        compiled
        and isinstance(cache_path, str)
        and cache_path
        and (Path(cache_path) / "meta.json").is_file()
    )
    hot_cache_hit = bool(compiled and hot_cache.get("hit"))
    cache_invalidated = bool(compiled and not hot_cache_hit)

    runtime = hot_opt.get("runtime") if isinstance(hot_opt.get("runtime"), Mapping) else {}
    kernel_calls = int(runtime.get("kernel_calls") or 0)
    fallback_calls = int(runtime.get("fallback_calls") or 0)
    guard_failed = int(runtime.get("guard_failed") or 0)

    verification = cold_opt.get("verification") if isinstance(cold_opt.get("verification"), Mapping) else None
    verification_equal: bool | None
    if compiled:
        verification_equal = bool(verification and verification.get("outputs_equal"))
    else:
        verification_equal = None

    if compiled:
        python_median_ms = float(benchmark.get("baseline_median_ms") or 0.0)
        kernel_median_ms: float | None = float(benchmark.get("kernel_median_ms") or 0.0)
        python_speedup = float(benchmark.get("speedup") or 0.0)
        effective_median_ms = kernel_median_ms
    else:
        python_median_ms = _measure_python_median(script_path, function)
        kernel_median_ms = None
        python_speedup = 1.0
        effective_median_ms = python_median_ms

    c_ref_name = descriptor.get("c_reference")
    c_info: dict[str, Any] | None = None
    c_median_ms: float | None = None
    vs_c: float | None = None
    if c_ref_name:
        c_name = str(c_ref_name)
        if c_name not in c_cache:
            c_cache[c_name] = _c_reference(suite_dir, c_name, work_dir, compiler)
        c_info = c_cache[c_name]
        if c_info.get("available"):
            c_median_ms = float(c_info.get("median_ms") or 0.0)
            if effective_median_ms and effective_median_ms > 0 and c_median_ms > 0:
                vs_c = c_median_ms / effective_median_ms

    cold_ok = cold.record.get("status") == "ok" and cold.exit_code == 0
    hot_ok = hot.record.get("status") == "ok" and hot.exit_code == 0
    status = "ok" if (cold_ok and hot_ok) else "failed"
    reason = None
    if not compiled:
        reason = _reason_for_uncompiled(cold_rec, function)
    elif status != "ok":
        reason = f"cold/hot run failed (cold={cold_rec.get('status')}, hot={hot_rec.get('status')})"

    return {
        "id": case_id,
        "category": str(descriptor.get("category") or ""),
        "description": str(descriptor.get("description") or ""),
        "script": str(descriptor["script"]),
        "function": function,
        "compiled": compiled,
        "status": status,
        "reason": reason,
        "python_median_ms": _round(python_median_ms, 6),
        "kernel_median_ms": _round(kernel_median_ms, 6),
        "effective_median_ms": _round(effective_median_ms, 6),
        "python_speedup": _round(python_speedup, 4),
        "c_reference": str(c_ref_name) if c_ref_name else None,
        "c_reference_available": bool(c_info and c_info.get("available")),
        "c_reference_reason": None if (not c_info or c_info.get("available")) else c_info.get("reason"),
        "c_median_ms": _round(c_median_ms, 6),
        "vs_c": _round(vs_c, 4),
        "cache_written": cache_written,
        "hot_cache_hit": hot_cache_hit,
        "cache_invalidated": cache_invalidated,
        "kernel_calls": kernel_calls,
        "fallback_calls": fallback_calls,
        "guard_failed": guard_failed,
        "verification_equal": verification_equal,
        "verification_kind": (verification or {}).get("kind") if verification else None,
        "cold_wall_ms": _round(cold_rec.get("quota_used", {}).get("wall_ms"), 2),
        "hot_wall_ms": _round(hot_rec.get("quota_used", {}).get("wall_ms"), 2),
    }


def summarize(cases: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(cases)
    compiled = [case for case in cases if case.get("compiled")]
    python_speedups = [float(case["python_speedup"]) for case in compiled]
    vs_c_compiled = [
        float(case["vs_c"])
        for case in compiled
        if isinstance(case.get("vs_c"), (int, float)) and case["vs_c"] > 0
    ]
    vs_c_all = [
        float(case["vs_c"])
        for case in cases
        if isinstance(case.get("vs_c"), (int, float)) and case["vs_c"] > 0
    ]
    kernel_calls = sum(int(case.get("kernel_calls") or 0) for case in cases)
    fallback_calls = sum(int(case.get("fallback_calls") or 0) for case in cases)
    fallback_rate = (fallback_calls / kernel_calls) if kernel_calls > 0 else 0.0
    return {
        "cases": total,
        "compiled_cases": len(compiled),
        "compile_coverage": _round((len(compiled) / total) if total else 0.0, 4),
        "geomean_python_speedup": _round(_geomean(python_speedups), 4),
        "geomean_vs_c": _round(_geomean(vs_c_compiled), 4),
        "geomean_vs_c_all": _round(_geomean(vs_c_all), 4),
        "kernel_calls": kernel_calls,
        "fallback_calls": fallback_calls,
        "fallback_rate": _round(fallback_rate, 4),
        "cold_startup_ms": _round(_median(case.get("cold_wall_ms") or 0.0 for case in cases), 2),
        "hot_startup_ms": _round(_median(case.get("hot_wall_ms") or 0.0 for case in cases), 2),
        "cache_writes": sum(1 for case in cases if case.get("cache_written")),
        "cache_hits": sum(1 for case in cases if case.get("hot_cache_hit")),
        "cache_invalidations": sum(1 for case in cases if case.get("cache_invalidated")),
        "c_references": sum(1 for case in cases if case.get("c_median_ms") is not None),
    }


def run_bench(
    *,
    suite_dir: str | Path | None = None,
    cases: Iterable[str] | None = None,
    parallel: bool = False,
) -> dict[str, Any]:
    """Run the benchmark suite and return a `keel.m6.bench.v1` report."""
    from . import record as record_mod

    suite = Path(suite_dir).expanduser().resolve() if suite_dir is not None else default_suite_dir()
    if suite is None or not suite.is_dir():
        raise ValueError(
            "bench suite not found; run from the keel repo, pass --suite DIR, or set KEEL_BENCH_DIR"
        )
    selected_ids = [str(item).strip() for item in cases or [] if str(item).strip()]
    by_id = {str(item["id"]): item for item in CASES}
    if selected_ids:
        unknown = [item for item in selected_ids if item not in by_id]
        if unknown:
            raise ValueError(f"unknown benchmark case(s): {', '.join(unknown)}")
        selected = [item for item in CASES if str(item["id"]) in selected_ids]
    else:
        selected = list(CASES)
    if not selected:
        raise ValueError("no benchmark cases selected")

    compiler = _find_compiler()
    work_root = Path(tempfile.mkdtemp(prefix="keel-bench-")).resolve()
    cache_dir = work_root / "cache"
    results: list[dict[str, Any]] = []
    c_cache: dict[str, dict[str, Any]] = {}
    try:
        env_updates = {
            "KEEL_CACHE_DIR": str(cache_dir),
            "KEEL_PARALLEL": "1" if parallel else "0",
        }
        with _temp_env(env_updates):
            for descriptor in selected:
                results.append(
                    _run_case(suite, descriptor, work_root, c_cache, compiler)
                )
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    return {
        "schema": SCHEMA,
        "kind": "report",
        "created_at": record_mod.utc_now_iso(),
        "suite": str(suite),
        "environment": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "machine": os.uname().machine,
            "parallel": bool(parallel),
            "compiler": compiler,
        },
        "summary": summarize(results),
        "cases": results,
    }


def evaluate_gate(
    report: Mapping[str, Any], baseline: Mapping[str, Any]
) -> tuple[bool, list[str]]:
    """Compare a bench report against a recorded baseline; return (ok, reasons)."""
    reasons: list[str] = []
    if not isinstance(report, Mapping) or report.get("schema") != SCHEMA:
        reasons.append(f"report schema is not {SCHEMA}")
    if not isinstance(baseline, Mapping) or baseline.get("schema") != SCHEMA:
        reasons.append(f"baseline schema is not {SCHEMA}")
    if reasons:
        return False, reasons

    gate = dict(DEFAULT_GATE)
    if isinstance(baseline.get("gate"), Mapping):
        gate.update(baseline["gate"])
    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    base_summary = baseline.get("summary") if isinstance(baseline.get("summary"), Mapping) else {}
    cases = {
        str(item.get("id")): item
        for item in (report.get("cases") or [])
        if isinstance(item, Mapping)
    }
    base_cases = {
        str(item.get("id")): item
        for item in (baseline.get("cases") or [])
        if isinstance(item, Mapping)
    }

    for cid in sorted(base_cases):
        if cid not in cases:
            reasons.append(f"missing case: {cid}")

    if gate.get("require_status_ok", True):
        for cid in sorted(cases):
            status = cases[cid].get("status")
            if status != "ok":
                reasons.append(f"case {cid} status is {status!r} (expected 'ok')")

    for cid in sorted(base_cases):
        base = base_cases[cid]
        current = cases.get(cid)
        if current is not None and base.get("compiled") and not current.get("compiled"):
            detail = current.get("reason") or "no reason recorded"
            reasons.append(
                f"case {cid} expected compiled but is now uncompiled: {detail}"
            )

    for cid in sorted(cases):
        current = cases[cid]
        if not current.get("compiled"):
            continue
        if gate.get("require_cache_written", True) and not current.get("cache_written"):
            reasons.append(f"case {cid} cache was not written on cold build")
        if gate.get("require_cache_hit", True) and not current.get("hot_cache_hit"):
            reasons.append(f"case {cid} cache invalidated: warm run missed the cache")
        if gate.get("require_verification", True) and current.get("verification_equal") is not True:
            reasons.append(f"case {cid} verification failed: outputs are not equal")

    coverage = float(summary.get("compile_coverage") or 0.0)
    min_coverage = float(gate.get("min_compile_coverage") or 0.0)
    if coverage + 1e-9 < min_coverage:
        reasons.append(f"compile coverage {coverage:.4f} < {min_coverage:.4f}")

    fallback_rate = float(summary.get("fallback_rate") or 0.0)
    max_fallback = float(gate.get("max_fallback_rate") or 0.0)
    if fallback_rate > max_fallback + 1e-12:
        reasons.append(f"fallback rate {fallback_rate:.4f} > {max_fallback:.4f}")

    def check_regression(
        label: str,
        base_value: Any,
        current_value: Any,
        pct: Any,
    ) -> None:
        if pct is None:
            return
        try:
            base_float = float(base_value or 0.0)
            cur_float = float(current_value or 0.0)
            pct_float = float(pct)
        except (TypeError, ValueError):
            return
        if base_float <= 0 or pct_float < 0:
            return
        floor = base_float * (1.0 - pct_float / 100.0)
        if cur_float < floor - 1e-12:
            reasons.append(
                f"{label}: {cur_float:.4g}x < baseline {base_float:.4g}x "
                f"(threshold -{pct_float:g}%, floor {floor:.4g}x)"
            )

    check_regression(
        "speedup regression",
        base_summary.get("geomean_python_speedup"),
        summary.get("geomean_python_speedup"),
        gate.get("max_geomean_regression_pct"),
    )
    check_regression(
        "vs C speedup regression",
        base_summary.get("geomean_vs_c"),
        summary.get("geomean_vs_c"),
        gate.get("max_vs_c_regression_pct"),
    )
    return (not reasons, reasons)


def load_json(path: str | Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return payload


def render_summary(report: Mapping[str, Any]) -> str:
    summary = report.get("summary") or {}
    cases = report.get("cases") or []
    lines = [
        f"keel bench — {summary.get('cases', 0)} 个样例，"
        f"已编译 {summary.get('compiled_cases', 0)} 个"
        f"（覆盖率 {float(summary.get('compile_coverage') or 0.0) * 100:.1f}%）"
    ]
    for case in cases:
        cid = str(case.get("id"))
        state = "编译" if case.get("compiled") else "未编译"
        speed = case.get("python_speedup")
        vs_c = case.get("vs_c")
        speed_text = f"{float(speed):.2f}x" if isinstance(speed, (int, float)) else "—"
        vs_c_text = f"{float(vs_c):.2f}x" if isinstance(vs_c, (int, float)) else "—"
        cache_text = (
            "缓存命中"
            if case.get("hot_cache_hit")
            else ("缓存失效" if case.get("compiled") else "无内核")
        )
        lines.append(
            f"  {cid:<14} {str(case.get('category') or ''):<14} {state:<4} "
            f"vs Python {speed_text:<8} vs C {vs_c_text:<8} "
            f"冷 {float(case.get('cold_wall_ms') or 0.0):.0f}ms "
            f"热 {float(case.get('hot_wall_ms') or 0.0):.0f}ms  {cache_text}"
        )
    lines.append(
        f"几何平均加速：vs Python {float(summary.get('geomean_python_speedup') or 0.0):.2f}x；"
        f"vs C {float(summary.get('geomean_vs_c') or 0.0):.2f}x（全部样例含未编译："
        f"{float(summary.get('geomean_vs_c_all') or 0.0):.2f}x；C 参考 "
        f"{summary.get('c_references', 0)} 项）"
    )
    lines.append(
        f"编译覆盖率 {float(summary.get('compile_coverage') or 0.0) * 100:.1f}% · "
        f"回退率 {float(summary.get('fallback_rate') or 0.0) * 100:.2f}% · "
        f"缓存写入 {summary.get('cache_writes', 0)} / 命中 {summary.get('cache_hits', 0)} / "
        f"失效 {summary.get('cache_invalidations', 0)}"
    )
    lines.append(
        f"冷启动中位数 {float(summary.get('cold_startup_ms') or 0.0):.0f}ms → "
        f"热启动中位数 {float(summary.get('hot_startup_ms') or 0.0):.0f}ms"
    )
    gate = report.get("gate")
    if isinstance(gate, Mapping):
        if gate.get("ok"):
            lines.append("门禁：通过")
        else:
            lines.append("门禁：失败")
            for reason in gate.get("reasons") or []:
                lines.append(f"  - {reason}")
    return "\n".join(lines)
