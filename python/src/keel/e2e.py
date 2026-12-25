"""M7-S1: end-to-end workload suite, metrics and regression gate.

`keel bench --workloads` runs realistic-shaped scripts and measures whole
process wall time:

* plain Python: `python -B script` (median of N runs);
* Keel cold build: `python -m keel build script --out cold` (one run);
* Keel warm run: `python -m keel run script --out hot` (median of N runs);

It emits a reproducible `keel.m7.e2e.v1` report combining end-to-end speedups
with the kernel-level metrics from `runs.jsonl`. `evaluate_e2e_gate` is the CI
gate for end-to-end regressions, lost compilation, cache invalidation, failed
verification, bad status and missing workloads.
"""

from __future__ import annotations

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

SCHEMA = "keel.m7.e2e.v1"

WORKLOADS: list[dict[str, Any]] = [
    {
        "id": "numeric_stats",
        "category": "numeric",
        "script": "numeric_stats.py",
        "function": "sum_list",
        "description": "批量纯数值 float list 统计求和（字节码 JIT）",
    },
    {
        "id": "etl_rows",
        "category": "business_rows",
        "script": "etl_rows.py",
        "function": "total_price",
        "description": "批量 list[dict] 业务聚合（列式影子 SoA）",
    },
    {
        "id": "text_clean",
        "category": "strings",
        "script": "text_clean.py",
        "function": "word_score",
        "description": "文本清洗逐字符扫描（S5 字符串循环：ASCII 快路径 + 通用码点回退）",
    },
    {
        "id": "nested_matrix",
        "category": "nested",
        "script": "nested_matrix.py",
        "function": "nested_sum",
        "description": "嵌套循环归约",
    },
    {
        "id": "mixed_io",
        "category": "io_mix",
        "script": "mixed_io.py",
        "function": "sum_parsed",
        "description": "文件 I/O + 浮点解析 + 编译求和",
    },
    {
        "id": "call_chain",
        "category": "call_chain",
        "script": "call_chain.py",
        "function": "call_chain",
        "description": "热点循环调用纯 Python leaf helper（S4 跨函数内联目标）",
    },
    {
        "id": "group_filter",
        "category": "filter_aggregate",
        "script": "group_filter.py",
        "function": "filtered_total",
        "description": "list[dict] 条件过滤 + 聚合（S5 过滤聚合目标）",
    },
    {
        "id": "io_batch",
        "category": "io_batch",
        "script": "io_batch.py",
        "function": "clean_parse_sum",
        "description": "TMPDIR 多行数值文本批量清洗/解析/聚合（S5 批量 I/O 目标）",
    },
]

DEFAULT_GATE: dict[str, Any] = {
    "max_e2e_regression_pct": 40.0,
    "max_geomean_regression_pct": 40.0,
    "min_compile_coverage": 0.6,
    "max_fallback_rate": 0.0,
    "require_cache_hit": True,
    "require_cache_written": True,
    "require_verification": True,
    "require_status_ok": True,
}


def repo_root() -> Path:
    # <repo>/python/src/keel/e2e.py -> <repo>
    return Path(__file__).resolve().parents[3]


def default_workloads_dir() -> Path | None:
    override = os.environ.get("KEEL_WORKLOADS_DIR")
    if override:
        path = Path(override).expanduser()
        return path if path.is_dir() else None
    candidates = [repo_root() / "bench" / "workloads", Path.cwd() / "bench" / "workloads"]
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


def _round(value: Any, digits: int = 4) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _utc_now() -> str:
    from . import record as record_mod

    return record_mod.utc_now_iso()


def _base_env(cache_dir: Path, tmp_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["KEEL_CACHE_DIR"] = str(cache_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["KEEL_PARALLEL"] = "0"
    src = repo_root() / "python" / "src"
    if (src / "keel" / "__init__.py").is_file():
        existing = env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p]
        if str(src) not in parts:
            env["PYTHONPATH"] = os.pathsep.join([str(src), *parts])
    return env


def _run_proc(argv: list[str], env: Mapping[str, str], timeout: float = 240.0) -> tuple[int, float]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            env=dict(env),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
        return int(proc.returncode), (time.monotonic() - started) * 1000.0
    except subprocess.TimeoutExpired:
        return 124, (time.monotonic() - started) * 1000.0


def _read_records(out_dir: Path) -> list[dict[str, Any]]:
    path = out_dir / "runs.jsonl"
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                records.append(item)
    except OSError:
        return []
    return records


def _reason_for_uncompiled(record: Mapping[str, Any], function: str) -> str:
    from . import bench as bench_layer

    return bench_layer._reason_for_uncompiled(record, function)


def _hotspot_share(record: Mapping[str, Any], function: str) -> float:
    profile = record.get("profile")
    if not isinstance(profile, Mapping):
        return 0.0
    top = profile.get("top")
    if not isinstance(top, list):
        return 0.0
    for row in top:
        if isinstance(row, Mapping) and row.get("func") == function:
            try:
                return float(row.get("share") or 0.0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _run_workload(
    workloads_dir: Path,
    descriptor: Mapping[str, Any],
    work_root: Path,
    reps: int,
) -> dict[str, Any]:
    workload_id = str(descriptor["id"])
    script = workloads_dir / str(descriptor["script"])
    function = str(descriptor["function"])
    work_dir = work_root / workload_id
    cache_dir = work_dir / "cache"
    tmp_dir = work_dir / "tmp"
    cold_out = work_dir / "cold"
    hot_out = work_dir / "hot"
    for path in (cache_dir, tmp_dir, cold_out, hot_out):
        path.mkdir(parents=True, exist_ok=True)
    env = _base_env(cache_dir, tmp_dir)

    python_walls: list[float] = []
    python_rc = 0
    for _ in range(reps):
        rc, wall = _run_proc([sys.executable, "-B", str(script)], env, timeout=180.0)
        python_rc = python_rc or rc
        python_walls.append(wall)

    # The benchmark harness adds full profiling/verification around the
    # workload; keep the user-facing safety defaults untouched but give the
    # harness enough CPU/wall budget on slow shared CI runners.
    quota_args = ["--cpu-ms", "120000", "--wall-ms", "240000"]
    cold_rc, cold_wall = _run_proc(
        [
            sys.executable,
            "-B",
            "-m",
            "keel",
            "build",
            str(script),
            "--out",
            str(cold_out),
            *quota_args,
        ],
        env,
        timeout=240.0,
    )
    cold_records = _read_records(cold_out)
    cold_record: dict[str, Any] = cold_records[-1] if cold_records else {}

    hot_walls: list[float] = []
    hot_rc = 0
    for _ in range(reps):
        rc, wall = _run_proc(
            [
                sys.executable,
                "-B",
                "-m",
                "keel",
                "run",
                str(script),
                "--out",
                str(hot_out),
                *quota_args,
            ],
            env,
            timeout=180.0,
        )
        hot_rc = hot_rc or rc
        hot_walls.append(wall)
    hot_records = _read_records(hot_out)
    hot_record: dict[str, Any] = hot_records[-1] if hot_records else {}

    cold_opt = cold_record.get("optimization") if isinstance(cold_record.get("optimization"), Mapping) else {}
    hot_opt = hot_record.get("optimization") if isinstance(hot_record.get("optimization"), Mapping) else {}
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
    if compiled:
        verification_equal: bool | None = bool(verification and verification.get("outputs_equal"))
        python_speedup = float(benchmark.get("speedup") or 0.0)
    else:
        verification_equal = None
        python_speedup = 1.0

    python_wall_ms = _median(python_walls)
    hot_wall_ms = _median(hot_walls)
    e2e_hot = (python_wall_ms / hot_wall_ms) if hot_wall_ms > 0 else 0.0
    e2e_cold = (python_wall_ms / cold_wall) if cold_wall > 0 else 0.0

    cold_ok = cold_rc == 0 and cold_record.get("status") == "ok"
    hot_ok = hot_rc == 0 and hot_record.get("status") == "ok"
    python_ok = python_rc == 0
    status = "ok" if (python_ok and cold_ok and hot_ok) else "failed"
    reason = None
    if not compiled:
        reason = _reason_for_uncompiled(cold_record, function) if cold_record else "cold build produced no record"
    elif status != "ok":
        reason = (
            f"run failed (python_rc={python_rc}, cold_rc={cold_rc}, hot_rc={hot_rc})"
        )

    return {
        "id": workload_id,
        "category": str(descriptor.get("category") or ""),
        "description": str(descriptor.get("description") or ""),
        "script": str(descriptor["script"]),
        "function": function,
        "compiled": compiled,
        "status": status,
        "reason": reason,
        "python_wall_ms": _round(python_wall_ms, 2),
        "cold_wall_ms": _round(cold_wall, 2),
        "hot_wall_ms": _round(hot_wall_ms, 2),
        "e2e_speedup_hot": _round(e2e_hot, 4),
        "e2e_speedup_cold": _round(e2e_cold, 4),
        "python_speedup": _round(python_speedup, 4),
        "hotspot_share": _round(_hotspot_share(cold_record, function), 4),
        "cache_written": cache_written,
        "hot_cache_hit": hot_cache_hit,
        "cache_invalidated": cache_invalidated,
        "kernel_calls": kernel_calls,
        "fallback_calls": fallback_calls,
        "guard_failed": guard_failed,
        "verification_equal": verification_equal,
        "python_reps": reps,
        "hot_reps": reps,
        "cold_reps": 1,
    }


def summarize_e2e(cases: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(cases)
    compiled = [case for case in cases if case.get("compiled")]
    e2e_hot = [float(case["e2e_speedup_hot"]) for case in cases if isinstance(case.get("e2e_speedup_hot"), (int, float))]
    e2e_cold = [float(case["e2e_speedup_cold"]) for case in cases if isinstance(case.get("e2e_speedup_cold"), (int, float))]
    kernel_speedups = [float(case["python_speedup"]) for case in compiled]
    kernel_calls = sum(int(case.get("kernel_calls") or 0) for case in cases)
    fallback_calls = sum(int(case.get("fallback_calls") or 0) for case in cases)
    fallback_rate = (fallback_calls / kernel_calls) if kernel_calls > 0 else 0.0
    return {
        "cases": total,
        "compiled_cases": len(compiled),
        "compile_coverage": _round((len(compiled) / total) if total else 0.0, 4),
        "geomean_e2e_hot": _round(_geomean(e2e_hot), 4),
        "geomean_e2e_cold": _round(_geomean(e2e_cold), 4),
        "geomean_python_speedup": _round(_geomean(kernel_speedups), 4),
        "kernel_calls": kernel_calls,
        "fallback_calls": fallback_calls,
        "fallback_rate": _round(fallback_rate, 4),
        "python_wall_median_ms": _round(_median(case.get("python_wall_ms") or 0.0 for case in cases), 2),
        "cold_wall_median_ms": _round(_median(case.get("cold_wall_ms") or 0.0 for case in cases), 2),
        "hot_wall_median_ms": _round(_median(case.get("hot_wall_ms") or 0.0 for case in cases), 2),
        "cache_writes": sum(1 for case in cases if case.get("cache_written")),
        "cache_hits": sum(1 for case in cases if case.get("hot_cache_hit")),
        "cache_invalidations": sum(1 for case in cases if case.get("cache_invalidated")),
    }


def run_workloads(
    *,
    workloads_dir: str | Path | None = None,
    cases: Iterable[str] | None = None,
    reps: int | None = None,
) -> dict[str, Any]:
    """Run the end-to-end workload suite and return a `keel.m7.e2e.v1` report."""
    suite = (
        Path(workloads_dir).expanduser().resolve()
        if workloads_dir is not None
        else default_workloads_dir()
    )
    if suite is None or not suite.is_dir():
        raise ValueError(
            "workload suite not found; run from the keel repo, pass --workloads-dir, or set KEEL_WORKLOADS_DIR"
        )
    if reps is None:
        raw_reps = os.environ.get("KEEL_E2E_REPS", "3")
        try:
            reps = int(raw_reps)
        except ValueError:
            reps = 3
    reps = max(1, int(reps))

    selected_ids = [str(item).strip() for item in cases or [] if str(item).strip()]
    by_id = {str(item["id"]): item for item in WORKLOADS}
    if selected_ids:
        unknown = [item for item in selected_ids if item not in by_id]
        if unknown:
            raise ValueError(f"unknown workload(s): {', '.join(unknown)}")
        selected = [item for item in WORKLOADS if str(item["id"]) in selected_ids]
    else:
        selected = list(WORKLOADS)
    if not selected:
        raise ValueError("no workloads selected")
    for descriptor in selected:
        if not (suite / str(descriptor["script"])).is_file():
            raise ValueError(f"workload script missing: {suite / str(descriptor['script'])}")

    work_root = Path(tempfile.mkdtemp(prefix="keel-e2e-")).resolve()
    results: list[dict[str, Any]] = []
    try:
        for descriptor in selected:
            results.append(_run_workload(suite, descriptor, work_root, reps))
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    return {
        "schema": SCHEMA,
        "kind": "report",
        "created_at": _utc_now(),
        "suite": str(suite),
        "environment": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "machine": os.uname().machine,
            "reps": reps,
            "cold_reps": 1,
        },
        "summary": summarize_e2e(results),
        "cases": results,
    }


def _check_regression(
    reasons: list[str],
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


def evaluate_e2e_gate(
    report: Mapping[str, Any], baseline: Mapping[str, Any]
) -> tuple[bool, list[str]]:
    """Compare an e2e report against a recorded baseline; return (ok, reasons)."""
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
            reasons.append(f"missing workload: {cid}")

    for cid in sorted(cases):
        if cid not in base_cases:
            reasons.append(
                f"baseline missing workload: {cid}; refresh baseline with "
                "`keel bench --workloads --out bench/workloads/baseline.json` (old baseline migration)"
            )

    # A baseline may intentionally record a known-uncompiled workload, but it
    # must be truthful: no compiled=true claim and an explicit reason; a case
    # without the marker is treated as a regression.
    for cid in sorted(base_cases):
        base = base_cases[cid]
        if not base.get("compiled"):
            if base.get("expected_uncompiled") is not True:
                reasons.append(
                    f"baseline workload {cid} is uncompiled without expected_uncompiled=true"
                )
            elif not str(base.get("reason") or "").strip():
                reasons.append(
                    f"baseline workload {cid} is marked expected_uncompiled without a reason"
                )
        elif base.get("expected_uncompiled") is True:
            reasons.append(
                f"baseline workload {cid} cannot be both compiled=true and expected_uncompiled=true"
            )

    if gate.get("require_status_ok", True):
        for cid in sorted(cases):
            if cases[cid].get("status") != "ok":
                reasons.append(
                    f"workload {cid} status is {cases[cid].get('status')!r} (expected 'ok')"
                )

    for cid in sorted(base_cases):
        base = base_cases[cid]
        current = cases.get(cid)
        if current is not None and base.get("compiled") and not current.get("compiled"):
            detail = current.get("reason") or "no reason recorded"
            reasons.append(
                f"workload {cid} expected compiled but is now uncompiled: {detail}"
            )

    for cid in sorted(cases):
        current = cases[cid]
        label = f"workload {cid}"
        if current.get("compiled"):
            if gate.get("require_cache_written", True) and not current.get("cache_written"):
                reasons.append(f"{label} cache was not written on cold build")
            if gate.get("require_cache_hit", True) and not current.get("hot_cache_hit"):
                reasons.append(f"{label} cache invalidated: warm run missed the cache")
            if gate.get("require_verification", True) and current.get("verification_equal") is not True:
                reasons.append(f"{label} verification failed: outputs are not equal")
        _check_regression(
            reasons,
            f"e2e regression {cid}",
            (base_cases.get(cid) or {}).get("e2e_speedup_hot"),
            current.get("e2e_speedup_hot"),
            gate.get("max_e2e_regression_pct"),
        )

    coverage = float(summary.get("compile_coverage") or 0.0)
    min_coverage = float(gate.get("min_compile_coverage") or 0.0)
    if coverage + 1e-9 < min_coverage:
        reasons.append(f"compile coverage {coverage:.4f} < {min_coverage:.4f}")

    fallback_rate = float(summary.get("fallback_rate") or 0.0)
    max_fallback = float(gate.get("max_fallback_rate") or 0.0)
    if fallback_rate > max_fallback + 1e-12:
        reasons.append(f"fallback rate {fallback_rate:.4f} > {max_fallback:.4f}")

    _check_regression(
        reasons,
        "e2e regression",
        base_summary.get("geomean_e2e_hot"),
        summary.get("geomean_e2e_hot"),
        gate.get("max_geomean_regression_pct"),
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
        f"keel bench --workloads — {summary.get('cases', 0)} 个真实负载，"
        f"已编译 {summary.get('compiled_cases', 0)} 个"
        f"（覆盖率 {float(summary.get('compile_coverage') or 0.0) * 100:.1f}%）"
    ]
    for case in cases:
        cid = str(case.get("id"))
        state = "编译" if case.get("compiled") else "未编译"
        e2e_hot = case.get("e2e_speedup_hot")
        e2e_cold = case.get("e2e_speedup_cold")
        kernel = case.get("python_speedup")
        share = case.get("hotspot_share")
        hot_text = f"{float(e2e_hot):.2f}x" if isinstance(e2e_hot, (int, float)) else "—"
        cold_text = f"{float(e2e_cold):.2f}x" if isinstance(e2e_cold, (int, float)) else "—"
        kernel_text = f"{float(kernel):.2f}x" if isinstance(kernel, (int, float)) else "—"
        share_text = f"{float(share) * 100:.0f}%" if isinstance(share, (int, float)) else "—"
        cache_text = "缓存命中" if case.get("hot_cache_hit") else "无缓存命中"
        lines.append(
            f"  {cid:<14} {str(case.get('category') or ''):<14} {state:<5} "
            f"端到端 {hot_text}（冷 {cold_text}） 内核 {kernel_text} 热点 {share_text} "
            f"Python {float(case.get('python_wall_ms') or 0.0):.0f}ms 热 {float(case.get('hot_wall_ms') or 0.0):.0f}ms "
            f"冷 {float(case.get('cold_wall_ms') or 0.0):.0f}ms  {cache_text}"
        )
    lines.append(
        f"几何平均端到端加速：热 {float(summary.get('geomean_e2e_hot') or 0.0):.2f}x；"
        f"冷 {float(summary.get('geomean_e2e_cold') or 0.0):.2f}x；"
        f"内核（已编译）{float(summary.get('geomean_python_speedup') or 0.0):.2f}x"
    )
    lines.append(
        f"编译覆盖率 {float(summary.get('compile_coverage') or 0.0) * 100:.1f}% · "
        f"回退率 {float(summary.get('fallback_rate') or 0.0) * 100:.2f}% · "
        f"缓存写入 {summary.get('cache_writes', 0)} / 命中 {summary.get('cache_hits', 0)} / "
        f"失效 {summary.get('cache_invalidations', 0)}"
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
