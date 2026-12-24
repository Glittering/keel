"""Human-readable rendering of a Keel RunRecord (Markdown + terminal summary)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _bool(value: Any) -> str:
    return "true" if value else "false"


def _location(entry: dict[str, Any]) -> str:
    file = entry.get("file", "?")
    line = entry.get("line", 0)
    return f"{file}:{line}" if line else str(file)


def _hotspot_rows(record: dict[str, Any]) -> list[dict[str, Any]]:
    profile = record.get("profile") or {}
    return list(profile.get("top") or [])


def _optimization_lines(record: dict[str, Any]) -> list[str]:
    optimization = record.get("optimization")
    if not isinstance(optimization, dict):
        return []
    lines = [
        "",
        "## Optimization",
        "",
        f"- **Status**: `{optimization.get('status')}`",
    ]
    if optimization.get("backend"):
        lines.append(f"- **Backend**: `{optimization.get('backend')}`")
    if optimization.get("function") is not None:
        location = f"`{optimization.get('function')}`"
        if optimization.get("line"):
            location += f" (line {optimization.get('line')})"
        lines.append(f"- **Function**: {location}")
    cache_info = optimization.get("cache") or {}
    if isinstance(cache_info, dict) and cache_info:
        lines.append(
            f"- **Cache**: hit `{_bool(cache_info.get('hit'))}`, "
            f"key `{cache_info.get('key')}`, path `{cache_info.get('path')}`"
        )
    verification = optimization.get("verification")
    if isinstance(verification, dict):
        lines.append(
            f"- **Verification**: cases {verification.get('cases')}, "
            f"outputs_equal `{_bool(verification.get('outputs_equal'))}`, "
            f"kind `{verification.get('kind')}`"
        )
    benchmark = optimization.get("benchmark")
    if isinstance(benchmark, dict):
        lines.append(
            f"- **Benchmark**: same_machine `{_bool(benchmark.get('same_machine'))}`, "
            f"speedup `{benchmark.get('speedup')}x`, "
            f"baseline `{benchmark.get('baseline_median_ms')}` ms, "
            f"kernel `{benchmark.get('kernel_median_ms')}` ms, "
            f"threshold `{benchmark.get('threshold')}x`, "
            f"accepted `{_bool(benchmark.get('accepted'))}`"
        )
    runtime = optimization.get("runtime")
    if isinstance(runtime, dict):
        calls = runtime.get("calls", 0)
        kernel_calls = runtime.get("kernel_calls", 0)
        lines.append(
            f"- **Runtime**: calls {calls}, "
            f"kernel calls `{kernel_calls}/{calls}`, "
            f"fallback calls {runtime.get('fallback_calls', 0)}, "
            f"guard passed {runtime.get('guard_passed', 0)}, "
            f"guard failed {runtime.get('guard_failed', 0)}"
        )
        reasons = runtime.get("reasons") or {}
        if isinstance(reasons, dict) and reasons:
            detail = "; ".join(
                f"{reason} (x{count})" for reason, count in sorted(reasons.items())
            )
            lines.append(f"- **Fallback/guard reasons**: {detail}")
    if optimization.get("reason"):
        lines.append(f"- **Reason**: {optimization.get('reason')}")
    return lines


def render_markdown(record: dict[str, Any]) -> str:
    sandbox = record.get("sandbox") or {}
    exit_info = record.get("exit") or {}
    used = record.get("quota_used") or {}
    quota = record.get("quota") or {}
    profile = record.get("profile") or {}
    rows = _hotspot_rows(record)

    lines: list[str] = [
        "# Keel Run Report",
        "",
        f"- **Run**: `{record.get('run_id')}`",
        f"- **Created**: `{record.get('created_at')}`",
        f"- **Status**: `{record.get('status')}`",
        f"- **Entry**: `{record.get('entry')}`",
        f"- **Code hash**: `{record.get('code_hash')}`",
        (
            f"- **Exit**: code `{exit_info.get('code')}`, "
            f"signal `{exit_info.get('signal')}`, "
            f"timeout `{_bool(exit_info.get('timeout'))}`, "
            f"cpu_limit `{_bool(exit_info.get('cpu_limit'))}`, "
            f"memory_limit `{_bool(exit_info.get('memory_limit'))}`"
            + (
                f", reason `{exit_info.get('reason')}`"
                if exit_info.get("reason")
                else ""
            )
        ),
        (
            f"- **Sandbox**: strength `{sandbox.get('strength')}` "
            f"(`{sandbox.get('kind')}`); network `{sandbox.get('network')}`; "
            f"workspace `{sandbox.get('workspace')}`"
        ),
        (
            f"- **Quota**: wall `{quota.get('wall_ms')}` ms, "
            f"cpu `{quota.get('cpu_ms')}` ms, mem `{quota.get('mem_mb')}` MB"
        ),
        (
            f"- **Used**: wall `{used.get('wall_ms')}` ms, "
            f"cpu `{used.get('cpu_ms')}` ms, "
            f"peak rss `{used.get('peak_mem_mb')}` MB"
        ),
        "",
        "## Hotspots (top by self time)",
        "",
    ]

    if profile.get("available") and rows:
        lines.extend(
            [
                "| # | Function | Location | Self ms | Cum ms | Calls | Share |",
                "|---|----------|----------|---------|--------|-------|-------|",
            ]
        )
        for index, row in enumerate(rows, start=1):
            lines.append(
                f"| {index} | `{row.get('func')}` | `{_location(row)}` | "
                f"{row.get('self_ms')} | {row.get('cum_ms')} | "
                f"{row.get('calls')} | {row.get('share', 0) * 100:.1f}% |"
            )
        lines.extend(
            [
                "",
                "_Profile via cProfile; profiling adds overhead (M1 observe only)._",
            ]
        )
    elif profile.get("available"):
        lines.append("_Profile collected, but no hotspot rows were reported._")
    else:
        lines.append(
            "_No profile data available (the process ended before the profile was written)._"
        )

    lines.extend(_optimization_lines(record))

    exception = record.get("exception")
    if exception:
        lines.extend(
            [
                "",
                "## Exception",
                "",
                f"`{exception.get('type')}: {exception.get('message')}`",
                "",
                "```text",
                str(exception.get("traceback", "")).rstrip(),
                "```",
            ]
        )

    warnings = record.get("warnings") or []
    if warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {warning}" for warning in warnings)

    lines.append("")
    return "\n".join(lines)


def render_summary(
    record: dict[str, Any], *, report_path: Path, record_path: Path
) -> str:
    sandbox = record.get("sandbox") or {}
    exit_info = record.get("exit") or {}
    used = record.get("quota_used") or {}
    rows = _hotspot_rows(record)
    profile = record.get("profile") or {}

    reason = f" ({exit_info.get('reason')})" if exit_info.get("reason") else ""
    lines = [
        (
            f"keel run {record.get('run_id')} — status {record.get('status')}, "
            f"exit {exit_info.get('code')}{reason}"
        ),
        (
            f"  sandbox: {sandbox.get('strength')} ({sandbox.get('kind')}; "
            f"network {sandbox.get('network')}, workspace {sandbox.get('workspace')})"
        ),
        (
            f"  quota used: wall {used.get('wall_ms')} ms, "
            f"cpu {used.get('cpu_ms')} ms, peak rss {used.get('peak_mem_mb')} MB"
        ),
    ]
    if profile.get("available") and rows:
        lines.append("  top hotspots:")
        for index, row in enumerate(rows, start=1):
            lines.append(
                f"    {index}. {row.get('func')} ({_location(row)}) "
                f"self {row.get('self_ms')} ms, calls {row.get('calls')}"
            )
    else:
        lines.append("  top hotspots: (no profile data)")

    optimization = record.get("optimization")
    if isinstance(optimization, dict) and optimization:
        summary = f"  optimization: {optimization.get('status')}"
        if optimization.get("function"):
            summary += f" `{optimization.get('function')}`"
        benchmark = optimization.get("benchmark")
        if isinstance(benchmark, dict) and benchmark.get("speedup") is not None:
            summary += f", speedup {benchmark.get('speedup')}x"
        runtime = optimization.get("runtime")
        if isinstance(runtime, dict):
            summary += (
                f", kernel {runtime.get('kernel_calls', 0)}/{runtime.get('calls', 0)}"
                f", fallback {runtime.get('fallback_calls', 0)}"
            )
        if optimization.get("reason"):
            summary += f" — {optimization.get('reason')}"
        lines.append(summary)

    exception = record.get("exception")
    if exception:
        lines.append(f"  exception: {exception.get('type')}: {exception.get('message')}")
    for warning in record.get("warnings") or []:
        lines.append(f"  warning: {warning}")

    lines.extend(
        [
            f"  report: {report_path}",
            f"  record: {record_path}",
        ]
    )
    return "\n".join(lines)
