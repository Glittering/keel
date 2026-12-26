"""M7-S6: `keel optimize` — one-command multi-round AI optimization loop.

The loop stays offline and model-free: Keel profiles the script in an isolated
cache, packs the bytecode trace + IR + benchmark context into a prompt and a
context JSON file, then calls a user-supplied external agent command with:

- ``KEEL_OPTIMIZE_CONTEXT``: path to the round's context JSON
- ``KEEL_OPTIMIZE_ROUND``: 1-based round number
- ``KEEL_OPTIMIZE_OUT``: where the agent should write its `keel.m6.ai.v1` bundle

Every candidate goes through the existing M6 whitelist + differential/fuzz +
benchmark evidence gates (`bytecode_ai.run_bundle`).  Candidate kernels are
evaluated in a staging cache; only the fastest passing candidate of all rounds
is installed into the workspace cache, and the superseded candidate's reason is
recorded.  The workspace itself is never modified for kernel candidates.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import fixer
from .record import utc_now_iso

SCHEMA = "keel.m7.optimize.v1"
PLAN_SCHEMA = "keel.m7.optimize.plan.v1"
DEFAULT_ROUNDS = 2
MAX_ROUNDS = 5
DEFAULT_TIMEOUT = 600
AGENT_ENV = "KEEL_AGENT_CMD"
CONFIG_REL = ".keel/optimize.json"


def _parse_agent_value(raw: Any, *, source: str, config_path: str | None = None) -> dict[str, Any]:
    """Normalize an agent command from CLI/env/config into a shell command."""
    result: dict[str, Any] = {
        "source": source,
        "command": None,
        "argv": [],
        "config_path": config_path,
        "issue": None,
    }
    if isinstance(raw, (list, tuple)):
        if not raw or any(not isinstance(item, str) or not item.strip() for item in raw):
            result["issue"] = (
                f".keel/optimize.json agent_cmd 数组必须是非空字符串列表（来源：{source}）"
            )
            return result
        argv = [str(item) for item in raw]
        result["argv"] = argv
        result["command"] = shlex.join(argv)
        return result
    if not isinstance(raw, str):
        result["issue"] = f"agent_cmd 必须是字符串或字符串数组（来源：{source}）"
        return result
    text = raw.strip()
    if not text:
        result["issue"] = f"agent_cmd 为空（来源：{source}）"
        return result
    try:
        argv = shlex.split(text)
    except ValueError as exc:
        result["issue"] = f"agent_cmd 无法解析（来源：{source}）：{exc}"
        return result
    if not argv:
        result["issue"] = f"agent_cmd 为空（来源：{source}）"
        return result
    result["argv"] = argv
    result["command"] = text
    return result


def resolve_agent_cmd(
    explicit: str | None,
    workspace: str | Path,
) -> dict[str, Any]:
    """Resolve the external agent command.

    Priority: explicit ``--agent-cmd`` > environment ``KEEL_AGENT_CMD`` >
    project config ``.keel/optimize.json`` (``agent_cmd`` string or array).
    Never raises on malformed config; returns ``command=None`` + ``issue``.
    """
    ws = Path(workspace).resolve()
    if explicit is not None:
        result = _parse_agent_value(explicit, source="explicit")
        if result["command"] is None and result["issue"]:
            result["issue"] = f"invalid --agent-cmd：{result['issue']}"
        return result
    env_value = os.environ.get(AGENT_ENV)
    if env_value is not None and env_value.strip():
        return _parse_agent_value(env_value, source="env")
    cfg_path = ws / CONFIG_REL
    if not cfg_path.is_file():
        return {
            "source": "none",
            "command": None,
            "argv": [],
            "config_path": None,
            "issue": None,
        }
    cfg_text = str(cfg_path)
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "source": "none",
            "command": None,
            "argv": [],
            "config_path": cfg_text,
            "issue": f"无法读取 {CONFIG_REL}：{type(exc).__name__}: {exc}",
        }
    if not isinstance(loaded, dict):
        return {
            "source": "none",
            "command": None,
            "argv": [],
            "config_path": cfg_text,
            "issue": f"{CONFIG_REL} 必须是 JSON 对象",
        }
    raw = loaded.get("agent_cmd")
    if raw is None:
        return {
            "source": "none",
            "command": None,
            "argv": [],
            "config_path": cfg_text,
            "issue": None,
        }
    result = _parse_agent_value(raw, source="config", config_path=cfg_text)
    if result["command"] is None and result["issue"]:
        result["issue"] = f"{CONFIG_REL} 配置无效：{result['issue']}"
    return result


def _prompt_ready_next_step(script_rel: str, issue: str | None = None) -> str:
    prefix = f"下一步：{issue}；" if issue else "下一步："
    return (
        f"{prefix}配置编码 Agent 后重新运行——可执行 export KEEL_AGENT_CMD='<你的编码 Agent 命令>'，"
        f"或写入 .keel/optimize.json 的 agent_cmd（字符串或数组），"
        f"也可直接运行 keel optimize --agent-cmd \"<你的编码 Agent 命令>\" {script_rel}。"
    )


def _fill_next_step(report: dict[str, Any]) -> None:
    if isinstance(report.get("next_step"), str) and report["next_step"].strip():
        return
    script_rel = str(report.get("script") or "script.py")
    status = report.get("status")
    rollback = report.get("rollback") if isinstance(report.get("rollback"), Mapping) else None
    if status == "prompt_ready":
        report["next_step"] = _prompt_ready_next_step(script_rel)
    elif rollback and rollback.get("command"):
        report["next_step"] = (
            f"下一步：运行 keel run {script_rel} 验证加速效果；"
            f"如需回退执行：{rollback.get('command')}"
        )
    elif report.get("exit_code") == 0:
        report["next_step"] = f"下一步：运行 keel run {script_rel} 验证效果。"
    else:
        report["next_step"] = (
            f"下一步：查看 optimize.md 中的原因与建议后，修正脚本或 Agent 命令再重跑 "
            f"keel optimize {script_rel}。"
        )


@contextmanager
def _override_cache_dir(path: Path) -> Iterator[None]:
    old = os.environ.get("KEEL_CACHE_DIR")
    os.environ["KEEL_CACHE_DIR"] = str(path)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("KEEL_CACHE_DIR", None)
        else:
            os.environ["KEEL_CACHE_DIR"] = old


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _script_rel(workspace: Path, script_path: Path) -> str:
    try:
        return script_path.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return str(script_path).replace(os.sep, "/")


def _previous_best_summary(best: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(best, Mapping):
        return None
    benchmark = best.get("benchmark") if isinstance(best.get("benchmark"), Mapping) else {}
    return {
        "id": best.get("id"),
        "kind": best.get("kind"),
        "summary": best.get("summary"),
        "speedup": benchmark.get("speedup"),
        "cache_key": best.get("cache_key"),
    }


def _round_prompt(
    context: Mapping[str, Any],
    *,
    workspace: Path,
    skill: Path | None,
    round_no: int,
    rounds: int,
    best: Mapping[str, Any] | None,
    history: list[dict[str, Any]],
) -> str:
    from . import bytecode_ai

    if context:
        body = bytecode_ai.render_prompt(context, workspace=workspace, skill=skill)
    else:
        body = ""
    previous = _previous_best_summary(best)
    from .corelang.agent_gate import PROMPT_SUMMARY

    lines = [
        f"# Keel 多轮优化任务（第 {round_no} / {rounds} 轮）",
        "",
        "你正在通过 `keel optimize` 多轮优化同一个热点。请尽量给出比当前最佳更快的候选；",
        "所有候选仍必须遵守下面的候选包格式与安全白名单。",
        "",
        f"- 当前轮次：`{round_no}` / `{rounds}`",
        f"- 当前最佳：`{json.dumps(previous, ensure_ascii=False)}`",
        f"- 之前轮次摘要：`{json.dumps(history, ensure_ascii=False)}`" if history else "- 之前轮次摘要：`[]`",
        "",
        "逐轮环境变量：`KEEL_OPTIMIZE_CONTEXT`（本轮 context JSON）、"
        "`KEEL_OPTIMIZE_ROUND`（轮次）、`KEEL_OPTIMIZE_OUT`（候选包输出路径）、"
        "`KEEL_OPTIMIZE_PROMPT`（本提示词路径）。",
        "",
        "---",
        "",
        body,
        "",
        "---",
        "",
        PROMPT_SUMMARY,
        "",
    ]
    return "\n".join(lines)


def _base_report(
    *,
    script_rel: str,
    workspace: Path,
    rounds: int,
    agent_cmd: str | None,
    agent_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "created_at": utc_now_iso(),
        "status": "prompt_ready",
        "script": script_rel,
        "workspace": str(workspace),
        "agent_cmd": agent_cmd,
        "agent_config": dict(agent_config or {}),
        "next_step": None,
        "rounds_requested": int(rounds),
        "rounds_run": 0,
        "rounds": [],
        "adopted": [],
        "rejected": [],
        "best": None,
        "evidence": None,
        "rollback": None,
        "hotspot": None,
        "prompt": None,
        "plan": None,
        "reasons": [],
        "exit_code": 0,
    }


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Keel optimize 报告",
        "",
        f"- 脚本：`{report.get('script')}`",
        f"- 状态：`{report.get('status')}`",
        f"- 轮次：实际 {report.get('rounds_run')} / 请求 {report.get('rounds_requested')}",
    ]
    hotspot = report.get("hotspot") if isinstance(report.get("hotspot"), Mapping) else None
    if hotspot:
        lines.append(
            f"- 热点：`{hotspot.get('function')}`（{hotspot.get('file')}:{hotspot.get('line')}）"
        )
    if report.get("prompt"):
        lines.append(f"- 提示词：`{report.get('prompt')}`")
    best = report.get("best") if isinstance(report.get("best"), Mapping) else None
    if best:
        speed = (best.get("benchmark") or {}).get("speedup") if isinstance(best.get("benchmark"), Mapping) else None
        lines.append(
            f"- 最终最佳：`{best.get('id')}`（{best.get('kind')}）"
            + (f"，加速 `{speed}x`" if speed is not None else "")
        )
    if report.get("rollback"):
        rollback = report["rollback"] if isinstance(report["rollback"], Mapping) else {}
        if rollback.get("command"):
            lines.append(f"- 回滚：`{rollback.get('command')}`")
    if report.get("next_step"):
        lines.append(f"- {report.get('next_step')}")
    core1 = report.get("core1") if isinstance(report.get("core1"), Mapping) else None
    if core1:
        lines.append(f"- Core-1 迁移：`{core1.get('migrate_command')}`；校验：`{core1.get('check_command')}`")
    lines.append("")
    adopted = report.get("adopted") or []
    if adopted:
        lines += ["## 采纳记录", ""]
        for item in adopted:
            speed = (item.get("benchmark") or {}).get("speedup") if isinstance(item.get("benchmark"), Mapping) else None
            line = (
                f"- 第 {item.get('round')} 轮 `{item.get('id')}`（{item.get('kind')}）"
                f"：{item.get('status')}"
            )
            if speed is not None:
                line += f"，加速 `{speed}x`"
            if item.get("reason"):
                line += f" — {item.get('reason')}"
            lines.append(line)
        lines.append("")
    rejected = report.get("rejected") or []
    if rejected:
        lines += ["## 未采纳候选 / 原因", ""]
        for item in rejected:
            lines.append(
                f"- 第 {item.get('round')} 轮 `{item.get('id')}`：{item.get('reason')}"
            )
        lines.append("")
    rounds = report.get("rounds") or []
    if rounds:
        lines += ["## 轮次详情", ""]
        for round_item in rounds:
            lines.append(
                f"### 第 {round_item.get('round')} 轮 — {round_item.get('status')}"
            )
            if round_item.get("reason"):
                lines.append(f"- 原因：{round_item.get('reason')}")
            if round_item.get("audit"):
                lines.append(f"- 审计：`{round_item.get('audit')}`")
            for cand in round_item.get("candidates") or []:
                lines.append(
                    f"- `{cand.get('id')}`（{cand.get('kind')}）：{cand.get('status')}"
                    + (f" — {cand.get('reason')}" if cand.get("reason") else "")
                )
            lines.append("")
    if report.get("reasons"):
        lines += ["## 说明", ""]
        for reason in report["reasons"]:
            lines.append(f"- {reason}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _write_report(out_root: Path, report: dict[str, Any]) -> None:
    _fill_next_step(report)
    _write_json(out_root / "optimize.json", report)
    (out_root / "optimize.md").write_text(_render_markdown(report), encoding="utf-8")


def _plan_payload(
    *,
    script_rel: str,
    workspace: Path,
    rounds: int,
    context: Mapping[str, Any] | None,
    prompt_path: Path,
) -> dict[str, Any]:
    from . import bytecode_ai

    hotspot = bytecode_ai.hotspot_summary(context) if context else None
    steps = [
        "keel optimize 在隔离缓存里做一次 baseline build（不污染工作区缓存）",
        "把 trace + IR + arg_spec + benchmark 打包为 context JSON 和提示词",
        f"最多 {rounds} 轮调用外部 Agent；每轮候选走白名单 + 测试 + 差分/fuzz + 基准证据门禁",
        "只在 staging 缓存中比较；最终只把实测最快的候选安装到工作区缓存",
        "记录每轮候选、采纳/淘汰原因、证据与回滚命令到 optimize.json/optimize.md",
    ]
    return {
        "schema": PLAN_SCHEMA,
        "created_at": utc_now_iso(),
        "script": script_rel,
        "workspace": str(workspace),
        "rounds": rounds,
        "hotspot": hotspot,
        "prompt": str(prompt_path),
        "steps": steps,
        "agent_contract": {
            "schema": "keel.m6.ai.v1",
            "env": ["KEEL_OPTIMIZE_CONTEXT", "KEEL_OPTIMIZE_ROUND", "KEEL_OPTIMIZE_OUT", "KEEL_OPTIMIZE_PROMPT"],
        },
        "constraints": [
            "不修改工作区源码（source 候选只走既有 M4 证据/PR 流程）",
            "不修改已有测试文件",
            "C 候选只允许白名单头文件与调用，禁止危险系统调用/内联汇编",
            "只采纳通过差分/fuzz/基准且实测加速比严格优于当前最佳的候选",
        ],
    }


def _install_best_entry(
    snapshot: Path,
    *,
    real_cache_dir: Path,
    code_hash: str,
    function: str,
) -> tuple[Path, list[str]]:
    """Install a staged verified bytecode entry into the workspace cache.

    Also removes stale bytecode entries for the same script/function so a warm
    `keel run` deterministically picks the optimized kernel.
    """
    from . import cache

    meta_path = snapshot / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError(f"invalid staged metadata: {meta_path}")
    key = str(meta.get("key") or "")
    kernel_file = str(meta.get("kernel_file") or "")
    if not key or not kernel_file:
        raise ValueError(f"staged entry is missing key/kernel_file: {snapshot}")
    kernel_path = snapshot / kernel_file
    source_code = (snapshot / "kernel.c").read_text(encoding="utf-8")
    if not kernel_path.is_file():
        raise FileNotFoundError(f"staged kernel missing: {kernel_path}")

    real_cache_dir.mkdir(parents=True, exist_ok=True)
    installed = cache.store_entry(
        real_cache_dir, key=key, kernel_path=kernel_path, source_code=source_code, meta=meta
    )
    replaced: list[str] = []
    try:
        entries = list(real_cache_dir.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry == installed or not entry.is_dir() or entry.name.startswith("."):
            continue
        meta_path_other = entry / "meta.json"
        if not meta_path_other.is_file():
            continue
        try:
            other = json.loads(meta_path_other.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(other, dict):
            continue
        if (
            other.get("backend") == cache.BYTECODE_BACKEND
            and other.get("code_hash") == code_hash
            and other.get("function") == function
        ):
            shutil.rmtree(entry, ignore_errors=True)
            replaced.append(str(entry))
    return installed, replaced


def _parse_bundle_from_output(
    candidates_path: Path, stdout: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    if candidates_path.is_file():
        try:
            loaded = json.loads(candidates_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"外部 Agent 写出的候选包不是合法 JSON：{exc}"
        if isinstance(loaded, dict):
            return loaded, None
        return None, "外部 Agent 写出的候选包不是 JSON 对象"
    parsed = fixer._extract_proposal_from_stdout(stdout)
    if parsed is None:
        return None, "外部 Agent 没有产出候选包（未写 $KEEL_OPTIMIZE_OUT，stdout 里也没有 JSON）"
    try:
        _write_json(candidates_path, parsed)
    except OSError:
        pass
    return parsed, None


def _snapshot_entry(entry: Path, destination: Path) -> Path:
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(entry, destination)
    return destination


def _selected_summary(selected: Mapping[str, Any], *, round_no: int) -> dict[str, Any]:
    benchmark = selected.get("benchmark") if isinstance(selected.get("benchmark"), Mapping) else None
    return {
        "round": round_no,
        "id": selected.get("id"),
        "kind": selected.get("kind"),
        "summary": selected.get("summary"),
        "status": "adopted",
        "benchmark": benchmark,
        "speedup": benchmark.get("speedup") if benchmark else None,
        "cache_key": selected.get("cache_key"),
        "cache_path": selected.get("cache_path"),
        "evidence": selected.get("evidence"),
        "verdict": selected.get("verdict"),
        "reason": None,
    }


def run_optimize(
    script: str | Path,
    *,
    out_dir: str | Path,
    agent_cmd: str | None = None,
    rounds: int = DEFAULT_ROUNDS,
    tests: str | Path | None = None,
    auto: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    policy: Any = None,
) -> dict[str, Any]:
    """Run the one-command optimize flow and write optimize.json/optimize.md."""
    from . import bytecode_ai, optflow, runner

    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1 or rounds > MAX_ROUNDS:
        raise ValueError(f"--rounds must be an integer between 1 and {MAX_ROUNDS}")

    workspace = Path.cwd().resolve()
    script_path = Path(script)
    if not script_path.is_absolute():
        script_path = workspace / script_path
    script_path = script_path.resolve()
    if not script_path.is_file():
        raise FileNotFoundError(str(script))
    script_rel = _script_rel(workspace, script_path)

    agent_resolution = resolve_agent_cmd(agent_cmd, workspace)
    effective_agent_cmd = agent_resolution.get("command")
    agent_config = {
        "source": agent_resolution.get("source"),
        "command": effective_agent_cmd,
        "argv": list(agent_resolution.get("argv") or []),
        "config_path": agent_resolution.get("config_path"),
        "issue": agent_resolution.get("issue"),
    }

    out_root = Path(out_dir).resolve()
    opt_dir = out_root / "optimize"
    opt_dir.mkdir(parents=True, exist_ok=True)
    build_dir = opt_dir / "build"
    prompt_path = opt_dir / "prompt.md"
    plan_path = opt_dir / "plan.json"

    real_cache_dir = optflow.cache_dir_for(workspace)
    baseline_cache = Path(tempfile.mkdtemp(prefix="keel-opt-base-")).resolve()
    staging_dir = Path(tempfile.mkdtemp(prefix="keel-opt-stage-", dir=str(opt_dir))).resolve()
    snapshot_root = Path(tempfile.mkdtemp(prefix="keel-opt-best-")).resolve()

    report = _base_report(
        script_rel=script_rel,
        workspace=workspace,
        rounds=rounds,
        agent_cmd=effective_agent_cmd,
        agent_config=agent_config,
    )
    report["prompt"] = str(prompt_path)
    report["plan"] = str(plan_path)
    report["out_dir"] = str(out_root)
    from .corelang.agent_gate import optimize_guidance

    report["core1"] = optimize_guidance(script_rel)

    if agent_resolution.get("source") == "explicit" and agent_resolution.get("issue"):
        report["status"] = "rejected"
        report["exit_code"] = 1
        report["reasons"] = [str(agent_resolution["issue"])]
        _write_report(out_root, report)
        return report

    try:
        # 1) Baseline build in an isolated cache: fresh profile + trace + plan
        #    without writing anything into the workspace or its real cache.
        with _override_cache_dir(baseline_cache):
            result = runner.run_script(
                script_rel,
                policy=policy,
                out_dir=build_dir,
                force_profile=True,
                quiet=True,
            )
            record = result.record
            artifacts = record.get("artifacts") or []
            report_path = Path(artifacts[0]) if artifacts else build_dir / "report.md"
            if record.get("status") != "ok":
                report["status"] = "rejected"
                report["exit_code"] = 1
                report["reasons"] = [
                    f"baseline build failed with status {record.get('status')}"
                ]
                _write_report(out_root, report)
                return report
            try:
                context = bytecode_ai.prepare_context(
                    record,
                    script=script_path,
                    report_path=report_path,
                    workspace=workspace,
                )
            except Exception:
                context = None

        skill = fixer.find_skill(workspace)
        tests_rel = tests if tests is not None else fixer.default_tests(workspace, script_path)
        if context is None:
            # No bytecode hotspot (e.g. numpy numeric script): still emit a
            # prompt-only plan; agent proposals are handled through M5 fixer.
            report["hotspot"] = None
            from .corelang.agent_gate import PROMPT_SUMMARY

            fallback_prompt = fixer.render_prompt(
                record,
                script=script_rel,
                report_path=report_path,
                workspace=workspace,
            )
            fallback_prompt = fallback_prompt.rstrip() + "\n\n---\n\n" + PROMPT_SUMMARY + "\n"
            prompt_path.write_text(fallback_prompt, encoding="utf-8")
            _write_json(
                plan_path,
                _plan_payload(
                    script_rel=script_rel,
                    workspace=workspace,
                    rounds=rounds,
                    context=None,
                    prompt_path=prompt_path,
                ),
            )
            if not effective_agent_cmd:
                issue = agent_resolution.get("issue")
                report["status"] = "prompt_ready"
                report["exit_code"] = 0
                report["next_step"] = _prompt_ready_next_step(script_rel, issue)
                report["reasons"] = [
                    f"Agent 配置不可用或未配置：{issue}；提示词已生成，工作区与缓存未改动"
                    if issue
                    else "未配置外部 Agent（未提供 --agent-cmd，环境变量 KEEL_AGENT_CMD 与 .keel/optimize.json 的 agent_cmd 均未设置）；提示词已生成，工作区与缓存未改动"
                ]
                _write_report(out_root, report)
                return report
            report["status"] = "rejected"
            report["exit_code"] = 1
            report["reasons"] = [
                "no bytecode-JIT hotspot found; use `keel build <script> --fix` for the M5 source path"
            ]
            _write_report(out_root, report)
            return report

        report["hotspot"] = bytecode_ai.hotspot_summary(context)
        staging_context = dict(context)
        staging_context["cache_dir"] = str(staging_dir)

        initial_prompt = _round_prompt(
            staging_context,
            workspace=workspace,
            skill=skill,
            round_no=1,
            rounds=rounds,
            best=None,
            history=[],
        )
        prompt_path.write_text(initial_prompt, encoding="utf-8")
        _write_json(
            plan_path,
            _plan_payload(
                script_rel=script_rel,
                workspace=workspace,
                rounds=rounds,
                context=staging_context,
                prompt_path=prompt_path,
            ),
        )

        if not effective_agent_cmd:
            issue = agent_resolution.get("issue")
            report["status"] = "prompt_ready"
            report["exit_code"] = 0
            report["next_step"] = _prompt_ready_next_step(script_rel, issue)
            report["reasons"] = [
                f"Agent 配置不可用或未配置：{issue}；提示词已生成，工作区与缓存未改动"
                if issue
                else "未配置外部 Agent（未提供 --agent-cmd，环境变量 KEEL_AGENT_CMD 与 .keel/optimize.json 的 agent_cmd 均未设置）；提示词已生成，工作区与缓存未改动"
            ]
            _write_report(out_root, report)
            return report

        cmd_argv = list(agent_resolution.get("argv") or [])
        if not cmd_argv:
            report["status"] = "rejected"
            report["exit_code"] = 1
            report["reasons"] = ["invalid --agent-cmd (empty command)"]
            _write_report(out_root, report)
            return report

        best: dict[str, Any] | None = None
        best_speed: float | None = None
        best_snapshot: Path | None = None
        source_result: dict[str, Any] | None = None
        history: list[dict[str, Any]] = []

        for round_no in range(1, rounds + 1):
            report["rounds_run"] = round_no
            round_dir = opt_dir / f"round-{round_no}"
            round_dir.mkdir(parents=True, exist_ok=True)
            context_for_round = dict(staging_context)
            context_for_round["round"] = round_no
            context_for_round["rounds_requested"] = rounds
            context_for_round["previous_best"] = _previous_best_summary(best)
            context_for_round["previous_rounds"] = list(history)
            context_path = round_dir / "context.json"
            _write_json(context_path, context_for_round)
            round_prompt_path = round_dir / "prompt.md"
            round_prompt_path.write_text(
                _round_prompt(
                    staging_context,
                    workspace=workspace,
                    skill=skill,
                    round_no=round_no,
                    rounds=rounds,
                    best=best,
                    history=history,
                ),
                encoding="utf-8",
            )
            candidates_path = round_dir / "candidates.json"
            if candidates_path.exists():
                candidates_path.unlink()
            env = os.environ.copy()
            env.update(
                {
                    "KEEL_OPTIMIZE_CONTEXT": str(context_path),
                    "KEEL_OPTIMIZE_ROUND": str(round_no),
                    "KEEL_OPTIMIZE_OUT": str(candidates_path),
                    "KEEL_OPTIMIZE_PROMPT": str(round_prompt_path),
                    "KEEL_OPTIMIZE_REPORT": str(report_path),
                    "KEEL_OPTIMIZE_SKILL": str(skill) if skill else "",
                    "KEEL_OPTIMIZE_SCRIPT": str(script_path),
                    "KEEL_OPTIMIZE_WORKSPACE": str(workspace),
                }
            )
            returncode, stdout, stderr, run_error = fixer._run_command(
                effective_agent_cmd or "", workspace=workspace, env=env, timeout=timeout
            )
            round_record: dict[str, Any] = {
                "round": round_no,
                "status": "rejected",
                "reason": None,
                "reasons": [],
                "selected": None,
                "candidates": [],
                "evidence": None,
                "audit": str(round_dir / "audit.jsonl"),
                "context": str(context_path),
                "prompt": str(round_prompt_path),
                "candidates_file": str(candidates_path) if candidates_path.is_file() else None,
                "stdout": str(round_dir / "stdout.txt"),
                "stderr": str(round_dir / "stderr.txt"),
            }
            # Persist raw agent output for debugging/audit.
            try:
                (round_dir / "stdout.txt").write_text(stdout or "", encoding="utf-8")
                (round_dir / "stderr.txt").write_text(stderr or "", encoding="utf-8")
            except OSError:
                pass

            if run_error is not None or returncode != 0:
                if run_error is not None:
                    reason = run_error
                else:
                    tail = (stderr or stdout or "").strip().splitlines()[-3:]
                    detail = " | ".join(line.strip() for line in tail if line.strip())
                    reason = f"外部 Agent 命令失败（exit {returncode}）" + (
                        f"：{detail}" if detail else ""
                    )
                round_record["status"] = "agent_failed"
                round_record["reason"] = reason
                round_record["reasons"] = [reason]
                report["rounds"].append(round_record)
                report["rejected"].append(
                    {"round": round_no, "id": None, "kind": None, "status": "agent_failed", "reason": reason}
                )
                history.append(
                    {"round": round_no, "status": "agent_failed", "reason": reason}
                )
                if best is not None:
                    break
                continue

            bundle, bundle_error = _parse_bundle_from_output(candidates_path, stdout)
            if bundle is None:
                reason = str(bundle_error or "invalid candidate bundle")
                round_record["status"] = "rejected"
                round_record["reason"] = reason
                round_record["reasons"] = [reason]
                round_record["candidates_file"] = (
                    str(candidates_path) if candidates_path.is_file() else None
                )
                report["rounds"].append(round_record)
                report["rejected"].append(
                    {"round": round_no, "id": None, "kind": None, "status": "rejected", "reason": reason}
                )
                history.append({"round": round_no, "status": "rejected", "reason": reason})
                if best is not None:
                    break
                continue

            round_record["candidates_file"] = str(candidates_path)
            bundle_result = bytecode_ai.run_bundle(
                bundle,
                staging_context,
                agent_out=round_dir,
                auto=auto,
                tests=tests_rel,
            )
            raw_status = str(bundle_result.get("status") or "rejected")
            candidates = list(bundle_result.get("candidates") or [])
            round_record["candidates"] = candidates
            round_record["raw_status"] = raw_status

            selected = bundle_result.get("selected") if isinstance(bundle_result.get("selected"), Mapping) else None
            if raw_status in ("adopted", "merged", "fallback_pr", "pr_ready") and selected is not None:
                summary = _selected_summary(selected, round_no=round_no)
                kind = str(selected.get("kind") or "")
                speedup = summary.get("speedup")
                round_record["selected"] = {
                    "id": summary.get("id"),
                    "kind": summary.get("kind"),
                    "speedup": speedup,
                    "cache_key": summary.get("cache_key"),
                    "cache_path": summary.get("cache_path"),
                }
                round_record["evidence"] = summary.get("evidence")
                if kind == "ir-pass" or kind == "c-kernel":
                    if speedup is None:
                        reason = f"第 {round_no} 轮候选 {summary.get('id')} 缺少基准加速比"
                        round_record["status"] = "rejected"
                        round_record["reason"] = reason
                        round_record["reasons"] = [reason]
                        report["rejected"].append(
                            {"round": round_no, "id": summary.get("id"), "kind": kind, "status": "rejected", "reason": reason}
                        )
                        history.append({"round": round_no, "status": "rejected", "reason": reason})
                        if best is not None:
                            break
                        continue
                    if best is not None and best_speed is not None and float(speedup) <= best_speed:
                        reason = (
                            f"第 {round_no} 轮最优 {summary.get('id')} 加速 {float(speedup):.4f}x "
                            f"不优于当前最佳 {best.get('id')} {best_speed:.4f}x，停止并保留最佳"
                        )
                        round_record["status"] = "not_better"
                        round_record["reason"] = reason
                        round_record["reasons"] = [reason]
                        for cand in candidates:
                            if cand.get("id") == summary.get("id"):
                                cand["status"] = "not_better"
                                cand["reason"] = reason
                        report["rejected"].append(
                            {"round": round_no, "id": summary.get("id"), "kind": kind, "status": "not_better", "reason": reason}
                        )
                        report["rounds"].append(round_record)
                        history.append({"round": round_no, "status": "not_better", "reason": reason})
                        break
                    # Better than current best (or first adoption).
                    if best is not None:
                        for prior in report["adopted"]:
                            if prior.get("status") == "adopted" and prior.get("id") == best.get("id") and prior.get("round") != round_no:
                                prior["status"] = "superseded"
                                prior["reason"] = (
                                    f"被第 {round_no} 轮 {summary.get('id')} 取代："
                                    f"{float(speedup):.4f}x > {best_speed:.4f}x"
                                )
                    staging_entry = Path(str(selected.get("cache_path") or ""))
                    if not staging_entry.is_dir():
                        reason = f"第 {round_no} 轮候选缓存条目缺失：{staging_entry}"
                        round_record["status"] = "rejected"
                        round_record["reason"] = reason
                        round_record["reasons"] = [reason]
                        report["rejected"].append(
                            {"round": round_no, "id": summary.get("id"), "kind": kind, "status": "rejected", "reason": reason}
                        )
                        history.append({"round": round_no, "status": "rejected", "reason": reason})
                        if best is not None:
                            break
                        continue
                    best_snapshot = _snapshot_entry(
                        staging_entry, snapshot_root / f"round-{round_no}"
                    )
                    summary["status"] = "adopted"
                    summary["reason"] = None
                    summary["_snapshot"] = str(best_snapshot)
                    report["adopted"].append(summary)
                    best = summary
                    best_speed = float(speedup)
                    round_record["status"] = "adopted"
                    round_record["reason"] = None
                    report["rounds"].append(round_record)
                    history.append(
                        {
                            "round": round_no,
                            "status": "adopted",
                            "id": summary.get("id"),
                            "speedup": speedup,
                        }
                    )
                    continue
                # source candidate accepted by the M4 PR/auto pipeline
                summary["branch"] = bundle_result.get("branch")
                summary["merge_commit"] = bundle_result.get("merge_commit")
                summary["merged"] = bool(bundle_result.get("merged"))
                summary["pr"] = bundle_result.get("pr")
                summary["changed_files"] = list(bundle_result.get("changed_files") or [])
                summary["transform"] = bundle_result.get("transform")
                summary["source_status"] = raw_status
                report["adopted"].append(summary)
                best = summary
                source_result = dict(bundle_result)
                round_record["status"] = "adopted"
                round_record["reason"] = None
                round_record["evidence"] = bundle_result.get("evidence")
                report["rounds"].append(round_record)
                history.append(
                    {"round": round_no, "status": "adopted", "id": summary.get("id"), "kind": "source"}
                )
                break

            # Bundle rejected (all candidates failed schema/whitelist/evidence).
            reasons = [str(item) for item in (bundle_result.get("reasons") or [])]
            reason = reasons[0] if reasons else f"第 {round_no} 轮没有候选通过证据门禁"
            round_record["status"] = "rejected"
            round_record["reason"] = reason
            round_record["reasons"] = reasons or [reason]
            if candidates:
                for cand in candidates:
                    report["rejected"].append({"round": round_no, **dict(cand)})
            else:
                report["rejected"].append(
                    {"round": round_no, "id": None, "kind": None, "status": "rejected", "reason": reason}
                )
            report["rounds"].append(round_record)
            history.append({"round": round_no, "status": "rejected", "reason": reason})
            if best is not None:
                break
            # Without a best candidate yet, keep trying remaining rounds: the
            # next round's context includes this rejection reason.

        for round_item in report["rounds"]:
            try:
                _write_json(
                    opt_dir / f"round-{round_item.get('round')}" / "result.json",
                    round_item,
                )
            except OSError:
                pass

        if best is not None and source_result is None:
            snapshot = best_snapshot
            if snapshot is None and isinstance(best.get("_snapshot"), str):
                snapshot = Path(best["_snapshot"])
            if snapshot is None or not snapshot.is_dir():
                reason = "best candidate snapshot missing; cannot install cache entry"
                report["status"] = "rejected"
                report["exit_code"] = 1
                report["reasons"] = [reason]
                best["status"] = "rejected"
                best["reason"] = reason
                _write_report(out_root, report)
                return report
            try:
                installed, replaced = _install_best_entry(
                    snapshot,
                    real_cache_dir=real_cache_dir,
                    code_hash=str(context.get("code_hash") or ""),
                    function=str(context.get("function") or ""),
                )
            except Exception as exc:  # noqa: BLE001 - install failure rejects adoption
                reason = f"cache install failed: {type(exc).__name__}: {exc}"
                report["status"] = "rejected"
                report["exit_code"] = 1
                report["reasons"] = [reason]
                best["status"] = "rejected"
                best["reason"] = reason
                report["rejected"].append(
                    {"round": best.get("round"), "id": best.get("id"), "kind": best.get("kind"), "status": "rejected", "reason": reason}
                )
                _write_report(out_root, report)
                return report
            for item in report["adopted"]:
                if item.get("id") == best.get("id") and item.get("round") == best.get("round"):
                    item["cache_path"] = str(installed)
            best["cache_path"] = str(installed)
            best["replaced_entries"] = list(replaced)
            best.pop("_snapshot", None)
            report["status"] = "adopted"
            report["exit_code"] = 0
            report["best"] = best
            report["evidence"] = best.get("evidence")
            report["rollback"] = {
                "strategy": "delete adopted bytecode cache entry",
                "command": f"rm -rf {fixer.shlex.quote(str(installed))}",
                "cache_key": best.get("cache_key"),
                "cache_path": str(installed),
            }
            report["reasons"] = []
            _write_report(out_root, report)
            return report

        if best is not None and source_result is not None:
            report["status"] = str(source_result.get("status") or "adopted")
            report["exit_code"] = 0
            report["best"] = best
            report["evidence"] = source_result.get("evidence")
            report["rollback"] = source_result.get("rollback")
            report["summary"] = source_result.get("summary")
            report["transform"] = source_result.get("transform")
            report["changed_files"] = list(source_result.get("changed_files") or [])
            report["branch"] = source_result.get("branch")
            report["merge_commit"] = source_result.get("merge_commit")
            report["merged"] = bool(source_result.get("merged"))
            report["pr"] = source_result.get("pr")
            report["reasons"] = []
            _write_report(out_root, report)
            return report

        report["status"] = "rejected"
        report["exit_code"] = 1
        reasons: list[str] = []
        for item in report["rejected"]:
            text = str(item.get("reason") or item.get("status") or "rejected")
            if item.get("id"):
                reasons.append(f"{item.get('id')}: {text}")
            else:
                reasons.append(text)
        report["reasons"] = reasons or ["no candidate was adopted"]
        _write_report(out_root, report)
        return report
    finally:
        shutil.rmtree(baseline_cache, ignore_errors=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        shutil.rmtree(snapshot_root, ignore_errors=True)


def render_summary(report: Mapping[str, Any]) -> str:
    status = report.get("status")
    lines = [
        f"keel optimize — 状态 {status}（{report.get('script')}）",
        f"轮次：{report.get('rounds_run')} / {report.get('rounds_requested')}",
    ]
    best = report.get("best") if isinstance(report.get("best"), Mapping) else None
    if best:
        speed = (best.get("benchmark") or {}).get("speedup") if isinstance(best.get("benchmark"), Mapping) else None
        lines.append(
            f"最佳：{best.get('id')}（{best.get('kind')}）"
            + (f"，加速 {speed}x" if speed is not None else "")
        )
    if report.get("adopted"):
        lines.append(
            "采纳记录："
            + "；".join(
                f"第 {item.get('round')} 轮 {item.get('id')}（{item.get('status')}）"
                for item in report["adopted"]
            )
        )
    if report.get("rejected"):
        lines.append(f"未采纳候选：{len(report['rejected'])} 个（原因见报告）")
    if status == "prompt_ready":
        lines.append("未执行外部 Agent（未配置 Agent，工作区与缓存未改动）。")
        lines.append(f"提示词：{report.get('prompt')}")
        if report.get("next_step"):
            lines.append(str(report.get("next_step")))
    elif report.get("rollback") and isinstance(report["rollback"], Mapping):
        lines.append(f"回滚：{report['rollback'].get('command')}")
    if status != "prompt_ready" and report.get("next_step"):
        lines.append(str(report.get("next_step")))
    if report.get("reasons") and status != "prompt_ready":
        lines.append("原因：")
        for reason in report["reasons"]:
            lines.append(f"  - {reason}")
    out_dir = report.get("out_dir")
    if out_dir:
        lines.append(f"报告：{out_dir}/optimize.json")
    return "\n".join(lines)
