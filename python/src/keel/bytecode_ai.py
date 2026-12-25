"""M6-S9: AI bytecode optimization closed loop.

This module turns a bytecode-JIT hotspot's runtime evidence into a prompt for
an external coding agent, collects its `keel.m6.ai.v1` candidates, and routes
every candidate through whitelist + evidence gates before anything is adopted.

Candidate kinds:

- `ir-pass`: a subset/order of the whitelisted IR passes plus `vectorize` /
  `parallel` flags. The candidate IR is compiled, verified by differential and
  fuzz cases, and benchmarked in a sandboxed child.
- `c-kernel`: a complete C source implementing the `keel-bc-*` ABI. It first
  passes a static safety whitelist, then is compiled and verified like above.
- `source`: a normal `keel.m4.proposal.v1` source rewrite (changes to the entry
  script); it is delegated to `agent.run_agent` (isolated worktree -> evidence
  pipeline -> PR / auto-merge).

For multiple kernel candidates, all passing candidates are ranked by their
measured speedup and the fastest one is adopted into the bytecode cache. The
workspace is never modified for kernel adoption; only the cache entry and
audit/evidence artifacts are written.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping

from . import agent as agent_layer
from . import bytecode_passes
from .record import sha256_file, utc_now_iso

SCHEMA = "keel.m6.ai.v1"
PROPOSAL_SCHEMA = "keel.m4.proposal.v1"
KERNEL_KINDS = ("ir-pass", "c-kernel")
ALL_KINDS = ("ir-pass", "ir-rule", "c-kernel", "source")
MAX_C_SOURCE_CHARS = 1_000_000
_FUZZ_SEED_OFFSET = 101
_MIN_VERIFY_REPS = 7

_ALLOWED_C_HEADERS = {
    "stdint.h",
    "stdlib.h",
    "string.h",
    "math.h",
    "pthread.h",
    "sched.h",
    "unistd.h",
    "pthread/qos.h",
    "omp.h",
    "dlfcn.h",
    "Python.h",
}

_INCLUDE_RE = re.compile(r"^\s*#\s*include\s*([<\"])([^>\"]+)[>\"]")
_FORBIDDEN_C_CALLS = re.compile(
    r"\b("
    r"system|popen|execv|execve|execvp|execl|execlp|execle|"
    r"fork|vfork|posix_spawn|posix_spawnp|dlopen|dlsym|dlclose|"
    r"syscall|ptrace|socket|connect|bind|listen|accept|"
    r"fopen|freopen|open|openat|creat|remove|unlink|rename|"
    r"chmod|chown|mkdir|rmdir|setenv|putenv|"
    r"read|write|recv|send|raise|kill"
    r")\s*\("
)
_FORBIDDEN_C_TOKENS = re.compile(
    r"__asm__|\basm\s*\(|__attribute__\s*\(\s*\(\s*constructor|"
    r"\bPyRun_[A-Za-z0-9_]*|\bPyEval_[A-Za-z0-9_]*|"
    r"\bPyImport_[A-Za-z0-9_]*|\bPyObject_Call[A-Za-z0-9_]*|"
    r"\bPyObject_GetAttr[A-Za-z0-9_]*|\bPyObject_SetAttr[A-Za-z0-9_]*|"
    r"\bPySys_[A-Za-z0-9_]*|\bPyOS_[A-Za-z0-9_]*|"
    r"\bPy_Main\b|\bPy_BytesMain\b|\bPy_Initialize[A-Za-z0-9_]*|"
    r"\bPy_Finalize[A-Za-z0-9_]*|\bPyGILState_[A-Za-z0-9_]*"
)
_CALL_REQUIRED_ABI = re.compile(r"\bkeel_bc_abi\s*\(")
_CALL_REQUIRED_CALL = re.compile(r"\bkeel_bc_call\s*\(")


CANDIDATE_EXAMPLE = """{
  "schema": "keel.m6.ai.v1",
  "summary": "候选说明",
  "candidates": [
    {
      "id": "ir-1",
      "kind": "ir-pass",
      "summary": "启用全部 IR pass 并向量化/并行",
      "passes": ["copy_prop", "constant_fold", "strength_reduce", "licm", "hoist_guards", "dce"],
      "vectorize": true,
      "parallel": true
    },
    {
      "id": "c-1",
      "kind": "c-kernel",
      "summary": "手写 C 内核（可选）",
      "source": "#include <Python.h>\\n... const char* keel_bc_abi(void) ... int keel_bc_call(...) ..."
    },
    {
      "id": "src-1",
      "kind": "source",
      "summary": "源码改写（可选）",
      "transform": "local-annotation",
      "changes": [{"path": "examples/sum_list.py", "content": "<完整文件内容>"}]
    }
  ]
}"""


# ---------------------------------------------------------------------------
# Context gathering (trace + IR + benchmark for one hotspot)
# ---------------------------------------------------------------------------


def _find_trace_job(
    traces: Any, function: str | None, line: int | None
) -> dict[str, Any] | None:
    if not isinstance(traces, list):
        return None
    jobs = [
        job
        for job in traces
        if isinstance(job, dict) and isinstance(job.get("trace"), dict)
    ]
    for job in jobs:
        if job.get("function") != function:
            continue
        if line is None or int(job.get("line", -1)) == int(line):
            return job
    return None


def _read_cache_plan_context(
    cache_dir: Path,
    *,
    code_hash: str,
    function: str | None,
    line: int | None,
) -> dict[str, Any]:
    """Return trace/IR/arg_spec/benchmark from a cached verified plan, if any."""
    from . import optflow

    result: dict[str, Any] = {}
    try:
        hardware, platform_info = optflow.environment()
        plans = optflow.load_plans(
            cache_dir,
            code_hash=code_hash,
            hardware=hardware,
            platform=platform_info,
        )
    except Exception:
        return result
    for plan in plans:
        if plan.get("backend") != "bytecode-c":
            continue
        if function is not None and plan.get("function") != function:
            continue
        if line is not None and int(plan.get("line", -1)) != int(line):
            continue
        result["plan"] = plan
        if isinstance(plan.get("benchmark"), dict) and "benchmark" not in result:
            result["benchmark"] = plan["benchmark"]
        if isinstance(plan.get("arg_spec"), list) and "arg_spec" not in result:
            result["arg_spec"] = plan["arg_spec"]
        meta_path = Path(plan.get("cache_dir") or "") / "meta.json"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
        if isinstance(meta, dict):
            ai_ctx = meta.get("ai_context")
            if isinstance(ai_ctx, dict):
                if isinstance(ai_ctx.get("trace"), dict) and "trace" not in result:
                    result["trace"] = ai_ctx["trace"]
                if isinstance(ai_ctx.get("ir"), dict) and "ir" not in result:
                    result["ir"] = ai_ctx["ir"]
                if isinstance(ai_ctx.get("arg_spec"), list) and "arg_spec" not in result:
                    result["arg_spec"] = ai_ctx["arg_spec"]
            if "benchmark" not in result and isinstance(meta.get("benchmark"), dict):
                result["benchmark"] = meta["benchmark"]
            if isinstance(meta.get("arg_spec"), list) and "arg_spec" not in result:
                result["arg_spec"] = meta["arg_spec"]
        break
    return result


def _function_source(entry_abs: Path, function: str, line: int | None) -> str | None:
    try:
        source = entry_abs.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(entry_abs))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function
            and (line is None or node.lineno == int(line))
        ):
            return ast.get_source_segment(source, node)
    return None


def prepare_context(
    record: Mapping[str, Any],
    *,
    script: str | Path,
    report_path: str | Path,
    workspace: str | Path,
) -> dict[str, Any] | None:
    """Build the AI bytecode prompt context for a build record.

    Returns None when the build did not target the bytecode backend (e.g. a
    numpy numeric hotspot), so `keel build --fix` keeps the M5 source-rewrite
    prompt path unchanged for those cases.
    """
    from . import bytecode_ir, bytecode_opt, optflow
    from . import cache as cache_mod

    opt = record.get("optimization")
    if not isinstance(opt, Mapping):
        return None
    pattern = opt.get("pattern") if isinstance(opt.get("pattern"), Mapping) else {}
    backend = opt.get("backend")
    if backend != cache_mod.BYTECODE_BACKEND and pattern.get("kind") != "bytecode":
        return None

    ws = Path(workspace).resolve()
    script_path = Path(script)
    if not script_path.is_absolute():
        script_path = ws / script_path
    script_path = script_path.resolve()
    try:
        script_rel = script_path.relative_to(ws).as_posix()
    except ValueError:
        script_rel = str(script).replace(os.sep, "/")

    function = opt.get("function") if isinstance(opt.get("function"), str) else None
    line = opt.get("line") if isinstance(opt.get("line"), int) else None

    # 1) traces persisted by this build (cold runs)
    trace: dict[str, Any] | None = None
    arg_spec: list[dict[str, Any]] | None = None
    traces_path = Path(report_path).resolve().parent / "bytecode_traces.json"
    if traces_path.is_file():
        try:
            loaded = json.loads(traces_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        job = _find_trace_job(loaded, function, line)
        if isinstance(job, Mapping):
            if function is None and isinstance(job.get("function"), str):
                function = job["function"]
            if line is None and isinstance(job.get("line"), int):
                line = int(job["line"])
            if isinstance(job.get("trace"), dict):
                trace = job["trace"]
            if isinstance(job.get("arg_spec"), list):
                arg_spec = job["arg_spec"]

    if function is None:
        # No explicit hotspot: pick the first traced user function.
        if isinstance(loaded if traces_path.is_file() else None, list):
            job = _find_trace_job(loaded, None, None)
            if isinstance(job, Mapping):
                function = str(job.get("function"))
                line = int(job.get("line", 0)) if isinstance(job.get("line"), int) else None
                trace = job.get("trace") if isinstance(job.get("trace"), dict) else None
                arg_spec = job.get("arg_spec") if isinstance(job.get("arg_spec"), list) else None
    if function is None:
        return None

    code_hash = record.get("code_hash") or sha256_file(script_path)
    cache_dir = optflow.cache_dir_for(ws)
    hardware, platform_info = optflow.environment()

    # 2) cached plan metadata (warm builds, or cold after verification)
    cached = _read_cache_plan_context(
        cache_dir, code_hash=str(code_hash), function=function, line=line
    )
    if trace is None and isinstance(cached.get("trace"), dict):
        trace = cached["trace"]
    if arg_spec is None and isinstance(cached.get("arg_spec"), list):
        arg_spec = cached["arg_spec"]
    benchmark = opt.get("benchmark") if isinstance(opt.get("benchmark"), dict) else None
    if benchmark is None and isinstance(cached.get("benchmark"), dict):
        benchmark = cached["benchmark"]
    if not arg_spec and isinstance(pattern.get("arg_spec"), list):
        arg_spec = pattern["arg_spec"]

    # 3) build optimized IR for the prompt (and cache/pattern signature)
    ir: dict[str, Any] | None = cached.get("ir") if isinstance(cached.get("ir"), dict) else None
    ir_error: str | None = None
    code = None
    raw_ir = None
    if trace is not None:
        try:
            code = bytecode_opt._function_code(
                script_path, function, int(line) if line is not None else 0
            )
            raw_ir = bytecode_ir.build_ir(code, trace)
            default_ir = bytecode_passes.optimize_ir(raw_ir)
            if ir is None:
                ir = default_ir
            if arg_spec is None and isinstance(default_ir.get("arg_spec"), list):
                arg_spec = default_ir.get("arg_spec")
        except Exception as exc:  # noqa: BLE001 - prompt must still be produced
            ir_error = f"{type(exc).__name__}: {exc}"
            if code is None:
                try:
                    code = bytecode_opt._function_code(
                        script_path, function, int(line) if line is not None else 0
                    )
                except Exception:
                    code = None
    elif ir is None:
        ir_error = "no bytecode trace available for this hotspot"

    if ir is None:
        trace_signature = pattern.get("trace_signature") if isinstance(pattern.get("trace_signature"), str) else None
        if trace_signature is None and isinstance(arg_spec, list):
            trace_signature = hashlib.sha256(
                json.dumps(arg_spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
    else:
        trace_signature = bytecode_opt._ir_signature(ir)

    # Advice (Chinese category / reason / before-after rewrite hints) for
    # uncompilable hotspots is forwarded to the prompt so the agent can return
    # an executable source candidate instead of guessing.
    advice_entry: dict[str, Any] | None = None
    advice_payload = record.get("advice")
    if isinstance(advice_payload, Mapping):
        for item in advice_payload.get("not_accelerated") or []:
            if not isinstance(item, Mapping):
                continue
            if item.get("function") != function:
                continue
            if line is not None and item.get("line") not in (None, line):
                continue
            advice_entry = dict(item)
            break

    return {
        "schema": "keel.m6.ai.context.v1",
        "created_at": utc_now_iso(),
        "workspace": str(ws),
        "script_rel": script_rel,
        "entry_abs": str(script_path),
        "report_path": str(Path(report_path).resolve()),
        "run_id": record.get("run_id"),
        "code_hash": str(code_hash),
        "cache_dir": str(cache_dir),
        "hardware": hardware,
        "platform": platform_info,
        "function": function,
        "line": int(line) if line is not None else None,
        "source": _function_source(script_path, function, line),
        "trace": trace,
        "ir": ir,
        "ir_error": ir_error,
        "arg_spec": arg_spec or [],
        "benchmark": benchmark,
        "trace_signature": trace_signature,
        "advice": advice_entry,
        "optimization": {
            "status": opt.get("status"),
            "reason": opt.get("reason"),
            "backend": backend,
            "function": function,
            "line": line,
            "verification": opt.get("verification"),
        },
    }


def hotspot_summary(context: Mapping[str, Any]) -> dict[str, Any]:
    advice = context.get("advice") if isinstance(context.get("advice"), Mapping) else {}
    return {
        "function": context.get("function"),
        "line": context.get("line"),
        "file": context.get("script_rel"),
        "status": (context.get("optimization") or {}).get("status"),
        "reason": (context.get("optimization") or {}).get("reason"),
        "category": advice.get("category"),
        "benchmark": context.get("benchmark"),
    }


# ---------------------------------------------------------------------------
# Prompt rendering
# ---------------------------------------------------------------------------


def render_prompt(
    context: Mapping[str, Any],
    *,
    workspace: str | Path,
    skill: Path | None,
) -> str:
    """Render a Chinese prompt with source + trace + IR + benchmark data."""
    from .fixer import PROMPT_RULES

    opt = context.get("optimization") or {}
    benchmark = context.get("benchmark")
    trace = context.get("trace")
    ir = context.get("ir")
    source = context.get("source") or ""
    lines = [
        "# Keel AI 字节码优化任务",
        "",
        f"请优化 `{context.get('script_rel')}` 中函数 `{context.get('function')}` 的字节码 JIT 内核。",
        "Keel 已经把运行时 trace、类型化 IR 和基准数据打包在下面；",
        "你可以给出若干候选（IR pass 片段 / 新 C 内核 / 源码改写），Keel 会在沙箱里",
        "跑白名单门禁 + 差分/fuzz + 基准测试，多候选自动选最快，通过证据后才会采纳。",
        "",
        f"- 工作区：`{context.get('workspace')}`",
        f"- 入口脚本：`{context.get('script_rel')}`",
        f"- 目标函数：`{context.get('function')}`（line {context.get('line')}）",
        f"- 体检报告：`{context.get('report_path')}`",
        f"- 使用说明（SKILL）：`{skill}`" if skill else "- 使用说明（SKILL）：（未找到 skills/keel/SKILL.md）",
        f"- 上一次尝试：status=`{opt.get('status')}`"
        + (f"，reason=`{opt.get('reason')}`" if opt.get("reason") else ""),
        "",
    ]
    advice = context.get("advice") if isinstance(context.get("advice"), Mapping) else None
    if advice or opt.get("status") == "not_supported":
        advice = dict(advice or {})
        suggestion = (
            advice.get("suggestion") if isinstance(advice.get("suggestion"), Mapping) else {}
        )
        before_text = str(suggestion.get("before") or "")
        after_text = str(suggestion.get("after") or "")
        lines += [
            "## 不可编译原因与改写建议",
            "",
            f"- 类别：`{advice.get('category') or 'unsupported_bytecode'}`",
            f"- 原因：{advice.get('reason') or opt.get('reason') or '当前热点不满足字节码内核条件，未生成特化内核'}",
            f"- 建议：{suggestion.get('summary') or '把不支持的写法改写成可编译的标准循环/表达式。'}",
            "",
            "改前：",
            "",
            "```python",
            before_text.rstrip() if before_text else source.rstrip(),
            "```",
            "",
            "改后：",
            "",
            "```python",
            (
                after_text.rstrip()
                if after_text
                else "# 请根据上面的中文原因改写成受支持的写法，并给出完整入口脚本内容"
            ),
            "```",
            "",
            "如果热点当前不可编译，请优先给出 `source` 候选（完整文件内容），"
            "由 Keel 走测试保护 + 差分/fuzz + 基准证据管线验证。",
            "",
        ]
    lines += [
        "",
        "## 函数源码",
        "",
        "```python",
        source.rstrip(),
        "```",
        "",
        "## Trace 数据（运行时反馈）",
        "",
        "```json",
        json.dumps(trace, ensure_ascii=False, indent=2, sort_keys=True) if trace is not None else "null",
        "```",
        "",
        "## 观测参数（arg_spec）",
        "",
        "```json",
        json.dumps(
            {"arg_spec": context.get("arg_spec") or []},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        "```",
        "",
        "## IR（keel.m6.ir.v1，默认优化 pass 之后）",
        "",
        "```json",
        json.dumps(ir, ensure_ascii=False, indent=2, sort_keys=True) if ir is not None else "null",
        "```",
    ]
    if context.get("ir_error"):
        lines += ["", f"> IR 生成提示：`{context.get('ir_error')}`"]
    lines += [
        "",
        "## 基准数据（benchmark）",
        "",
        "```json",
        json.dumps(
            {
                "benchmark": benchmark,
                "verification": opt.get("verification"),
                "threshold": 1.2,
                "note": "没有 benchmark 时表示上一次编译/验证没通过，原因见“上一次尝试”",
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        "```",
        "",
        "## 可用的 IR pass 白名单",
        "",
        "- `" + "`、`".join(bytecode_passes.PASS_NAMES) + "`",
        "",
        "## 输出要求（必须严格遵守）",
        "",
        "只输出一个 JSON 对象，schema 为 `keel.m6.ai.v1`，写到 `$KEEL_FIX_OUT` 指向的文件，",
        "或直接打印到 stdout。格式示例：",
        "",
        "```json",
        CANDIDATE_EXAMPLE,
        "```",
        "",
        "`candidates` 数组（非空）里每个候选：",
        "",
        "- 公共字段：`id`（唯一字符串）、`kind`（`ir-pass` / `c-kernel` / `source`）、`summary`（一句话说明）",
        "- `ir-pass`：`passes`（上面白名单的子集；省略表示全部）、`vectorize`（布尔，默认 true）、`parallel`（布尔，默认 true）",
        "- `c-kernel`：`source`（完整 C 代码，必须定义 `keel_bc_abi` 和 `keel_bc_call`，实现 `keel-bc-v1` 或 `keel-bc-v2` ABI）；"
        "只允许白名单头文件（`Python.h`、`stdint.h`、`stdlib.h`、`string.h`、`math.h`、`pthread.h`、`sched.h`、`unistd.h`、`pthread/qos.h`、`omp.h`），"
        "禁止本地 `#include \"...\"`、危险调用（system/popen/exec/fork/dlopen/文件与网络 IO 等）和内联汇编",
        "- `source`：`transform`、`changes`（完整文件内容；禁止改已有测试文件；必须改入口脚本）；走 M4 证据管线（PR/自动合并）",
        "",
        "硬性约束：",
        "",
        "- 所有内核候选都会先通过白名单门禁，再跑现有测试 + 差分 + fuzz + 基准（阈值 1.2x）；",
        "  差分不一致、低于阈值、非法/不安全候选都会被拒绝并写明原因",
        "- 多个内核候选都会评估，自动采纳加速比最高的通过者；采纳只写入 Keel 字节码缓存，不改源代码",
        "- 不要自己修改工作区文件；由 Keel 在缓存/隔离 worktree 中落地",
        "",
        "## 环境变量",
        "",
        "- `KEEL_FIX_PROMPT`：本提示词文件路径",
        "- `KEEL_FIX_OUT`：候选 JSON 应写入的路径",
        "- `KEEL_FIX_REPORT`：体检报告路径",
        "- `KEEL_FIX_SKILL`：SKILL.md 路径（可能为空）",
        "- `KEEL_FIX_SCRIPT`：入口脚本路径",
        "- `KEEL_FIX_WORKSPACE`：工作区路径",
        "",
        "## 源码改写格式（如果给出 source 候选）",
        "",
        PROMPT_RULES.replace("{script_rel}", str(context.get("script_rel"))),
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Whitelist gates
# ---------------------------------------------------------------------------


def _ir_candidate_params(cand: Mapping[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    passes = cand.get("passes")
    if passes is not None:
        if not isinstance(passes, list) or any(not isinstance(p, str) for p in passes):
            return False, "IR pass whitelist rejected: passes must be a list of strings", {}
        unknown = [p for p in passes if p not in bytecode_passes.PASS_NAMES]
        if unknown:
            return (
                False,
                f"IR pass whitelist rejected: unknown IR pass {unknown[0]!r} "
                f"(allowed: {', '.join(bytecode_passes.PASS_NAMES)})",
                {},
            )
        normalized_passes: list[str] | None = []
        seen: set[str] = set()
        for name in passes:
            if name not in seen:
                normalized_passes.append(name)
                seen.add(name)
    else:
        normalized_passes = None
    flags: dict[str, bool] = {}
    for flag in ("vectorize", "parallel"):
        if flag in cand:
            value = cand[flag]
            if not isinstance(value, bool):
                return False, f"IR pass whitelist rejected: {flag} must be a boolean", {}
            flags[flag] = value
        else:
            flags[flag] = True
    return True, "ok", {"passes": normalized_passes, **flags}


def c_source_issue(source: Any) -> str | None:
    """Return a rejection reason for unsafe/invalid C candidate source."""
    if not isinstance(source, str) or not source.strip():
        return "c-kernel whitelist rejected: missing non-empty source"
    if "\x00" in source:
        return "c-kernel whitelist rejected: null byte in source"
    if len(source) > MAX_C_SOURCE_CHARS:
        return f"c-kernel whitelist rejected: source too large ({len(source)} chars)"
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        if re.match(r"^#\s*include\b", stripped):
            match = _INCLUDE_RE.match(line)
            if not match:
                return f"c-kernel whitelist rejected: malformed include line {stripped!r}"
            delimiter, header = match.group(1), match.group(2).strip()
            if delimiter == '"':
                return (
                    "c-kernel whitelist rejected: local include not allowed "
                    f"(#include \"{header}\")"
                )
            if header not in _ALLOWED_C_HEADERS:
                return (
                    "c-kernel whitelist rejected: include not in whitelist "
                    f"(<{header}>)"
                )
    if not _CALL_REQUIRED_ABI.search(source):
        return "c-kernel whitelist rejected: missing keel_bc_abi symbol"
    if not _CALL_REQUIRED_CALL.search(source):
        return "c-kernel whitelist rejected: missing keel_bc_call symbol"
    # The shared generated prelude uses one benign inline-assembly op for
    # CPU spin relaxation; allow exactly that pattern, reject any other asm.
    scanned = source.replace('__asm__ __volatile__("yield" ::: "memory")', "")
    # The generated BOL prelude's shared dict-watch hub resolves exactly these
    # two names via dlsym(RTLD_DEFAULT, ...); allow only that literal pattern
    # so candidate kernels cannot perform arbitrary symbol lookups.
    scanned = scanned.replace(
        'dlsym(RTLD_DEFAULT, "keel_hub_register_global")', ""
    ).replace('dlsym(RTLD_DEFAULT, "keel_hub_watch_global")', "")
    forbidden = _FORBIDDEN_C_CALLS.search(scanned)
    if forbidden:
        return (
            "c-kernel whitelist rejected: forbidden function call "
            f"{forbidden.group(1)!r}"
        )
    token = _FORBIDDEN_C_TOKENS.search(scanned)
    if token:
        return (
            "c-kernel whitelist rejected: forbidden construct "
            f"{token.group(0).strip()!r}"
        )
    return None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._")
    return cleaned or "candidate"


def _normalize_kind(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    if raw == "ir-rule":
        return "ir-pass"
    if raw in ("ir-pass", "c-kernel", "source"):
        return raw
    return None


# ---------------------------------------------------------------------------
# Evidence checks for bytecode kernel candidates
# ---------------------------------------------------------------------------


def _differential_check(verify: Mapping[str, Any]) -> dict[str, Any]:
    if verify.get("kind") == "verifier_error":
        return {
            "status": "error",
            "cases": 0,
            "mismatches": 0,
            "details": [],
            "detail": verify.get("reason") or "verifier error",
            "oracle": "python-vs-kernel",
        }
    cases = int(verify.get("cases") or 0)
    if not verify.get("outputs_equal"):
        return {
            "status": "fail",
            "cases": cases,
            "mismatches": 1,
            "details": [
                {
                    "suite": "bytecode",
                    "case": 1,
                    "reason": verify.get("reason") or "output differs",
                }
            ],
            "oracle": "python-vs-kernel",
        }
    if cases <= 0:
        return {
            "status": "error",
            "cases": 0,
            "mismatches": 0,
            "details": [],
            "detail": verify.get("reason") or "no verification cases ran",
            "oracle": "python-vs-kernel",
        }
    return {
        "status": "pass",
        "cases": cases,
        "mismatches": 0,
        "details": [],
        "oracle": "python-vs-kernel",
    }


def _fuzz_check(verify: Mapping[str, Any]) -> dict[str, Any]:
    diff = _differential_check(verify)
    return {
        "status": diff["status"],
        "cases": diff["cases"],
        "mismatches": diff["mismatches"],
        "crashes": 1 if verify.get("kind") == "verifier_error" else 0,
        "guard_cases": 0,
        "guard_rejections": 0,
        "guard_failures": 0,
        "details": diff["details"],
        "oracle": "python-vs-kernel(random-fuzz)",
    }


def _bench_check(
    verify: Mapping[str, Any], *, threshold: float, reps: int
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    bm = verify.get("benchmark")
    if not isinstance(bm, Mapping):
        status = (
            "error"
            if verify.get("kind") in ("verifier_error", "unsupported_input")
            else "fail"
        )
        reason = verify.get("reason") or "benchmark evidence missing"
        return (
            {
                "status": status,
                "speedup": None,
                "threshold": threshold,
                "accepted": False,
                "reps": reps,
                "same_machine": True,
                "baseline": None,
                "candidate": None,
                "detail": reason,
                "reason": reason,
            },
            None,
        )
    accepted = bool(bm.get("accepted") and verify.get("accepted"))
    speedup = bm.get("speedup")
    normalized = {
        "same_machine": bool(bm.get("same_machine", True)),
        "speedup": speedup,
        "threshold": bm.get("threshold", threshold),
        "accepted": accepted,
        "reps": int(bm.get("reps", reps)),
        "baseline_median_ms": bm.get("baseline_median_ms"),
        "kernel_median_ms": bm.get("kernel_median_ms"),
    }
    reason = None
    if not accepted:
        reason = verify.get("reason") or "speedup below threshold"
    check = {
        "status": "pass" if accepted else "fail",
        "speedup": speedup,
        "threshold": normalized["threshold"],
        "accepted": accepted,
        "reps": normalized["reps"],
        "same_machine": normalized["same_machine"],
        "baseline": normalized["baseline_median_ms"],
        "candidate": normalized["kernel_median_ms"],
        "detail": reason,
        "reason": reason,
    }
    return check, normalized


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _base_result(agent_out: Path, audit_path: Path) -> dict[str, Any]:
    return {
        "bytecode_mode": True,
        "mode": "bytecode",
        "status": "rejected",
        "reasons": [],
        "summary": None,
        "transform": None,
        "changed_files": [],
        "branch": None,
        "merge_commit": None,
        "merged": False,
        "pr": None,
        "evidence": None,
        "rollback": None,
        "selected": None,
        "candidates": [],
        "audit": str(audit_path),
        "exit_code": 1,
        "agent_out": str(agent_out),
    }


def _candidate_record(cid: str, kind: str | None, summary: str | None) -> dict[str, Any]:
    return {
        "id": cid,
        "kind": kind,
        "summary": summary,
        "status": "rejected",
        "stage": None,
        "reason": None,
        "verdict": None,
        "benchmark": None,
        "evidence": None,
        "whitelist": None,
        "cache_key": None,
        "cache_path": None,
    }


def _resolve_tests_dir(workspace: Path, script_path: Path, tests: str | Path | None) -> Path:
    if tests is None:
        return script_path.parent / "tests"
    raw = Path(tests)
    return raw if raw.is_absolute() else workspace / raw


def _convert_source_candidate(cand: Mapping[str, Any], default_summary: str | None) -> dict[str, Any]:
    nested = cand.get("proposal")
    proposal: dict[str, Any] = {}
    if isinstance(nested, Mapping):
        proposal.update(nested)
    for key in ("schema", "summary", "transform", "changes", "diagnosis", "evaluation"):
        if key in cand and not isinstance(nested, Mapping):
            proposal[key] = cand[key]
        elif key in cand and key not in proposal:
            proposal[key] = cand[key]
    proposal["schema"] = PROPOSAL_SCHEMA
    if not isinstance(proposal.get("summary"), str) or not proposal["summary"].strip():
        proposal["summary"] = default_summary or "AI bytecode source rewrite"
    if not isinstance(proposal.get("transform"), str) or not proposal["transform"].strip():
        proposal["transform"] = "bytecode-source-rewrite"
    return proposal


def _evaluate_kernel_candidate(
    cand: Mapping[str, Any],
    *,
    cid: str,
    kind: str,
    context: Mapping[str, Any],
    tests_result: Mapping[str, Any],
    workspace: Path,
    agent_out: Path,
    audit: Any,
    build_dirs: list[Path],
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Gate one kernel candidate; returns (record, artifacts, bundle)."""
    from . import _bc_verify, bytecode_codegen, bytecode_ir, bytecode_opt, evidence, optflow

    summary = cand.get("summary") if isinstance(cand.get("summary"), str) else None
    rec = _candidate_record(cid, kind, summary)
    audit.record(
        "candidate_received",
        candidate_id=cid,
        kind=kind,
        summary=summary or "",
    )

    # ---- whitelist gate ---------------------------------------------------
    if kind == "ir-pass":
        ok, reason, params = _ir_candidate_params(cand)
    else:
        source_issue = c_source_issue(cand.get("source"))
        ok = source_issue is None
        reason = "ok" if ok else str(source_issue)
        params = {}
    rec["whitelist"] = {"eligible": bool(ok), "kind": kind, "reason": reason}
    audit.record("whitelist_checked", candidate_id=cid, kind=kind, eligible=bool(ok), reason=reason)
    if not ok:
        rec["stage"] = "whitelist"
        rec["reason"] = reason
        audit.record("candidate_rejected", candidate_id=cid, kind=kind, stage="whitelist", reason=reason)
        return rec, None, None

    # ---- build / compile --------------------------------------------------
    build_dir = Path(tempfile.mkdtemp(prefix="keel-ai-bc-")).resolve()
    build_dirs.append(build_dir)
    compiled: dict[str, Any] = {}
    try:
        if kind == "ir-pass":
            trace = context.get("trace")
            if not isinstance(trace, Mapping):
                raise ValueError("IR candidate requires bytecode trace data; none available")
            try:
                code = bytecode_opt._function_code(
                    Path(str(context["entry_abs"])),
                    str(context["function"]),
                    int(context["line"]) if context.get("line") is not None else 0,
                )
                raw_ir = bytecode_ir.build_ir(code, dict(trace))
                passes = params.get("passes")
                opt_ir = bytecode_passes.optimize_ir(raw_ir, passes=passes)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"cannot build candidate IR: {type(exc).__name__}: {exc}") from exc
            signature = bytecode_opt._ir_signature(opt_ir)
            try:
                kernel_path = bytecode_codegen.compile_ir(
                    opt_ir,
                    build_dir,
                    optimize=False,
                    vectorize=bool(params.get("vectorize", True)),
                    parallel=bool(params.get("parallel", True)),
                )
            except bytecode_codegen.BCCompileError as exc:
                raise ValueError(f"native compilation failed: {exc}") from exc
            source_c = (build_dir / "bytecode_kernel.c").read_text(encoding="utf-8")
            compiled = {
                "passes": list(bytecode_passes.PASS_NAMES) if params.get("passes") is None else list(params["passes"]),
                "vectorize": bool(params.get("vectorize", True)),
                "parallel": bool(params.get("parallel", True)),
            }
            candidate_info_extra: dict[str, Any] = {"passes": compiled["passes"], "vectorize": compiled["vectorize"], "parallel": compiled["parallel"]}
        else:
            source_c = str(cand.get("source"))
            try:
                kernel_path = bytecode_codegen.compile_c_source(source_c, build_dir)
            except bytecode_codegen.BCCompileError as exc:
                raise ValueError(f"native compilation failed: {exc}") from exc
            signature = context.get("trace_signature")
            if not isinstance(signature, str) or not signature:
                signature = hashlib.sha256(source_c.encode("utf-8")).hexdigest()[:16]
            candidate_info_extra = {"c_source_sha": hashlib.sha256(source_c.encode("utf-8")).hexdigest()}
    except ValueError as exc:
        reason = str(exc)
        rec["stage"] = "compile"
        rec["reason"] = reason
        audit.record("candidate_rejected", candidate_id=cid, kind=kind, stage="compile", reason=reason)
        return rec, None, None

    arg_spec = context.get("arg_spec")
    if not isinstance(arg_spec, list) or not arg_spec:
        reason = "missing observed argument spec (arg_spec) for verification"
        rec["stage"] = "input"
        rec["reason"] = reason
        audit.record("candidate_rejected", candidate_id=cid, kind=kind, stage="input", reason=reason)
        return rec, None, None

    threshold = float(optflow.DEFAULT_THRESHOLD)
    reps = max(int(optflow.DEFAULT_REPS), _MIN_VERIFY_REPS)
    seed = int(optflow.DEFAULT_SEED)
    verify_base = {
        "script": str(context["entry_abs"]),
        "function": str(context["function"]),
        "line": int(context["line"]) if context.get("line") is not None else None,
        "kernel_path": str(kernel_path),
        "arg_spec": arg_spec,
        "threshold": threshold,
        "reps": reps,
        "seed": seed,
    }
    try:
        verify = _bc_verify.run_verification({**verify_base, "bench": True})
        fuzz_verify = _bc_verify.run_verification(
            {**verify_base, "bench": False, "seed": seed + _FUZZ_SEED_OFFSET}
        )
    except Exception as exc:  # noqa: BLE001
        verify = {
            "accepted": False,
            "kind": "verifier_error",
            "outputs_equal": False,
            "cases": 0,
            "reason": f"verifier failed: {type(exc).__name__}: {exc}",
            "benchmark": None,
            "fallback_cases": 0,
        }
        fuzz_verify = verify

    differential = _differential_check(verify)
    fuzz = _fuzz_check(fuzz_verify)
    bench, normalized_benchmark = _bench_check(verify, threshold=threshold, reps=reps)
    fallback = {
        "triggered": int(verify.get("fallback_cases") or 0),
        "reasons": {},
    }
    candidate_info = {
        "kind": "bytecode",
        "candidate_kind": kind,
        "candidate_id": cid,
        "function": str(context["function"]),
        "line": int(context["line"]) if context.get("line") is not None else None,
        "kernel_path": str(kernel_path),
        "kernel_sha": sha256_file(kernel_path),
        "source_sha": hashlib.sha256(source_c.encode("utf-8")).hexdigest(),
        **candidate_info_extra,
    }
    baseline_info = {
        "entry": str(context["script_rel"]),
        "code_hash": str(context["code_hash"]),
        "run_id": context.get("run_id"),
    }
    checks = {
        "tests": dict(tests_result),
        "differential": differential,
        "fuzz": fuzz,
        "bench": bench,
    }
    bundle = evidence.make_bundle(
        candidate=candidate_info,
        baseline=baseline_info,
        checks=checks,
        fallback=fallback,
    )
    evidence_dir = agent_out / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_name(cid)
    ev_json = evidence_dir / f"{safe}.json"
    ev_md = evidence_dir / f"{safe}.md"
    ev_json.write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    ev_md.write_text(evidence.render_markdown(bundle), encoding="utf-8")
    verdict = str(bundle.get("verdict") or "insufficient_evidence")
    audit.record(
        "evidence_built",
        candidate_id=cid,
        kind=kind,
        bundle_id=bundle.get("bundle_id"),
        verdict=verdict,
        reasons=list(bundle.get("reasons") or []),
        evidence_path=str(ev_json),
    )
    rec["verdict"] = verdict
    rec["benchmark"] = normalized_benchmark
    rec["cases"] = int(differential.get("cases") or 0)
    rec["evidence"] = {
        "bundle_id": bundle.get("bundle_id"),
        "verdict": verdict,
        "path": str(ev_json),
        "markdown_path": str(ev_md),
        "reasons": list(bundle.get("reasons") or []),
    }
    if verdict != "pass":
        reason = "; ".join(str(item) for item in (bundle.get("reasons") or [])) or (
            f"evidence verdict `{verdict}` is not pass"
        )
        rec["status"] = "rejected"
        rec["stage"] = "evidence"
        rec["reason"] = reason
        audit.record(
            "candidate_rejected",
            candidate_id=cid,
            kind=kind,
            stage="evidence",
            verdict=verdict,
            reason=reason,
        )
        return rec, None, bundle

    rec["status"] = "passed_evidence"
    rec["reason"] = None
    artifacts = {
        "kernel_path": kernel_path,
        "source_c": source_c,
        "signature": signature,
        "build_dir": build_dir,
        "kind": kind,
        "summary": summary,
        "candidate": candidate_info,
        "compiled": compiled,
    }
    return rec, artifacts, bundle


def _adopt_kernel(
    winner: Mapping[str, Any],
    artifacts: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> tuple[Path, str]:
    from . import bytecode_opt, cache

    entry, key = _adopt_kernel_inner(winner, artifacts, context, cache, bytecode_opt)
    return entry, key


def _adopt_kernel_inner(winner, artifacts, context, cache, bytecode_opt):
    key = bytecode_opt.make_plan_key(
        code_hash=str(context["code_hash"]),
        function=str(context["function"]),
        line=int(context["line"]) if context.get("line") is not None else 0,
        trace_signature=str(artifacts["signature"]),
        hardware=str(context["hardware"]),
        platform=context["platform"],
    )
    cases = int(winner.get("cases") or 0)
    meta = {
        "schema": cache.BYTECODE_SCHEMA,
        "backend": cache.BYTECODE_BACKEND,
        "status": "verified",
        "key": key,
        "code_hash": str(context["code_hash"]),
        "function": str(context["function"]),
        "line": int(context["line"]) if context.get("line") is not None else 0,
        "pattern": {
            "kind": "bytecode",
            "trace_signature": str(artifacts["signature"]),
            "arg_spec": context.get("arg_spec") or [],
        },
        "trace_signature": str(artifacts["signature"]),
        "arg_spec": context.get("arg_spec") or [],
        "hardware": str(context["hardware"]),
        "platform": context["platform"],
        "created_at": utc_now_iso(),
        "benchmark": winner.get("benchmark"),
        "verification": {
            "cases": cases,
            "outputs_equal": True,
            "kind": "verified",
            "reason": None,
        },
        "ai_candidate": {
            "id": winner.get("id"),
            "kind": winner.get("kind"),
            "summary": winner.get("summary"),
            "bundle_id": (winner.get("evidence") or {}).get("bundle_id"),
            "adopted_at": utc_now_iso(),
        },
        "ai_context": {
            "trace": context.get("trace"),
            "ir": context.get("ir"),
            "arg_spec": context.get("arg_spec") or [],
        },
    }
    entry = cache.store_entry(
        context["cache_dir"],
        key=key,
        kernel_path=artifacts["kernel_path"],
        source_code=str(artifacts["source_c"]),
        meta=meta,
    )
    return entry, key


def run_bundle(
    bundle: Any,
    context: Mapping[str, Any],
    *,
    agent_out: str | Path,
    auto: bool = False,
    tests: str | Path | None = None,
) -> dict[str, Any]:
    """Gate all candidates in a `keel.m6.ai.v1` bundle and adopt the winner."""
    from . import evidence

    workspace = Path(str(context["workspace"])).resolve()
    entry_abs = Path(str(context["entry_abs"])).resolve()
    script_rel = str(context["script_rel"])
    out_dir = Path(agent_out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    audit = agent_layer._AuditLog(out_dir)
    result = _base_result(out_dir, out_dir / "audit.jsonl")
    audit.record(
        "agent_started",
        mode="bytecode",
        script=script_rel,
        workspace=str(workspace),
        function=context.get("function"),
    )

    def finish(status: str, reasons: list[str]) -> dict[str, Any]:
        result["status"] = status
        result["reasons"] = list(reasons)
        result["exit_code"] = 0 if status in ("adopted", "pr_ready", "merged", "fallback_pr") else 1
        audit.record(
            "agent_finished",
            status=status,
            exit_code=result["exit_code"],
            reasons=list(reasons),
        )
        return result

    if not isinstance(bundle, Mapping):
        reason = "invalid bytecode candidate bundle: expected a JSON object"
        audit.record("candidate_rejected", candidate_id=None, stage="schema", reason=reason)
        return finish("rejected", [reason])
    if bundle.get("schema") != SCHEMA:
        reason = (
            f"invalid bytecode candidate bundle schema: {bundle.get('schema')!r} "
            f"(expected {SCHEMA!r})"
        )
        audit.record("candidate_rejected", candidate_id=None, stage="schema", reason=reason)
        return finish("rejected", [reason])
    raw_candidates = bundle.get("candidates")
    if not isinstance(raw_candidates, list) or not raw_candidates:
        reason = "bytecode candidate bundle must contain a non-empty `candidates` list"
        audit.record("candidate_rejected", candidate_id=None, stage="schema", reason=reason)
        return finish("rejected", [reason])

    tests_path = _resolve_tests_dir(workspace, entry_abs, tests)
    try:
        manifest = {
            "schema": evidence.TEST_MANIFEST_SCHEMA,
            "files": evidence.snapshot_tests(tests_path),
        }
        (out_dir / "test-manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tests_result = evidence.run_test_suite(
            workspace, tests_path, manifest=manifest, timeout=120.0
        )
    except Exception as exc:  # noqa: BLE001 - evidence must never crash the loop
        tests_result = {
            "status": "error",
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "total": 0,
            "runner": "unknown",
            "detail": f"test suite failed to run: {type(exc).__name__}: {exc}",
        }
    audit.record(
        "tests_evidence",
        status=tests_result.get("status"),
        passed=tests_result.get("passed", 0),
        failed=tests_result.get("failed", 0),
    )

    records: list[dict[str, Any]] = []
    artifacts_by_id: dict[str, dict[str, Any]] = {}
    bundles_by_id: dict[str, dict[str, Any]] = {}
    kernel_build_dirs: list[Path] = []
    seen_ids: set[str] = set()

    normalized: list[tuple[str, str | None, Mapping[str, Any]]] = []
    for index, raw in enumerate(raw_candidates, start=1):
        cid = (
            raw.get("id")
            if isinstance(raw, Mapping) and isinstance(raw.get("id"), str) and raw.get("id").strip()
            else f"cand-{index}"
        )
        cid = str(cid).strip()
        if cid in seen_ids:
            rec = _candidate_record(cid, None, None)
            rec["stage"] = "schema"
            rec["reason"] = f"duplicate candidate id: {cid}"
            records.append(rec)
            audit.record("candidate_received", candidate_id=cid, kind=None, summary="")
            audit.record("candidate_rejected", candidate_id=cid, stage="schema", reason=rec["reason"])
            continue
        seen_ids.add(cid)
        if not isinstance(raw, Mapping):
            rec = _candidate_record(cid, None, None)
            rec["stage"] = "schema"
            rec["reason"] = f"candidate #{index} must be an object"
            records.append(rec)
            audit.record("candidate_received", candidate_id=cid, kind=None, summary="")
            audit.record("candidate_rejected", candidate_id=cid, stage="schema", reason=rec["reason"])
            continue
        summary = raw.get("summary") if isinstance(raw.get("summary"), str) else None
        kind = _normalize_kind(raw.get("kind"))
        if kind is None:
            rec = _candidate_record(cid, raw.get("kind") if isinstance(raw.get("kind"), str) else None, summary)
            rec["stage"] = "schema"
            rec["reason"] = (
                f"unknown candidate kind {raw.get('kind')!r} "
                f"(allowed: {', '.join(ALL_KINDS)})"
            )
            records.append(rec)
            audit.record("candidate_received", candidate_id=cid, kind=raw.get("kind"), summary=summary or "")
            audit.record("candidate_rejected", candidate_id=cid, kind=raw.get("kind"), stage="schema", reason=rec["reason"])
            continue
        normalized.append((cid, kind, raw))

    kernel_items = [(cid, kind, raw) for cid, kind, raw in normalized if kind in KERNEL_KINDS]
    source_items = [(cid, kind, raw) for cid, kind, raw in normalized if kind == "source"]

    # ---- kernel candidates (IR pass / C kernel) ---------------------------
    try:
        for cid, kind, raw in kernel_items:
            rec, artifacts, bundle_obj = _evaluate_kernel_candidate(
                raw,
                cid=cid,
                kind=str(kind),
                context=context,
                tests_result=tests_result,
                workspace=workspace,
                agent_out=out_dir,
                audit=audit,
                build_dirs=kernel_build_dirs,
            )
            records.append(rec)
            if artifacts is not None:
                artifacts_by_id[cid] = artifacts
            if bundle_obj is not None:
                bundles_by_id[cid] = bundle_obj

        eligible = [
            rec
            for rec in records
            if rec.get("status") == "passed_evidence"
            and (rec.get("benchmark") or {}).get("speedup") is not None
        ]
        winner: dict[str, Any] | None = None
        if eligible:
            winner = max(
                eligible,
                key=lambda item: float((item.get("benchmark") or {}).get("speedup") or 0.0),
            )
            artifacts = artifacts_by_id.get(str(winner["id"]))
            assert artifacts is not None
            try:
                entry, key = _adopt_kernel(winner, artifacts, context=context)
            except Exception as exc:  # noqa: BLE001 - cache failure rejects adoption
                reason = f"cache adoption failed: {type(exc).__name__}: {exc}"
                winner["status"] = "rejected"
                winner["stage"] = "cache"
                winner["reason"] = reason
                audit.record("candidate_rejected", candidate_id=winner["id"], kind=winner["kind"], stage="cache", reason=reason)
                winner = None
                eligible = []
            else:
                winner["status"] = "adopted"
                winner["cache_key"] = key
                winner["cache_path"] = str(entry)
                winner_speed = float((winner.get("benchmark") or {}).get("speedup") or 0.0)
                audit.record(
                    "candidate_selected",
                    candidate_id=winner["id"],
                    kind=winner["kind"],
                    speedup=winner_speed,
                    cache_key=key,
                    cache_path=str(entry),
                    eligible_count=len(eligible),
                )
                for rec in eligible:
                    if rec is winner:
                        continue
                    speed = rec.get("benchmark", {}).get("speedup") if isinstance(rec.get("benchmark"), dict) else None
                    rec["status"] = "not_selected"
                    rec["reason"] = (
                        f"passed evidence but slower than {winner['id']}: "
                        f"{speed}x < {winner_speed}x"
                    )
                    audit.record(
                        "candidate_not_selected",
                        candidate_id=rec["id"],
                        kind=rec["kind"],
                        reason=rec["reason"],
                        speedup=speed,
                        winner=winner["id"],
                    )
                audit.record(
                    "candidate_adopted",
                    candidate_id=winner["id"],
                    kind=winner["kind"],
                    key=key,
                    cache_path=str(entry),
                    summary=winner.get("summary"),
                    benchmark=winner.get("benchmark"),
                    evidence=winner.get("evidence"),
                )
                winner_bundle = bundles_by_id.get(str(winner["id"]))
                if winner_bundle is not None:
                    (out_dir / "evidence.json").write_text(
                        json.dumps(winner_bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    (out_dir / "evidence.md").write_text(
                        evidence.render_markdown(winner_bundle), encoding="utf-8"
                    )
                result["selected"] = dict(winner)
                result["candidates"] = records
                result["evidence"] = winner.get("evidence")
                result["summary"] = winner.get("summary")
                result["transform"] = (
                    "bytecode-ir-pass" if winner.get("kind") == "ir-pass" else "bytecode-c-kernel"
                )
                result["rollback"] = {
                    "strategy": "delete adopted bytecode cache entry",
                    "command": f"rm -rf {shlex_quote(str(entry))}",
                    "cache_key": key,
                    "cache_path": str(entry),
                }
                # Rejected candidate reasons are still visible in `candidates`.
                return finish("adopted", [])
    finally:
        for directory in kernel_build_dirs:
            shutil.rmtree(directory, ignore_errors=True)

    # ---- source candidates (only when no kernel candidate won) -----------
    source_accepted: dict[str, Any] | None = None
    source_bundle_result: dict[str, Any] | None = None
    for cid, _kind, raw in source_items:
        rec = _candidate_record(cid, "source", raw.get("summary") if isinstance(raw.get("summary"), str) else None)
        audit.record("candidate_received", candidate_id=cid, kind="source", summary=rec.get("summary") or "")
        proposal = _convert_source_candidate(raw, rec.get("summary"))
        if not isinstance(proposal.get("evaluation"), Mapping) and isinstance(
            context.get("function"), str
        ):
            evaluation: dict[str, Any] = {"function": context.get("function")}
            if isinstance(context.get("line"), int):
                evaluation["line"] = context.get("line")
            arg_spec_ctx = context.get("arg_spec")
            if isinstance(arg_spec_ctx, list) and arg_spec_ctx:
                evaluation["arg_spec"] = arg_spec_ctx
            proposal["evaluation"] = evaluation
        try:
            normalized_proposal = agent_layer.validate_proposal(
                proposal,
                workspace=workspace,
                tests_dir=tests_path,
                entry=script_rel,
            )
        except agent_layer.ProposalRejected as exc:
            reason = str(exc)
            rec["stage"] = "validation"
            rec["reason"] = reason
            rec["whitelist"] = {"eligible": False, "kind": "source", "reason": reason}
            records.append(rec)
            audit.record("whitelist_checked", candidate_id=cid, kind="source", eligible=False, reason=reason)
            audit.record("candidate_rejected", candidate_id=cid, kind="source", stage="validation", reason=reason)
            continue
        whitelist = agent_layer._check_auto_whitelist(normalized_proposal, workspace, script_rel)
        rec["whitelist"] = whitelist
        audit.record(
            "whitelist_checked",
            candidate_id=cid,
            kind="source",
            eligible=bool(whitelist.get("eligible")),
            reason=whitelist.get("reason"),
        )
        nested_out = out_dir / f"source-{_safe_name(cid)}"
        agent_result = agent_layer.run_agent(
            script_rel,
            mode="auto" if auto else "pr",
            proposal=proposal,
            out=nested_out,
            tests=tests,
        )
        agent_status = str(agent_result.get("status") or "rejected")
        accepted = agent_status in ("pr_ready", "merged", "fallback_pr")
        rec["agent_status"] = agent_status
        rec["verdict"] = (agent_result.get("evidence") or {}).get("verdict")
        rec["evidence"] = agent_result.get("evidence")
        rec["branch"] = agent_result.get("branch")
        rec["merge_commit"] = agent_result.get("merge_commit")
        rec["pr"] = agent_result.get("pr")
        rec["changed_files"] = list(agent_result.get("changed_files") or [])
        rec["transform"] = agent_result.get("transform")
        rec["audit"] = str(nested_out / "audit.jsonl")
        if accepted:
            rec["status"] = "adopted"
            rec["reason"] = None
            audit.record(
                "candidate_adopted",
                candidate_id=cid,
                kind="source",
                agent_status=agent_status,
                branch=agent_result.get("branch"),
                merge_commit=agent_result.get("merge_commit"),
                summary=agent_result.get("summary"),
                evidence=agent_result.get("evidence"),
            )
            if source_accepted is None:
                source_accepted = rec
                source_bundle_result = agent_result
        else:
            reason = "; ".join(str(x) for x in (agent_result.get("reasons") or [])) or (
                f"agent status `{agent_status}`"
            )
            rec["status"] = "rejected"
            rec["stage"] = "evidence"
            rec["reason"] = reason
            audit.record("candidate_rejected", candidate_id=cid, kind="source", stage="evidence", reason=reason)
        records.append(rec)

    result["candidates"] = records
    if source_accepted is not None and source_bundle_result is not None:
        result["selected"] = dict(source_accepted)
        result["status"] = str(source_bundle_result.get("status"))
        result["mode"] = source_bundle_result.get("mode")
        result["reasons"] = list(source_bundle_result.get("reasons") or [])
        result["summary"] = source_bundle_result.get("summary")
        result["transform"] = source_bundle_result.get("transform")
        result["changed_files"] = list(source_bundle_result.get("changed_files") or [])
        result["branch"] = source_bundle_result.get("branch")
        result["merge_commit"] = source_bundle_result.get("merge_commit")
        result["merged"] = bool(
            source_bundle_result.get("merged") or source_bundle_result.get("merge_commit")
        )
        result["pr"] = source_bundle_result.get("pr")
        result["evidence"] = source_bundle_result.get("evidence")
        result["rollback"] = source_bundle_result.get("rollback")
        result["exit_code"] = 0
        audit.record(
            "candidate_selected",
            candidate_id=source_accepted["id"],
            kind="source",
            agent_status=result["status"],
        )
        return finish(str(result["status"]), list(result["reasons"]))

    # ---- nothing adopted --------------------------------------------------
    reasons: list[str] = []
    candidates = result.get("candidates") or []
    if not candidates:
        reasons = ["bytecode candidate bundle produced no candidates"]
        audit.record("candidate_rejected", candidate_id=None, stage="schema", reason=reasons[0])
    else:
        for rec in candidates:
            reason = str(rec.get("reason") or rec.get("status") or "rejected")
            if rec.get("id") is not None:
                reasons.append(f"{rec['id']}: {reason}")
            else:
                reasons.append(reason)
    return finish("rejected", reasons)


def shlex_quote(value: str) -> str:
    import shlex

    return shlex.quote(value)