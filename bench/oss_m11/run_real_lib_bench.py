#!/usr/bin/env python3
"""M11 baseline: measure Keel against real Python libraries textdistance/jieba.

This is a *gap measurement* harness, not a claim of acceleration: it runs the
same steady-state library workloads under plain CPython and under the current
`keel build` / `keel run` pipeline, then records what Keel actually reported
(optimized count, reasons, profile hotspots) and which bytecode ops block the
current bytecode backend in the libraries' hot functions.

Requirements: run with an interpreter that has `textdistance==4.6.3` and
`jieba==0.42.1` installed (see docs/PLAN_M11.md for the temp-venv setup).
No library source is modified; no network is used by the benchmark itself.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO = BENCH_DIR.parents[1]
PYTHON_SRC = REPO / "python" / "src"
SCHEMA = "keel.m11.reallibbench.v1"

PACKAGE_VERSIONS = {"textdistance": "4.6.3", "jieba": "0.42.1"}

TEXT_A = ("the quick brown fox jumps over the lazy dog " * 2).strip()
TEXT_B = ("the quick brown cat jumps over a lazy dog " * 2).strip()
TEXTDISTANCE_REPS = 300
JIEBA_SENTENCES = 5000
JIEBA_BASE = (
    "今天天气很好，我们一起去公园散步，看到很多花和树。"
    "人工智能技术正在改变软件开发的方式，性能优化需要结合实际场景。"
)
JIEBA_PROBE_SENTENCE = "今天天气很好，我们一起去公园散步，看到很多花和树。"

_RESULT_RE = re.compile(
    r"^RESULT (?P<result>\d+) EXPECTED (?P<expected>\d+) TIME (?P<time>[0-9]+(?:\.[0-9]+)?)$",
    re.MULTILINE,
)


def textdistance_driver_source() -> str:
    return (
        "import time\n"
        "from textdistance import Levenshtein\n"
        "\n"
        f"A = {TEXT_A!r}\n"
        f"B = {TEXT_B!r}\n"
        "calc = Levenshtein(qval=1)\n"
        "expected = calc(A, B)\n"
        "started = time.perf_counter()\n"
        "total = 0\n"
        f"for _ in range({TEXTDISTANCE_REPS}):\n"
        "    total += calc(A, B)\n"
        "elapsed = time.perf_counter() - started\n"
        'print(f"RESULT {total} EXPECTED {expected * %d} TIME {elapsed:.6f}")\n'
        % TEXTDISTANCE_REPS
    )


def jieba_driver_source() -> str:
    return (
        "import time\n"
        "import jieba\n"
        "\n"
        f"BASE = {JIEBA_BASE!r}\n"
        f"SENTENCES = [f'第{{i}}条消息：{{BASE[: 20 + (i % 30)]}}' for i in range({JIEBA_SENTENCES})]\n"
        "expected = 0\n"
        "for s in SENTENCES:\n"
        "    expected += len(jieba.lcut(s))\n"
        "started = time.perf_counter()\n"
        "total = 0\n"
        "for s in SENTENCES:\n"
        "    total += len(jieba.lcut(s))\n"
        "elapsed = time.perf_counter() - started\n"
        'print(f"RESULT {total} EXPECTED {expected} TIME {elapsed:.6f}")\n'
    )


def parse_benchmark_output(stdout: str) -> dict[str, int | float]:
    matches = list(_RESULT_RE.finditer(stdout))
    if not matches:
        raise ValueError("benchmark output has no RESULT/EXPECTED/TIME line")
    match = matches[-1]
    result = int(match.group("result"))
    expected = int(match.group("expected"))
    time_s = float(match.group("time"))
    if result != expected:
        raise ValueError(f"benchmark result mismatch: RESULT={result} EXPECTED={expected}")
    if not math.isfinite(time_s) or time_s < 0:
        raise ValueError(f"invalid benchmark time: {time_s!r}")
    return {"result": result, "expected": expected, "time_s": time_s}


def summarize_trace(trace: dict) -> dict:
    loop = trace.get("loop") if isinstance(trace.get("loop"), dict) else {}
    return {
        "unsupported_ops": list(trace.get("unsupported_ops") or []),
        "truncated": bool(trace.get("truncated")),
        "loop_ops": list(loop.get("ops") or []),
        "loop_iterations": int(loop.get("iterations") or 0),
    }


def _run(cmd: list[str], *, env: dict[str, str] | None = None, timeout: float = 180.0):
    return subprocess.run(
        cmd,
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _run_timed(cmd: list[str], *, env: dict[str, str], timeout: float = 180.0) -> dict[str, object]:
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    proc = _run(cmd, env=env, timeout=timeout)
    wall_s = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_s = max(0.0, (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime))
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "wall_s": wall_s,
        "cpu_s": cpu_s,
    }


def _fail(step: str, outcome: dict[str, object]) -> None:
    print(f"{step} failed (exit {outcome['returncode']})", file=sys.stderr)
    print(str(outcome.get("stdout") or ""), file=sys.stderr)
    print(str(outcome.get("stderr") or ""), file=sys.stderr)
    raise SystemExit(1)


def _last_record(records_path: Path) -> dict[str, object]:
    lines = [line for line in records_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"no records in {records_path}")
    return json.loads(lines[-1])


def _stats(samples: list[dict[str, object]]) -> dict[str, object]:
    script_times = [float(s["script_time_s"]) for s in samples]
    walls = [float(s["wall_s"]) for s in samples]
    cpus = [float(s["cpu_s"]) for s in samples]
    return {
        "samples": samples,
        "median_script_s": round(statistics.median(script_times), 6),
        "median_wall_s": round(statistics.median(walls), 6),
        "median_cpu_s": round(statistics.median(cpus), 6),
        "min_script_s": round(min(script_times), 6),
    }


def keel_build_command(name: str, python: str, script: str, out: str) -> list[str]:
    cmd = [python, "-m", "keel", "build", script, "--out", out]
    if name in ("textdistance", "jieba"):
        cmd += ["--observe-lib", name]
    return cmd


def keel_run_command(name: str, python: str, script: str, out: str) -> list[str]:
    return [python, "-m", "keel", "run", script, "--out", out]


def summarize_record(record: dict[str, object]) -> dict[str, object]:
    profile = record.get("profile") if isinstance(record.get("profile"), dict) else {}
    top = []
    for row in (profile.get("top") or [])[:5]:
        if isinstance(row, dict):
            top.append(
                {
                    "function": row.get("func"),
                    "file": row.get("file"),
                    "line": row.get("line"),
                    "self_ms": row.get("self_ms"),
                    "cum_ms": row.get("cum_ms"),
                    "calls": row.get("calls"),
                    "share": row.get("share"),
                }
            )
    opt = record.get("optimization") if isinstance(record.get("optimization"), dict) else {}
    adv = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    adv_entries = []
    for entry in (adv.get("not_accelerated") or [])[:5]:
        if isinstance(entry, dict):
            blockers = entry.get("blockers") if isinstance(entry.get("blockers"), list) else []
            suggestion = entry.get("suggestion") if isinstance(entry.get("suggestion"), dict) else {}
            adv_entries.append(
                {
                    "function": entry.get("function"),
                    "file": entry.get("file"),
                    "line": entry.get("line"),
                    "category": entry.get("category"),
                    "reason": entry.get("reason"),
                    "unsupported_ops": list(entry.get("unsupported_ops") or []),
                    "blocker_kinds": [
                        b.get("kind") for b in blockers if isinstance(b, dict) and b.get("kind")
                    ],
                    "suggestion": suggestion.get("summary"),
                }
            )
    return {
        "record_status": record.get("status"),
        "hotspot_source": record.get("hotspot_source"),
        "profile_total_ms": profile.get("total_ms"),
        "profile_top": top,
        "optimization": {
            "status": opt.get("status"),
            "function": opt.get("function"),
            "line": opt.get("line"),
            "backend": opt.get("backend"),
            "reason": opt.get("reason"),
        },
        "advice": {
            "accelerated_count": len(adv.get("accelerated") or []),
            "not_accelerated_count": len(adv.get("not_accelerated") or []),
            "entries": adv_entries,
        },
    }


def trace_library_probes() -> dict[str, object]:
    """Trace the real hot functions directly to record current bytecode blockers."""
    if str(PYTHON_SRC) not in sys.path:
        sys.path.insert(0, str(PYTHON_SRC))
    probes: dict[str, object] = {}
    try:
        from keel.bytecode_trace import trace_function
    except Exception as exc:  # keel import should work from repo
        return {"error": f"keel import failed: {type(exc).__name__}: {exc}"}

    try:
        import textdistance

        lev = textdistance.Levenshtein(qval=1)
        probes["textdistance.Levenshtein._cycled"] = summarize_trace(
            trace_function(lev._cycled, (TEXT_A, TEXT_B))
        )
    except Exception as exc:
        probes["textdistance.Levenshtein._cycled"] = {"error": f"{type(exc).__name__}: {exc}"}

    try:
        import jieba

        jieba.dt.initialize()
        dag = jieba.dt.get_DAG(JIEBA_PROBE_SENTENCE)
        route: dict[int, tuple[float, int]] = {}
        probes["jieba.Tokenizer.get_DAG"] = summarize_trace(
            trace_function(jieba.dt.get_DAG, (JIEBA_PROBE_SENTENCE,))
        )
        probes["jieba.Tokenizer.calc"] = summarize_trace(
            trace_function(jieba.dt.calc, (JIEBA_PROBE_SENTENCE, dag, route))
        )
    except Exception as exc:
        probes["jieba.Tokenizer.get_DAG"] = {"error": f"{type(exc).__name__}: {exc}"}
    return probes


def _check_packages(python: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, wanted in PACKAGE_VERSIONS.items():
        proc = _run([python, "-c", f"import importlib.metadata as m; print(m.version({name!r}))"])
        if proc.returncode != 0:
            print(
                f"missing package {name}=={wanted} for {python}; install it before running this benchmark",
                file=sys.stderr,
            )
            print(proc.stderr, file=sys.stderr)
            raise SystemExit(2)
        got = proc.stdout.strip()
        if got != wanted:
            print(f"package version mismatch: {name}={got}, expected pinned {wanted}", file=sys.stderr)
            raise SystemExit(2)
        out[name] = got
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keel M11 real-library gap benchmark (textdistance/jieba)")
    parser.add_argument("--python", default=sys.executable, help="interpreter with pinned libraries")
    parser.add_argument("--work-dir", default=None, help="working directory for artifacts/cache")
    parser.add_argument("--repeats", type=int, default=3, help="timed repeats per mode (default: 3)")
    parser.add_argument("--warmup", type=int, default=1, help="untimed warmup runs per mode (default: 1)")
    parser.add_argument("--out", default=None, help="write JSON report to this path")
    args = parser.parse_args(argv)

    python = os.path.abspath(args.python)
    repeats = max(1, int(args.repeats))
    warmup = max(0, int(args.warmup))
    versions = _check_packages(python)
    workdir = Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="keel-m11-reallib-"))
    workdir.mkdir(parents=True, exist_ok=True)

    env_keel = os.environ.copy()
    pythonpath = env_keel.get("PYTHONPATH", "")
    env_keel["PYTHONPATH"] = str(PYTHON_SRC) + (os.pathsep + pythonpath if pythonpath else "")
    env_keel["KEEL_CACHE_DIR"] = str(workdir / "keel_cache")
    env_keel["KEEL_HOME"] = str(workdir / "keel_home")
    env_plain = os.environ.copy()
    env_plain.pop("KEEL_CACHE_DIR", None)
    env_plain.pop("KEEL_HOME", None)

    cases = {
        "textdistance": {
            "source": textdistance_driver_source(),
            "description": "Levenshtein()._cycled on two 88-char strings, 300 calls",
        },
        "jieba": {
            "source": jieba_driver_source(),
            "description": "jieba.lcut on 5000 unique Chinese sentences (steady state, dictionary warmed before timing)",
        },
    }

    results: dict[str, object] = {}
    for name, spec in cases.items():
        source = str(spec["source"])
        script = workdir / f"{name}_bench.py"
        script.write_text(source, encoding="utf-8")
        build_out = workdir / f"{name}_build_out"
        run_out = workdir / f"{name}_run_out"
        for stale in (build_out, run_out):
            if stale.exists():
                shutil.rmtree(stale)
        plain_cmd = [python, str(script)]
        build_cmd = keel_build_command(name, python, str(script), str(build_out))
        run_cmd = keel_run_command(name, python, str(script), str(run_out))

        def collect(cmd: list[str], env: dict[str, str], label: str):
            samples = []
            for i in range(warmup + repeats):
                outcome = _run_timed(cmd, env=env)
                if outcome["returncode"] != 0:
                    _fail(label, outcome)
                parsed = parse_benchmark_output(str(outcome["stdout"]))
                sample = {
                    "script_time_s": round(float(parsed["time_s"]), 6),
                    "wall_s": round(float(outcome["wall_s"]), 6),
                    "cpu_s": round(float(outcome["cpu_s"]), 6),
                    "result": int(parsed["result"]),
                    "expected": int(parsed["expected"]),
                }
                if i >= warmup:
                    samples.append(sample)
            return samples

        plain_samples = collect(plain_cmd, env_plain, f"{name}-plain")
        plain_stats = _stats(plain_samples)

        build_outcome = _run_timed(build_cmd, env=env_keel)
        if build_outcome["returncode"] != 0:
            _fail(f"{name}-keel-build", build_outcome)
        build_parsed = parse_benchmark_output(str(build_outcome["stdout"]))
        build_record_path = build_out / "runs.jsonl"
        build_record = _last_record(build_record_path) if build_record_path.is_file() else {}
        build_summary = summarize_record(build_record) if build_record else {}
        build_stdout_lines = [line for line in str(build_outcome["stdout"]).splitlines() if line.strip()]
        build_summary_lines = [line for line in build_stdout_lines if not line.startswith("RESULT ")][:20]

        run_samples = collect(run_cmd, env_keel, f"{name}-keel-run")
        run_stats = _stats(run_samples)
        run_record_path = run_out / "runs.jsonl"
        run_record = _last_record(run_record_path) if run_record_path.is_file() else {}
        run_summary = summarize_record(run_record) if run_record else {}

        baseline_result = int(plain_samples[0]["result"])
        outputs_match = all(int(s["result"]) == baseline_result for s in run_samples)
        if int(build_parsed["result"]) != baseline_result:
            outputs_match = False

        ratio = round(
            float(plain_stats["median_script_s"]) / max(float(run_stats["median_script_s"]), 1e-9),
            3,
        )
        results[name] = {
            "description": spec["description"],
            "script": str(script),
            "plain_python": plain_stats,
            "keel_build": {
                "wall_s": round(float(build_outcome["wall_s"]), 6),
                "cpu_s": round(float(build_outcome["cpu_s"]), 6),
                "script_time_s": round(float(build_parsed["time_s"]), 6),
                "result": int(build_parsed["result"]),
                "summary": build_summary,
                "summary_lines": build_summary_lines,
            },
            "keel_run": {
                **run_stats,
                "all_outputs_match": outputs_match,
                "summary": run_summary,
            },
            "ratio_plain_over_keel_script_median": ratio,
        }

    trace_probes = trace_library_probes()
    payload: dict[str, object] = {
        "schema": SCHEMA,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "python": {"executable": python, "version": sys.version.split()[0]},
        "platform": {
            "platform": platform.platform(),
            "system": platform.system(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
        "package_versions": versions,
        "repeat_protocol": {"warmup": warmup, "repeats": repeats},
        "cases": results,
        "bytecode_trace_probes": trace_probes,
        "artifacts": {"workdir": str(workdir)},
    }

    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"schema: {SCHEMA}; python {sys.version.split()[0]}; packages {versions}")
    for name, data in results.items():
        plain = data["plain_python"]
        run = data["keel_run"]
        build = data["keel_build"]
        adv = (run.get("summary") or {}).get("advice") or {}
        opt = (run.get("summary") or {}).get("optimization") or {}
        print(
            f"{name}: plain script {plain['median_script_s']:.6f}s, "
            f"keel build script {build['script_time_s']:.6f}s, "
            f"keel run script {run['median_script_s']:.6f}s "
            f"(plain/keel {data['ratio_plain_over_keel_script_median']}x), "
            f"opt={opt.get('status')} accel={adv.get('accelerated_count')} not_accel={adv.get('not_accelerated_count')} "
            f"outputs_match={run.get('all_outputs_match')}"
        )
        print(f"  build summary lines: {build.get('summary_lines')}")
    print("bytecode trace probes:")
    for fn, summary in trace_probes.items():
        print(f"  {fn}: {json.dumps(summary, ensure_ascii=False)}")
    print(f"workdir: {workdir}")
    if args.out:
        print(f"json: {Path(args.out).resolve()}")
    return 0 if all(c["keel_run"].get("all_outputs_match") for c in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())