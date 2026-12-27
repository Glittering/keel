"""Host-side validation/service layer for the M13 mixed analytics example."""

from __future__ import annotations

import math

SCHEMA = "keel.m13.mixed_analytics.v1"
MAX_VALUES = 500_000
ENGINES = ("core1", "python")


class AnalyticsRequestError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None, status: int = 400):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def validate_analyze_payload(payload) -> tuple[list[float], str]:
    if not isinstance(payload, dict):
        raise AnalyticsRequestError("validation_error", "请求体必须是 JSON 对象", {"field": "body"})
    if "values" not in payload:
        raise AnalyticsRequestError("validation_error", "缺少字段 values", {"field": "values"})
    raw_values = payload["values"]
    if not isinstance(raw_values, list):
        raise AnalyticsRequestError("validation_error", "values 必须是数字数组", {"field": "values"})
    if len(raw_values) == 0:
        raise AnalyticsRequestError("validation_error", "values 不能为空数组", {"field": "values"})
    if len(raw_values) > MAX_VALUES:
        raise AnalyticsRequestError(
            "validation_error",
            f"values 长度 {len(raw_values)} 超过上限 {MAX_VALUES}",
            {"field": "values"},
        )
    values: list[float] = []
    for index, item in enumerate(raw_values):
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise AnalyticsRequestError(
                "validation_error",
                f"values[{index}] 必须是有限数字（不能是布尔值/NaN/Infinity）",
                {"field": "values", "index": index},
            )
        values.append(float(item))
    engine = payload.get("engine", "core1")
    if not isinstance(engine, str) or engine not in ENGINES:
        raise AnalyticsRequestError(
            "validation_error",
            f"engine 必须是 {list(ENGINES)} 之一",
            {"field": "engine"},
        )
    extra = sorted(set(payload) - {"values", "engine"})
    if extra:
        raise AnalyticsRequestError(
            "validation_error",
            f"包含未知字段：{extra[0]}",
            {"field": extra[0]},
        )
    return values, engine


def _finalize_stats(
    count: int, total: float, sumsq: float, sumcube: float, vmin: float, vmax: float
) -> dict:
    n = int(count)
    if n <= 0:
        return {
            "count": 0,
            "total": 0.0,
            "mean": 0.0,
            "variance": 0.0,
            "third_moment": 0.0,
            "min": 0.0,
            "max": 0.0,
        }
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


def _pure_stats(values: list[float]) -> tuple[int, float, float, float, float, float]:
    n = len(values)
    if n == 0:
        return 0, 0.0, 0.0, 0.0, 0.0, 0.0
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
    return n, total, sumsq, sumcube, vmin, vmax


def pure_python_summarize(values: list[float]) -> dict:
    # Callers pass already-normalized floats (see validate_analyze_payload), matching
    # the Core-1 ABI input; no extra copy/conversion so timings are apples-to-apples.
    n, total, sumsq, sumcube, vmin, vmax = _pure_stats(values)
    return _finalize_stats(n, total, sumsq, sumcube, vmin, vmax)


class AnalyticsService:
    """Validates JSON requests, dispatches to Core-1 ABI or pure-Python reference."""

    def __init__(self, lib):
        if "summarize" not in getattr(lib, "functions", {}):
            raise ValueError("CoreLibrary 缺少导出函数 summarize")
        self.lib = lib

    def core1_metrics(self, values: list[float]) -> dict:
        stats = self.lib.summarize(values)
        return _finalize_stats(
            stats["count"],
            float(stats["total"]),
            float(stats["sumsq"]),
            float(stats["sumcube"]),
            float(stats["vmin"]),
            float(stats["vmax"]),
        )

    def analyze(self, payload) -> dict:
        values, engine = validate_analyze_payload(payload)
        if engine == "core1":
            metrics = self.core1_metrics(values)
        else:
            metrics = pure_python_summarize(values)
        return {"schema": SCHEMA, "engine": engine, **metrics}
