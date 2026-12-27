#!/usr/bin/env python3
"""Real benchmark: pure Python vs Python+Core-1 for the mixed analytics example.

Measures per-size compute, full service (validation + compute + result dict),
local HTTP round-trip (JSON encode/decode + network loopback), and cross-layer
overhead. Never fabricates numbers; reports actual timings from this machine.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import os
import platform
import statistics
import sys
import threading
import time
import urllib.request
from pathlib import Path

try:
    from .analytics import AnalyticsService, pure_python_summarize
except ImportError:  # executed as a script: host/ is on sys.path
    from analytics import AnalyticsService, pure_python_summarize

try:
    from .api import create_server
except ImportError:
    from api import create_server

from keel.host.core_abi import CoreLibrary

SCHEMA = "keel.m13.mixed_bench.v1"


def make_values(n: int) -> list[float]:
    return [math.sin(i * 0.001) * 100.0 + (i % 17) * 0.1 for i in range(n)]


def _measure(fn, repeats: int, warmup: int, *, clock=time.perf_counter) -> list[float]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(repeats):
        started = clock()
        fn()
        samples.append((clock() - started) * 1000.0)
    return samples


def _summary(samples: list[float]) -> dict:
    return {
        "min_ms": min(samples),
        "median_ms": statistics.median(samples),
        "samples_ms": samples,
    }


def _max_abs_diff(a: dict, b: dict) -> float:
    keys = ("total", "mean", "variance", "third_moment", "min", "max")
    return max(abs(float(a[k]) - float(b[k])) for k in keys)


def _http_measure(base_url: str, body: bytes, repeats: int, warmup: int) -> list[float]:
    def one():
        request = urllib.request.Request(
            base_url + "/analyze",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            json.loads(response.read().decode("utf-8"))

    return _measure(one, repeats, warmup)


def benchmark(
    lib,
    *,
    sizes: tuple[int, ...] | list[int] = (16, 200_000),
    repeats: int = 5,
    warmup: int = 1,
    include_http: bool = True,
) -> dict:
    if repeats < 1:
        raise ValueError("repeats must be >= 1")
    if warmup < 0:
        raise ValueError("warmup must be >= 0")
    if not sizes or any(int(n) < 1 for n in sizes):
        raise ValueError("sizes must be positive integers")
    service = AnalyticsService(lib)

    server = create_server("127.0.0.1", 0, service) if include_http else None
    thread = None
    base_url = None
    if server is not None:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

    results: list[dict] = []
    try:
        for size in sizes:
            n = int(size)
            values = make_values(n)
            core_result = service.analyze({"values": values, "engine": "core1"})
            py_result = service.analyze({"values": values, "engine": "python"})
            diff = _max_abs_diff(core_result, py_result)

            # Compute-only timing uses process CPU time so scheduling stalls on a
            # shared runner cannot skew the pure-Python vs Core-1 comparison.
            # Service and HTTP measurements still use wall-clock latency.
            py_samples = _measure(
                lambda: pure_python_summarize(values), repeats, warmup, clock=time.process_time
            )
            core_samples = _measure(
                lambda: service.core1_metrics(values), repeats, warmup, clock=time.process_time
            )
            py_summary = _summary(py_samples)
            core_summary = _summary(core_samples)

            svc_py_samples = _measure(
                lambda: service.analyze({"values": values, "engine": "python"}), repeats, warmup
            )
            svc_core_samples = _measure(
                lambda: service.analyze({"values": values, "engine": "core1"}), repeats, warmup
            )
            svc_py = _summary(svc_py_samples)
            svc_core = _summary(svc_core_samples)

            http_py = None
            http_core = None
            if server is not None:
                body_core = json.dumps({"values": values}).encode("utf-8")
                body_py = json.dumps({"values": values, "engine": "python"}).encode("utf-8")
                http_py_samples = _http_measure(base_url, body_py, repeats, warmup)
                http_core_samples = _http_measure(base_url, body_core, repeats, warmup)
                http_py = _summary(http_py_samples)
                http_core = _summary(http_core_samples)

            item = {
                "values": n,
                "repeats": repeats,
                "warmup": warmup,
                "max_abs_diff": diff,
                "compute": {
                    "python_min_ms": py_summary["min_ms"],
                    "python_median_ms": py_summary["median_ms"],
                    "python_samples_ms": py_summary["samples_ms"],
                    "core1_min_ms": core_summary["min_ms"],
                    "core1_median_ms": core_summary["median_ms"],
                    "core1_samples_ms": core_summary["samples_ms"],
                    "speedup": (
                        py_summary["median_ms"] / core_summary["median_ms"]
                        if core_summary["median_ms"] > 0
                        else 0.0
                    ),
                },
                "service": {
                    "python_min_ms": svc_py["min_ms"],
                    "python_median_ms": svc_py["median_ms"],
                    "python_samples_ms": svc_py["samples_ms"],
                    "core1_min_ms": svc_core["min_ms"],
                    "core1_median_ms": svc_core["median_ms"],
                    "core1_samples_ms": svc_core["samples_ms"],
                },
                "cross_layer": {
                    "core1_overhead_ms": svc_core["median_ms"] - core_summary["median_ms"],
                    "python_overhead_ms": svc_py["median_ms"] - py_summary["median_ms"],
                    "http_core1_overhead_ms": (
                        http_core["median_ms"] - svc_core["median_ms"] if http_core is not None else None
                    ),
                },
            }
            if server is not None:
                item["http"] = {
                    "python_min_ms": http_py["min_ms"],
                    "python_median_ms": http_py["median_ms"],
                    "python_samples_ms": http_py["samples_ms"],
                    "core1_min_ms": http_core["min_ms"],
                    "core1_median_ms": http_core["median_ms"],
                    "core1_samples_ms": http_core["samples_ms"],
                }
            results.append(item)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
            if thread is not None:
                thread.join(timeout=5)
    return {
        "schema": SCHEMA,
        "generated_at_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "processor": platform.processor(),
            "cpu_count": os.cpu_count(),
        },
        "sizes": [int(s) for s in sizes],
        "compute_clock": "process_time",
        "repeats": repeats,
        "warmup": warmup,
        "results": results,
    }


def _parse_sizes(text: str) -> tuple[int, ...]:
    sizes: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) < 1:
            raise ValueError(f"非法 size：{part!r}")
        sizes.append(int(part))
    if not sizes:
        raise ValueError("sizes 不能为空")
    return tuple(sizes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keel M13 mixed analytics benchmark")
    parser.add_argument("--build-dir", default=None, help="项目构建目录（默认 KEEL_PROJECT_BUILD_DIR 或 .keel/project-build）")
    parser.add_argument("--sizes", default="16,200000", help="逗号分隔的数据量列表")
    parser.add_argument("--repeats", type=int, default=5, help="每个测量重复次数")
    parser.add_argument("--warmup", type=int, default=1, help="预热次数")
    args = parser.parse_args(argv)
    if args.build_dir:
        build_dir = Path(args.build_dir).expanduser().resolve()
    elif os.environ.get("KEEL_PROJECT_BUILD_DIR"):
        build_dir = Path(os.environ["KEEL_PROJECT_BUILD_DIR"]).expanduser().resolve()
    else:
        build_dir = Path(__file__).resolve().parents[1] / ".keel" / "project-build"
    manifest_path = build_dir / "summarize" / "manifest.json"
    if not manifest_path.is_file():
        print(
            f"mixed.kernel_missing: 未找到内核构建产物 {manifest_path}；请先运行 `keel project build`",
            file=sys.stderr,
        )
        return 2
    try:
        sizes = _parse_sizes(args.sizes)
        lib = CoreLibrary.load(manifest_path)
        report = benchmark(lib, sizes=sizes, repeats=args.repeats, warmup=args.warmup)
    except Exception as exc:
        print(f"mixed.benchmark_failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
