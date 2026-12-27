"""Pure-Python Host reference implementation plus optional Core-1 ABI dispatch."""

from __future__ import annotations

import os
from pathlib import Path

SCHEMA = "keel.m13.ai_eval.stats.v1"
STAT_KEYS = ("count", "total", "mean", "variance", "third_moment", "min", "max")


def _finalize_stats(count: int, total: float, sumsq: float, sumcube: float, vmin: float, vmax: float) -> dict:
    n = int(count)
    if n <= 0:
        return {"count": 0, "total": 0.0, "mean": 0.0, "variance": 0.0, "third_moment": 0.0, "min": 0.0, "max": 0.0}
    mean = total / n
    variance = sumsq / n - mean * mean
    third_moment = sumcube / n
    return {
        "count": n,
        "total": total,
        "mean": mean,
        "variance": variance,
        "third_moment": third_moment,
        "min": vmin,
        "max": vmax,
    }


def pure_summarize(values: list[float]) -> dict:
    n = len(values)
    if n == 0:
        return _finalize_stats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    total = 0.0
    sumsq = 0.0
    sumcube = 0.0
    vmin = values[0]
    vmax = values[0]
    for x in values:
        total += x
        sumsq += x * x
        sumcube += x * x * x
        if x < vmin:
            vmin = x
        if x > vmax:
            vmax = x
    return _finalize_stats(n, total, sumsq, sumcube, vmin, vmax)


def resolve_build_dir() -> Path:
    env = os.environ.get("KEEL_PROJECT_BUILD_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[1] / ".keel" / "project-build"


def load_core_library():
    from keel.host.core_abi import CoreLibrary

    manifest = resolve_build_dir() / "summarize" / "manifest.json"
    return CoreLibrary.load(manifest)


def core1_summarize(values: list[float], lib) -> dict:
    stats = lib.summarize(values)
    return _finalize_stats(
        stats["count"],
        float(stats["total"]),
        float(stats["sumsq"]),
        float(stats["sumcube"]),
        float(stats["vmin"]),
        float(stats["vmax"]),
    )
