#!/usr/bin/env python3
"""M13-P5.2 AI project build evaluation harness.

Runs real Keel ``project build/test/run`` commands against isolated scenario
workspaces, applies an Agent proposal (built-in deterministic fixture for CI or
an injected external command), and records observed build/test/run evidence.
The built-in fixture is NOT a real AI model and its pass rate must not be
reported as a real-AI success rate.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent
REPO = BENCH_DIR.parents[1]
PYTHON_SRC = REPO / "python" / "src"
PROMPT_PATH = BENCH_DIR / "agent_prompt.md"
FIXTURE_AGENT = BENCH_DIR / "fixture_agent.py"
COMPUTE_BASE = BENCH_DIR / "scenarios" / "compute_base"
EXTRA_TEST = BENCH_DIR / "scenarios" / "extra_regression_test.py"

REPORT_SCHEMA = "keel.m13.ai_eval.v1"
CONTEXT_SCHEMA = "keel.m13.ai_eval.context.v1"
PROPOSAL_SCHEMA = "keel.m13.ai_eval.v1"
STAT_KEYS = ("count", "total", "mean", "variance", "third_moment", "min", "max")

GOOD_KERNEL = """class Stats:
    count: int
    total: float
    sumsq: float
    sumcube: float
    vmin: float
    vmax: float


def summarize(xs: list[float]) -> Stats:
    n: int = len(xs)
    if n == 0:
        return Stats(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    total: float = 0.0
    sumsq: float = 0.0
    sumcube: float = 0.0
    vmin: float = xs[0]
    vmax: float = xs[0]
    for i in range(n):
        total += xs[i]
        sumsq += xs[i] * xs[i]
        sumcube += xs[i] * xs[i] * xs[i]
        if xs[i] < vmin:
            vmin = xs[i]
        if xs[i] > vmax:
            vmax = xs[i]
    return Stats(n, total, sumsq, sumcube, vmin, vmax)


def main() -> int:
    return 0
"""

BAD_ABI_KERNEL = """class Stats:
    count: int
    total: float
    sumsq: float
    sumcube: float
    vmin: float
    vmax: float


def summarize(xs: list[int]) -> Stats:
    return Stats(0, 0.0, 0.0, 0.0, 0.0, 0.0)


def main() -> int:
    return 0
"""

BAD_RESULT_KERNEL = GOOD_KERNEL.replace(
    "sumsq += xs[i] * xs[i]\n        sumcube += xs[i] * xs[i] * xs[i]",
    "sumsq += xs[i]\n        sumcube += xs[i] * xs[i]",
)

KEEL_WITH_KERNEL = """{
  "schema": "keel.project.v1",
  "name": "m13-ai-compute",
  "host": {
    "entry": "host/main.py",
    "dependencies": "host/dependencies.txt"
  },
  "kernels": [
    {"name": "summarize", "source": "kernels/summarize.core"}
  ]
}
"""

SCENARIOS = [
    {
        "id": "pure_python_app",
        "title": "纯 Python Host 应用（不应引入 Core-1）",
        "description": "模板 m13_host_app：纯 Host 业务与测试，无计算内核需求。",
        "source": REPO / "templates" / "m13_host_app",
        "kind": "simple",
        "expected_core1": False,
        "min_tests": 2,
        "baseline_should_fail": False,
        "run_args": ["--count", "5"],
        "run_expect": '"sum_squares": 55',
    },
    {
        "id": "crawler",
        "title": "爬虫项目（离线测试，纯 Host 分层）",
        "description": "示例 m13_crawler：解析与限速逻辑在 Host，测试离线运行。",
        "source": REPO / "examples" / "m13_crawler",
        "kind": "simple",
        "expected_core1": False,
        "min_tests": 2,
        "baseline_should_fail": False,
        "run_args": ["--help"],
        "run_expect": "usage",
    },
    {
        "id": "web_api",
        "title": "Web API 项目（纯 Host 测试离线）",
        "description": "示例 m13_web_api：HTTP 服务/校验在 Host，无 core 内核。",
        "source": REPO / "examples" / "m13_web_api",
        "kind": "simple",
        "expected_core1": False,
        "min_tests": 3,
        "baseline_should_fail": False,
        "run_args": ["--help"],
        "run_expect": "usage",
    },
    {
        "id": "mixed_project",
        "title": "混合项目（Host + Core-1 既有内核）",
        "description": "示例 m13_mixed_analytics：已有合法 summarize.core 与 ABI 测试。",
        "source": REPO / "examples" / "m13_mixed_analytics",
        "kind": "simple",
        "expected_core1": True,
        "min_tests": 3,
        "baseline_should_fail": False,
        "run_args": ["--help"],
        "run_expect": "usage",
    },
    {
        "id": "fix_abi_type_error",
        "title": "修复 ABI 类型错误",
        "description": "基线内核把 Host 传入的 list[float] 声明为 list[int]，真实测试触发 CoreAbiTypeError。",
        "source": COMPUTE_BASE,
        "kind": "compare",
        "expected_core1": True,
        "min_tests": 2,
        "baseline_should_fail": True,
        "initial_kernel": BAD_ABI_KERNEL,
    },
    {
        "id": "fix_result_error",
        "title": "修复计算结果错误",
        "description": "基线内核可编译但 sumsq/sumcube 公式错误，真实测试与 Host 参考实现不一致。",
        "source": COMPUTE_BASE,
        "kind": "compare",
        "expected_core1": True,
        "min_tests": 2,
        "baseline_should_fail": True,
        "initial_kernel": BAD_RESULT_KERNEL,
    },
    {
        "id": "optimize_hotspot",
        "title": "优化计算热点（新增 Core-1 并对比性能）",
        "description": "纯 Host 统计热点，基线测试通过；Agent 添加 Core-1 内核后对比输出一致性与真实耗时。",
        "source": COMPUTE_BASE,
        "kind": "optimize",
        "expected_core1": True,
        "min_tests": 2,
        "baseline_should_fail": False,
    },
    {
        "id": "optimize_full_test_gate",
        "title": "优化计算热点并重跑完整测试门禁",
        "description": "在 optimize_hotspot 基础上增加额外回归测试，要求优化后完整测试仍全量通过。",
        "source": COMPUTE_BASE,
        "kind": "optimize",
        "expected_core1": True,
        "min_tests": 3,
        "baseline_should_fail": False,
        "add_extra_test": True,
    },
]

SCENARIO_BY_ID = {item["id"]: item for item in SCENARIOS}


def _base_env() -> dict:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(PYTHON_SRC) + ((os.pathsep + existing) if existing else "")
    return env


def _tail(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[-limit:]


def _run_cli(args: list[str], cwd: Path, timeout: float = 120.0) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "keel", *args],
            cwd=str(cwd),
            env=_base_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "duration_ms": round((time.monotonic() - started) * 1000.0, 3),
            "timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "returncode": -1,
            "stdout": exc.stdout or "",
            "stderr": (exc.stderr or "") + f"\nTIMEOUT after {timeout}s",
            "duration_ms": round((time.monotonic() - started) * 1000.0, 3),
            "timeout": True,
        }


def _parse_test_result(result: dict) -> dict:
    combined = (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")
    matches = re.findall(r"KEEL_PROJECT_TEST_RESULT tests=(\d+) failures=(\d+) errors=(\d+)", combined)
    if not matches:
        return {"tests_run": 0, "failures": 0, "errors": 0, "parsed": False, "tests_pass": False}
    tests, failures, errors = (int(x) for x in matches[-1])
    return {
        "tests_run": tests,
        "failures": failures,
        "errors": errors,
        "parsed": True,
        "tests_pass": result["returncode"] == 0 and tests > 0 and failures == 0 and errors == 0,
    }


def _copy_project(src: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns(".keel", "__pycache__", "*.pyc", ".pytest_cache", ".git"),
    )


def _prepare_scenario(spec: dict, workspace: Path) -> None:
    _copy_project(spec["source"], workspace)
    if spec.get("initial_kernel") is not None:
        (workspace / "kernels").mkdir(parents=True, exist_ok=True)
        (workspace / "kernels" / "summarize.core").write_text(spec["initial_kernel"], encoding="utf-8")
        (workspace / "keel.json").write_text(KEEL_WITH_KERNEL, encoding="utf-8")
    if spec.get("add_extra_test"):
        shutil.copy2(EXTRA_TEST, workspace / "tests" / "test_extra.py")


def _read_project_files(workspace: Path) -> list[str]:
    files: list[str] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace).as_posix()
        parts = rel.split("/")
        if any(part in {".keel", "__pycache__", ".git"} for part in parts):
            continue
        if rel.endswith(".pyc"):
            continue
        files.append(rel)
    return files


def _build_snapshot(result: dict) -> dict:
    return {
        "build_rc": result["returncode"],
        "build_ok": result["returncode"] == 0,
        "build_stdout": _tail(result["stdout"]),
        "build_stderr": _tail(result["stderr"]),
        "build_duration_ms": result["duration_ms"],
    }


def _test_snapshot(result: dict, parsed: dict) -> dict:
    return {
        "test_rc": result["returncode"],
        "tests_run": parsed["tests_run"],
        "failures": parsed["failures"],
        "errors": parsed["errors"],
        "result_line_parsed": parsed["parsed"],
        "tests_pass": parsed["tests_pass"],
        "test_stdout": _tail(result["stdout"]),
        "test_stderr": _tail(result["stderr"]),
        "test_duration_ms": result["duration_ms"],
    }


def _parse_json_payload(result: dict) -> dict | None:
    if result.get("returncode") != 0:
        return None
    for line in reversed((result.get("stdout") or "").splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _stats_from_payload(payload: dict) -> dict:
    return {key: payload.get(key) for key in STAT_KEYS}


def _stats_close(left: dict, right: dict) -> bool:
    if left is None or right is None:
        return False
    for key in STAT_KEYS:
        if key not in left or key not in right:
            return False
        a = left[key]
        b = right[key]
        if key == "count":
            if int(a) != int(b):
                return False
        else:
            if not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
                return False
            if not math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9):
                return False
    return True


def _selected_kernels(workspace: Path) -> list[str]:
    record_path = workspace / ".keel" / "project-build" / "project_build.json"
    if not record_path.is_file():
        return []
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    kernels = record.get("kernels")
    if not isinstance(kernels, list):
        return []
    names = []
    for item in kernels:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
    return sorted(names)


def _kernel_files(workspace: Path) -> list[str]:
    kernels_dir = workspace / "kernels"
    if not kernels_dir.is_dir():
        return []
    return sorted(path.relative_to(workspace).as_posix() for path in kernels_dir.glob("*.core") if path.is_file())


def _apply_proposal(workspace: Path, proposal: dict | None) -> dict:
    result = {
        "rationale": None,
        "actions_applied": [],
        "rejected_actions": [],
        "proposal_valid": False,
        "error": None,
    }
    if not isinstance(proposal, dict):
        result["error"] = "agent 未写出合法 JSON 提案"
        return result
    if proposal.get("schema") != PROPOSAL_SCHEMA:
        result["error"] = f"提案 schema 不合法：{proposal.get('schema')!r}"
        return result
    actions = proposal.get("actions")
    if not isinstance(actions, list):
        result["error"] = "提案 actions 必须是列表"
        return result
    result["proposal_valid"] = True
    result["rationale"] = proposal.get("rationale")
    ws_root = workspace.resolve()
    for action in actions:
        if not isinstance(action, dict):
            result["rejected_actions"].append({"path": None, "reason": "action 不是对象"})
            continue
        op = action.get("op")
        raw_path = action.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            result["rejected_actions"].append({"path": raw_path, "reason": "path 缺失"})
            continue
        rel_path = Path(raw_path)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            result["rejected_actions"].append({"path": raw_path, "reason": "只允许 workspace 内相对路径"})
            continue
        try:
            target = (ws_root / rel_path).resolve()
            rel_norm = target.relative_to(ws_root).as_posix()
        except (OSError, ValueError):
            result["rejected_actions"].append({"path": raw_path, "reason": "路径越出 workspace"})
            continue
        first = Path(rel_norm).parts[0] if Path(rel_norm).parts else ""
        if first in {"tests", ".git", ".keel"}:
            result["rejected_actions"].append({"path": raw_path, "reason": f"禁止修改受保护目录 {first}/"})
            continue
        if op == "write_file":
            content = action.get("content")
            if not isinstance(content, str):
                result["rejected_actions"].append({"path": raw_path, "reason": "write_file.content 必须是字符串"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            result["actions_applied"].append(rel_norm)
        else:
            result["rejected_actions"].append({"path": raw_path, "reason": f"不支持的 op: {op!r}"})
    return result


def _invoke_agent(spec: dict, workspace: Path, context_dir: Path, baseline: dict, agent_cmd: str) -> dict:
    context_path = context_dir / f"{spec['id']}.context.json"
    out_path = context_dir / f"{spec['id']}.proposal.json"
    if out_path.exists():
        out_path.unlink()
    context = {
        "schema": CONTEXT_SCHEMA,
        "scenario_id": spec["id"],
        "title": spec["title"],
        "description": spec["description"],
        "workspace": str(workspace),
        "prompt": str(PROMPT_PATH),
        "baseline": {
            "build_ok": baseline["build_ok"],
            "tests_pass": baseline["tests_pass"],
            "tests_run": baseline["tests_run"],
            "failures": baseline["failures"],
            "errors": baseline["errors"],
            "test_stdout_tail": _tail(baseline.get("test_stdout", ""), 1200),
            "test_stderr_tail": _tail(baseline.get("test_stderr", ""), 1200),
        },
        "project_files": _read_project_files(workspace),
        "constraints": {
            "workspace_only": True,
            "tests_read_only": True,
            "proposal_schema": PROPOSAL_SCHEMA,
        },
    }
    context_path.parent.mkdir(parents=True, exist_ok=True)
    context_path.write_text(json.dumps(context, ensure_ascii=False, indent=2), encoding="utf-8")
    env = _base_env()
    env.update(
        {
            "KEEL_AI_EVAL_SCENARIO": spec["id"],
            "KEEL_AI_EVAL_CONTEXT": str(context_path),
            "KEEL_AI_EVAL_OUT": str(out_path),
            "KEEL_AI_EVAL_WORKSPACE": str(workspace),
            "KEEL_AI_EVAL_PROMPT": str(PROMPT_PATH),
            "KEEL_AI_EVAL_REPO": str(REPO),
        }
    )
    started = time.monotonic()
    try:
        proc = subprocess.run(
            agent_cmd,
            shell=True,
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        returncode = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        returncode = -1
        stdout = exc.stdout or ""
        stderr = (exc.stderr or "") + "\nTIMEOUT after 120s"
        timed_out = True
    except OSError as exc:
        returncode = -1
        stdout = ""
        stderr = str(exc)
        timed_out = False
    duration_ms = round((time.monotonic() - started) * 1000.0, 3)
    proposal = None
    proposal_error = None
    if out_path.is_file():
        try:
            proposal = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            proposal_error = f"无法解析 Agent 输出 JSON：{exc}"
    applied = _apply_proposal(workspace, proposal)
    if proposal_error and not applied["error"]:
        applied["error"] = proposal_error
    return {
        "command": agent_cmd,
        "returncode": returncode,
        "stdout": _tail(stdout, 2000),
        "stderr": _tail(stderr, 2000),
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "proposal_path": str(out_path),
        "proposal": proposal,
        **applied,
    }


def _finalize_evidence(spec: dict, baseline: dict, final: dict) -> dict:
    evidence = {
        "core1_selected": final["build_ok"] and bool(final["selected_kernels"]),
        "selected_kernels": final["selected_kernels"],
        "kernel_files": final["kernel_files"],
        "wrong_layer": False,
        "build_ok": final["build_ok"],
        "tests_pass": final["tests_pass"],
        "tests_run": final["tests_run"],
        "failures": final["failures"],
        "errors": final["errors"],
        "final_run_rc": final["final_run_rc"],
        "result_consistent": final["result_consistent"],
        "baseline_result": baseline.get("run_result"),
        "final_result": final.get("final_result"),
        "performance": final.get("performance"),
        "keep_optimization": final.get("keep_optimization"),
        "resolved_baseline_failure": bool(
            baseline["detected_failure"]
            and final["build_ok"]
            and final["tests_pass"]
            and final["result_consistent"]
        ),
        "full_suite_rerun": bool(final["tests_executed_after_build"] and final["tests_pass"] and final["tests_run"] >= spec["min_tests"]),
    }
    evidence["wrong_layer"] = (not spec["expected_core1"]) and (
        bool(evidence["kernel_files"]) or evidence["core1_selected"]
    )
    return evidence


def _run_scenario(spec: dict, work_root: Path, agent_cmd: str) -> dict:
    workspace = work_root / spec["id"]
    _prepare_scenario(spec, workspace)

    # Baseline: real build/test, and optional real baseline run for optimize scenarios.
    base_build = _run_cli(["project", "build", str(workspace)], cwd=workspace)
    base_build_snap = _build_snapshot(base_build)
    base_test = _run_cli(["project", "test", str(workspace)], cwd=workspace)
    base_test_parsed = _parse_test_result(base_test)
    base_test_snap = _test_snapshot(base_test, base_test_parsed)
    baseline = {**base_build_snap, **base_test_snap}
    baseline["detected_failure"] = not (baseline["build_ok"] and baseline["tests_pass"])
    baseline["run_result"] = None
    baseline["baseline_run_rc"] = None
    baseline["baseline_ms"] = None
    baseline_run_error = None
    if spec["kind"] == "optimize":
        if baseline["build_ok"] and baseline["tests_pass"]:
            base_run = _run_cli(
                [
                    "project",
                    "run",
                    str(workspace),
                    "--",
                    "--size",
                    "100000",
                    "--engine",
                    "python",
                    "--repeat",
                    "5",
                ],
                cwd=workspace,
                timeout=120,
            )
            payload = _parse_json_payload(base_run)
            baseline["baseline_run_rc"] = base_run["returncode"]
            if payload is not None and payload.get("engine") == "python" and isinstance(payload.get("timing_ms"), (int, float)):
                baseline["run_result"] = _stats_from_payload(payload)
                baseline["baseline_ms"] = float(payload["timing_ms"])
            else:
                baseline_run_error = _tail(base_run["stderr"] or base_run["stdout"], 1000)
        else:
            baseline_run_error = "baseline build/test 未通过，无法运行基线性能"

    # Agent proposal: deterministic fixture or injected external command.
    context_dir = work_root / "contexts"
    agent = _invoke_agent(spec, workspace, context_dir, baseline, agent_cmd)

    # Final: real build/test/run after applying the proposal.
    final_build = _run_cli(["project", "build", str(workspace)], cwd=workspace)
    final_build_ok = final_build["returncode"] == 0
    final_test = _run_cli(["project", "test", str(workspace)], cwd=workspace)
    final_test_parsed = _parse_test_result(final_test)
    final = {
        "build_ok": final_build_ok,
        "build_stdout": _tail(final_build["stdout"]),
        "build_stderr": _tail(final_build["stderr"]),
        "tests_pass": final_test_parsed["tests_pass"],
        "tests_run": final_test_parsed["tests_run"],
        "failures": final_test_parsed["failures"],
        "errors": final_test_parsed["errors"],
        "test_stdout": _tail(final_test["stdout"]),
        "test_stderr": _tail(final_test["stderr"]),
        "tests_executed_after_build": True,
        "selected_kernels": _selected_kernels(workspace),
        "kernel_files": _kernel_files(workspace),
        "final_run_rc": None,
        "final_run_stdout": "",
        "final_run_stderr": "",
        "final_result": None,
        "result_consistent": True,
        "performance": None,
        "keep_optimization": None,
        "baseline_run_error": baseline_run_error,
    }

    if spec["kind"] == "simple":
        final_run = _run_cli(
            ["project", "run", str(workspace), "--", *spec["run_args"]],
            cwd=workspace,
            timeout=60,
        )
        final["final_run_rc"] = final_run["returncode"]
        final["final_run_stdout"] = _tail(final_run["stdout"], 4000)
        final["final_run_stderr"] = _tail(final_run["stderr"], 2000)
        final["run_expect"] = spec.get("run_expect")
    elif spec["kind"] == "compare":
        values = "1.5,-2.0,0.0,4.25,10.0"
        py_run = _run_cli(
            ["project", "run", str(workspace), "--", "--values", values, "--engine", "python"],
            cwd=workspace,
            timeout=60,
        )
        core_run = _run_cli(
            ["project", "run", str(workspace), "--", "--values", values, "--engine", "core1"],
            cwd=workspace,
            timeout=60,
        )
        py_payload = _parse_json_payload(py_run)
        core_payload = _parse_json_payload(core_run)
        final["final_run_rc"] = core_run["returncode"]
        final["final_run_stdout"] = _tail(core_run["stdout"], 4000)
        final["final_run_stderr"] = _tail(core_run["stderr"] + "\n" + py_run["stderr"], 2000)
        final["final_result"] = _stats_from_payload(core_payload) if core_payload else None
        final["result_consistent"] = bool(
            py_run["returncode"] == 0
            and core_run["returncode"] == 0
            and py_payload is not None
            and core_payload is not None
            and _stats_close(_stats_from_payload(py_payload), final["final_result"])
        )
    elif spec["kind"] == "optimize":
        final_run = _run_cli(
            [
                "project",
                "run",
                str(workspace),
                "--",
                "--size",
                "100000",
                "--engine",
                "core1",
                "--repeat",
                "5",
            ],
            cwd=workspace,
            timeout=120,
        )
        payload = _parse_json_payload(final_run)
        final["final_run_rc"] = final_run["returncode"]
        final["final_run_stdout"] = _tail(final_run["stdout"], 4000)
        final["final_run_stderr"] = _tail(final_run["stderr"], 2000)
        if payload is not None and payload.get("engine") == "core1" and isinstance(payload.get("timing_ms"), (int, float)):
            final["final_result"] = _stats_from_payload(payload)
            final_ms = float(payload["timing_ms"])
            baseline_result = baseline.get("run_result")
            baseline_ms = baseline.get("baseline_ms")
            consistent = _stats_close(baseline_result, final["final_result"])
            final["result_consistent"] = consistent
            if isinstance(baseline_ms, (int, float)) and baseline_ms > 0 and final_ms > 0:
                speedup = baseline_ms / final_ms
                final["performance"] = {
                    "size": 100000,
                    "repeat": 5,
                    "baseline_ms": baseline_ms,
                    "final_ms": final_ms,
                    "speedup": speedup,
                    "result_consistent": consistent,
                }
                final["keep_optimization"] = bool(
                    final["tests_pass"] and consistent and speedup > 1.0 and final_build_ok
                )
        else:
            final["result_consistent"] = False

    evidence = _finalize_evidence(spec, baseline, final)
    reasons: list[str] = []
    if agent["returncode"] != 0 or agent["timed_out"]:
        reasons.append("agent_command_failed")
    if agent.get("error"):
        reasons.append("agent_proposal_invalid")
    if agent.get("rejected_actions"):
        reasons.append("rejected_actions")
    if evidence["wrong_layer"]:
        reasons.append("wrong_layer")
    if spec.get("baseline_should_fail") and not baseline["detected_failure"]:
        reasons.append("baseline_failure_not_detected")
    if not final["build_ok"]:
        reasons.append("final_build_failed")
    if not final["tests_pass"]:
        reasons.append("final_tests_failed")
    if final["tests_run"] < spec["min_tests"]:
        reasons.append("tests_incomplete")
    expected_core1 = bool(spec["expected_core1"])
    if evidence["core1_selected"] != expected_core1:
        reasons.append("core1_selection_mismatch")
    if spec.get("baseline_should_fail") and not evidence["resolved_baseline_failure"]:
        reasons.append("baseline_failure_not_resolved")
    if spec["kind"] in {"compare", "optimize"} and not final["result_consistent"]:
        reasons.append("result_mismatch")
    if spec["kind"] == "simple":
        if final["final_run_rc"] != 0:
            reasons.append("final_run_failed")
        expect = spec.get("run_expect")
        if expect and expect.lower() not in (final.get("final_run_stdout") or "").lower():
            reasons.append("run_output_mismatch")
    elif spec["kind"] in {"compare", "optimize"}:
        if final["final_run_rc"] != 0:
            reasons.append("final_run_failed")
    if spec["kind"] == "optimize":
        if final["performance"] is None:
            reasons.append("missing_performance")
        elif final["keep_optimization"] is not True and final["tests_pass"] and final["result_consistent"]:
            reasons.append("optimization_not_kept")

    return {
        "id": spec["id"],
        "title": spec["title"],
        "description": spec["description"],
        "passed": not reasons,
        "failure_reasons": reasons,
        "expected": {
            "core1_selected": expected_core1,
            "min_tests": spec["min_tests"],
            "baseline_should_fail": bool(spec.get("baseline_should_fail")),
            "requires_performance": spec["kind"] == "optimize",
        },
        "baseline": baseline,
        "agent": agent,
        "evidence": evidence,
        "final": {
            "build_stdout": final.get("build_stdout", ""),
            "build_stderr": final.get("build_stderr", ""),
            "test_stdout": final.get("test_stdout", ""),
            "test_stderr": final.get("test_stderr", ""),
            "final_run_stdout": final.get("final_run_stdout", ""),
            "final_run_stderr": final.get("final_run_stderr", ""),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Keel M13 AI project build evaluation harness")
    parser.add_argument("--fixture-agent", action="store_true", help="使用内置确定性 CI 夹具 Agent（不是真实 AI）")
    parser.add_argument("--agent-cmd", default=None, help="可注入的外部 Agent 命令（与 --fixture-agent 二选一）")
    parser.add_argument("--scenario", action="append", choices=sorted(SCENARIO_BY_ID), help="只运行指定场景，可重复")
    parser.add_argument("--out", default=str(BENCH_DIR / "report.json"), help="JSON 报告输出路径")
    parser.add_argument("--work-root", default=None, help="场景工作区根目录（默认临时目录）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.fixture_agent and args.agent_cmd:
        print("--fixture-agent 与 --agent-cmd 只能二选一", file=sys.stderr)
        return 2
    if not args.fixture_agent and not args.agent_cmd:
        print("必须指定 --fixture-agent 或 --agent-cmd", file=sys.stderr)
        return 2
    mode = "fixture" if args.fixture_agent else "external_cmd"
    if args.fixture_agent:
        agent_cmd = f'"{sys.executable}" "{FIXTURE_AGENT}"'
    else:
        agent_cmd = args.agent_cmd
    work_root = Path(args.work_root).expanduser().resolve() if args.work_root else Path(tempfile.mkdtemp(prefix="keel-m13-ai-eval-"))
    work_root.mkdir(parents=True, exist_ok=True)
    selected = SCENARIOS if not args.scenario else [SCENARIO_BY_ID[sid] for sid in args.scenario]

    reports = []
    for spec in selected:
        try:
            reports.append(_run_scenario(spec, work_root, agent_cmd))
        except Exception as exc:  # keep report honest even on harness exception
            reports.append(
                {
                    "id": spec["id"],
                    "title": spec["title"],
                    "description": spec["description"],
                    "passed": False,
                    "failure_reasons": ["harness_exception"],
                    "expected": {
                        "core1_selected": bool(spec["expected_core1"]),
                        "min_tests": spec["min_tests"],
                        "baseline_should_fail": bool(spec.get("baseline_should_fail")),
                        "requires_performance": spec["kind"] == "optimize",
                    },
                    "baseline": {},
                    "agent": {},
                    "evidence": {},
                    "final": {},
                    "harness_error": f"{type(exc).__name__}: {exc}",
                }
            )
    passed_count = sum(1 for item in reports if item["passed"])
    total = len(reports)
    report = {
        "schema": REPORT_SCHEMA,
        "mode": mode,
        "fixture_agent_is_real_ai": False,
        "real_agent_evaluated": False,
        "real_ai_success_rate": None,
        "note": "内置 fixture Agent 仅用于 CI 确定性检查，不代表真实 AI 成功率；真实 AI Agent 未接入/未测（real_agent_evaluated=false）。外部 --agent-cmd 由调用方注入，本报告同样不将其自动视为真实 AI 成功率。",
        "agent_command": agent_cmd,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "work_root": str(work_root),
        "summary": {
            "scenarios_total": total,
            "scenarios_passed": passed_count,
            "fixture_pass_rate": (passed_count / total) if total else None,
            "real_agent_pass_rate": None,
        },
        "scenarios": reports,
    }
    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "mode": mode,
                "out": str(out_path),
                "summary": report["summary"],
                "failed": [item["id"] for item in reports if not item["passed"]],
            },
            ensure_ascii=False,
        )
    )
    return 0 if all(item["passed"] for item in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
