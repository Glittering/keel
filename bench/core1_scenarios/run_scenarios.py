#!/usr/bin/env python3
"""Core-1 real-scenario validation gate (acceptance + performance + AI candidates).

Each scenario is a complete small tool hot path:
  Python glue/input extraction -> Core-1 native workload -> numeric output.
The runner is deliberately honest: it compares candidate stdout with the
Python reference and a hand-written C11 reference, measures child CPU time
(median wall time and min child CPU time reported), and refuses candidates that
fail syntax/semantics, output differential, or vs-C/vs-Python thresholds.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "python" / "src"))

from keel.corelang import check_source, find_c_compiler  # noqa: E402
from keel.corelang.native_cache import compile_native_cached  # noqa: E402

SCHEMA = "keel.core1.scenarios.report.v1"


def _run(cmd: list[str], *, cwd: Path, input_bytes: bytes, timeout: float = 60.0):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def _timed(cmd: list[str], *, cwd: Path, input_bytes: bytes, repeats: int, warmup: int):
    for _ in range(max(0, warmup)):
        _run(cmd, cwd=cwd, input_bytes=input_bytes)
    walls: list[float] = []
    cpus: list[float] = []
    last: subprocess.CompletedProcess[bytes] | None = None
    for _ in range(max(1, repeats)):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        t0 = time.perf_counter()
        last = _run(cmd, cwd=cwd, input_bytes=input_bytes)
        walls.append(time.perf_counter() - t0)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpus.append(max(0.0, (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)))
    assert last is not None
    return statistics.median(walls), min(cpus), last


def _geomean(values: list[float]) -> float:
    return math.exp(sum(math.log(max(v, 1e-12)) for v in values) / len(values)) if values else 0.0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Keel Core-1 scenario gate")
    ap.add_argument("--manifest", default=str(HERE / "manifest.json"))
    ap.add_argument("--only", default=None, help="comma-separated case names")
    ap.add_argument("--candidates", default=None, help="directory with <case>/core1.py agent candidates")
    ap.add_argument("--out", default=None, help="write JSON report")
    ap.add_argument("--work-dir", default=None, help="persistent work directory (cache, C refs)")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--warmup", type=int, default=1)
    args = ap.parse_args(argv)

    manifest_path = Path(args.manifest)
    if not manifest_path.is_absolute():
        manifest_path = HERE / manifest_path
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    thresholds = manifest.get("thresholds") or {}
    min_vs_c = float(thresholds.get("min_vs_c", 0.8))
    min_vs_python = float(thresholds.get("min_vs_python", 10.0))

    cases = manifest["cases"]
    if args.only:
        wanted = [x.strip() for x in args.only.split(",") if x.strip()]
        by_name = {c["name"]: c for c in cases}
        missing = [n for n in wanted if n not in by_name]
        if missing:
            print(f"unknown scenario(s): {', '.join(missing)}", file=sys.stderr)
            return 2
        cases = [by_name[n] for n in wanted]

    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="keel-core1-scen-"))
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = work_dir / "cache"
    old_cache = os.environ.get("KEEL_CACHE_DIR")
    os.environ["KEEL_CACHE_DIR"] = str(cache_dir)
    cc = find_c_compiler()
    candidate_root = Path(args.candidates).resolve() if args.candidates else None

    results: list[dict] = []
    try:
        for case in cases:
            name = str(case["name"])
            core_path = HERE / case["script"]
            source_path = core_path
            if candidate_root is not None:
                cand = candidate_root / name / "core1.py"
                if not cand.is_file():
                    results.append({"name": name, "correct": False, "ok": False, "error": f"missing candidate: {cand}", "source": str(cand)})
                    continue
                source_path = cand
            source = source_path.read_text(encoding="utf-8")
            diags = check_source(source, filename=str(source_path))
            if diags:
                results.append({
                    "name": name,
                    "source": str(source_path),
                    "correct": False,
                    "ok": False,
                    "error": "core check failed: " + ", ".join(d.code for d in diags),
                    "authoring": case.get("authoring", {}),
                })
                continue
            try:
                cached = compile_native_cached(source, filename=str(source_path), workspace=work_dir, cc=cc)
            except Exception as exc:
                results.append({
                    "name": name,
                    "source": str(source_path),
                    "correct": False,
                    "ok": False,
                    "error": f"native compile failed: {exc}",
                    "authoring": case.get("authoring", {}),
                })
                continue

            py_ref = HERE / case["python_ref"]
            c_ref = HERE / case["c_ref"]
            input_path = HERE / case["input"]
            input_bytes = input_path.read_bytes()
            c_exe = work_dir / f"ref_{name}"
            c_build = work_dir / f"ref_{name}.c"
            c_build.write_text(c_ref.read_text(encoding="utf-8"), encoding="utf-8")
            comp = subprocess.run(
                [cc, "-std=c11", "-O3", "-ffp-contract=off", str(c_build), "-o", str(c_exe), "-lm"],
                capture_output=True, text=True, timeout=60,
            )
            if comp.returncode != 0:
                results.append({"name": name, "source": str(source_path), "correct": False, "ok": False, "error": f"C reference compile failed: {comp.stderr.strip()}"})
                continue

            cmd_py = [sys.executable, str(py_ref)]
            cmd_c = [str(c_exe)]
            cmd_core = [str(cached.exe_path)]
            py_wall, py_cpu, py_run = _timed(cmd_py, cwd=HERE, input_bytes=input_bytes, repeats=args.repeats, warmup=args.warmup)
            c_wall, c_cpu, c_run = _timed(cmd_c, cwd=HERE, input_bytes=input_bytes, repeats=args.repeats, warmup=args.warmup)
            core_wall, core_cpu, core_run = _timed(cmd_core, cwd=HERE, input_bytes=input_bytes, repeats=args.repeats, warmup=args.warmup)
            py_out = py_run.stdout.decode("utf-8", "replace")
            c_out = c_run.stdout.decode("utf-8", "replace")
            core_out = core_run.stdout.decode("utf-8", "replace")
            c_ref_match = c_run.returncode == 0 and c_out == py_out
            correct = (
                py_run.returncode == 0 and c_ref_match and core_run.returncode == 0
                and core_out == py_out and not (core_run.stderr or b"").strip()
            )
            vs_c = c_cpu / core_cpu if core_cpu > 0 else 0.0
            vs_py = py_cpu / core_cpu if core_cpu > 0 else 0.0
            ok = bool(correct and vs_c >= min_vs_c and vs_py >= min_vs_python)
            results.append({
                "name": name,
                "title": case.get("title", ""),
                "source": str(source_path),
                "correct": correct,
                "c_reference_matches_python": c_ref_match,
                "ok": ok,
                "wall_s": {"python": py_wall, "c": c_wall, "core1": core_wall},
                "cpu_s": {"python": py_cpu, "c": c_cpu, "core1": core_cpu},
                "vs_c": round(vs_c, 4),
                "vs_python": round(vs_py, 4),
                "output_sha": __import__("hashlib").sha256(core_out.encode("utf-8")).hexdigest(),
                "authoring": case.get("authoring", {}),
                "cache": cached.cache_info,
                "compile": cached.compile_info,
            })
    finally:
        if old_cache is None:
            os.environ.pop("KEEL_CACHE_DIR", None)
        else:
            os.environ["KEEL_CACHE_DIR"] = old_cache

    ok_cases = [r for r in results if r.get("ok")]
    all_ok = len(ok_cases) == len(results) and len(results) > 0
    report = {
        "schema": SCHEMA,
        "manifest": str(manifest_path),
        "candidates": str(candidate_root) if candidate_root else None,
        "thresholds": {"min_vs_c": min_vs_c, "min_vs_python": min_vs_python},
        "ok": all_ok,
        "summary": {
            "cases": len(results),
            "passed": len(ok_cases),
            "geomean_vs_c": round(_geomean([r["vs_c"] for r in ok_cases]), 4) if ok_cases else 0.0,
            "geomean_vs_python": round(_geomean([r["vs_python"] for r in ok_cases]), 4) if ok_cases else 0.0,
        },
        "cases": results,
    }
    if args.out:
        outp = Path(args.out)
        outp.parent.mkdir(parents=True, exist_ok=True)
        outp.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for r in results:
        if r.get("ok"):
            print(f"PASS {r['name']}: vs_C={r['vs_c']}x vs_Python={r['vs_python']}x correct={r['correct']}")
        else:
            if r.get("error"):
                detail = str(r.get("error"))
            else:
                detail = "correct=%s vs_C=%s vs_Python=%s" % (r.get("correct"), r.get("vs_c"), r.get("vs_python"))
            print("FAIL %s: %s" % (r["name"], detail))
    print(f"RESULT: {'ok' if all_ok else 'failed'} ({len(ok_cases)}/{len(results)})")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
