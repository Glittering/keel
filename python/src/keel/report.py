"""Human-readable rendering of a Keel RunRecord (Markdown + terminal summaries).

M5 adds two user-facing sections at the top of the report — 「已加速」 and
「没加速」 — rendered from `record["advice"]` (see advice.py). Old sections
(Optimization, Hotspots, Exception...) stay for compatibility and debugging.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _bool(value: Any) -> str:
    return "true" if value else "false"


def _location(entry: dict[str, Any]) -> str:
    file = entry.get("file", "?")
    line = entry.get("line", 0)
    return f"{file}:{line}" if line else str(file)


def _pretty_path(record: dict[str, Any], file_text: Any) -> str:
    """Show workspace-relative paths when possible."""
    if not isinstance(file_text, str) or not file_text:
        return "?"
    workspace = record.get("workspace")
    if workspace:
        try:
            return str(Path(file_text).resolve().relative_to(Path(workspace).resolve()))
        except (ValueError, OSError):
            return file_text
    return file_text


def _pretty_location(record: dict[str, Any], entry: dict[str, Any]) -> str:
    file_text = _pretty_path(record, entry.get("file"))
    line = entry.get("line") or 0
    return f"{file_text}:{line}" if line else file_text


def _hotspot_rows(record: dict[str, Any]) -> list[dict[str, Any]]:
    profile = record.get("profile") or {}
    return list(profile.get("top") or [])


def _fmt_num(value: Any, digits: int = 1) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    return f"{value:.{digits}f}"


def _pct(fraction: Any) -> str:
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return "?"
    return f"{fraction * 100:.1f}%"


def _cache_label(value: Any) -> str:
    return "命中" if value == "hit" else "已写入"


# ---------------------------------------------------------------------------
# M9-S5 Core-1 native report helpers
# ---------------------------------------------------------------------------


def _is_core1(record: dict[str, Any]) -> bool:
    return record.get("execution_backend") == "core1-native" or isinstance(
        record.get("core1"), dict
    )


def _core1_state_label(record: dict[str, Any]) -> str:
    core1 = record.get("core1") if isinstance(record.get("core1"), dict) else {}
    cache = core1.get("cache") if isinstance(core1.get("cache"), dict) else {}
    compile_info = core1.get("compile") if isinstance(core1.get("compile"), dict) else {}
    status = compile_info.get("status")
    if status == "error":
        return "编译失败"
    if cache.get("hit") or status == "cache_hit":
        return "已缓存"
    if status == "rebuilt":
        return "已重建"
    return "已编译"


def _permission_note(record: dict[str, Any]) -> str:
    sandbox = record.get("sandbox") or {}
    quota = record.get("quota") or {}
    parts: list[str] = []
    if sandbox.get("network") == "allow":
        parts.append("network=allow")
    if sandbox.get("workspace") == "rw":
        parts.append("workspace=rw")
    if quota.get("wall_ms") == 0 or quota.get("cpu_ms") == 0:
        parts.append("长驻模式（无墙钟/CPU 配额）")
    return "，".join(parts)


def _core1_markdown(record: dict[str, Any]) -> str:
    sandbox = record.get("sandbox") or {}
    exit_info = record.get("exit") or {}
    used = record.get("quota_used") or {}
    quota = record.get("quota") or {}
    core1 = record.get("core1") if isinstance(record.get("core1"), dict) else {}
    cache = core1.get("cache") if isinstance(core1.get("cache"), dict) else {}
    compile_info = (
        core1.get("compile") if isinstance(core1.get("compile"), dict) else {}
    )
    compiler = core1.get("compiler") if isinstance(core1.get("compiler"), dict) else {}
    run_info = core1.get("run") if isinstance(core1.get("run"), dict) else {}

    lines: list[str] = [
        "# Keel Run Report",
        "",
        f"- **Run**: `{record.get('run_id')}`",
        f"- **Created**: `{record.get('created_at')}`",
        f"- **Status**: `{record.get('status')}`",
        f"- **Entry**: `{record.get('entry')}`",
        f"- **Code hash**: `{record.get('code_hash')}`",
        "- **Backend**: `core1-native`",
        "- **core_version**: `1`",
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
        *(
            [f"- **Permissions**: {_permission_note(record)}"]
            if _permission_note(record)
            else []
        ),
        (
            f"- **Used**: wall `{used.get('wall_ms')}` ms, "
            f"cpu `{used.get('cpu_ms')}` ms, "
            f"peak rss `{used.get('peak_mem_mb')}` MB"
        ),
        "",
        "## Core-1 原生",
        "",
        f"- **Backend**: `core1-native`",
        f"- **core_version**: `1`",
        f"- **编译/缓存**: {_core1_state_label(record)}"
        + (
            f"（编译 {_fmt_num(compile_info.get('ms'), 1)} ms）"
            if compile_info.get("status") != "cache_hit"
            else "（命中缓存，无需重新编译）"
        ),
        (
            f"- **Cache**: hit `{_bool(cache.get('hit'))}`, "
            f"key `{cache.get('key')}`, path `{cache.get('path')}`"
        ),
    ]
    if cache.get("reason") or compile_info.get("reason"):
        lines.append(
            f"- **缓存说明**: {compile_info.get('reason') or cache.get('reason')}"
        )
    if compile_info.get("error"):
        lines.extend(
            [
                f"- **编译错误**: {compile_info.get('error')}",
            ]
        )
        if compile_info.get("c_path"):
            lines.append(f"- **C 源码**: `{compile_info.get('c_path')}`")
    if compiler:
        lines.append(
            f"- **Compiler**: `{compiler.get('path', '')}` "
            f"（{compiler.get('version') or 'version unknown'}）"
        )
    if run_info:
        lines.append(
            f"- **执行结果**: value `{run_info.get('value')}`, "
            f"error_code `{run_info.get('error_code')}`, "
            f"ret_type `{run_info.get('ret_type')}`"
        )
        if run_info.get("stderr"):
            lines.extend(["", "```text", str(run_info.get("stderr")).rstrip(), "```"])
    exception = record.get("exception")
    if exception:
        lines.extend(
            [
                "",
                "## Exception",
                "",
                f"`{exception.get('type')}: {exception.get('message')}`",
            ]
        )
        tb = str(exception.get("traceback") or "").rstrip()
        if tb:
            lines.extend(["", "```text", tb, "```"])
    warnings = record.get("warnings") or []
    if warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {warning}" for warning in warnings)
    lines.append("")
    return "\n".join(lines)


def _core1_summary_lines(
    record: dict[str, Any], *, report_path: Path, record_path: Path, verbose: bool, build: bool
) -> list[str]:
    exit_info = record.get("exit") or {}
    reason = f" ({exit_info.get('reason')})" if exit_info.get("reason") else ""
    command = "keel build" if build else "keel run"
    lines = [
        (
            f"{command} {record.get('run_id')} — status {record.get('status')}, "
            f"exit {exit_info.get('code')}{reason}"
        )
    ]
    core1 = record.get("core1") if isinstance(record.get("core1"), dict) else {}
    cache = core1.get("cache") if isinstance(core1.get("cache"), dict) else {}
    compile_info = (
        core1.get("compile") if isinstance(core1.get("compile"), dict) else {}
    )
    compiler = core1.get("compiler") if isinstance(core1.get("compiler"), dict) else {}
    run_info = core1.get("run") if isinstance(core1.get("run"), dict) else {}
    label = _core1_state_label(record)
    if label == "编译失败":
        lines.append("Core-1 原生：编译失败")
        err = compile_info.get("error") or compile_info.get("reason") or (
            record.get("exception") or {}
        ).get("message")
        if err:
            lines.append(f"原因：{err}")
    else:
        if label == "已缓存":
            lines.append("Core-1 原生：已缓存（命中缓存，无需重新编译）")
        else:
            ms = _fmt_num(compile_info.get("ms"), 1)
            if label == "已重建":
                lines.append(f"Core-1 原生：已重建（编译 {ms} ms，{compile_info.get('reason') or '缓存已重建'}）")
            else:
                lines.append(f"Core-1 原生：已编译（编译 {ms} ms）")
        if verbose:
            lines.append(
                f"  cache: hit {_bool(cache.get('hit'))}, key {cache.get('key')}, "
                f"path {cache.get('path')}"
            )
            if compiler:
                lines.append(
                    f"  compiler: {compiler.get('path')} "
                    f"({compiler.get('version') or 'version unknown'})"
                )
            sandbox = record.get("sandbox") or {}
            used = record.get("quota_used") or {}
            lines.append(
                f"  sandbox: {sandbox.get('strength')} ({sandbox.get('kind')}; "
                f"network {sandbox.get('network')}, workspace {sandbox.get('workspace')})"
            )
            lines.append(
                f"  quota used: wall {used.get('wall_ms')} ms, cpu {used.get('cpu_ms')} ms, "
                f"peak rss {used.get('peak_mem_mb')} MB"
            )
            lines.append(
                f"  run: value {run_info.get('value')}, "
                f"error_code {run_info.get('error_code')}, "
                f"ret_type {run_info.get('ret_type')}"
            )
    exception = record.get("exception")
    if exception and record.get("status") != "compile_error":
        lines.append(f"异常：{exception.get('type')}: {exception.get('message')}")
    lines.append(f"报告：{report_path}")
    if build:
        lines.append(f"记录：{record_path}")
    return lines


# ---------------------------------------------------------------------------
# M5 advice sections
# ---------------------------------------------------------------------------


def _advice_available(record: dict[str, Any]) -> bool:
    advice = record.get("advice")
    return isinstance(advice, dict) and bool(advice.get("available"))


def _advice_markdown(record: dict[str, Any]) -> list[str]:
    advice = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    lines: list[str] = ["", "## 已加速", ""]

    if not advice:
        lines.append("_本次没有热点分析数据。_")
        return lines

    if not advice.get("available"):
        exit_info = record.get("exit") or {}
        reason = exit_info.get("reason") or record.get("status")
        lines.append(
            f"_基线运行没有成功完成（status `{record.get('status')}`），本次没有做热点分析。_"
        )
        lines.extend(["", "## 没加速", "", f"_基线运行未完成（{reason}），无法给出优化建议。_"])
        return lines

    accelerated = advice.get("accelerated") or []
    if accelerated:
        lines.extend(
            [
                "| 函数 | 位置 | 基线 ms | 内核 ms | 加速比 | 缓存 |",
                "|---|---|---|---|---|---|",
            ]
        )
        for item in accelerated:
            inlined = item.get("inlined_helpers") or []
            func_label = f"`{item.get('function')}`"
            if inlined:
                func_label += f"（内联 {'、'.join(str(x) for x in inlined)}）"
            lines.append(
                f"| {func_label} | `{_pretty_location(record, item)}` | "
                f"{_fmt_num(item.get('baseline_ms'), 2)} | {_fmt_num(item.get('kernel_ms'), 2)} | "
                f"{_fmt_num(item.get('speedup'), 2)}x | {_cache_label(item.get('cache'))} |"
            )
    else:
        lines.append("_本次没有热点走 C 内核加速。_")

    lines.extend(["", "## 没加速", ""])
    not_accelerated = advice.get("not_accelerated") or []
    if not not_accelerated:
        lines.append("_没有发现需要处理的未加速热点。_")
        return lines

    for index, entry in enumerate(not_accelerated, start=1):
        lines.extend(
            [
                f"### {index}. `{entry.get('function')}` — `{_pretty_location(record, entry)}`",
                "",
                (
                    f"- 耗时：{_fmt_num(entry.get('self_ms'), 1)} ms"
                    f"（占 {_pct(entry.get('share'))}），调用 {entry.get('calls', 0)} 次"
                ),
                f"- 原因：{entry.get('reason')}",
            ]
        )
        unsupported_ops = entry.get("unsupported_ops") or []
        if unsupported_ops:
            lines.append(
                "- 字节码阻塞：" + "、".join(str(op) for op in unsupported_ops)
            )
        blockers = entry.get("blockers") or []
        if blockers:
            lines.append("- 阻塞分类：")
            for blocker in blockers:
                if not isinstance(blocker, dict):
                    continue
                blocker_ops = blocker.get("ops") or []
                ops_label = "（" + "、".join(str(op) for op in blocker_ops) + "）" if blocker_ops else ""
                lines.append(
                    f"  - {blocker.get('title', blocker.get('kind', '阻塞'))}{ops_label}："
                    f"{blocker.get('suggestion', '')}"
                )
        truncated = entry.get("trace_truncated")
        if truncated is True:
            lines.append(
                "- 追踪完整性：只采集到部分事件（truncated=true），以上判断只覆盖已采集到的执行路径"
            )
        elif truncated is False:
            lines.append("- 追踪完整性：已完整采集（truncated=false）")
        suggestion = entry.get("suggestion")
        if isinstance(suggestion, dict):
            lines.append(f"- 预计收益：{suggestion.get('est_gain', '—')}")
            lines.append(f"- 建议：{suggestion.get('summary', '')}")
            before = suggestion.get("before") or ""
            after = suggestion.get("after") or ""
            if before and after:
                lines.extend(["", "改前：", "", "```python", str(before).rstrip(), "```"])
                lines.extend(["", "改后：", "", "```python", str(after).rstrip(), "```"])
        else:
            lines.append("- 建议：暂无自动建议")
        lines.append("")
    if not_accelerated:
        script_path = _pretty_path(record, record.get("entry"))
        lines.extend(["## 下一步", ""])
        if any(entry.get("scope") != "library" for entry in not_accelerated):
            lines.append(
                f"- 按上方「改前/改后」手动修改后重跑 `keel run {script_path}`；"
                "或配置编码 Agent 后运行 "
                f"`keel optimize {script_path}` 自动改写并走证据门禁（配置 `KEEL_AGENT_CMD` 或 `.keel/optimize.json` 的 `agent_cmd`）。"
            )
        if any(entry.get("scope") == "library" for entry in not_accelerated):
            lines.append(
                "- 第三方库热点只做只读分析，Keel 不会修改库文件；可用 `--observe-lib <模块或文件>` 只读追踪其字节码阻塞，"
                "或把需要加速的热点逻辑移到入口脚本内。"
            )
        lines.append("")
    return lines


# ---------------------------------------------------------------------------
# Legacy detail sections
# ---------------------------------------------------------------------------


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
            f"bypass calls {runtime.get('bypass_calls', 0)}, "
            f"bypassed plans {runtime.get('bypass_plans', 0)}, "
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
    if _is_core1(record):
        return _core1_markdown(record)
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
        f"- **Hotspot source**: `{record.get('hotspot_source', 'profile')}`",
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
        *(
            [f"- **Permissions**: {_permission_note(record)}"]
            if _permission_note(record)
            else []
        ),
        (
            f"- **Used**: wall `{used.get('wall_ms')}` ms, "
            f"cpu `{used.get('cpu_ms')}` ms, "
            f"peak rss `{used.get('peak_mem_mb')}` MB"
        ),
    ]

    lines.extend(_advice_markdown(record))

    lines.extend(["", "## Hotspots (top by self time)", ""])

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
    elif profile.get("skipped"):
        lines.append(
            "_Cached plan hit: cProfile was skipped for a faster warm start (hotspot source: cached plan)._"
        )
    else:
        lines.append(
            "_No profile data available (the process ended before the profile was written)._"
        )

    lines.extend(_optimization_lines(record))

    core_check = record.get("core_check")
    if isinstance(core_check, dict) and not core_check.get("ok"):
        lines.extend(
            [
                "",
                "## Core-1 检查",
                "",
                "- 结果：未通过（走现有 Python 字节码热点路径，未按 Core-1 原生执行）",
            ]
        )
        diags = core_check.get("diagnostics") or []
        if diags and isinstance(diags[0], dict):
            first = diags[0]
            lines.append(
                f"- 原因：`{first.get('code')}` — {first.get('reason')}"
            )
            if first.get("hint"):
                lines.append(f"- 修复提示：{first.get('hint')}")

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


def _verbose_summary_lines(record: dict[str, Any]) -> list[str]:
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
        *(
            [f"  permissions: {_permission_note(record)}"]
            if _permission_note(record)
            else []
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
    elif profile.get("skipped"):
        lines.append("  top hotspots: (skipped — cached plan hit)")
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
                f", bypass {runtime.get('bypass_calls', 0)}"
                f" (plans {runtime.get('bypass_plans', 0)})"
            )
        if optimization.get("reason"):
            summary += f" — {optimization.get('reason')}"
        lines.append(summary)

    exception = record.get("exception")
    if exception:
        lines.append(f"  exception: {exception.get('type')}: {exception.get('message')}")
    for warning in record.get("warnings") or []:
        lines.append(f"  warning: {warning}")
    return lines


def _acceleration_brief(record: dict[str, Any]) -> str | None:
    """One-line human summary of the acceleration outcome, or None."""
    advice = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    accelerated = advice.get("accelerated") or []
    parts: list[str] = []
    for item in accelerated:
        speed = item.get("speedup")
        speed_text = f" {_fmt_num(speed, 1)}x" if isinstance(speed, (int, float)) else ""
        parts.append(
            f"`{item.get('function')}`{speed_text}（缓存{_cache_label(item.get('cache'))}）"
        )
    optimization = record.get("optimization")
    if isinstance(optimization, dict):
        status = optimization.get("status")
        func = optimization.get("function")
        if status == "fallback" and not parts:
            parts.append(f"`{func}` 本轮输入被守卫拒绝，已退回纯 Python（fallback）")
        elif status == "discarded" and not parts:
            parts.append(f"`{func}` 内核未启用（discarded）")
    return "；".join(parts) if parts else None


def render_summary(
    record: dict[str, Any],
    *,
    report_path: Path,
    record_path: Path,
    verbose: bool = False,
) -> str:
    if _is_core1(record):
        return "\n".join(
            _core1_summary_lines(
                record,
                report_path=report_path,
                record_path=record_path,
                verbose=verbose,
                build=False,
            )
        )
    exit_info = record.get("exit") or {}
    reason = f" ({exit_info.get('reason')})" if exit_info.get("reason") else ""
    first = (
        f"keel run {record.get('run_id')} — status {record.get('status')}, "
        f"exit {exit_info.get('code')}{reason}"
    )

    if verbose:
        lines = [first, *_verbose_summary_lines(record)[1:]]
        lines.extend([f"  report: {report_path}", f"  record: {record_path}"])
        return "\n".join(lines)

    acceleration = _acceleration_brief(record)
    advice = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    pending = len(advice.get("not_accelerated") or []) if advice.get("available") else 0
    lines = [first]
    permission_note = _permission_note(record)
    if permission_note:
        lines.append(f"权限：{permission_note}")
    lines.append(f"加速：{acceleration}" if acceleration else "加速：无")
    if advice.get("available"):
        if pending:
            lines.append(f"没加速：{pending} 个热点，原因和改法见报告")
            script_path = _pretty_path(record, record.get("entry"))
            lines.append(
                f"下一步：按报告改前/改后修改，或运行 keel optimize {script_path} 接入 Agent"
            )
        else:
            lines.append("没加速：无")
    elif record.get("status") != "ok":
        lines.append(f"没加速：基线运行未完成（{record.get('status')}），未做热点分析")
    exception = record.get("exception")
    if exception:
        lines.append(f"异常：{exception.get('type')}: {exception.get('message')}")
    lines.append(f"报告：{report_path}")
    return "\n".join(lines)


def render_build_summary(
    record: dict[str, Any], *, report_path: Path, record_path: Path
) -> str:
    """`keel build` terminal report: 已加速 / 没加速, concise."""
    if _is_core1(record):
        return "\n".join(
            _core1_summary_lines(
                record,
                report_path=report_path,
                record_path=record_path,
                verbose=False,
                build=True,
            )
        )
    exit_info = record.get("exit") or {}
    reason = f" ({exit_info.get('reason')})" if exit_info.get("reason") else ""
    lines = [
        (
            f"keel build {record.get('run_id')} — status {record.get('status')}, "
            f"exit {exit_info.get('code')}{reason}"
        )
    ]
    permission_note = _permission_note(record)
    if permission_note:
        lines.append(f"权限：{permission_note}")
    advice = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    if not advice.get("available"):
        if record.get("status") != "ok":
            lines.append("基线运行没有成功完成，本次未做热点分析；先修好脚本再 build。")
        else:
            lines.append("本次没有可用的热点分析数据。")
        lines.append(f"报告：{report_path}")
        return "\n".join(lines)

    accelerated = advice.get("accelerated") or []
    lines.append(f"已加速 {len(accelerated)} 个：")
    if accelerated:
        for index, item in enumerate(accelerated, start=1):
            speed = _fmt_num(item.get("speedup"), 1)
            inlined = item.get("inlined_helpers") or []
            inline_note = (
                f"（已内联 {'、'.join(str(x) for x in inlined)}）" if inlined else ""
            )
            lines.append(
                f"  {index}. {item.get('function')}（{_pretty_location(record, item)}）"
                f" 加速 {speed}x{inline_note}，缓存{_cache_label(item.get('cache'))}"
            )
    else:
        lines.append("  （无）")

    not_accelerated = advice.get("not_accelerated") or []
    lines.append(f"没加速 {len(not_accelerated)} 个：")
    if not_accelerated:
        for index, entry in enumerate(not_accelerated, start=1):
            lines.append(
                f"  {index}. {entry.get('function')}（{_pretty_location(record, entry)}）"
                f" 占 {_pct(entry.get('share'))} — {entry.get('reason')}"
            )
            suggestion = entry.get("suggestion")
            if entry.get("scope") == "library":
                lines.append("     说明：第三方库只读分析，不改库文件；详见报告")
            elif isinstance(suggestion, dict):
                gain = suggestion.get("est_gain")
                lines.append(f"     预计收益：{gain}；改法见报告（含改前/改后代码）")
            else:
                lines.append("     暂无自动建议")
    else:
        lines.append("  （无）")
    if not_accelerated:
        if any(entry.get("scope") != "library" for entry in not_accelerated):
            script_path = _pretty_path(record, record.get("entry"))
            lines.append(
                f"下一步：按报告里的改前/改后修改，或运行 keel optimize {script_path} 接入 Agent（配置 KEEL_AGENT_CMD 或 .keel/optimize.json）"
            )
        else:
            lines.append(
                "下一步：第三方库热点不会被直接改写；可用 --observe-lib 只读观察，或把热点逻辑移到入口脚本"
            )
    lines.append(f"报告：{report_path}")
    lines.append(f"记录：{record_path}")
    return "\n".join(lines)