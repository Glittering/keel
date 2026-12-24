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
