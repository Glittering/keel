"""Core-1 v0 static semantic checks: types, shapes, alias/writability, effects.

This module never executes user code. It runs after the S1 syntax gate and
rejects programs that cannot be given a single deterministic Core-1 meaning.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Optional

from .syntax import Diagnostic

SEMANTIC_RULE_CODES: tuple[str, ...] = (
    "core.type.missing_annotation",
    "core.type.unknown_type",
    "core.type.duplicate_def",
    "core.type.builtin_redefined",
    "core.type.unbound_var",
    "core.type.retype",
    "core.type.assign_type",
    "core.type.return_type",
    "core.type.missing_return",
    "core.type.unreachable",
    "core.type.arg_type",
    "core.type.arity",
    "core.type.missing_initializer",
    "core.type.int_literal_range",
    "core.type.mixed_list",
    "core.type.untyped_list",
    "core.type.list_element",
    "core.type.not_indexable",
    "core.type.index_type",
    "core.type.range_arg",
    "core.type.builtin_arg",
    "core.type.builtin_call",
    "core.type.arith_types",
    "core.type.unary_type",
    "core.type.bool_operand",
    "core.type.compare_types",
    "core.type.condition_type",
    "core.type.ifexp_types",
    "core.type.void_value",
    "core.type.missing_main",
    "core.type.main_signature",
    "core.type.function_value",
    "core.alias.param_write",
    "core.alias.readonly_write",
    "core.alias.escape_return",
    "core.effect.pure_function",
    "core.effect.unknown_call",
)

SCALAR_TYPES = ("int", "float", "bool")
BUILTIN_NAMES = frozenset({"range", "len", "print", "int", "float", "bool", "abs"})


@dataclass(frozen=True)
class CoreType:
    kind: str  # int | float | bool | list | void | error
    elem: Optional[str] = None

    def display(self) -> str:
        if self.kind == "list":
            return f"list[{self.elem}]"
        return self.kind


INT = CoreType("int")
FLOAT = CoreType("float")
BOOL = CoreType("bool")
VOID = CoreType("void")
ERROR = CoreType("error")
LIST_ANY = CoreType("list_any")
INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


def LIST(elem: str) -> CoreType:
    return CoreType("list", elem)


@dataclass(frozen=True)
class VarInfo:
    vtype: CoreType
    writable: bool = True
    readonly_reason: Optional[str] = None  # "param" | "alias" | None


@dataclass(frozen=True)
class FunctionSig:
    name: str
    params: tuple[CoreType, ...]
    ret: CoreType
    node: ast.FunctionDef


@dataclass
class Flow:
    env: dict[str, VarInfo]
    fallthrough: bool
    returns: bool


def _loc(node: ast.AST) -> tuple[int, int]:
    return int(getattr(node, "lineno", 1) or 1), int(getattr(node, "col_offset", 0) or 0) + 1


def _parse_annotation(annotation: Optional[ast.AST]) -> Optional[CoreType]:
    if annotation is None:
        return None
    if isinstance(annotation, ast.Name):
        if annotation.id in SCALAR_TYPES:
            return CoreType(annotation.id)
        return None
    if isinstance(annotation, ast.Subscript):
        if (
            isinstance(annotation.value, ast.Name)
            and annotation.value.id == "list"
            and isinstance(annotation.slice, ast.Name)
            and annotation.slice.id in SCALAR_TYPES
        ):
            return LIST(annotation.slice.id)
        return None
    return None


class _TypeChecker:
    def __init__(self) -> None:
        self.diagnostics: list[Diagnostic] = []
        self.functions: dict[str, FunctionSig] = {}
        self.current_func: Optional[FunctionSig] = None

    def _add(self, node: ast.AST, code: str, reason: str, hint: str) -> None:
        line, col = _loc(node)
        self.diagnostics.append(Diagnostic(code=code, line=line, col=col, reason=reason, hint=hint))

    def _flag_untyped_list(self, node: ast.AST) -> None:
        self._add(
            node,
            "core.type.untyped_list",
            "空列表字面量缺少 list[T] 类型上下文",
            "写成 xs: list[int] = []、返回 list[T] 或传给 list[T] 形参；裸赋值 x = [] 不合法",
        )

    # ------------------------------------------------------------------ module
    def check_module(self, module: ast.Module) -> None:
        for stmt in module.body:
            if isinstance(stmt, ast.FunctionDef):
                self._collect_function(stmt)
        main = self.functions.get("main")
        if main is None:
            self._add(
                module,
                "core.type.missing_main",
                "缺少入口函数 main()",
                "增加 def main() -> int/float/bool 作为 Core-1 程序入口",
            )
        else:
            if main.params:
                self._add(
                    main.node,
                    "core.type.main_signature",
                    "main 入口不能有参数",
                    "把输入移入被 main 调用的辅助函数，main 只保留零参数",
                )
            if main.ret.kind not in SCALAR_TYPES:
                self._add(
                    main.node,
                    "core.type.main_signature",
                    "main 入口返回值必须是 int/float/bool 标量",
                    "让 main 返回标量状态/结果，数组作为局部或被调函数参数",
                )

        for stmt in module.body:
            if isinstance(stmt, ast.FunctionDef):
                self._check_function(stmt)

    def _collect_function(self, node: ast.FunctionDef) -> None:
        if node.name in BUILTIN_NAMES:
            self._add(node, "core.type.builtin_redefined", f"不能重新定义内置名 {node.name!r}", "改用其他函数名")
        if node.name in self.functions:
            self._add(node, "core.type.duplicate_def", f"函数 {node.name!r} 重复定义", "合并或重命名重复函数")
            return

        params: list[CoreType] = []
        seen: set[str] = set()
        for arg in node.args.args:
            if arg.arg in seen:
                self._add(arg, "core.type.duplicate_def", f"参数 {arg.arg!r} 重复定义", "删除或重命名重复参数")
            seen.add(arg.arg)
            if arg.arg in BUILTIN_NAMES:
                self._add(arg, "core.type.builtin_redefined", f"参数不能使用内置名 {arg.arg!r}", "重命名该参数")
            if arg.annotation is None:
                self._add(arg, "core.type.missing_annotation", f"参数 {arg.arg!r} 缺少类型标注", "给参数标注 int/float/bool/list[T]")
                params.append(ERROR)
            else:
                parsed = _parse_annotation(arg.annotation)
                if parsed is None:
                    self._add(arg.annotation, "core.type.unknown_type", "不支持的 Core-1 参数类型", "只使用 int/float/bool/list[int|float|bool]")
                    params.append(ERROR)
                else:
                    params.append(parsed)

        if node.returns is None:
            self._add(node, "core.type.missing_annotation", f"函数 {node.name!r} 缺少返回类型标注", "在 -> 后标注 int/float/bool/list[T]")
            ret = ERROR
        else:
            parsed = _parse_annotation(node.returns)
            if parsed is None:
                self._add(node.returns, "core.type.unknown_type", "不支持的 Core-1 返回类型", "只使用 int/float/bool/list[int|float|bool]")
                ret = ERROR
            else:
                ret = parsed
        self.functions[node.name] = FunctionSig(node.name, tuple(params), ret, node)

    def _check_function(self, node: ast.FunctionDef) -> None:
        sig = self.functions.get(node.name)
        if sig is None or sig.node is not node:
            return  # duplicate definition: already reported
        self.current_func = sig
        env: dict[str, VarInfo] = {}
        for arg, ptype in zip(node.args.args, sig.params):
            if ptype.kind == "list":
                env[arg.arg] = VarInfo(ptype, writable=False, readonly_reason="param")
            else:
                env[arg.arg] = VarInfo(ptype, writable=True, readonly_reason=None)
        flow = self._block(node.body, env)
        if flow.fallthrough or not flow.returns:
            self._add(
                node,
                "core.type.missing_return",
                f"函数 {node.name!r} 存在未返回的路径或缺少 return",
                "保证每条可达路径都以 return 结束",
            )
        self.current_func = None

    # ------------------------------------------------------------------ blocks
    def _block(self, stmts: list[ast.stmt], env: dict[str, VarInfo]) -> Flow:
        env = dict(env)
        for idx, stmt in enumerate(stmts):
            flow = self._stmt(stmt, env)
            env = flow.env
            if not flow.fallthrough:
                for rest in stmts[idx + 1 :]:
                    self._add(rest, "core.type.unreachable", "return/break/continue 之后存在不可达代码", "删除不可达语句或修正控制流")
                return Flow(env, False, flow.returns)
        return Flow(env, True, False)

    def _stmt(self, node: ast.stmt, env: dict[str, VarInfo]) -> Flow:
        if isinstance(node, ast.Return):
            self._check_return(node, env)
            return Flow(env, False, True)
        if isinstance(node, ast.Break) or isinstance(node, ast.Continue):
            return Flow(env, False, False)
        if isinstance(node, ast.Assign):
            self._check_assign(node, env)
            return Flow(env, True, False)
        if isinstance(node, ast.AnnAssign):
            self._check_annassign(node, env)
            return Flow(env, True, False)
        if isinstance(node, ast.AugAssign):
            self._check_augassign(node, env)
            return Flow(env, True, False)
        if isinstance(node, ast.If):
            return self._check_if(node, env)
        if isinstance(node, ast.While):
            return self._check_while(node, env)
        if isinstance(node, ast.For):
            return self._check_for(node, env)
        if isinstance(node, ast.Expr):
            self._expr(node.value, env)
            return Flow(env, True, False)
        # Syntax gate already rejects everything else.
        return Flow(env, True, False)

    def _check_return(self, node: ast.Return, env: dict[str, VarInfo]) -> None:
        sig = self.current_func
        if sig is None:
            return
        if node.value is None:
            if sig.ret.kind != "error":
                self._add(node, "core.type.return_type", "return 缺少返回值但函数声明了返回类型", "返回声明类型的值")
            return
        val = self._expr(node.value, env)
        if val is LIST_ANY:
            if sig.ret.kind == "list":
                val = sig.ret
            else:
                self._flag_untyped_list(node.value)
                return
        if val is ERROR or sig.ret.kind == "error":
            return
        if val.kind == "void":
            self._add(node.value, "core.type.void_value", "void 表达式不能作为返回值", "不要把 print 等无返回值调用当作值使用")
            return
        if val != sig.ret:
            self._add(
                node.value,
                "core.type.return_type",
                f"返回值类型不匹配：期望 {sig.ret.display()}，实际 {val.display()}",
                "修改返回值表达式或函数返回类型，使二者一致",
            )
            return
        if sig.ret.kind == "list" and self._is_readonly_alias_expr(node.value, env):
            self._add(
                node.value,
                "core.alias.escape_return",
                "不能直接返回函数参数或只读别名的数组（会逃逸共享可变数组）",
                "返回新分配的局部数组，或改为返回标量结果",
            )

    def _check_assign(self, node: ast.Assign, env: dict[str, VarInfo]) -> None:
        value_type = self._expr(node.value, env)
        writable = self._expr_writable(node.value, env)
        target = node.targets[0]
        if value_type is LIST_ANY:
            if isinstance(target, ast.Name) and target.id in env and env[target.id].vtype.kind == "list":
                value_type = env[target.id].vtype
                writable = True
            else:
                self._flag_untyped_list(node.value)
                return
        if isinstance(target, ast.Name):
            self._bind_name(target, value_type, writable, env, annotated=False)
        elif isinstance(target, ast.Subscript):
            self._write_subscript(target, value_type, env)
        # Other targets are rejected by syntax.

    def _check_annassign(self, node: ast.AnnAssign, env: dict[str, VarInfo]) -> None:
        declared = _parse_annotation(node.annotation)
        if declared is None:
            self._add(node.annotation, "core.type.unknown_type", "不支持的 Core-1 变量类型标注", "使用 int/float/bool/list[int|float|bool]")
            declared = ERROR
        value_type = ERROR
        if node.value is None:
            self._add(node, "core.type.missing_initializer", "Core-1 局部变量标注必须同时初始化", "写成 x: T = 初值 或改在赋值处推断")
        else:
            value_type = self._expr(node.value, env)
            if value_type is LIST_ANY:
                if declared.kind == "list":
                    value_type = declared
                elif declared.kind != "error":
                    self._flag_untyped_list(node.value)
                    value_type = ERROR
        target = node.target
        if isinstance(target, ast.Name):
            if target.id in BUILTIN_NAMES:
                self._add(target, "core.type.builtin_redefined", f"不能给内置名 {target.id!r} 赋值/重定义", "改用其他变量名")
                env[target.id] = VarInfo(declared if declared.kind != "error" else ERROR)
                return
            if target.id in env:
                self._add(target, "core.type.duplicate_def", f"变量 {target.id!r} 重复类型标注", "同一局部变量只标注一次类型")
            if declared.kind != "error" and value_type is not ERROR and value_type is not VOID and value_type != declared:
                self._add(
                    node.value or target,
                    "core.type.assign_type",
                    f"赋值类型不匹配：{target.id} 声明为 {declared.display()}，实际为 {value_type.display()}",
                    "改为声明类型对应的值，或显式转换（如 float(x)）",
                )
            if declared.kind == "void":
                self._add(node.annotation, "core.type.unknown_type", "void 不能作为变量类型", "改用标量或 list[T]")
                declared = ERROR
            writable = True
            reason: Optional[str] = None
            if declared.kind == "list":
                fresh = self._expr_writable(node.value, env) if node.value is not None else True
                writable = fresh
                if not fresh:
                    reason = "alias"
            env[target.id] = VarInfo(declared, writable=writable, readonly_reason=reason)

    def _bind_name(
        self,
        target: ast.Name,
        value_type: CoreType,
        writable: bool,
        env: dict[str, VarInfo],
        annotated: bool = False,
    ) -> None:
        name = target.id
        if name in BUILTIN_NAMES:
            self._add(target, "core.type.builtin_redefined", f"不能给内置名 {name!r} 赋值/重定义", "改用其他变量名")
            if value_type is not ERROR:
                env[name] = VarInfo(value_type)
            return
        if value_type is VOID:
            self._add(target, "core.type.void_value", f"不能把无返回值表达式赋给 {name}", "去掉赋值或使用有返回值的表达式")
            return
        if name in env:
            existing = env[name]
            if value_type is not ERROR and value_type != existing.vtype:
                self._add(
                    target,
                    "core.type.retype",
                    f"变量 {name!r} 类型改变：原为 {existing.vtype.display()}，新值为 {value_type.display()}",
                    "Core-1 变量类型固定；需要新类型时使用新的变量名或显式转换",
                )
                return
            if value_type is ERROR:
                return
            reason: Optional[str] = None
            if value_type.kind == "list" and not writable:
                reason = "alias"
            env[name] = VarInfo(value_type, writable=writable, readonly_reason=reason)
            return
        if value_type is ERROR:
            return
        reason = "alias" if value_type.kind == "list" and not writable else None
        env[name] = VarInfo(value_type, writable=writable, readonly_reason=reason)

    def _write_subscript(self, target: ast.Subscript, value_type: CoreType, env: dict[str, VarInfo]) -> None:
        if value_type is LIST_ANY:
            self._flag_untyped_list(target)
            value_type = ERROR
        base_type = self._expr(target.value, env)
        idx_type = self._expr(target.slice, env)
        if idx_type is not ERROR and idx_type != INT:
            self._add(target.slice, "core.type.index_type", f"数组下标必须是 int，实际为 {idx_type.display()}", "使用 int 索引变量或整数字面量")
        if base_type is ERROR:
            return
        if base_type.kind != "list":
            self._add(target, "core.type.not_indexable", f"只有 list 支持下标写入，实际为 {base_type.display()}", "使用 list[int/float/bool] 局部数组")
            return
        if self._check_readonly_write(target, env):
            pass
        if isinstance(target.value, ast.List):
            self._add(target, "core.alias.readonly_write", "不能写入临时列表字面量的元素", "先把列表赋给局部变量再写入")
            return
        if value_type is ERROR:
            return
        elem_type = CoreType(base_type.elem or "")
        if value_type != elem_type:
            self._add(
                target,
                "core.type.assign_type",
                f"数组元素赋值类型不匹配：期望 {elem_type.display()}，实际 {value_type.display()}",
                "写入与数组元素类型一致的值",
            )

    def _check_readonly_write(self, target: ast.AST, env: dict[str, VarInfo]) -> bool:
        base = target.value if isinstance(target, ast.Subscript) else target
        if isinstance(base, ast.Name):
            info = env.get(base.id)
            if info is not None and info.vtype.kind == "list" and not info.writable:
                if info.readonly_reason == "param":
                    self._add(target, "core.alias.param_write", f"参数数组 {base.id!r} 在 Core-1 中只读，不能在函数内写入", "把结果写入新分配的局部数组并返回标量/新数组")
                else:
                    self._add(target, "core.alias.readonly_write", f"只读别名 {base.id!r} 指向参数数组，不能写入", "先创建新的局部数组副本，不要通过别名修改参数")
                return True
        return False

    def _check_augassign(self, node: ast.AugAssign, env: dict[str, VarInfo]) -> None:
        rhs = self._expr(node.value, env)
        if rhs is LIST_ANY:
            self._flag_untyped_list(node.value)
            rhs = ERROR
        target = node.target
        if isinstance(target, ast.Name):
            if target.id in BUILTIN_NAMES:
                self._add(target, "core.type.builtin_redefined", f"不能修改内置名 {target.id!r}", "改用其他变量名")
                return
            if target.id not in env:
                self._add(target, "core.type.unbound_var", f"变量 {target.id!r} 在使用前未初始化", "先赋值再使用")
                return
            info = env[target.id]
            result = self._binop_result(node.op, info.vtype, rhs, node)
            if result is not ERROR and info.vtype is not ERROR and result != info.vtype:
                self._add(
                    node,
                    "core.type.assign_type",
                    f"复合赋值结果类型不匹配：{target.id} 为 {info.vtype.display()}，结果变为 {result.display()}",
                    "改用显式表达式或保持左右类型一致",
                )
            return
        if isinstance(target, ast.Subscript):
            base_type = self._expr(target.value, env)
            idx_type = self._expr(target.slice, env)
            if idx_type is not ERROR and idx_type != INT:
                self._add(target.slice, "core.type.index_type", f"数组下标必须是 int，实际为 {idx_type.display()}", "使用 int 索引")
            if base_type is ERROR:
                return
            if base_type.kind != "list":
                self._add(target, "core.type.not_indexable", "只有 list 支持下标复合赋值", "改用局部数组")
                return
            self._check_readonly_write(target, env)
            elem_type = CoreType(base_type.elem or "")
            result = self._binop_result(node.op, elem_type, rhs, node)
            if result is not ERROR and result != elem_type:
                self._add(
                    node,
                    "core.type.assign_type",
                    f"数组元素复合赋值结果类型不匹配：期望 {elem_type.display()}，结果变为 {result.display()}",
                    "保持元素与运算结果类型一致",
                )

    def _check_if(self, node: ast.If, env: dict[str, VarInfo]) -> Flow:
        test = self._expr(node.test, env)
        if test is not ERROR and test != BOOL:
            self._add(node.test, "core.type.condition_type", f"if 条件必须是 bool，实际为 {test.display()}", "改写为比较/布尔表达式")
        body = self._block(node.body, dict(env))
        if node.orelse:
            other = self._block(node.orelse, dict(env))
        else:
            other = Flow(dict(env), True, False)
        if body.fallthrough and other.fallthrough:
            return Flow(self._merge_envs(body.env, other.env), True, False)
        if body.fallthrough:
            return Flow(body.env, True, False)
        if other.fallthrough:
            return Flow(other.env, True, False)
        return Flow(self._merge_envs(body.env, other.env), False, body.returns and other.returns)

    def _check_while(self, node: ast.While, env: dict[str, VarInfo]) -> Flow:
        test = self._expr(node.test, env)
        if test is not ERROR and test != BOOL:
            self._add(node.test, "core.type.condition_type", f"while 条件必须是 bool，实际为 {test.display()}", "改写为比较/布尔表达式")
        body = self._block(node.body, dict(env))
        return Flow(self._merge_envs(env, body.env), True, False)

    def _check_for(self, node: ast.For, env: dict[str, VarInfo]) -> Flow:
        iter_call = node.iter
        assert isinstance(iter_call, ast.Call) and isinstance(iter_call.func, ast.Name)
        for arg in iter_call.args:
            t = self._expr(arg, env)
            if t is not ERROR and t != INT:
                self._add(arg, "core.type.range_arg", f"range 参数必须是 int，实际为 {t.display()}", "使用 int 边界/步长")
        target = node.target
        assert isinstance(target, ast.Name)
        if target.id in BUILTIN_NAMES:
            self._add(target, "core.type.builtin_redefined", f"循环变量不能使用内置名 {target.id!r}", "重命名循环变量")
        body_env = dict(env)
        existing = body_env.get(target.id)
        if existing is not None and existing.vtype != INT and existing.vtype is not ERROR:
            self._add(target, "core.type.retype", f"循环变量 {target.id!r} 与已有类型 {existing.vtype.display()} 冲突", "使用新的 int 循环变量")
        body_env[target.id] = VarInfo(INT, writable=True, readonly_reason=None)
        body = self._block(node.body, body_env)
        after = self._merge_envs(env, body.env)
        after.pop(target.id, None) if target.id not in env else None
        return Flow(after, True, False)

    def _merge_envs(self, a: dict[str, VarInfo], b: dict[str, VarInfo]) -> dict[str, VarInfo]:
        out: dict[str, VarInfo] = {}
        for name in a.keys() & b.keys():
            va, vb = a[name], b[name]
            if va.vtype != vb.vtype:
                # Keep the original branch type; downstream mismatches are
                # reported where the value is used.
                out[name] = va
                continue
            writable = va.writable and vb.writable
            reason: Optional[str] = None
            if not writable:
                if va.readonly_reason == vb.readonly_reason and va.readonly_reason is not None:
                    reason = va.readonly_reason
                else:
                    reason = "alias"
            out[name] = VarInfo(va.vtype, writable=writable, readonly_reason=reason)
        return out

    # ------------------------------------------------------------- expressions
    def _expr(self, node: ast.AST, env: dict[str, VarInfo]) -> CoreType:
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, bool):
                return BOOL
            if isinstance(v, int):
                if v < INT64_MIN or v > INT64_MAX:
                    self._add(
                        node,
                        "core.type.int_literal_range",
                        f"整数字面量超出 Core-1 int64 范围：{v}",
                        "保持在 -9223372036854775808..9223372036854775807 内；-9223372036854775808 可直接写为负字面量",
                    )
                    return ERROR
                return INT
            if isinstance(v, float):
                return FLOAT
            return ERROR
        if isinstance(node, ast.Name):
            info = env.get(node.id)
            if info is not None:
                return info.vtype
            if node.id in BUILTIN_NAMES:
                self._add(node, "core.type.builtin_arg", f"内置函数名 {node.id!r} 不能当作值使用", "直接调用该内置函数")
                return ERROR
            if node.id in self.functions:
                self._add(node, "core.type.function_value", f"函数名 {node.id!r} 不能当作值使用", "直接调用函数")
                return ERROR
            self._add(node, "core.type.unbound_var", f"变量 {node.id!r} 在使用前未初始化", "先赋值或检查分支是否初始化")
            return ERROR
        if isinstance(node, ast.BinOp):
            left = self._expr(node.left, env)
            right = self._expr(node.right, env)
            return self._binop_result(node.op, left, right, node)
        if isinstance(node, ast.UnaryOp):
            if (
                isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) is int
                and node.operand.value == (1 << 63)
            ):
                return INT
            operand = self._expr(node.operand, env)
            if isinstance(node.op, ast.Not):
                if operand is not ERROR and operand != BOOL:
                    self._add(node, "core.type.bool_operand", f"not 操作数必须是 bool，实际为 {operand.display()}", "改用布尔表达式")
                return ERROR if operand is ERROR else BOOL
            if operand is ERROR:
                return ERROR
            if operand.kind in ("int", "float"):
                return operand
            self._add(node, "core.type.unary_type", f"一元 +/- 只支持 int/float，实际为 {operand.display()}", "移除或改为数值表达式")
            return ERROR
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                t = self._expr(value, env)
                if t is not ERROR and t != BOOL:
                    self._add(value, "core.type.bool_operand", f"and/or 操作数必须是 bool，实际为 {t.display()}", "两侧都使用 bool 表达式")
            return BOOL
        if isinstance(node, ast.Compare):
            left = self._expr(node.left, env)
            for op, comp in zip(node.ops, node.comparators):
                right = self._expr(comp, env)
                self._check_compare(op, left, right, node)
                left = right
            return BOOL
        if isinstance(node, ast.IfExp):
            test = self._expr(node.test, env)
            if test is not ERROR and test != BOOL:
                self._add(node.test, "core.type.condition_type", f"条件表达式条件必须是 bool，实际为 {test.display()}", "改写为布尔条件")
            body = self._expr(node.body, env)
            other = self._expr(node.orelse, env)
            if body is ERROR or other is ERROR:
                return ERROR
            if body != other:
                self._add(node, "core.type.ifexp_types", f"条件表达式两分支类型不一致：{body.display()} vs {other.display()}", "让两分支返回相同 Core-1 类型")
                return ERROR
            return body
        if isinstance(node, ast.Call):
            return self._check_call(node, env)
        if isinstance(node, ast.Subscript):
            base = self._expr(node.value, env)
            idx = self._expr(node.slice, env)
            if idx is not ERROR and idx != INT:
                self._add(node.slice, "core.type.index_type", f"数组下标必须是 int，实际为 {idx.display()}", "使用 int 下标")
            if base is ERROR:
                return ERROR
            if base.kind != "list":
                self._add(node, "core.type.not_indexable", f"只有 list 支持下标，实际为 {base.display()}", "使用 list[int/float/bool]")
                return ERROR
            return CoreType(base.elem or "")
        if isinstance(node, ast.List):
            if not node.elts:
                return LIST_ANY
            elem: Optional[CoreType] = None
            for elt in node.elts:
                t = self._expr(elt, env)
                if t is ERROR:
                    continue
                if t is LIST_ANY:
                    self._add(elt, "core.type.list_element", "Core-1 v0 不支持嵌套 list 元素", "使用一维标量数组")
                    continue
                if t.kind == "list":
                    self._add(elt, "core.type.list_element", "Core-1 v0 不支持嵌套 list 元素", "使用一维标量数组")
                    continue
                if t is VOID:
                    self._add(elt, "core.type.void_value", "无返回值表达式不能放入列表", "使用标量表达式")
                    continue
                if elem is None:
                    elem = t
                elif t != elem:
                    self._add(elt, "core.type.mixed_list", f"列表元素类型混装：{elem.display()} 与 {t.display()}", "列表字面量元素保持同一类型")
            if elem is None:
                return ERROR
            return LIST(elem.kind)
        return ERROR

    def _check_call(self, node: ast.Call, env: dict[str, VarInfo]) -> CoreType:
        assert isinstance(node.func, ast.Name)
        name = node.func.id
        args = [self._expr(arg, env) for arg in node.args]
        if name in BUILTIN_NAMES:
            for idx, arg_type in enumerate(args):
                if arg_type is LIST_ANY:
                    self._flag_untyped_list(node.args[idx])
                    args[idx] = ERROR

        def arity(n: int) -> bool:
            if len(args) != n:
                self._add(node, "core.type.arity", f"{name} 需要 {n} 个参数，实际 {len(args)} 个", f"按 {name} 的签名传 {n} 个参数")
                return False
            return True

        if name == "range":
            self._add(node, "core.type.builtin_call", "range 只能直接用于 for i in range(...)，不能作为普通表达式值", "把 range 写进 for 循环头")
            return ERROR
        if name == "len":
            if not arity(1):
                return ERROR
            if args[0] is ERROR:
                return INT
            if args[0].kind != "list":
                self._add(node, "core.type.builtin_arg", f"len 只接受 list，实际为 {args[0].display()}", "只对 list[int/float/bool] 调用 len")
                return ERROR
            return INT
        if name == "print":
            if self.current_func is None or self.current_func.name != "main":
                self._add(node, "core.effect.pure_function", "纯函数内禁止调用 print（外部效应只允许出现在 main 入口）", "把 print 移到 main，纯函数只返回计算结果")
            if not arity(1):
                return VOID
            if args[0] is ERROR:
                return VOID
            if args[0].kind not in SCALAR_TYPES:
                self._add(node, "core.type.builtin_arg", f"print 只接受 int/float/bool 标量，实际为 {args[0].display()}", "在边界层格式化字符串/容器")
            return VOID
        if name in ("int", "float", "bool"):
            if not arity(1):
                return ERROR
            target = CoreType(name)
            if args[0] is ERROR:
                return target
            if args[0].kind not in SCALAR_TYPES:
                self._add(node, "core.type.builtin_arg", f"{name}() 只接受 int/float/bool，实际为 {args[0].display()}", "只做标量显式转换")
                return ERROR
            return target
        if name == "abs":
            if not arity(1):
                return ERROR
            if args[0] is ERROR:
                return ERROR
            if args[0].kind == "int":
                return INT
            if args[0].kind == "float":
                return FLOAT
            self._add(node, "core.type.builtin_arg", f"abs 只接受 int/float，实际为 {args[0].display()}", "对数值调用 abs")
            return ERROR

        sig = self.functions.get(name)
        if sig is None:
            for idx, arg_type in enumerate(args):
                if arg_type is LIST_ANY:
                    self._flag_untyped_list(node.args[idx])
            if name in env:
                self._add(node, "core.effect.unknown_call", f"不能调用局部变量 {name!r}（Core-1 只允许调用顶层函数）", "改为调用顶层 def 函数")
            else:
                self._add(node, "core.effect.unknown_call", f"调用了未声明的函数 {name!r}", "先定义顶层函数，或只使用白名单内置函数")
            return ERROR
        if len(args) != len(sig.params):
            self._add(node, "core.type.arity", f"函数 {name!r} 需要 {len(sig.params)} 个参数，实际 {len(args)} 个", "按函数定义传参")
            return sig.ret
        for arg_node, arg_type, param_type in zip(node.args, args, sig.params):
            if arg_type is LIST_ANY:
                if param_type.kind == "list":
                    continue
                self._flag_untyped_list(arg_node)
                continue
            if arg_type is ERROR or param_type is ERROR:
                continue
            if arg_type != param_type:
                self._add(
                    arg_node,
                    "core.type.arg_type",
                    f"调用 {name!r} 参数类型不匹配：期望 {param_type.display()}，实际 {arg_type.display()}",
                    "传入与函数参数声明完全一致的类型",
                )
        return sig.ret

    def _binop_result(self, op: ast.operator, left: CoreType, right: CoreType, node: ast.AST) -> CoreType:
        if left is ERROR or right is ERROR:
            return ERROR
        if left.kind not in ("int", "float") or right.kind not in ("int", "float"):
            self._add(
                node,
                "core.type.arith_types",
                f"算术运算只支持 int/float 数值组合，实际为 {left.display()} 和 {right.display()}",
                "不要对 bool/list 做算术；需要转换时用 int()/float()",
            )
            return ERROR
        if isinstance(op, ast.Div):
            return FLOAT
        if isinstance(op, (ast.FloorDiv, ast.Mod)):
            return INT if left.kind == "int" and right.kind == "int" else FLOAT
        return INT if left.kind == "int" and right.kind == "int" else FLOAT

    def _check_compare(self, op: ast.cmpop, left: CoreType, right: CoreType, node: ast.AST) -> None:
        if left is ERROR or right is ERROR:
            return
        if left == right and left.kind in ("int", "float", "bool"):
            if not isinstance(op, (ast.Eq, ast.NotEq)) and left == BOOL:
                self._add(node, "core.type.compare_types", "bool 只支持 ==/!= 比较，不支持大小比较", "改用逻辑运算表达布尔关系")
            return
        if left.kind in ("int", "float") and right.kind in ("int", "float"):
            return
        self._add(
            node,
            "core.type.compare_types",
            f"比较两侧类型不兼容：{left.display()} 与 {right.display()}",
            "只比较同为标量的兼容类型（int/float 可混合数值比较）",
        )

    # ------------------------------------------------------------ alias helper
    def _expr_writable(self, node: Optional[ast.AST], env: dict[str, VarInfo]) -> bool:
        if node is None:
            return True
        if isinstance(node, ast.Name):
            info = env.get(node.id)
            return True if info is None else info.writable
        if isinstance(node, ast.List):
            return True
        if isinstance(node, ast.Call):
            # User functions returning list[T] are required to return fresh
            # arrays (see escape_return); builtins never return lists.
            return True
        if isinstance(node, ast.IfExp):
            return self._expr_writable(node.body, env) and self._expr_writable(node.orelse, env)
        return True

    def _is_readonly_alias_expr(self, node: ast.AST, env: dict[str, VarInfo]) -> bool:
        if isinstance(node, ast.Name):
            info = env.get(node.id)
            return bool(info is not None and info.vtype.kind == "list" and not info.writable)
        if isinstance(node, ast.IfExp):
            return self._is_readonly_alias_expr(node.body, env) or self._is_readonly_alias_expr(node.orelse, env)
        return False


def check_types(source: str, filename: str = "<string>") -> list[Diagnostic]:
    """Run Core-1 semantic checks on source (assumes syntax was validated)."""

    try:
        module = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    checker = _TypeChecker()
    checker.check_module(module)
    unique: dict[tuple[str, int, int], Diagnostic] = {}
    for diag in checker.diagnostics:
        unique.setdefault((diag.code, diag.line, diag.col), diag)
    return sorted(unique.values(), key=lambda d: (d.line, d.col, d.code))
