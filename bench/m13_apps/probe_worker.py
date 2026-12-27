#!/usr/bin/env python3
"""Child-process probe for M13 mixed app memory/startup/cross-layer overhead."""

from __future__ import annotations

import time

_SCRIPT_STARTED = time.perf_counter()

import argparse  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import resource  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M13 mixed app probe worker")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--engine", choices=("python", "core1"), required=True)
    parser.add_argument("--size", type=int, default=200000)
    parser.add_argument("--abi-calls", type=int, default=200)
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()
    host_dir = workspace / "host"
    sys.path.insert(0, str(host_dir))
    from analytics import AnalyticsService, pure_python_summarize  # noqa: E402

    service = None
    lib = None
    if args.engine == "core1":
        from keel.host.core_abi import CoreLibrary  # noqa: E402

        manifest = workspace / ".keel" / "project-build" / "summarize" / "manifest.json"
        lib = CoreLibrary.load(manifest)
        service = AnalyticsService(lib)
    init_ms = (time.perf_counter() - _SCRIPT_STARTED) * 1000.0

    values = [math.sin(i * 0.001) * 100.0 + (i % 17) * 0.1 for i in range(max(1, args.size))]
    started = time.perf_counter()
    if args.engine == "core1":
        result = service.analyze({"values": values, "engine": "core1"})
    else:
        result = pure_python_summarize(values)
    compute_ms = (time.perf_counter() - started) * 1000.0

    abi_call_ms = None
    if lib is not None:
        calls = max(1, int(args.abi_calls))
        probe_values = [1.0, 2.0, 3.0]
        lib.summarize(probe_values)  # warmup
        started = time.perf_counter()
        for _ in range(calls):
            lib.summarize(probe_values)
        abi_call_ms = (time.perf_counter() - started) * 1000.0 / calls

    peak_raw = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    peak_bytes = peak_raw if sys.platform == "darwin" else peak_raw * 1024
    print(
        json.dumps(
            {
                "engine": args.engine,
                "size": args.size,
                "peak_rss_bytes": peak_bytes,
                "init_ms": init_ms,
                "compute_ms": compute_ms,
                "abi_call_ms": abi_call_ms,
                "count": result["count"],
                "total": result["total"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
