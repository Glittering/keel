#!/usr/bin/env python3
"""Core-1 benchmark runner and regression gate (M9-S8).

Measures 5 S4-derived Core-1 workloads plus 2 structured record/enum workloads
against single-thread clang/cc `-O3 -ffp-contract=off` C references and CPython
baselines.  Writes deterministic JSON (`keel.m9.corebench.v1`) and exits non-zero
when output validation, baseline thresholds or previous-run regression fail.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO = BENCH_DIR.parents[1]
sys.path.insert(0, str(REPO / "python" / "src"))

from keel.corelang import compile_core, find_c_compiler  # noqa: E402
from keel.corelang.native_cache import compile_native_cached  # noqa: E402

SCHEMA = "keel.m9.corebench.v1"


def _resolve(path_text: str) -> Path:
    p = Path(path_text)
    return p if p.is_absolute() else (REPO / p)


def _run(cmd: list[str], *, env: dict[str, str] | None = None, capture: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(REPO),
        env=env,
        capture_output=capture,
        text=True,
        timeout=180,
        check=True,
    )


def _time_cmd_detail(
    cmd: list[str],
    *,
    repeats: int,
    warmup: int,
    env: dict[str, str] | None = None,
) -> tuple[float, float, str]:
    """Return (median wall_s, best child CPU_s, stdout).

    Ratios use the minimum child CPU time (user+sys) over repeats so scheduler
    contention / frequency dips on shared runners do not inflate startup
    subtraction; wall time is still reported as the median.
    """
    for _ in range(max(0, warmup)):
        _run(cmd, env=env)
    walls: list[float] = []
    cpus: list[float] = []
    last = ""
    for _ in range(max(1, repeats)):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        t0 = time.perf_counter()
        proc = _run(cmd, env=env)
        walls.append(time.perf_counter() - t0)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpus.append(
            max(
                0.0,
                (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime),
            )
        )
        last = proc.stdout
    return statistics.median(walls), min(cpus), last


def _time_cmd(
    cmd: list[str],
    *,
    repeats: int,
    warmup: int,
    env: dict[str, str] | None = None,
) -> tuple[float, str]:
    wall, _cpu, last = _time_cmd_detail(cmd, repeats=repeats, warmup=warmup, env=env)
    return wall, last


def _median(values: list[float]) -> float:
    return statistics.median(values) if values else 0.0


def _geomean(values: list[float]) -> float:
    return math.exp(sum(math.log(max(v, 1e-9)) for v in values) / len(values))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keel Core-1 benchmark + gate")
    parser.add_argument("--out", default=None, help="write JSON report to this path")
    parser.add_argument("--baseline", default=str(BENCH_DIR / "baseline.json"), help="baseline JSON (thresholds + expected outputs)")
    parser.add_argument("--previous", default=None, help="optional previous report JSON for regression comparison")
    parser.add_argument("--only", default=None, help="comma-separated case names")
    parser.add_argument("--repeats", type=int, default=3, help="timing repeats (median)")
    parser.add_argument("--warmup", type=int, default=1, help="warmup runs per benchmark")
    parser.add_argument("--cc", default=None, help="C compiler override")
    args = parser.parse_args(argv)

    manifest = json.loads((BENCH_DIR / "bench_manifest.json").read_text(encoding="utf-8"))
    baseline = json.loads(_resolve(args.baseline).read_text(encoding="utf-8"))
    all_cases = manifest["cases"]
    selected = all_cases
    if args.only:
        wanted = [x.strip() for x in args.only.split(",") if x.strip()]
        by_name = {c["name"]: c for c in all_cases}
        missing = [n for n in wanted if n not in by_name]
        if missing:
            print(f"unknown bench case(s): {', '.join(missing)}", file=sys.stderr)
            return 2
        selected = [by_name[n] for n in wanted]
    if not selected:
        print("no bench cases selected", file=sys.stderr)
        return 2

    cc = find_c_compiler(args.cc)
    workdir = Path(tempfile.mkdtemp(prefix="keel-corebench-"))
    cache_root = workdir / "cache"
    os.environ["KEEL_CACHE_DIR"] = str(cache_root)
    repeats = max(1, int(args.repeats))
    warmup = max(0, int(args.warmup))
    expected_map = baseline.get("expected_outputs") or {}
    thresholds = baseline.get("thresholds") or {}
    tol = float(thresholds.get("regression_tolerance", 0.25))

    noop_c = workdir / "noop.c"
    noop_exe = workdir / "noop"
    noop_c.write_text("int main(void){return 0;}\n", encoding="utf-8")
    _run([cc, "-std=c11", "-O3", str(noop_c), "-o", str(noop_exe)])
    c_startup_wall_s, c_startup_cpu_s, _ = _time_cmd_detail([str(noop_exe)], repeats=max(3, repeats), warmup=0)
    py_startup_wall_s, py_startup_cpu_s, _ = _time_cmd_detail([sys.executable, "-c", "pass"], repeats=max(3, repeats), warmup=0)

    # Warm-start measurement with a tiny Core-1 program through the real cache.
    noop_src = "def main() -> int:\n    return 0\n"
    compile_native_cached(noop_src, filename="<noop>", workspace=REPO, cc=cc)
    noop_cached = compile_native_cached(noop_src, filename="<noop>", workspace=REPO, cc=cc)
    warm_startup_s, _ = _time_cmd([str(noop_cached.exe_path)], repeats=max(3, repeats), warmup=0)

    case_reports: list[dict[str, object]] = []
    compile_times: list[float] = []
    ratios_c: list[float] = []
    ratios_py: list[float] = []
    warm_lookup_ms: list[float] = []
    cache_all_hits = True
    output_reasons: list[str] = []

    for case in selected:
        name = str(case["name"])
        script = BENCH_DIR / str(case["script"])
        c_ref = BENCH_DIR / str(case["c_ref"])
        py_ref = BENCH_DIR / str(case["py_ref"])
        source = script.read_text(encoding="utf-8")
        expected = str(expected_map.get(name, case.get("expected_output", ""))).strip()

        t0 = time.perf_counter()
        cached = compile_native_cached(source, filename=str(script), workspace=REPO, cc=cc)
        compile_s = time.perf_counter() - t0
        compile_times.append(compile_s)
        tl0 = time.perf_counter()
        second = compile_native_cached(source, filename=str(script), workspace=REPO, cc=cc)
        warm_lookup_ms.append((time.perf_counter() - tl0) * 1000.0)
        hit = bool(second.hit and second.exe_path == cached.exe_path)
        if not hit:
            cache_all_hits = False

        ref_exe = workdir / f"{name}_ref"
        _run([cc, "-std=c11", "-O3", "-ffp-contract=off", str(c_ref), "-o", str(ref_exe), "-lm"])

        native_wall_s, native_cpu_s, native_out = _time_cmd_detail(
            [str(cached.exe_path)], repeats=repeats, warmup=warmup
        )
        ref_wall_s, ref_cpu_s, ref_out = _time_cmd_detail([str(ref_exe)], repeats=repeats, warmup=warmup)
        py_wall_s, py_cpu_s, py_out = _time_cmd_detail(
            [sys.executable, str(py_ref)], repeats=repeats, warmup=warmup
        )

        native_out = native_out.strip()
        ref_out = ref_out.strip()
        py_out = py_out.strip()
        output_ok = native_out == ref_out == py_out == expected
        if not output_ok:
            output_reasons.append(
                f"输出不一致：{name} expected={expected!r} native={native_out!r} c={ref_out!r} python={py_out!r}"
            )

        native_compute = max(native_cpu_s - c_startup_cpu_s, 1e-6)
        ref_compute = max(ref_cpu_s - c_startup_cpu_s, 1e-6)
        py_compute = max(py_cpu_s - py_startup_cpu_s, 1e-6)
        ratio_c = ref_compute / native_compute
        ratio_py = py_compute / native_compute
        ratios_c.append(ratio_c)
        ratios_py.append(ratio_py)
        case_reports.append(
            {
                "name": name,
                "origin": str(case.get("origin", "")),
                "compile_s": round(compile_s, 6),
                "cache_hit": hit,
                "native_wall_s": round(native_wall_s, 6),
                "ref_c_wall_s": round(ref_wall_s, 6),
                "python_wall_s": round(py_wall_s, 6),
                "native_cpu_s": round(native_cpu_s, 6),
                "ref_c_cpu_s": round(ref_cpu_s, 6),
                "python_cpu_s": round(py_cpu_s, 6),
                "speedup_vs_c": round(ratio_c, 6),
                "speedup_vs_python": round(ratio_py, 6),
                "output": native_out,
                "ok": bool(output_ok),
            }
        )

    geomean_c = _geomean(ratios_c)
    geomean_py = _geomean(ratios_py)
    reasons = list(output_reasons)
    c_min = float(thresholds.get("geomean_vs_c_min", 0.85))
    py_min = float(thresholds.get("geomean_vs_python_min", 1.0))
    if geomean_c < c_min:
        reasons.append(f"性能低于基线阈值：geomean_vs_c={geomean_c:.3f} < {c_min:.3f}")
    if geomean_py < py_min:
        reasons.append(f"性能低于基线阈值：geomean_vs_python={geomean_py:.3f} < {py_min:.3f}")
    if args.previous:
        prev = json.loads(_resolve(args.previous).read_text(encoding="utf-8"))
        prev_c = float(prev.get("geomean_vs_c") or 0.0)
        if prev_c > 0:
            floor = prev_c * (1.0 - tol)
            if geomean_c < floor:
                reasons.append(
                    f"性能回退：geomean_vs_c={geomean_c:.3f} 低于上一次 {prev_c:.3f} 的允许下限 {floor:.3f}（容差 {tol:.0%}）"
                )
    gate_ok = not reasons

    payload = {
        "schema": SCHEMA,
        "cc": cc,
        "cases": case_reports,
        "compile_time_s": round(sum(compile_times), 6),
        "cache": {
            "hit": bool(cache_all_hits),
            "cold_compile_s": round(sum(compile_times), 6),
            "warm_compile_ms": round(_median(warm_lookup_ms), 3),
            "warm_startup_ms": round(warm_startup_s * 1000.0, 3),
        },
        "startup": {
            "native_startup_s": round(c_startup_wall_s, 6),
            "python_startup_s": round(py_startup_wall_s, 6),
            "native_startup_cpu_s": round(c_startup_cpu_s, 6),
            "python_startup_cpu_s": round(py_startup_cpu_s, 6),
        },
        "geomean_vs_c": round(geomean_c, 6),
        "geomean_vs_python": round(geomean_py, 6),
        "gate": {
            "ok": gate_ok,
            "reasons": reasons,
            "thresholds": {
                "geomean_vs_c_min": c_min,
                "geomean_vs_python_min": py_min,
                "regression_tolerance": tol,
            },
        },
    }
    out_path = _resolve(args.out) if args.out else (workdir / "corebench.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = (
        f"core bench {'ok' if gate_ok else 'FAIL'}: "
        f"geomean_vs_c={geomean_c:.3f} geomean_vs_python={geomean_py:.3f} "
        f"compile_time_s={sum(compile_times):.3f} cache_hit={cache_all_hits} out={out_path}"
    )
    case_lines = [
        f"  {c['name']}: vs_c={c['speedup_vs_c']:.3f} vs_python={c['speedup_vs_python']:.2f} "
        f"native_cpu={c['native_cpu_s']*1000:.1f}ms ref_c_cpu={c['ref_c_cpu_s']*1000:.1f}ms ok={c['ok']}"
        for c in case_reports
    ]
    print(summary)
    for line in case_lines:
        print(line)
    if not gate_ok:
        for reason in reasons:
            print(f"  - {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())