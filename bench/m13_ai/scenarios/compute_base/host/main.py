#!/usr/bin/env python3
"""CLI entry for the M13 AI eval compute sample."""

from __future__ import annotations

import argparse
import json
import math
import time

from stats import core1_summarize, load_core_library, pure_summarize


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 AI eval compute sample")
    parser.add_argument("--values", default="1.0,2.0,3.0", help="逗号分隔的浮点数")
    parser.add_argument("--size", type=int, default=0, help=">0 时生成确定性数组，忽略 --values")
    parser.add_argument("--engine", choices=("python", "core1"), default="python")
    parser.add_argument("--repeat", type=int, default=1)
    return parser


def build_values(args) -> list[float]:
    if args.size > 0:
        return [math.sin(i * 0.001) * 100.0 + (i % 17) * 0.1 for i in range(args.size)]
    return [float(part) for part in args.values.split(",") if part.strip()]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    values = build_values(args)
    if args.engine == "core1":
        lib = load_core_library()
        call = lambda: core1_summarize(values, lib)  # noqa: E731
    else:
        call = lambda: pure_summarize(values)  # noqa: E731
    repeats = max(1, args.repeat)
    started = time.perf_counter()
    result = {}
    for _ in range(repeats):
        result = call()
    elapsed_ms = (time.perf_counter() - started) * 1000.0 / repeats
    print(json.dumps({"engine": args.engine, **result, "timing_ms": round(elapsed_ms, 6)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
