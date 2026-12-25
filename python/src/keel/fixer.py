"""M5-P2: `keel build --fix` — hand the diagnosis to an external coding agent.

Keel itself stays offline and LLM-free. It writes a ready-to-use prompt
(`prompt.md`) containing the diagnosis, the hotspot advice and the proposal
schema, then optionally runs a user-supplied agent command (`--agent-cmd`).
Whatever `keel.m4.proposal.v1` JSON that command returns is routed through the
existing M4 pipeline (validate -> isolated git worktree -> evidence -> PR /
auto-merge), and the outcome is folded back into the build report.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Mapping

from . import agent as agent_layer
from .record import utc_now_iso

SCHEMA = "keel.m5.fix.v1"
PROPOSAL_SCHEMA = "keel.m4.proposal.v1"
DEFAULT_TIMEOUT = 600
ACCEPTED_STATUSES = ("pr_ready", "merged", "fallback_pr", "adopted")
REJECTED_STATUSES = ("rejected", "blocked", "proposal_rejected")

PROPOSAL_EXAMPLE = """{
  "schema": "keel.m4.proposal.v1",
  "summary": "一句话说明改了什么",
  "transform": "local-annotation",
  "changes": [
    {"path": "examples/hello_hotloop.py", "content": "<改动后的完整文件内容>"}
  ],
  "diagnosis": "为什么这样改",
  "evaluation": {"function": "dot", "line": 1, "shapes": [[1024]]}
}"""

PROMPT_RULES = f"""## 输出要求（必须严格遵守）

只输出一个 JSON 对象，schema 为 `keel.m4.proposal.v1`；写到 `$KEEL_FIX_OUT` 指向的文件，
或直接打印到 stdout。格式示例：

```json
{PROPOSAL_EXAMPLE}
```

字段说明：

- `schema`：固定 `keel.m4.proposal.v1`
- `summary`：非空字符串，一句话说明改了什么
- `transform`：改动类型。可用 `local-annotation`、`loop-invariant-hoist`、
  `pure-specialization-marker`（低风险，`--auto` 时可自动合并），或其它描述性名称（只出 PR）
- `changes`：非空数组；每项 `{{"path": "<相对工作区路径>", "content": "<完整文件内容>"}}`
- `diagnosis`：可选，字符串，说明修改依据
- `evaluation`：可选；热点函数/行号/输入形状，缺省时使用 Keel 缓存的热点计划

硬性约束：

- 只能修改源代码（入口脚本及其辅助模块），禁止修改已有测试文件（`tests/`）、测试清单、运行时策略，禁止越界路径
- 必须改动入口脚本 `{{script_rel}}`
- `content` 是完整文件内容，不是 diff
- 不要直接改动工作区文件；由 Keel 在隔离的 git worktree 中应用并跑证据（测试保护 + 差分/fuzz + 基准）"""


def find_skill(workspace: str | Path | None = None) -> Path | None:
    """Locate the repo's `skills/keel/SKILL.md` if it is shipped alongside."""
    candidates: list[Path] = []
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        candidates.append(here.parents[3] / "skills" / "keel" / "SKILL.md")
    if workspace is not None:
        candidates.append(Path(workspace).resolve() / "skills" / "keel" / "SKILL.md")
    candidates.append(Path.cwd().resolve() / "skills" / "keel" / "SKILL.md")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def default_tests(workspace: Path, script_path: Path) -> str | None:
    """Pick the obvious tests directory: `<workspace>/tests` first, then `<script_dir>/tests`."""
    for candidate in (workspace / "tests", script_path.parent / "tests"):
        if candidate.is_dir():
            try:
                return candidate.resolve().relative_to(workspace.resolve()).as_posix()
            except ValueError:
                return str(candidate.resolve())
    return None


def _advice_lines(record: Mapping[str, Any]) -> list[str]:
    advice = record.get("advice") if isinstance(record.get("advice"), dict) else {}
    if not advice.get("available"):
        return ["（本次没有可用的热点建议；先修好脚本再 build。）"]
    lines: list[str] = []
    accelerated = advice.get("accelerated") or []
    lines.append("### 已加速")
    if accelerated:
        for item in accelerated:
            lines.append(
                f"- `{item.get('function')}`（{item.get('file')}:{item.get('line')}）"
                f" 已加速 {item.get('speedup')}x"
            )
    else:
        lines.append("- （无）")
    lines.append("")
    lines.append("### 没加速（需要你处理）")
    not_accelerated = advice.get("not_accelerated") or []
    if not_accelerated:
        for index, entry in enumerate(not_accelerated, start=1):
            lines.append(f"### {index}. `{entry.get('function')}`（{entry.get('file')}:{entry.get('line')}）")
            lines.append(f"- 类别：`{entry.get('category')}`")
            lines.append(f"- 占比：{entry.get('share')}")
            lines.append(f"- 原因：{entry.get('reason')}")
            for key in ("suggestion", "advice", "after", "before", "example"):
                value = entry.get(key)
                if value:
                    lines.append(f"- {key}：\n\n```python\n{value}\n```")
            lines.append("")
    else:
        lines.append("- （无）")
    return lines


def render_prompt(
    record: Mapping[str, Any],
    *,
    script: str | Path,
    report_path: str | Path,
    workspace: str | Path,
) -> str:
    """Build the external-agent prompt (diagnosis + advice + output contract)."""
    ws = Path(workspace).resolve()
    script_path = Path(script)
    if not script_path.is_absolute():
        script_path = ws / script_path
    try:
        script_rel = script_path.resolve().relative_to(ws).as_posix()
    except ValueError:
        script_rel = str(script).replace(os.sep, "/")
    skill = find_skill(ws)
    try:
        source_text = script_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        source_text = None
    diagnosis = agent_layer.diagnose(record, source_text=source_text)

    lines = [
        "# Keel AI 修复任务",
        "",
        f"请优化 `{script_rel}` 的性能热点。Keel 已经完成体检，下面是诊断与建议；",
        "你需要返回一个修改提案 JSON，由 Keel 校验并跑证据后生成 PR。",
        "",
        f"- 工作区：`{ws}`",
        f"- 入口脚本：`{script_rel}`",
        f"- 体检报告：`{report_path}`",
        f"- 使用说明（SKILL）：`{skill}`" if skill else "- 使用说明（SKILL）：（未找到 skills/keel/SKILL.md）",
        "",
        diagnosis.rstrip(),
        "",
        "## 体检建议",
        "",
        *_advice_lines(record),
        "",
        PROMPT_RULES.replace("{script_rel}", script_rel),
        "",
        "## 环境变量",
        "",
        "- `KEEL_FIX_PROMPT`：本提示词文件路径",
        "- `KEEL_FIX_OUT`：提案 JSON 应写入的路径",
        "- `KEEL_FIX_REPORT`：体检报告路径",
        "- `KEEL_FIX_SKILL`：SKILL.md 路径（可能为空）",
        "- `KEEL_FIX_SCRIPT`：入口脚本路径",
        "- `KEEL_FIX_WORKSPACE`：工作区路径",
        "",
    ]
    return "\n".join(lines)


def _extract_proposal_from_stdout(stdout: str) -> Mapping[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    candidates: list[str] = [text]
    if "```" in text:
        parts = text.split("```")
        for part in parts:
            body = part.strip()
            if body.startswith("json"):
                body = body[4:].strip()
            if body.startswith("{") and body.endswith("}"):
                candidates.append(body)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            loaded = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(loaded, dict):
            return loaded
    return None


def _run_command(
    agent_cmd: str,
    *,
    workspace: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int | None, str, str, str | None]:
    try:
        completed = subprocess.run(
            agent_cmd,
            shell=True,
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, "", "", f"外部 Agent 命令超时（>{timeout}s）"
    except OSError as exc:
        return None, "", "", f"无法启动外部 Agent 命令：{type(exc).__name__}: {exc}"
    return completed.returncode, completed.stdout or "", completed.stderr or "", None


def _base_fix(
    *,
    script_rel: str,
    workspace: Path,
    agent_out: Path,
    prompt_path: Path,
    skill: Path | None,
    agent_cmd: str | None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "created_at": utc_now_iso(),
        "status": "prompt_ready",
        "script": script_rel,
        "workspace": str(workspace),
        "agent_out": str(agent_out),
        "prompt": str(prompt_path),
        "skill": str(skill) if skill else None,
        "agent_cmd": agent_cmd,
        "mode": None,
        "reasons": [],
        "proposal": None,
        "summary": None,
        "transform": None,
        "changed_files": [],
        "branch": None,
        "merge_commit": None,
        "merged": False,
        "pr": None,
        "evidence": None,
        "rollback": None,
        "exit_code": 0,
    }


def run_fix(
    record: Mapping[str, Any],
    *,
    script: str | Path,
    report_path: str | Path,
    out_dir: str | Path,
    agent_cmd: str | None = None,
    auto: bool = False,
    tests: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Write the prompt; if `agent_cmd` is given, run it and route its proposal."""
    workspace = Path.cwd().resolve()
    script_path = Path(script)
    if not script_path.is_absolute():
        script_path = workspace / script_path
    script_path = script_path.resolve()
    try:
        script_rel = script_path.relative_to(workspace).as_posix()
    except ValueError:
        script_rel = str(script).replace(os.sep, "/")

    out_root = Path(out_dir).resolve()
    agent_out = out_root / "agent"
    agent_out.mkdir(parents=True, exist_ok=True)
    prompt_path = agent_out / "prompt.md"
    skill = find_skill(workspace)

    from . import bytecode_ai

    bc_context = None
    try:
        bc_context = bytecode_ai.prepare_context(
            record, script=script_path, report_path=report_path, workspace=workspace
        )
    except Exception:
        bc_context = None
    if bc_context is not None:
        prompt_text = bytecode_ai.render_prompt(
            bc_context, workspace=workspace, skill=skill
        )
    else:
        prompt_text = render_prompt(
            record, script=script_rel, report_path=report_path, workspace=workspace
        )
    prompt_path.write_text(prompt_text, encoding="utf-8")
    fix = _base_fix(
        script_rel=script_rel,
        workspace=workspace,
        agent_out=agent_out,
        prompt_path=prompt_path,
        skill=skill,
        agent_cmd=agent_cmd,
    )
    if bc_context is not None:
        fix["bytecode_mode"] = True
        fix["mode"] = "bytecode"
        fix["hotspot"] = bytecode_ai.hotspot_summary(bc_context)

    if not agent_cmd:
        fix["reasons"] = [
            "no --agent-cmd supplied; prompt written, workspace untouched"
        ]
        return fix

    try:
        cmd_argv = shlex.split(agent_cmd)
    except ValueError:
        cmd_argv = []
    if not cmd_argv:
        fix["status"] = "rejected"
        fix["exit_code"] = 1
        fix["reasons"] = ["invalid --agent-cmd (empty command)"]
        return fix

    proposal_path = agent_out / "proposal.json"
    if proposal_path.exists():
        proposal_path.unlink()
    env = os.environ.copy()
    env.update(
        {
            "KEEL_FIX_PROMPT": str(prompt_path),
            "KEEL_FIX_OUT": str(proposal_path),
            "KEEL_FIX_REPORT": str(Path(report_path).resolve()),
            "KEEL_FIX_SKILL": str(skill) if skill else "",
            "KEEL_FIX_SCRIPT": str(script_path),
            "KEEL_FIX_WORKSPACE": str(workspace),
        }
    )
    returncode, stdout, stderr, run_error = _run_command(
        agent_cmd, workspace=workspace, env=env, timeout=timeout
    )
    if run_error is not None:
        fix["status"] = "agent_failed"
        fix["exit_code"] = 1
        fix["reasons"] = [run_error]
        return fix
    if returncode != 0:
        tail = (stderr or stdout or "").strip().splitlines()[-3:]
        detail = " | ".join(line.strip() for line in tail if line.strip())
        fix["status"] = "agent_failed"
        fix["exit_code"] = 1
        fix["reasons"] = [
            f"外部 Agent 命令失败（exit {returncode}）" + (f"：{detail}" if detail else "")
        ]
        return fix

    proposal: Mapping[str, Any] | None = None
    if proposal_path.is_file():
        try:
            loaded = json.loads(proposal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            fix["status"] = "rejected"
            fix["exit_code"] = 1
            fix["reasons"] = [f"外部 Agent 写出的提案不是合法 JSON：{exc}"]
            return fix
        if isinstance(loaded, dict):
            proposal = loaded
    if proposal is None:
        proposal = _extract_proposal_from_stdout(stdout)
        if proposal is not None:
            try:
                proposal_path.write_text(
                    json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError:
                pass
    if proposal is None:
        fix["status"] = "rejected"
        fix["exit_code"] = 1
        fix["reasons"] = [
            "外部 Agent 没有产出提案（未写 $KEEL_FIX_OUT，stdout 里也没有 JSON）"
        ]
        return fix
    fix["proposal"] = str(proposal_path)

    if bc_context is not None:
        if isinstance(proposal, Mapping):
            try:
                (agent_out / "candidates.json").write_text(
                    json.dumps(proposal, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                fix["candidates_file"] = str(agent_out / "candidates.json")
            except OSError:
                pass
        if proposal.get("schema") == PROPOSAL_SCHEMA:
            candidate = {
                "id": "src-1",
                "kind": "source",
                "summary": proposal.get("summary") or "legacy source proposal",
            }
            for key in ("transform", "changes", "diagnosis", "evaluation"):
                if key in proposal:
                    candidate[key] = proposal[key]
            bundle: Mapping[str, Any] = {
                "schema": bytecode_ai.SCHEMA,
                "summary": proposal.get("summary") or "legacy source proposal",
                "candidates": [candidate],
            }
        else:
            bundle = proposal
        bc_result = bytecode_ai.run_bundle(
            bundle,
            bc_context,
            agent_out=agent_out,
            auto=auto,
            tests=tests,
        )
        bc_result.pop("schema", None)
        fix.update(bc_result)
        fix["bytecode_mode"] = True
        fix["hotspot"] = bytecode_ai.hotspot_summary(bc_context)
        fix["exit_code"] = 0 if is_accepted(fix) else 1
        return fix

    agent_result = agent_layer.run_agent(
        script_rel,
        mode="auto" if auto else "pr",
        proposal=proposal,
        out=agent_out,
        tests=tests,
    )
    status = str(agent_result.get("status") or "rejected")
    fix.update(
        {
            "status": status,
            "mode": agent_result.get("mode"),
            "reasons": list(agent_result.get("reasons") or []),
            "summary": agent_result.get("summary"),
            "transform": agent_result.get("transform"),
            "changed_files": list(agent_result.get("changed_files") or []),
            "branch": agent_result.get("branch"),
            "merge_commit": agent_result.get("merge_commit"),
            "merged": bool(agent_result.get("merged") or agent_result.get("merge_commit")),
            "pr": agent_result.get("pr"),
            "evidence": agent_result.get("evidence"),
            "rollback": agent_result.get("rollback"),
            "exit_code": 0 if status in ACCEPTED_STATUSES else 1,
        }
    )
    return fix


def is_accepted(fix: Mapping[str, Any]) -> bool:
    return str(fix.get("status")) in ACCEPTED_STATUSES


def render_fix_summary(fix: Mapping[str, Any]) -> str:
    status = fix.get("status")
    if status == "prompt_ready":
        lines = [
            "AI 修复：未执行（没有给 --agent-cmd，工作区未改动）。",
            f"  给外部 Agent 的提示词：{fix.get('prompt')}",
        ]
        if fix.get("skill"):
            lines.append(f"  使用说明（SKILL）：{fix.get('skill')}")
        lines.append(
            "  接入任意编码 Agent：keel build <脚本> --fix --agent-cmd \"<你的 Agent 命令>\""
        )
        return "\n".join(lines)
    if is_accepted(fix):
        evidence = fix.get("evidence") if isinstance(fix.get("evidence"), dict) else {}
        lines = [
            f"AI 修复：已通过证据 — 状态 {status}，改动 {fix.get('transform')}，"
            f"文件 {', '.join(fix.get('changed_files') or []) or '（无）'}",
            f"  证据：verdict {evidence.get('verdict', 'pass')}，bundle {evidence.get('bundle_id', '?')}",
        ]
        selected = fix.get("selected") if isinstance(fix.get("selected"), dict) else None
        if fix.get("bytecode_mode") and selected:
            lines.append(f"  候选：{selected.get('id')}（{selected.get('kind')}）")
            bench = selected.get("benchmark") if isinstance(selected.get("benchmark"), dict) else {}
            if bench.get("speedup") is not None:
                lines.append(f"  加速比：{bench.get('speedup')}x")
            if selected.get("cache_path"):
                lines.append(f"  缓存条目：{selected.get('cache_path')}")
        pr = fix.get("pr") if isinstance(fix.get("pr"), dict) else {}
        if fix.get("branch"):
            lines.append(f"  分支：{fix.get('branch')}")
        if pr.get("markdown"):
            lines.append(f"  PR 说明：{pr.get('markdown')}")
        rollback = fix.get("rollback") if isinstance(fix.get("rollback"), dict) else {}
        if rollback.get("command"):
            lines.append(f"  回滚：{rollback.get('command')}")
        elif fix.get("branch"):
            lines.append(f"  回滚：没有合并，删除分支即可（git branch -D {fix.get('branch')}）")
        return "\n".join(lines)
    reasons = fix.get("reasons") or [f"状态 {status}"]
    lines = [f"AI 修复：被拒绝（{status}）— {reasons[0]}"]
    for reason in reasons[1:]:
        lines.append(f"  - {reason}")
    lines.append("  工作区没有任何改动，没有创建分支或合并。")
    return "\n".join(lines)


def append_report_section(report_path: str | Path, fix: Mapping[str, Any]) -> None:
    """Append the AI-suggestion outcome to the plain-language build report."""
    path = Path(report_path)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    status = fix.get("status")
    lines: list[str] = ["", ""]
    if status == "prompt_ready":
        lines += [
            "## AI 建议（未执行）",
            "",
            f"- 已生成给外部 Agent 的提示词：`{fix.get('prompt')}`",
            f"- 使用说明（SKILL）：`{fix.get('skill')}`" if fix.get("skill") else "- 使用说明（SKILL）：（未找到）",
            "",
            "Keel 不联网、不内置模型；用任意编码 Agent 接手即可：",
            "",
            "```bash",
            f'keel build "{fix.get("script")}" --fix --agent-cmd "<你的 Agent 命令>"',
            "```",
            "",
        ]
    elif is_accepted(fix):
        evidence = fix.get("evidence") if isinstance(fix.get("evidence"), dict) else {}
        pr = fix.get("pr") if isinstance(fix.get("pr"), dict) else {}
        rollback = fix.get("rollback") if isinstance(fix.get("rollback"), dict) else {}
        lines += [
            "## AI 建议（已通过证据）",
            "",
            f"- 状态：`{status}`",
            f"- 摘要：{fix.get('summary') or '（无）'}",
            f"- 改动类型：`{fix.get('transform')}`；改动文件：{', '.join(fix.get('changed_files') or []) or '（无）'}",
            f"- 证据：verdict `{evidence.get('verdict', 'pass')}`；bundle `{evidence.get('bundle_id', '?')}`",
        ]
        selected = fix.get("selected") if isinstance(fix.get("selected"), dict) else None
        if fix.get("bytecode_mode") and selected:
            lines.append(f"- 候选：`{selected.get('id')}`（`{selected.get('kind')}`）")
            bench = selected.get("benchmark") if isinstance(selected.get("benchmark"), dict) else {}
            if bench.get("speedup") is not None:
                lines.append(f"- 实测加速比：`{bench.get('speedup')}x`")
            if selected.get("cache_path"):
                lines.append(f"- 缓存条目：`{selected.get('cache_path')}`")
        if fix.get("branch"):
            lines.append(f"- 分支：`{fix.get('branch')}`")
        if fix.get("merge_commit"):
            lines.append(f"- 合并提交：`{fix.get('merge_commit')}`")
        if pr.get("markdown"):
            lines.append(f"- PR 说明：`{pr.get('markdown')}`")
        if pr.get("json"):
            lines.append(f"- PR 记录：`{pr.get('json')}`")
        if rollback.get("command"):
            lines.append(f"- 回滚：`{rollback.get('command')}`")
        elif fix.get("branch"):
            lines.append(f"- 回滚：未合并，删除分支即可：`git branch -D {fix.get('branch')}`")
        lines.append("")
    else:
        reasons = fix.get("reasons") or [f"状态 {status}"]
        lines += [
            "## AI 建议（被拒绝：原因）",
            "",
            f"- 状态：`{status}`",
        ]
        for reason in reasons:
            lines.append(f"- 原因：{reason}")
        if status == "agent_failed":
            lines.append("- 外部 Agent 命令失败，工作区没有任何改动。")
        else:
            lines.append("- 提案没有通过校验或证据检查；工作区没有任何改动，没有创建分支或合并。")
        lines.append("")
    path.write_text(existing.rstrip("\n") + "\n" + "\n".join(lines), encoding="utf-8")