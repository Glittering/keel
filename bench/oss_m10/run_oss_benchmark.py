#!/usr/bin/env python3
"""M10-S2 reproducible benchmark on a real open-source Python project.

Pins TheAlgorithms/Python at a fixed commit, copies one real upstream function
(`maths/next_prime_number.py::is_prime`) into an isolated benchmark harness
(removing only the upstream interactive `__main__` block and appending a timed
driver), and compares plain CPython against `keel build` + warm `keel run` on
the same machine and interpreter.

The upstream function AST is hash-checked before and after harness preparation
to prove the benchmarked function itself is unmodified.  No network is used
when `--upstream-dir` points at a local clone at the pinned commit.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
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
SCHEMA = "keel.m10.ossbench.v1"

PROJECT_NAME = "TheAlgorithms/Python"
REPO_URL = "https://github.com/TheAlgorithms/Python.git"
PINNED_COMMIT = "9059f70e80e3be3c987b9e7c20d63f5053b0d440"
UPSTREAM_FILE_REL = "maths/next_prime_number.py"
TARGET_FUNCTION = "is_prime"

# Near-10^12 workloads: one is_prime call does ~166k loop iterations, so the
# wrapper overhead (one guard per call) is negligible relative to the work.
WORKLOAD_NUMBERS = [999999999989, 999999999961, 1000000000039, 1000000000061, 999999999937]
WORKLOAD_REPEATS = 20

_RESULT_RE = re.compile(
    r"^RESULT (?P<result>\d+) EXPECTED (?P<expected>\d+) TIME (?P<time>[0-9]+(?:\.[0-9]+)?)$",
    re.MULTILINE,
)


def _is_main_guard(test: ast.expr) -> bool:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False

    def is_name(node: ast.expr) -> bool:
        return isinstance(node, ast.Name) and node.id == "__name__"

    def is_main(node: ast.expr) -> bool:
        return isinstance(node, ast.Constant) and node.value == "__main__"

    return (is_name(test.left) and is_main(test.comparators[0])) or (
        is_main(test.left) and is_name(test.comparators[0])
    )


def function_ast_sha256(source: str, function_name: str) -> str:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name:
            dumped = ast.dump(node, include_attributes=False).encode("utf-8")
            return hashlib.sha256(dumped).hexdigest()
    raise ValueError(f"upstream function {function_name!r} not found at module top level")


def build_benchmark_driver(numbers: list[int], repeats: int) -> str:
    if not numbers:
        raise ValueError("workload numbers must not be empty")
    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    return (
        '\nif __name__ == "__main__":\n'
        "    import time\n"
        f"    numbers = {list(numbers)!r}\n"
        "    expected = 0\n"
        "    for n in numbers:\n"
        "        if is_prime(n):\n"
        "            expected += 1\n"
        "    started = time.perf_counter()\n"
        "    total = 0\n"
        f"    for _ in range({int(repeats)}):\n"
        "        for n in numbers:\n"
        "            if is_prime(n):\n"
        "                total += 1\n"
        "    elapsed = time.perf_counter() - started\n"
        '    print(f"RESULT {total} EXPECTED {expected * %d} TIME {elapsed:.6f}")\n' % int(repeats)
    )


def build_harness(upstream_source: str, function_name: str, driver: str) -> str:
    before_hash = function_ast_sha256(upstream_source, function_name)
    tree = ast.parse(upstream_source)
    main_guard = None
    for node in tree.body:
        if isinstance(node, ast.If) and _is_main_guard(node.test):
            main_guard = node
            break
    if main_guard is not None:
        lines = upstream_source.splitlines()
        trailing = lines[main_guard.end_lineno :]
        if any(line.strip() for line in trailing):
            raise ValueError("upstream __main__ block is not trailing; refusing to cut unrelated code")
        base = "\n".join(lines[: main_guard.lineno - 1]).rstrip() + "\n"
    else:
        base = upstream_source.rstrip() + "\n"
    harness = base + "\n" + driver.lstrip("\n")
    if not harness.endswith("\n"):
        harness += "\n"
    after_hash = function_ast_sha256(harness, function_name)
    if after_hash != before_hash:
        raise ValueError("benchmark harness changed the upstream function AST")
    return harness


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


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None, timeout: float = 120.0):
    return subprocess.run(
        cmd,
        cwd=str(cwd or REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _run_timed(cmd: list[str], *, env: dict[str, str], timeout: float = 120.0) -> dict[str, object]:
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.perf_counter()
    proc = _run(cmd, env=env, timeout=timeout)
    wall_s = time.perf_counter() - started
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_s = max(
        0.0,
        (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime),
    )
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


def _optimization_summary(record: dict[str, object]) -> dict[str, object]:
    opt = record.get("optimization") or {}
    cache = opt.get("cache") or {}
    benchmark = opt.get("benchmark") or {}
    verification = opt.get("verification") or {}
    runtime = opt.get("runtime") or {}
    return {
        "record_status": record.get("status"),
        "optimization_status": opt.get("status"),
        "function": opt.get("function"),
        "line": opt.get("line"),
        "backend": opt.get("backend"),
        "reason": opt.get("reason"),
        "pattern_kind": (opt.get("pattern") or {}).get("kind"),
        "cache_hit": cache.get("hit"),
        "cache_key": cache.get("key"),
        "benchmark": benchmark,
        "verification": verification,
        "runtime": runtime or None,
    }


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
        "min_wall_s": round(min(walls), 6),
        "min_cpu_s": round(min(cpus), 6),
    }


def _clone_pinned(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    commands = [
        ["git", "init", "-q", str(dest)],
        ["git", "-C", str(dest), "remote", "add", "origin", REPO_URL],
        ["git", "-C", str(dest), "fetch", "--depth", "1", "origin", PINNED_COMMIT],
        ["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"],
    ]
    for cmd in commands:
        proc = _run(cmd, cwd=REPO, timeout=180.0)
        if proc.returncode != 0:
            print(proc.stdout, proc.stderr, file=sys.stderr)
            raise SystemExit(f"failed to clone pinned upstream: {' '.join(cmd)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keel M10-S2 reproducible OSS benchmark")
    parser.add_argument("--upstream-dir", default=None, help="local TheAlgorithms/Python clone at the pinned commit")
    parser.add_argument("--python", default=sys.executable, help="Python interpreter to use (default: current)")
    parser.add_argument("--work-dir", default=None, help="working directory for artifacts/cache (default: temp)")
    parser.add_argument("--repeats", type=int, default=5, help="timed repeats per mode (default: 5)")
    parser.add_argument("--warmup", type=int, default=1, help="untimed warmup runs per mode (default: 1)")
    parser.add_argument("--out", default=None, help="write JSON report to this path")
    args = parser.parse_args(argv)

    repeats = max(1, int(args.repeats))
    warmup = max(0, int(args.warmup))
    python = os.path.abspath(args.python)
    workdir = Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="keel-m10-ossbench-"))
    workdir.mkdir(parents=True, exist_ok=True)

    if args.upstream_dir:
        upstream_dir = Path(args.upstream_dir).resolve()
        if not upstream_dir.is_dir():
            print(f"upstream dir not found: {upstream_dir}", file=sys.stderr)
            return 2
        commit_verified = False
        if (upstream_dir / ".git").exists():
            head_proc = _run(["git", "-C", str(upstream_dir), "rev-parse", "HEAD"])
            if head_proc.returncode != 0:
                print(head_proc.stderr, file=sys.stderr)
                return 2
            head = head_proc.stdout.strip()
            if head != PINNED_COMMIT:
                print(
                    f"upstream commit mismatch: {head} != pinned {PINNED_COMMIT}; "
                    "checkout the pinned commit or omit --upstream-dir to clone it",
                    file=sys.stderr,
                )
                return 2
            commit_verified = True
    else:
        upstream_dir = workdir / "upstream"
        if upstream_dir.exists():
            shutil.rmtree(upstream_dir)
        _clone_pinned(upstream_dir)
        commit_verified = True

    upstream_file = upstream_dir / UPSTREAM_FILE_REL
    if not upstream_file.is_file():
        print(f"upstream file not found: {upstream_file}", file=sys.stderr)
        return 2
    upstream_source = upstream_file.read_text(encoding="utf-8")
    upstream_file_sha256 = hashlib.sha256(upstream_source.encode("utf-8")).hexdigest()
    driver = build_benchmark_driver(WORKLOAD_NUMBERS, WORKLOAD_REPEATS)
    harness = build_harness(upstream_source, TARGET_FUNCTION, driver)
    function_sha256 = function_ast_sha256(harness, TARGET_FUNCTION)

    harness_path = workdir / "bench_next_prime_number.py"
    harness_path.write_text(harness, encoding="utf-8")

    env_keel = os.environ.copy()
    python_src = str(REPO / "python" / "src")
    existing_pythonpath = env_keel.get("PYTHONPATH", "")
    env_keel["PYTHONPATH"] = python_src + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    env_keel["KEEL_CACHE_DIR"] = str(workdir / "keel_cache")
    env_keel["KEEL_HOME"] = str(workdir / "keel_home")
    env_plain = os.environ.copy()
    env_plain.pop("KEEL_CACHE_DIR", None)
    env_plain.pop("KEEL_HOME", None)

    plain_cmd = [python, str(harness_path)]
    build_out = workdir / "build_out"
    run_out = workdir / "run_out"
    for stale in (build_out, run_out):
        if stale.exists():
            shutil.rmtree(stale)
    build_cmd = [python, "-m", "keel", "build", str(harness_path), "--out", str(build_out)]
    run_cmd = [python, "-m", "keel", "run", str(harness_path), "--out", str(run_out)]

    def collect_mode(cmd: list[str], env: dict[str, str], label: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        warmups: list[dict[str, object]] = []
        samples: list[dict[str, object]] = []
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
            if i < warmup:
                warmups.append(sample)
            else:
                samples.append(sample)
        return warmups, samples

    plain_warmups, plain_samples = collect_mode(plain_cmd, env_plain, "plain-python")
    plain_stats = _stats(plain_samples)

    build_outcome = _run_timed(build_cmd, env=env_keel)
    if build_outcome["returncode"] != 0:
        _fail("keel-build", build_outcome)
    build_parsed = parse_benchmark_output(str(build_outcome["stdout"]))
    build_record_path = build_out / "runs.jsonl"
    build_record = _last_record(build_record_path) if build_record_path.is_file() else {}
    build_opt = _optimization_summary(build_record) if build_record else {}

    keel_warmups, keel_samples = collect_mode(run_cmd, env_keel, "keel-warm-run")
    keel_stats = _stats(keel_samples)
    run_record_path = run_out / "runs.jsonl"
    run_record = _last_record(run_record_path) if run_record_path.is_file() else {}
    run_opt = _optimization_summary(run_record) if run_record else {}

    baseline_result = int(plain_samples[0]["result"])
    outputs_match = all(int(s["result"]) == baseline_result for s in keel_samples)
    expected_build_result = int(build_parsed["result"])
    if expected_build_result != baseline_result:
        outputs_match = False

    speedup = {
        "script_median": round(float(plain_stats["median_script_s"]) / max(float(keel_stats["median_script_s"]), 1e-9), 3),
        "wall_median": round(float(plain_stats["median_wall_s"]) / max(float(keel_stats["median_wall_s"]), 1e-9), 3),
        "cpu_median": round(float(plain_stats["median_cpu_s"]) / max(float(keel_stats["median_cpu_s"]), 1e-9), 3),
    }

    payload: dict[str, object] = {
        "schema": SCHEMA,
        "project": PROJECT_NAME,
        "repo_url": REPO_URL,
        "pinned_commit": PINNED_COMMIT,
        "commit_verified": commit_verified,
        "upstream_file": UPSTREAM_FILE_REL,
        "upstream_file_sha256": upstream_file_sha256,
        "target_function": TARGET_FUNCTION,
        "function_ast_sha256": function_sha256,
        "harness": {
            "workload_numbers": WORKLOAD_NUMBERS,
            "workload_repeats": WORKLOAD_REPEATS,
            "timed_function_calls": len(WORKLOAD_NUMBERS) * WORKLOAD_REPEATS,
            "result": baseline_result,
            "adaptation": "removed trailing upstream interactive __main__ block; appended timed driver; function AST hash unchanged",
        },
        "commands": {
            "plain_python": plain_cmd,
            "keel_build": build_cmd,
            "keel_warm_run": run_cmd,
        },
        "python": {"executable": python, "version": sys.version.split()[0]},
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "platform": {
            "platform": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
        },
        "repeat_protocol": {"warmup": warmup, "repeats": repeats},
        "plain_python": plain_stats,
        "keel_build": {
            "wall_s": round(float(build_outcome["wall_s"]), 6),
            "cpu_s": round(float(build_outcome["cpu_s"]), 6),
            "script_time_s": round(float(build_parsed["time_s"]), 6),
            "result": int(build_parsed["result"]),
            "optimization": build_opt,
            "stdout_tail": str(build_outcome["stdout"]).strip().splitlines()[-8:],
        },
        "keel_warm_run": {
            **keel_stats,
            "all_outputs_match": outputs_match,
            "optimization": run_opt,
        },
        "speedup": speedup,
        "artifacts": {
            "workdir": str(workdir),
            "harness_script": str(harness_path),
            "build_out": str(build_out),
            "run_out": str(run_out),
        },
    }

    if args.out:
        out_path = Path(args.out).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"project: {PROJECT_NAME} @ {PINNED_COMMIT}")
    print(f"function: {TARGET_FUNCTION} in {UPSTREAM_FILE_REL} (AST sha256 {function_sha256[:12]}…)")
    print(
        "plain python: script median "
        f"{plain_stats['median_script_s']:.6f}s, wall {plain_stats['median_wall_s']:.6f}s, "
        f"cpu {plain_stats['median_cpu_s']:.6f}s"
    )
    print(
        "keel warm run: script median "
        f"{keel_stats['median_script_s']:.6f}s, wall {keel_stats['median_wall_s']:.6f}s, "
        f"cpu {keel_stats['median_cpu_s']:.6f}s"
    )
    print(
        f"speedup: script {speedup['script_median']}x, wall {speedup['wall_median']}x, "
        f"cpu {speedup['cpu_median']}x; outputs_match={outputs_match}"
    )
    print(f"keel build benchmark: {json.dumps(build_opt.get('benchmark'), ensure_ascii=False)}")
    print(f"keel warm runtime: {json.dumps(run_opt.get('runtime'), ensure_ascii=False)}")
    print(f"workdir: {workdir}")
    if args.out:
        print(f"json: {Path(args.out).resolve()}")
    return 0 if outputs_match else 1


if __name__ == "__main__":
    raise SystemExit(main())