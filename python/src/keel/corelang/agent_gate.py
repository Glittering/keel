"""Agent-facing Core-1 gate: prompt template, validation and prompt summary.

The LLM stays outside Keel's hot path.  An agent that wants to write Core-1
must emit Core-1 only; every candidate is checked statically first
(`keel core check` semantics: syntax + types + effects + IR build) before it is
allowed anywhere near compilation or merging.  Validation is pure: it never
writes the workspace or cache.
"""

from __future__ import annotations

from typing import Any

GATE_SCHEMA = "keel.m9.agent_gate.v1"

PROMPT_TEMPLATE = """\
# Core-1 生成任务

目标函数：`{function}`
只输出一个 Core-1 源文件（Python 语法子集），不要解释、不要 Markdown 代码围栏、
不要使用 Core-1 之外的语法或标准库。

## Core-1 规则摘要

- 顶层只允许 `def`、固定字段 record `class Point: x: int / y: int`、
  标签联合 enum `class Shape: class Circle: radius: float`；禁止 import、
  装饰器、默认参数、`*args`、嵌套函数/闭包、类方法、字符串、dict/set、异常。
- 类型必须显式标注：`int`、`float`、`bool`、`list[int]`/`list[float]`/`list[bool]`、
  record、enum、`Result[T, E]`、`Option[T]`。
- 支持 `if/elif/else`、`while`、`for i in range(...)`、`break/continue`、
  `return`、算术/比较/布尔表达式、字段读写 `p.x` / `p.x = v`、数组下标。
- enum/Result/Option 只能用 `match` 位置模式穷尽分支；`Ok/Err/Some/Nothing`
  必须有明确类型上下文。
- 只有 `main` 可调用 `print_int/print_float/print_bool`、`input_int/input_float`、`input_int_array/input_float_array`、`print_int_array/print_float_array`；
  `main` 零参数、返回标量。纯函数内禁止 I/O。

## 必须通过的校验

把候选保存为文件后必须先运行：

```sh
keel core check <候选文件>
```

只有 `keel core check` 返回 0（语法+语义全部通过）才允许进入编译/合并；
被拒绝时按中文诊断的 reason/hint 修改候选并重新检查，不得绕过。

## 示例骨架

```python
class Point:
    x: int
    y: int


def add_point(p: Point, bonus: int) -> int:
    return p.x + p.y + bonus


def main() -> int:
    p: Point = Point(3, 4)
    total: int = add_point(p, 5)
    print_int(total)
    return 0
```

旧 Python 纯计算函数可用 `keel core migrate <文件> --function <函数名> --out <目录>`
生成 Core-1 候选后再用 `keel core check` 校验。
"""

PROMPT_SUMMARY = """\
## Core-1 迁移建议（M9）

Core-1 是 Keel 的有限核心语言（record/enum、Result[T, E] 与 Option[T]、受限 match、
标量/数组循环、`main` 中的 print_int/print_float/print_bool、input_int/input_float、input_int_array/input_float_array 与 print_int_array/print_float_array 数值数组边界）；
通过 `keel core check <文件>` 的 Core-1 文件会直接编译为本机机器码，不再走 Python 热点路径。
- 校验命令：`keel core check <候选文件>`（语法+语义不通过不得进入编译/合并）。
- 迁移命令：`keel core migrate <文件> --function <热点函数> --out <目录>` 可把可证明的纯计算
  函数翻译成 Core-1 候选（默认不改源文件；`--apply` 保留提案校验、git 干净检查与备份/差异）。
- 迁移写法边界：只使用 Core-1 基本语法；动态 dict/set、字符串、闭包、异常、生成器、
  默认参数、属性方法调用等请改写为标量/数组/record 循环或显式 Result 错误值。
"""


def _diag_dict(diag: Any) -> dict[str, Any]:
    if isinstance(diag, dict):
        return {
            "code": str(diag.get("code") or ""),
            "line": int(diag.get("line") or 1),
            "col": int(diag.get("col") or 1),
            "reason": str(diag.get("reason") or ""),
            "hint": str(diag.get("hint") or ""),
        }
    return {
        "code": str(getattr(diag, "code", "")),
        "line": int(getattr(diag, "line", 1) or 1),
        "col": int(getattr(diag, "col", 1) or 1),
        "reason": str(getattr(diag, "reason", "")),
        "hint": str(getattr(diag, "hint", "")),
    }


def validate_agent_output(source: str, *, filename: str = "<agent>") -> dict[str, Any]:
    """Validate agent-produced Core-1 source without touching the workspace.

    Returns a structured gate result: ``ok`` means syntax + semantic checks pass,
    ``compilable`` additionally means the typed CFG IR builds.  Invalid output
    carries structured Chinese diagnostics (code/line/col/reason/hint).
    """

    from .ir_build import CoreCompileError, build_ir
    from .validate import check_source

    if not isinstance(source, str) or not source.strip():
        return {
            "schema": GATE_SCHEMA,
            "ok": False,
            "compilable": False,
            "ir_schema": None,
            "diagnostics": [
                {
                    "code": "core.syntax.empty",
                    "line": 1,
                    "col": 1,
                    "reason": "Agent 输出为空，无法作为 Core-1 源文件。",
                    "hint": "按提示词只输出一个完整 Core-1 文件，并用 keel core check 校验。",
                }
            ],
        }
    diagnostics = check_source(source, filename=filename)
    if diagnostics:
        return {
            "schema": GATE_SCHEMA,
            "ok": False,
            "compilable": False,
            "ir_schema": None,
            "diagnostics": [_diag_dict(d) for d in diagnostics],
        }
    try:
        module = build_ir(source, filename=filename)
    except CoreCompileError as exc:
        return {
            "schema": GATE_SCHEMA,
            "ok": False,
            "compilable": False,
            "ir_schema": None,
            "diagnostics": [_diag_dict(d) for d in exc.diagnostics],
        }
    except Exception as exc:  # pragma: no cover - defensive gate
        return {
            "schema": GATE_SCHEMA,
            "ok": False,
            "compilable": False,
            "ir_schema": None,
            "diagnostics": [
                {
                    "code": "core.ir.build_error",
                    "line": 1,
                    "col": 1,
                    "reason": f"Core-1 已通过静态检查，但构建 IR 失败：{exc}",
                    "hint": "简化写法后重试；若仍失败请把该样例反馈给 Keel 维护者。",
                }
            ],
        }
    schema = None
    try:
        schema = module.to_dict().get("schema")
    except Exception:
        schema = "keel.m9.coreir.v1"
    return {
        "schema": GATE_SCHEMA,
        "ok": True,
        "compilable": True,
        "ir_schema": schema or "keel.m9.coreir.v1",
        "diagnostics": [],
    }


def render_prompt(*, function: str | None = None, source: str | None = None) -> str:
    """Render the Core-1-only agent prompt template (source is context only)."""

    prompt = PROMPT_TEMPLATE.format(function=function or "<目标函数>")
    if source:
        prompt += "\n## 待迁移/优化函数（参考，仅供理解意图）\n\n```python\n" + source.rstrip() + "\n```\n"
    return prompt


def optimize_guidance(script_rel: str, function: str | None = None) -> dict[str, Any]:
    """Structured Core-1 migration guidance embedded in optimize reports."""

    func = function or "<热点函数>"
    return {
        "schema": "keel.m9.optimize_core1.v1",
        "check_command": f"keel core check <候选文件>（基于 {script_rel}）",
        "migrate_command": f"keel core migrate {script_rel} --function {func} --out .keel-core1",
        "summary": PROMPT_SUMMARY,
    }
