"""Deterministic migration prototype: old Python pure functions -> Core-1.

Only an AST-provable subset is translated (scalars, lists, loops over range,
conditionals/aggregation, pure recursion, fixed-field record construction and
field access).  Anything outside the subset is reported item-by-item in
Chinese; migration never claims success for unsupported code and never touches
the source file unless `--out` (new file) or explicit `--apply` (git-clean
proposal gate + backup/diff/atomic write) is requested.
"""

from __future__ import annotations

import ast
import copy
import difflib
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

MIGRATE_SCHEMA = "keel.m9.coremigrate.v1"

_ALLOWED_BUILTINS = {
    "range",
    "len",
    "abs",
    "int",
    "float",
    "bool",
    "Ok",
    "Err",
    "Some",
    "Nothing",
}
_IO_NAMES = {"print", "print_int", "print_float", "print_bool", "input_int", "input_float", "input_int_array", "input_float_array", "print_int_array", "print_float_array"}
_SCALARS = {"int", "float", "bool"}


def _loc(node: ast.AST) -> tuple[int, int]:
    return int(getattr(node, "lineno", 1) or 1), int(getattr(node, "col_offset", 0) or 0) + 1


def _item(node: ast.AST | None, kind: str, reason: str, hint: str) -> dict[str, Any]:
    line, col = _loc(node) if node is not None else (1, 1)
    return {
        "kind": kind,
        "line": line,
        "col": col,
        "reason": reason,
        "hint": hint,
    }


def _type_text(node: ast.AST | None) -> str:
    if node is None:
        return ""
    return ast.unparse(node).replace(" ", "")


def _is_dataclass_decorator(dec: ast.AST) -> bool:
    if isinstance(dec, ast.Name):
        return dec.id == "dataclass"
    if isinstance(dec, ast.Attribute) and isinstance(dec.value, ast.Name):
        return dec.value.id == "dataclasses" and dec.attr == "dataclass"
    return False


def _record_class_fields(node: ast.ClassDef) -> list[tuple[str, str]] | None:
    """Return [(field, type)] if node is a plain fixed-field record class."""

    if node.bases or node.keywords:
        return None
    decorators = getattr(node, "decorator_list", [])
    if any(not _is_dataclass_decorator(d) for d in decorators):
        return None
    fields: list[tuple[str, str]] = []
    stmts = list(node.body)
    if stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant) and isinstance(stmts[0].value.value, str):
        stmts = stmts[1:]
    for stmt in stmts:
        if not isinstance(stmt, ast.AnnAssign):
            return None
        if not isinstance(stmt.target, ast.Name) or stmt.value is not None:
            return None
        fields.append((stmt.target.id, _type_text(stmt.annotation)))
    if not fields:
        return None
    return fields


def _strip_docstring(fn: ast.FunctionDef) -> ast.FunctionDef:
    node = copy.deepcopy(fn)
    node.decorator_list = []
    if (
        node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    ):
        node.body = node.body[1:] or [ast.Pass()]
    return node


def _called_names(fn: ast.FunctionDef) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            names.add(node.func.id)
    return names


def _referenced_names(fn: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            # annotations are their own Name nodes; arg name itself is local
            pass
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
    return names


class _SubsetChecker(ast.NodeVisitor):
    def __init__(
        self,
        *,
        source_functions: set[str],
        record_classes: set[str],
        deps: set[str],
        has_import_issue: bool,
    ):
        self.source_functions = source_functions
        self.record_classes = record_classes
        self.deps = deps
        self.unsupported: list[dict[str, Any]] = []
        self._function_roots: set[int] = set()

    def check_function(self, fn: ast.FunctionDef) -> None:
        args = fn.args
        if fn.decorator_list:
            self.unsupported.append(
                _item(fn, "decorator", "不支持带装饰器的函数装饰器写法。", "去掉装饰器，只保留普通 def 函数。")
            )
        if args.defaults or any(d is not None for d in args.kw_defaults):
            self.unsupported.append(
                _item(fn, "default_args", "不支持默认参数（Core-1 调用必须按位置显式传参）。", "删除默认值，所有实参显式传入。")
            )
        if args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs:
            self.unsupported.append(
                _item(fn, "varargs", "不支持 *args/**kwargs/仅关键字/仅位置参数。", "改成普通固定参数列表。")
            )
        for name in ("posonlyargs", "args", "kwonlyargs"):
            for arg in getattr(args, name, []):
                if arg.annotation is None:
                    self.unsupported.append(
                        _item(fn, "missing_annotation", f"参数 `{arg.arg}` 缺少类型标注。", "为参数补显式类型（int/float/bool/list[...]/record）。")
                    )
        if fn.returns is None:
            self.unsupported.append(
                _item(fn, "missing_annotation", f"函数 `{fn.name}` 缺少返回类型标注。", "补 `-> int/float/bool` 等显式返回类型。")
            )
        if self._function_roots == set():
            self._function_roots.add(id(fn))
        body = fn.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        for stmt in body:
            self.visit(stmt)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if id(node) in self._function_roots:
            self.generic_visit(node)
            return
        self.unsupported.append(
            _item(node, "nested_function", "不支持嵌套函数/闭包定义。", "把嵌套函数提升为顶层纯函数，并通过参数传值。")
        )

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.unsupported.append(
            _item(node, "lambda", "不支持 lambda 匿名函数。", "改写为顶层纯函数。")
        )

    def visit_Dict(self, node: ast.Dict) -> None:
        self.unsupported.append(
            _item(node, "dict", "不支持动态 dict 字面量。", "用固定字段 record 或标量/数组重写。")
        )

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self.unsupported.append(
            _item(node, "dict", "不支持 dict 推导式。", "用 range 循环与标量/数组重写。")
        )

    def visit_Set(self, node: ast.Set) -> None:
        self.unsupported.append(
            _item(node, "set", "不支持动态 set 字面量。", "用 bool 数组或计数变量重写。")
        )

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self.unsupported.append(
            _item(node, "set", "不支持 set 推导式。", "用 range 循环与标量/数组重写。")
        )

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self.unsupported.append(
            _item(node, "comprehension", "不支持列表推导式。", "改写为 for i in range(...) 循环并显式填充/累加。")
        )

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self.unsupported.append(
            _item(node, "generator", "不支持生成器表达式。", "改写为普通循环与 list[...]。")
        )

    def visit_Yield(self, node: ast.Yield) -> None:
        self.unsupported.append(
            _item(node, "generator", "不支持生成器 yield。", "改写为返回标量/数组结果的普通函数。")
        )

    visit_YieldFrom = visit_Yield

    def visit_Try(self, node: ast.Try) -> None:
        self.unsupported.append(
            _item(node, "try", "不支持异常处理 try/except/finally。", "Core-1 用显式 Result/Option 或标量返回值表达错误。")
        )

    def visit_With(self, node: ast.With) -> None:
        self.unsupported.append(
            _item(node, "with", "不支持 with 上下文管理。", "移除资源上下文，只做纯计算。")
        )

    def visit_Raise(self, node: ast.Raise) -> None:
        self.unsupported.append(
            _item(node, "raise", "不支持 raise 抛出异常。", "改用显式错误返回值（Result）。")
        )

    def visit_Assert(self, node: ast.Assert) -> None:
        self.unsupported.append(
            _item(node, "assert", "不支持 assert 断言。", "改为 if 条件分支返回显式错误值。")
        )

    def visit_Import(self, node: ast.Import) -> None:
        self.unsupported.append(
            _item(node, "import", "不支持 import 导入模块。", "移除 import，只使用 Core-1 内置语法。")
        )

    visit_ImportFrom = visit_Import

    def visit_Global(self, node: ast.Global) -> None:
        self.unsupported.append(
            _item(node, "global", "不支持 global/nonlocal 全局状态。", "全部通过参数和返回值传递。")
        )

    visit_Nonlocal = visit_Global

    def visit_Delete(self, node: ast.Delete) -> None:
        self.unsupported.append(
            _item(node, "delete", "不支持 del 删除语句。", "用新的局部变量或分支重写。")
        )

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.unsupported.append(
            _item(node, "walrus", "不支持 := 海象表达式。", "拆成普通赋值语句。")
        )

    def visit_Starred(self, node: ast.Starred) -> None:
        self.unsupported.append(
            _item(node, "starred", "不支持 * 解包/展开。", "逐个显式传入或索引访问。")
        )

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self.unsupported.append(
            _item(node, "string", "不支持 f-string/字符串拼接。", "Core-1 v0 不支持字符串，改用数值计算。")
        )

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if isinstance(value, (str, bytes)):
            self.unsupported.append(
                _item(node, "string", "不支持字符串/字节字面量。", "Core-1 v0 只支持数值与布尔值。")
            )
        elif value is None:
            self.unsupported.append(
                _item(node, "none", "不支持 None 值。", "用显式 Result/Option 或标量哨兵值。")
            )
        elif isinstance(value, complex):
            self.unsupported.append(
                _item(node, "complex", "不支持复数。", "改用 int/float。")
            )

    def visit_For(self, node: ast.For) -> None:
        if not (isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Name) and node.iter.func.id == "range"):
            self.unsupported.append(
                _item(node, "for_non_range", "for 循环只支持遍历 range(...)。", "改为 for i in range(len(xs)): 并用 xs[i] 访问。")
            )
        if not isinstance(node.target, ast.Name):
            self.unsupported.append(
                _item(node, "for_target", "for 循环变量必须是单个普通变量名。", "改为 for i in range(...):。")
            )
        if node.orelse:
            self.unsupported.append(
                _item(node, "for_else", "不支持 for-else。", "改写为普通循环加标志变量。")
            )
        self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        if node.orelse:
            self.unsupported.append(
                _item(node, "while_else", "不支持 while-else。", "改写为普通 while 加退出判断。")
            )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        root = node
        while isinstance(root, ast.Attribute):
            if root is not node:
                pass
            root = root.value
        if not isinstance(root, ast.Name):
            self.unsupported.append(
                _item(node, "attribute", "不支持非变量根的属性链访问。", "只保留 record 字段访问 p.x 或 Variant 模式匹配。")
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if node.keywords:
            self.unsupported.append(
                _item(node, "keyword_call", "不支持关键字参数调用。", "改为按位置传参。")
            )
        if isinstance(node.func, ast.Attribute):
            self.unsupported.append(
                _item(node, "method_call", "不支持属性/方法调用（如 xs.append(...)）。", "改用显式循环、下标赋值或纯函数调用。")
            )
        elif isinstance(node.func, ast.Name):
            name = node.func.id
            if name in _IO_NAMES:
                self.unsupported.append(
                    _item(node, "io_call", f"纯计算函数内不支持 I/O 调用 `{name}`。", "把输入输出留在 main，函数只做纯计算返回结果。")
                )
            elif name not in _ALLOWED_BUILTINS and name not in self.record_classes:
                if name not in self.source_functions:
                    self.unsupported.append(
                        _item(node, "unknown_call", f"调用了不在迁移范围内的函数 `{name}`。", "只调用已标注类型的源文件函数或 Core-1 内置函数。")
                    )
        else:
            self.unsupported.append(
                _item(node, "call", "不支持动态函数调用表达式。", "改为普通函数名调用。")
            )
        self.generic_visit(node)


def _sample_value(type_str: str, record_fields: dict[str, list[tuple[str, str]]], index: int = 0, depth: int = 0) -> str | None:
    t = type_str.replace(" ", "")
    if t == "int":
        return str(2 + index)
    if t == "float":
        return "1.5" if index == 0 else "2.5"
    if t == "bool":
        return "True"
    if t == "list[int]":
        return "[1, 2, 3, 4]"
    if t == "list[float]":
        return "[1.5, 2.5, 3.5]"
    if t == "list[bool]":
        return "[True, False, True]"
    if t in record_fields and depth < 8:
        parts: list[str] = []
        for idx, (_fname, ftype) in enumerate(record_fields[t]):
            val = _sample_value(ftype, record_fields, idx, depth + 1)
            if val is None:
                return None
            parts.append(val)
        return f"{t}({', '.join(parts)})"
    return None


def _unsupported_from_diagnostics(diags: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for d in diags:
        out.append(
            {
                "kind": "core1_check",
                "line": int(getattr(d, "line", 1) or 1),
                "col": int(getattr(d, "col", 1) or 1),
                "code": str(getattr(d, "code", "")),
                "reason": str(getattr(d, "reason", "")),
                "hint": str(getattr(d, "hint", "")),
            }
        )
    return out


def migrate_source(source: str, function: str, *, filename: str = "<string>") -> dict[str, Any]:
    """Translate one typed pure Python function to a Core-1 candidate program."""

    from .validate import check_source

    base: dict[str, Any] = {
        "schema": MIGRATE_SCHEMA,
        "ok": False,
        "function": function,
        "candidate": None,
        "classes": [],
        "functions": [],
        "sample_args": [],
        "unsupported": [],
    }
    try:
        module = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        base["unsupported"] = [
            _item(None, "syntax", f"源文件 Python 语法错误：{exc.msg}", "先修复原始 Python 语法再迁移。")
        ]
        return base

    module_unsupported: list[dict[str, Any]] = []
    # Module docstring is ignored; imports outside dataclass/__future__ are not migrated.
    module_body = list(module.body)
    if (
        module_body
        and isinstance(module_body[0], ast.Expr)
        and isinstance(module_body[0].value, ast.Constant)
        and isinstance(module_body[0].value.value, str)
    ):
        module_body = module_body[1:]
    imports_ok = False
    for stmt in module_body:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.module == "dataclasses" and all(a.name == "dataclass" for a in stmt.names):
                continue
            if stmt.module == "__future__" and all(a.name == "annotations" for a in stmt.names):
                continue
            module_unsupported.append(
                _item(stmt, "import", f"不支持顶层 import `{stmt.module}`。", "移除该 import，只使用 Core-1 内置能力。")
            )
        elif isinstance(stmt, ast.Import):
            module_unsupported.append(
                _item(stmt, "import", "不支持顶层 import 语句。", "移除 import，只使用 Core-1 内置能力。")
            )
    if module_unsupported:
        base["unsupported"] = module_unsupported
        return base

    source_functions: dict[str, ast.FunctionDef] = {}
    simple_classes: dict[str, ast.ClassDef] = {}
    complex_classes: set[str] = set()
    for stmt in module_body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if isinstance(stmt, ast.AsyncFunctionDef):
                complex_classes.add(stmt.name)
            else:
                source_functions[stmt.name] = stmt
        elif isinstance(stmt, ast.ClassDef):
            fields = _record_class_fields(stmt)
            if fields is None:
                complex_classes.add(stmt.name)
            else:
                simple_classes[stmt.name] = stmt

    if function not in source_functions:
        base["unsupported"] = [
            _item(None, "missing_function", f"源文件中找不到顶层函数 `{function}`。", "确认 --function 与顶层 def 名称一致。")
        ]
        return base
    if function == "main":
        base["unsupported"] = [
            _item(source_functions[function], "main_target", "不支持迁移 main 函数本身。", "选择一个纯计算函数，工具会自动生成 Core-1 main 测试入口。")
        ]
        return base

    # Collect transitive dependencies among source functions (pure calls).
    deps: list[str] = []
    seen: set[str] = set()
    stack = [function]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        fn_node = source_functions[name]
        for called in sorted(_called_names(fn_node)):
            if called in source_functions and called not in seen:
                stack.append(called)
            elif called in complex_classes:
                module_unsupported.append(
                    _item(fn_node, "complex_class", f"函数 `{name}` 调用了非固定字段 class `{called}`。", "只使用纯字段 record class 或普通函数。")
                )
    for stmt in module_body:
        if isinstance(stmt, ast.ClassDef) and stmt.name in complex_classes:
            base["classes"] = [c for c in base["classes"]]
    # Order deps before selected function (post-order DFS).
    dep_order: list[str] = []
    visited: set[str] = set()

    def dfs(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        for called in sorted(_called_names(source_functions[name])):
            if called in source_functions and called != function:
                dfs(called)
        if name != function:
            dep_order.append(name)

    dfs(function)
    selected_order = dep_order + [function]
    allowed_funcs = set(selected_order)

    # Record classes referenced by selected functions/classes.
    referenced: set[str] = set()
    for name in selected_order:
        referenced |= _referenced_names(source_functions[name])
    used_records = [cname for cname in simple_classes if cname in referenced]
    for cname in referenced & complex_classes:
        module_unsupported.append(
            _item(None, "complex_class", f"使用了非固定字段 class `{cname}`。", "改用仅含 `字段: 类型` 的 record class，或纯标量/数组。")
        )

    checker = _SubsetChecker(
        source_functions=set(source_functions),
        record_classes=set(simple_classes),
        deps=set(dep_order),
        has_import_issue=False,
    )
    # Only calls to functions in selected_order are acceptable; unknown source
    # functions would have been pulled into selected_order already.
    checker.source_functions = allowed_funcs
    for name in selected_order:
        checker.check_function(source_functions[name])
    unsupported = module_unsupported + checker.unsupported
    if unsupported:
        base["unsupported"] = unsupported
        return base

    record_fields: dict[str, list[tuple[str, str]]] = {
        cname: [f for f in (_record_class_fields(simple_classes[cname]) or [])]
        for cname in simple_classes
    }
    # Validate record field types are scalars or record.
    for cname in used_records:
        for fname, ftype in record_fields[cname]:
            ft = ftype.replace(" ", "")
            if ft not in _SCALARS and ft not in record_fields:
                base["unsupported"] = [
                    _item(simple_classes[cname], "record_field", f"record `{cname}` 字段 `{fname}` 类型 `{ftype}` 不在迁移范围内。", "record 字段只支持 int/float/bool 或已声明 record。")
                ]
                return base

    # Build imports-free candidate classes.
    lines: list[str] = []
    for cname in used_records:
        lines.append(f"class {cname}:")
        for fname, ftype in record_fields[cname]:
            lines.append(f"    {fname}: {ftype}")
        lines.append("")
        lines.append("")
    # Functions deps then target.
    emitted: list[str] = []
    for name in selected_order:
        fn_text = ast.unparse(_strip_docstring(source_functions[name]))
        lines.append(fn_text)
        lines.append("")
        lines.append("")
        emitted.append(name)

    target = source_functions[function]
    ret_type = _type_text(target.returns)
    if ret_type not in _SCALARS:
        base["unsupported"] = [
            _item(target, "return_type", f"目标函数返回类型 `{ret_type or '<缺失>'}` 不能直接作为 main 输出（需 int/float/bool）。", "让目标函数返回 int/float/bool，或拆分纯计算部分。")
        ]
        return base
    print_fn = {"int": "print_int", "float": "print_float", "bool": "print_bool"}[ret_type]

    main_lines = ["def main() -> int:"]
    call_args: list[str] = []
    sample_args: list[dict[str, str]] = []
    for idx, arg in enumerate(target.args.args):
        atype = _type_text(arg.annotation)
        t_norm = atype.replace(" ", "")
        if t_norm == "int":
            expr = "5"
        elif t_norm == "float":
            expr = "2.5"
        elif t_norm == "bool":
            expr = "True"
        else:
            expr = _sample_value(atype, record_fields, idx)
        if expr is None:
            base["unsupported"] = [
                _item(arg, "param_type", f"参数 `{arg.arg}` 类型 `{atype or '<缺失>'}` 暂不支持自动生成样例输入。", "使用 int/float/bool/list[...]/record 参数。")
            ]
            return base
        main_lines.append(f"    {arg.arg}: {atype} = {expr}")
        call_args.append(arg.arg)
        sample_args.append({"name": arg.arg, "type": atype, "expr": expr})
    main_lines.append(f"    {print_fn}({function}({', '.join(call_args)}))")
    main_lines.append("    return 0")
    lines.extend(main_lines)
    lines.append("")
    candidate = "\n".join(lines)

    diagnostics = check_source(candidate, filename="<migrated>")
    if diagnostics:
        base["unsupported"] = _unsupported_from_diagnostics(diagnostics)
        return base

    base.update(
        {
            "ok": True,
            "candidate": candidate,
            "classes": used_records,
            "functions": emitted,
            "sample_args": sample_args,
        }
    )
    return base


def _git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(workspace), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _apply_candidate(script: Path, original: str, candidate: str, out_dir: Path | None) -> tuple[bool, dict[str, Any]]:
    """Apply a migrated candidate with M4-style proposal + git-clean protections."""

    from .. import agent as agent_mod
    from .validate import check_source

    info: dict[str, Any] = {}
    workspace = Path.cwd().resolve()
    resolved = script.resolve()
    try:
        rel = resolved.relative_to(workspace)
    except ValueError:
        return False, {"reasons": ["迁移写回被拒绝：目标文件不在当前工作区目录内。"]}
    if check_source(candidate, filename=str(rel)):
        return False, {"reasons": ["迁移写回被拒绝：候选未通过 keel core check。"]}
    ok_repo = _git(workspace, "rev-parse", "--is-inside-work-tree")
    if ok_repo.returncode != 0 or ok_repo.stdout.strip() != "true":
        return False, {"reasons": ["迁移写回被拒绝：当前目录不是 git 仓库（--apply 需要 git 保护；请用 --out 输出候选）。"]}
    head = _git(workspace, "rev-parse", "--verify", "HEAD")
    if head.returncode != 0:
        return False, {"reasons": ["迁移写回被拒绝：git 仓库还没有提交（detached/空仓库无法保留可回滚保护）。"]}
    dirty = _git(workspace, "status", "--porcelain", "--untracked-files=no")
    if dirty.stdout.strip():
        return False, {"reasons": ["迁移写回被拒绝：工作区有未提交改动，请先提交或暂存后再用 --apply。"]}
    proposal = {
        "schema": agent_mod.PROPOSAL_SCHEMA,
        "summary": f"Core-1 migrate {rel.as_posix()}",
        "diagnosis": "由 keel core migrate 生成并通过 keel core check 的 Core-1 候选。",
        "transform": "core1-migration",
        "changes": [{"path": rel.as_posix(), "content": candidate}],
    }
    try:
        agent_mod.validate_proposal(proposal, workspace=workspace, entry=rel.as_posix())
    except Exception as exc:
        return False, {"reasons": [f"迁移写回被拒绝：{exc}"]}

    dest_dir = (out_dir.resolve() if out_dir is not None else resolved.parent)
    dest_dir.mkdir(parents=True, exist_ok=True)
    backup = dest_dir / f"{resolved.stem}.core1-backup.py"
    diff_path = dest_dir / f"{resolved.stem}.core1.diff"
    backup.write_text(original, encoding="utf-8")
    diff_text = "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            candidate.splitlines(keepends=True),
            fromfile=resolved.name,
            tofile=f"{resolved.name} (Core-1)",
        )
    )
    diff_path.write_text(diff_text, encoding="utf-8")
    info.update({"backup": str(backup), "diff_path": str(diff_path)})
    # Atomic replacement in the same directory.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{resolved.name}.", suffix=".tmp", dir=str(resolved.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(candidate)
        try:
            os.chmod(tmp_name, resolved.stat().st_mode)
        except OSError:
            pass
        os.replace(tmp_name, resolved)
    except Exception as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return False, {"reasons": [f"迁移写回失败（源文件未改动）：{exc}"]}
    info["applied"] = True
    return True, info


def run_migrate_file(
    path: str | Path,
    function: str,
    *,
    out_dir: str | Path | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    script = Path(path)
    if not script.is_file():
        return {
            "schema": MIGRATE_SCHEMA,
            "ok": False,
            "function": function,
            "candidate": None,
            "unsupported": [],
            "reasons": [f"文件不存在：{path}"],
        }
    try:
        original = script.read_text(encoding="utf-8")
    except OSError as exc:
        return {
            "schema": MIGRATE_SCHEMA,
            "ok": False,
            "function": function,
            "candidate": None,
            "unsupported": [],
            "reasons": [f"无法读取文件 {path}：{exc}"],
        }
    payload = migrate_source(original, function, filename=str(script))
    payload["file"] = str(script)
    if not payload.get("ok"):
        payload.setdefault("reasons", [])
        if not payload.get("unsupported"):
            payload["reasons"] = ["迁移失败：请检查输入文件。"]
        return payload
    candidate = str(payload["candidate"])
    out_path: Path | None = None
    if out_dir is not None:
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        out_path = (dest / f"{script.stem}.{function}.core1.py").resolve()
        out_path.write_text(candidate, encoding="utf-8")
        payload["output"] = str(out_path)
    if apply:
        ok, info = _apply_candidate(script, original, candidate, Path(out_dir) if out_dir is not None else None)
        if not ok:
            payload["ok"] = False
            payload["applied"] = False
            payload["reasons"] = list(info.get("reasons") or ["迁移写回失败。"])
            return payload
        payload.update(info)
    return payload
