"""Core-1 v0 static semantic checks: types, shapes, alias/writability, effects.

This module never executes user code. It runs after the S1 syntax gate and
rejects programs that cannot be given a single deterministic Core-1 meaning.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Optional

from .syntax import Diagnostic
from .typerep import (
    BOOL,
    CoreType,
    ENUM,
    ERROR,
    FLOAT,
    INT,
    LIST,
    LIST_ANY,
    OPTION,
    RECORD,
    RESULT,
    VOID,
)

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
    "core.type.record_field_type",
    "core.type.record_cycle",
    "core.type.record_arity",
    "core.type.record_field",
    "core.type.enum_variant",
    "core.type.enum_arity",
    "core.type.enum_duplicate",
    "core.type.match_subject",
    "core.type.match_pattern",
    "core.type.match_exhaustive",
    "core.type.match_duplicate",
    "core.type.untyped_result",
    "core.type.untyped_option",
)

SCALAR_TYPES = ("int", "float", "bool")
BUILTIN_NAMES = frozenset({"range", "len", "print", "print_int", "print_float", "print_bool", "input_int", "input_float", "input_int_array", "input_float_array", "print_int_array", "print_float_array", "int", "float", "bool", "abs", "Ok", "Err", "Some", "Nothing"})


INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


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


def _parse_annotation(
    annotation: Optional[ast.AST],
    record_names: Optional[set[str]] = None,
    enum_names: Optional[set[str]] = None,
) -> Optional[CoreType]:
    records = record_names or set()
    enums = enum_names or set()
    if annotation is None:
        return None
    if isinstance(annotation, ast.Name):
        if annotation.id in SCALAR_TYPES:
            return CoreType(annotation.id)
        if annotation.id in records:
            return RECORD(annotation.id)
        if annotation.id in enums:
            return ENUM(annotation.id)
        return None
    if isinstance(annotation, ast.Subscript) and isinstance(annotation.value, ast.Name):
        head = annotation.value.id
        if head == "list":
            sl = annotation.slice
            if isinstance(sl, ast.Name):
                if sl.id in SCALAR_TYPES:
                    return LIST(sl.id)
                if sl.id in records or sl.id in enums:
                    return CoreType("list", elem=sl.id)
            return None
        if head == "Option":
            inner = _parse_annotation(annotation.slice, records, enums)
            if inner is None or inner.kind not in ("int", "float", "bool", "record"):
                return None
            return OPTION(inner)
        if head == "Result":
            sl = annotation.slice
            if isinstance(sl, ast.Tuple) and len(sl.elts) == 2:
                ok = _parse_annotation(sl.elts[0], records, enums)
                err = _parse_annotation(sl.elts[1], records, enums)
                if ok is None or err is None:
                    return None
                if ok.kind not in ("int", "float", "bool", "record") or err.kind not in ("int", "float", "bool", "record"):
                    return None
                return RESULT(ok, err)
            return None
    return None

class _TypeChecker:
    def __init__(self) -> None:
        self.diagnostics: list[Diagnostic] = []
        self.functions: dict[str, FunctionSig] = {}
        self.current_func: Optional[FunctionSig] = None
        self.records: dict[str, list[tuple[str, CoreType]]] = {}
        self.enums: dict[str, list[tuple[str, list[tuple[str, CoreType]], ast.AST]]] = {}
        self.record_names: set[str] = set()
        self.enum_names: set[str] = set()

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

    def _parse_type_node(self, node: ast.AST, *, field_context: bool = False) -> CoreType:
        parsed = _parse_annotation(node, self.record_names, self.enum_names)
        if parsed is None:
            if field_context:
                self._add(
                    node,
                    "core.type.record_field_type",
                    "record/enum 字段类型只允许 int/float/bool 或已声明 record",
                    "把列表/Result/Option/动态类型放到函数参数或返回值，不要放进固定布局字段",
                )
                return ERROR
            self._add(
                node,
                "core.type.unknown_type",
                "不支持的 Core-1 类型标注",
                "只使用 int/float/bool、已声明 record/enum、list[标量]、Result[T, E] 或 Option[T]",
            )
            return ERROR
        if parsed.kind == "list" and parsed.elem not in SCALAR_TYPES:
            self._add(
                node,
                "core.type.list_element",
                f"Core-1 list 只允许 int/float/bool 标量元素，不能是 {parsed.elem}",
                "使用一维标量数组；record/enum 请按值传递或作为函数参数",
            )
            return ERROR
        if field_context and parsed.kind not in ("int", "float", "bool", "record"):
            self._add(
                node,
                "core.type.record_field_type",
                f"record/enum 字段类型只允许 int/float/bool 或 record，实际为 {parsed.display()}",
                "固定布局字段只保存标量或嵌套 record；其余类型作为函数参数/返回值",
            )
            return ERROR
        return parsed

    # ------------------------------------------------------------------ module
    def check_module(self, module: ast.Module) -> None:
        class_nodes: dict[str, ast.ClassDef] = {}
        for stmt in module.body:
            if not isinstance(stmt, ast.ClassDef):
                continue
            if stmt.name in BUILTIN_NAMES:
                self._add(stmt, "core.type.builtin_redefined", f"类型名不能使用内置名 {stmt.name!r}", "重命名类型")
                continue
            if stmt.name in class_nodes:
                self._add(stmt, "core.type.duplicate_def", f"类型 {stmt.name!r} 重复定义", "合并或重命名重复类型")
                continue
            class_nodes[stmt.name] = stmt
            if any(isinstance(body_stmt, ast.ClassDef) for body_stmt in stmt.body):
                self.enum_names.add(stmt.name)
            else:
                self.record_names.add(stmt.name)

        # Parse record declarations (fields may refer to other records/enums
        # declared later; cycles are checked below).
        for name, node in class_nodes.items():
            if name in self.record_names:
                fields: list[tuple[str, CoreType]] = []
                seen: set[str] = set()
                for body_stmt in node.body:
                    if not isinstance(body_stmt, ast.AnnAssign):
                        continue
                    assert isinstance(body_stmt.target, ast.Name)
                    fname = body_stmt.target.id
                    if fname in seen:
                        self._add(body_stmt, "core.type.duplicate_def", f"record {name} 字段 {fname!r} 重复定义", "重命名重复字段")
                        continue
                    seen.add(fname)
                    ftype = self._parse_type_node(body_stmt.annotation, field_context=True)
                    fields.append((fname, ftype))
                self.records[name] = fields

        # Parse enum declarations.
        for name, node in class_nodes.items():
            if name not in self.enum_names:
                continue
            variants: list[tuple[str, list[tuple[str, CoreType]], ast.AST]] = []
            seen_variants: set[str] = set()
            for variant_node in node.body:
                if not isinstance(variant_node, ast.ClassDef):
                    continue
                vname = variant_node.name
                if vname in seen_variants:
                    self._add(variant_node, "core.type.enum_duplicate", f"enum {name} 变体 {vname!r} 重复定义", "每个 variant 只能声明一次")
                    continue
                seen_variants.add(vname)
                fields: list[tuple[str, CoreType]] = []
                seen_fields: set[str] = set()
                for body_stmt in variant_node.body:
                    if isinstance(body_stmt, ast.Pass):
                        continue
                    if not isinstance(body_stmt, ast.AnnAssign):
                        continue
                    assert isinstance(body_stmt.target, ast.Name)
                    fname = body_stmt.target.id
                    if fname in seen_fields:
                        self._add(body_stmt, "core.type.duplicate_def", f"enum {name}.{vname} 字段 {fname!r} 重复定义", "重命名重复字段")
                        continue
                    seen_fields.add(fname)
                    ftype = self._parse_type_node(body_stmt.annotation, field_context=True)
                    fields.append((fname, ftype))
                variants.append((vname, fields, variant_node))
            self.enums[name] = variants

        # Reject record cycles (value layout cannot be recursive).
        def visit_record(rname: str, stack: list[str]) -> None:
            for _fname, ftype in self.records.get(rname, []):
                if ftype.kind != "record" or not ftype.name:
                    continue
                if ftype.name in stack:
                    cycle = " -> ".join([*stack, ftype.name])
                    self._add(class_nodes[rname], "core.type.record_cycle", f"record 存在递归/循环嵌套：{cycle}", "record 字段不能包含自身或相互引用；改成显式输入/输出或标量参数")
                    break
                visit_record(ftype.name, [*stack, ftype.name])

        for rname in sorted(self.records):
            visit_record(rname, [rname])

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
        if node.name in self.record_names or node.name in self.enum_names:
            self._add(node, "core.type.duplicate_def", f"函数 {node.name!r} 与类型同名", "重命名函数或类型")
            return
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
                params.append(self._parse_type_node(arg.annotation))

        if node.returns is None:
            self._add(node, "core.type.missing_annotation", f"函数 {node.name!r} 缺少返回类型标注", "在 -> 后标注 int/float/bool/list[T]")
            ret = ERROR
        else:
            ret = self._parse_type_node(node.returns)
            if ret.kind == "void":
                self._add(node.returns, "core.type.unknown_type", "void 不能作为函数返回类型", "改用标量/list/record/enum/Result/Option")
                ret = ERROR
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
        if isinstance(node, ast.Match):
            return self._check_match(node, env)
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
        val = self._expr(node.value, env, expected=sig.ret)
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

    def _write_attribute(self, target: ast.Attribute, value_type: CoreType, env: dict[str, VarInfo]) -> None:
        attrs: list[str] = []
        cur: ast.AST = target
        while isinstance(cur, ast.Attribute):
            attrs.append(cur.attr)
            cur = cur.value
        attrs.reverse()
        if not isinstance(cur, ast.Name):
            self._add(target, "core.type.record_field", "record 字段赋值目标必须从局部变量开始", "先把值赋给局部变量，再写 p.x 或 p.inner.x")
            return
        info = env.get(cur.id)
        if info is None:
            self._add(cur, "core.type.unbound_var", f"变量 {cur.id!r} 在使用前未初始化", "先赋值再访问字段")
            return
        cur_type = info.vtype
        if cur_type is ERROR:
            return
        for idx, attr in enumerate(attrs):
            if cur_type.kind != "record":
                self._add(target, "core.type.record_field", f"只有 record 支持字段访问/写入，实际类型为 {cur_type.display()}", "枚举请用 match 分支解构；record 字段使用固定字段名")
                return
            fields = dict(self.records.get(cur_type.name or "", []))
            if attr not in fields:
                self._add(target, "core.type.record_field", f"record {cur_type.name} 没有字段 {attr!r}", "改用已声明的固定字段名")
                return
            next_type = fields[attr]
            cur_type = next_type
        if value_type is ERROR or cur_type is ERROR:
            return
        if value_type is LIST_ANY:
            self._flag_untyped_list(target)
            return
        if value_type != cur_type:
            self._add(
                target,
                "core.type.assign_type",
                f"record 字段赋值类型不匹配：{cur.id}.{'.'.join(attrs)} 声明为 {cur_type.display()}，实际为 {value_type.display()}",
                "写入与字段声明类型一致的值",
            )

    def _check_assign(self, node: ast.Assign, env: dict[str, VarInfo]) -> None:
        target = node.targets[0]
        expected: Optional[CoreType] = None
        if isinstance(target, ast.Name) and target.id in env:
            expected = env[target.id].vtype
        value_type = self._expr(node.value, env, expected=expected)
        writable = self._expr_writable(node.value, env)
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
        elif isinstance(target, ast.Attribute):
            self._write_attribute(target, value_type, env)

    def _check_annassign(self, node: ast.AnnAssign, env: dict[str, VarInfo]) -> None:
        declared = self._parse_type_node(node.annotation)
        value_type = ERROR
        if node.value is None:
            self._add(node, "core.type.missing_initializer", "Core-1 局部变量标注必须同时初始化", "写成 x: T = 初值 或改在赋值处推断")
        else:
            value_type = self._expr(node.value, env, expected=declared if declared is not ERROR else None)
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
                self._add(node.annotation, "core.type.unknown_type", "void 不能作为变量类型", "改用标量、list、record/enum、Result/Option")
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
        target = node.target
        if isinstance(target, ast.Attribute):
            old_type = self._expr(target, env)
            rhs = self._expr(node.value, env)
            if old_type is ERROR or rhs is ERROR:
                return
            result = self._binop_result(node.op, old_type, rhs, node)
            if result is not ERROR and result != old_type:
                self._add(node, "core.type.assign_type", f"record 字段复合赋值结果类型不匹配：字段为 {old_type.display()}，结果变为 {result.display()}", "保持字段与运算结果类型一致")
                return
            self._write_attribute(target, result, env)
            return
        rhs = self._expr(node.value, env)
        if rhs is LIST_ANY:
            self._flag_untyped_list(node.value)
            rhs = ERROR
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

    def _check_match(self, node: ast.Match, env: dict[str, VarInfo]) -> Flow:
        subject = node.subject
        if not isinstance(subject, ast.Name):
            self._add(node, "core.type.match_subject", "match 分支对象必须是局部变量", "先把值赋给局部变量再 match")
            for case in node.cases:
                self._block(case.body, dict(env))
            return Flow(env, True, False)
        info = env.get(subject.id)
        if info is None:
            self._add(subject, "core.type.unbound_var", f"变量 {subject.id!r} 在使用前未初始化", "先赋值再 match")
            for case in node.cases:
                self._block(case.body, dict(env))
            return Flow(env, True, False)
        stype = info.vtype
        if stype is ERROR:
            for case in node.cases:
                self._block(case.body, dict(env))
            return Flow(env, True, False)
        if stype.kind not in ("enum", "result", "option"):
            self._add(node, "core.type.match_subject", f"match 只支持 enum/Result/Option 值，实际为 {stype.display()}", "标量用 if/elif；record 用字段访问；enum/Result/Option 用 match 穷尽分支")
            for case in node.cases:
                self._block(case.body, dict(env))
            return Flow(env, True, False)

        variants: list[tuple[str, list[CoreType]]] = []
        if stype.kind == "enum":
            for vname, fields, _vnode in self.enums.get(stype.name or "", []):
                variants.append((vname, [ft for _fn, ft in fields]))
        elif stype.kind == "result":
            variants = [("Ok", [stype.args[0]]), ("Err", [stype.args[1]])]
        else:
            variants = [("Some", [stype.args[0]]), ("Nothing", [])]
        vmap = {name: types for name, types in variants}
        seen: set[str] = set()
        falling_envs: list[dict[str, VarInfo]] = []
        returns_all = True
        for case in node.cases:
            pat = case.pattern
            vname: Optional[str] = None
            pat_fields: list[CoreType] = []
            if isinstance(pat, ast.MatchClass):
                cls = pat.cls
                if isinstance(cls, ast.Attribute) and isinstance(cls.value, ast.Name):
                    if stype.kind != "enum" or cls.value.id != stype.name:
                        self._add(pat, "core.type.match_pattern", f"match 分支类型不匹配：当前对象为 {stype.display()}，模式却是 {cls.value.id}.{cls.attr}", "按 match 对象的 enum 类型写变体模式")
                    elif cls.attr not in vmap:
                        self._add(pat, "core.type.enum_variant", f"enum {stype.name} 没有变体 {cls.attr!r}", "只使用已声明的 enum 变体")
                    else:
                        vname = cls.attr
                elif isinstance(cls, ast.Name):
                    expected_kind = "result" if cls.id in ("Ok", "Err") else "option" if cls.id in ("Some", "Nothing") else None
                    if expected_kind != stype.kind or cls.id not in vmap:
                        self._add(pat, "core.type.match_pattern", f"match 模式 {cls.id} 与对象类型 {stype.display()} 不匹配", "Result 用 Ok/Err，Option 用 Some/Nothing，enum 用 Enum.Variant")
                    else:
                        vname = cls.id
                else:
                    self._add(pat, "core.type.match_pattern", "不支持的 match 模式", "使用 Enum.Variant(...)/Ok(...)/Nothing() 位置模式")
            else:
                self._add(pat, "core.type.match_pattern", "Core-1 match 只支持类型变体位置模式", "改用 Enum.Variant(x)/Ok(v)/Nothing() 模式")

            if vname is not None:
                if vname in seen:
                    self._add(pat, "core.type.match_duplicate", f"match 分支变体 {vname!r} 重复", "每个变体只匹配一次")
                seen.add(vname)
                pat_fields = vmap[vname]
                if len(pat.patterns) != len(pat_fields):
                    self._add(pat, "core.type.match_pattern", f"match 变体 {vname} 需要 {len(pat_fields)} 个绑定，实际 {len(pat.patterns)} 个", "按变体字段数量绑定局部变量")
                if pat.kwd_attrs or pat.kwd_patterns:
                    self._add(pat, "core.type.match_pattern", "Core-1 match 不支持关键字字段模式", "改用位置模式 Variant(a, b)")
            case_env = dict(env)
            for idx, sub in enumerate(pat.patterns):
                if isinstance(sub, ast.MatchAs) and sub.pattern is None:
                    if sub.name is None:
                        continue
                    if sub.name in BUILTIN_NAMES:
                        self._add(sub, "core.type.builtin_redefined", f"match 绑定不能使用内置名 {sub.name!r}", "重命名绑定变量")
                    bind_type = pat_fields[idx] if idx < len(pat_fields) else ERROR
                    # Case-local binding shadows outer variables by value copy.
                    case_env[sub.name] = VarInfo(bind_type, writable=True, readonly_reason=None)
                else:
                    self._add(sub, "core.type.match_pattern", "Core-1 match 绑定只允许位置变量名（或 _ 忽略）", "写成 case Variant(x): / case Variant(_):")
            flow = self._block(case.body, case_env)
            if flow.fallthrough:
                falling_envs.append(flow.env)
            else:
                returns_all = returns_all and flow.returns
        missing = [name for name in vmap if name not in seen]
        if missing:
            self._add(node, "core.type.match_exhaustive", f"match 未覆盖全部变体，缺少：{', '.join(missing)}", "为每个 enum/Result/Option 变体写一个 case")
        if not falling_envs:
            return Flow(dict(env), False, returns_all)
        merged = falling_envs[0]
        for env_i in falling_envs[1:]:
            merged = self._merge_envs(merged, env_i)
        return Flow(merged, True, False)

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
    def _record_fields(self, name: str) -> dict[str, CoreType]:
        return dict(self.records.get(name, []))

    def _expr(self, node: ast.AST, env: dict[str, VarInfo], expected: Optional[CoreType] = None) -> CoreType:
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
            if node.id in self.records or node.id in self.enums:
                self._add(node, "core.type.builtin_arg", f"类型名 {node.id!r} 不能直接当作值使用", "构造 record 用 Point(...)，枚举用 Shape.Variant(...)")
                return ERROR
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
            body = self._expr(node.body, env, expected=expected)
            other = self._expr(node.orelse, env, expected=expected)
            if body is LIST_ANY and expected is not None and expected.kind == "list":
                body = expected
            if other is LIST_ANY and expected is not None and expected.kind == "list":
                other = expected
            if body is ERROR or other is ERROR:
                return ERROR
            if body != other:
                self._add(node, "core.type.ifexp_types", f"条件表达式两分支类型不一致：{body.display()} vs {other.display()}", "让两分支返回相同 Core-1 类型")
                return ERROR
            return body
        if isinstance(node, ast.Call):
            return self._check_call(node, env, expected=expected)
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
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in self.enums:
                self._add(node, "core.type.enum_variant", "enum 变体只能用于构造调用，不能直接作为值", "写成 Shape.Circle(...) 构造，分支用 match")
                return ERROR
            base = self._expr(node.value, env)
            if base is ERROR:
                return ERROR
            if base.kind == "record":
                fields = self._record_fields(base.name or "")
                if node.attr not in fields:
                    self._add(node, "core.type.record_field", f"record {base.name} 没有字段 {node.attr!r}", "改用已声明的固定字段名")
                    return ERROR
                return fields[node.attr]
            if base.kind == "enum":
                self._add(node, "core.type.record_field", f"enum 类型 {base.display()} 不支持直接字段访问，字段只能通过 match 解构", "用 match 分支绑定变体字段")
                return ERROR
            self._add(node, "core.type.record_field", f"只有 record 支持字段访问，实际类型为 {base.display()}", "标量/数组直接用变量和下标；record 字段用 p.x")
            return ERROR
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
                if t.kind not in SCALAR_TYPES:
                    self._add(elt, "core.type.list_element", f"list 元素只允许 int/float/bool 标量，实际为 {t.display()}", "record/enum 按值传递，不要放入数组")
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

    def _check_call(self, node: ast.Call, env: dict[str, VarInfo], expected: Optional[CoreType] = None) -> CoreType:
        func = node.func
        # Enum variant constructor: Shape.Circle(args)
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and func.value.id in self.enums:
                ename = func.value.id
                variant = None
                for vname, fields, _vnode in self.enums.get(ename, []):
                    if vname == func.attr:
                        variant = fields
                        break
                if variant is None:
                    self._add(func, "core.type.enum_variant", f"enum {ename} 没有变体 {func.attr!r}", "只构造已声明的 enum 变体")
                    for arg in node.args:
                        self._expr(arg, env)
                    return ERROR
                if len(node.args) != len(variant):
                    self._add(node, "core.type.enum_arity", f"enum 变体 {ename}.{func.attr} 需要 {len(variant)} 个参数，实际 {len(node.args)} 个", "按变体字段数量传参")
                for arg, (fname, ftype) in zip(node.args, variant):
                    at = self._expr(arg, env, expected=ftype)
                    if at is not ERROR and ftype is not ERROR and at != ftype:
                        self._add(arg, "core.type.arg_type", f"enum 变体 {ename}.{func.attr} 字段 {fname!r} 类型不匹配：期望 {ftype.display()}，实际 {at.display()}", "传入与变体字段声明一致的类型")
                for arg in node.args[len(variant):]:
                    self._expr(arg, env)
                return ENUM(ename)
            if isinstance(func.value, ast.Name):
                base = env.get(func.value.id)
                if base is None:
                    self._add(func, "core.effect.unknown_call", f"调用了未声明的类型/函数 {func.value.id!r}", "只允许调用 enum 变体构造器、record 构造器或顶层函数")
                else:
                    self._add(func, "core.effect.unknown_call", f"Core-1 不支持属性方法调用 {func.value.id}.{func.attr}", "改为顶层纯函数 + 显式参数")
            else:
                self._add(func, "core.effect.unknown_call", "Core-1 不支持动态属性调用", "只调用顶层函数、record/enum 构造器或白名单内置函数")
            for arg in node.args:
                self._expr(arg, env)
            return ERROR
        if not isinstance(func, ast.Name):
            self._add(node, "core.effect.unknown_call", "Core-1 只允许调用函数名或受支持构造器", "改为顶层函数/内置函数调用")
            for arg in node.args:
                self._expr(arg, env)
            return ERROR
        name = func.id

        # Result / Option constructors with contextual expected type.
        if name in ("Ok", "Err", "Some", "Nothing"):
            needed_kind = "result" if name in ("Ok", "Err") else "option"
            expected_ok = expected is not None and expected.kind == needed_kind
            arg_types = [self._expr(arg, env) for arg in node.args]
            if not expected_ok:
                code = "core.type.untyped_result" if needed_kind == "result" else "core.type.untyped_option"
                self._add(node, code, f"{name}() 缺少明确的 {'Result[T, E]' if needed_kind == 'result' else 'Option[T]'} 类型上下文", "在变量标注、函数返回值或参数位置写明 Result[...] / Option[...] 类型")
                return ERROR
            assert expected is not None
            arity_needed = 0 if name == "Nothing" else 1
            if len(node.args) != arity_needed:
                self._add(node, "core.type.arity", f"{name} 需要 {arity_needed} 个参数，实际 {len(node.args)} 个", f"按 {name} 构造签名传参")
                return expected
            if name == "Nothing":
                return expected
            if name in ("Ok", "Err"):
                payload_expected = expected.args[0] if name == "Ok" else expected.args[1]
            else:
                payload_expected = expected.args[0]
            # Re-check argument with expected payload for nested constructors.
            at = self._expr(node.args[0], env, expected=payload_expected)
            if at is LIST_ANY:
                self._flag_untyped_list(node.args[0])
                return expected
            if at is not ERROR and payload_expected is not ERROR and at != payload_expected:
                self._add(node.args[0], "core.type.arg_type", f"{name} 载荷类型不匹配：期望 {payload_expected.display()}，实际 {at.display()}", "传入与 Result/Option 类型参数一致的值")
            return expected

        # Record constructor: Point(...)
        if name in self.records:
            fields = self.records[name]
            if len(node.args) != len(fields):
                self._add(node, "core.type.record_arity", f"record {name} 需要 {len(fields)} 个字段参数，实际 {len(node.args)} 个", "按 record 字段顺序传参")
            for arg, (fname, ftype) in zip(node.args, fields):
                at = self._expr(arg, env, expected=ftype)
                if at is ERROR or ftype is ERROR:
                    continue
                if at is LIST_ANY:
                    self._flag_untyped_list(arg)
                    continue
                if at != ftype:
                    self._add(arg, "core.type.arg_type", f"record {name} 字段 {fname!r} 类型不匹配：期望 {ftype.display()}，实际 {at.display()}", "传入与字段声明一致的类型")
            for arg in node.args[len(fields):]:
                self._expr(arg, env)
            return RECORD(name)

        if name in ("range", "len", "print", "print_int", "print_float", "print_bool", "input_int", "input_float", "input_int_array", "input_float_array", "print_int_array", "print_float_array", "int", "float", "bool", "abs"):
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
            if name in ("print_int", "print_float", "print_bool", "print"):
                if self.current_func is None or self.current_func.name != "main":
                    self._add(node, "core.effect.pure_function", f"纯函数内禁止调用 {name}（外部效应只允许出现在 main 入口）", f"把 {name} 移到 main，纯函数只返回计算结果")
                if not arity(1):
                    return VOID
                if args[0] is ERROR:
                    return VOID
                expected_scalar = {"print_int": "int", "print_float": "float", "print_bool": "bool"}.get(name)
                if expected_scalar is not None:
                    if args[0].kind != expected_scalar:
                        self._add(node, "core.type.builtin_arg", f"{name} 需要 {expected_scalar} 参数，实际为 {args[0].display()}", f"传入 {expected_scalar} 值")
                elif args[0].kind not in SCALAR_TYPES:
                    self._add(node, "core.type.builtin_arg", f"print 只接受 int/float/bool 标量，实际为 {args[0].display()}", "在边界层格式化字符串/容器")
                return VOID
            if name in ("input_int", "input_float"):
                if self.current_func is None or self.current_func.name != "main":
                    self._add(node, "core.effect.pure_function", f"纯函数内禁止调用 {name}（输入边界只允许出现在 main 入口）", f"把 {name} 移到 main，再通过参数传给纯函数")
                if not arity(0):
                    return INT if name == "input_int" else FLOAT
                return INT if name == "input_int" else FLOAT
            if name in ("input_int_array", "input_float_array"):
                result_type = LIST("int") if name == "input_int_array" else LIST("float")
                if self.current_func is None or self.current_func.name != "main":
                    self._add(node, "core.effect.pure_function", f"纯函数内禁止调用 {name}（输入边界只允许出现在 main 入口）", f"把 {name} 移到 main，再通过参数传给纯函数")
                if not arity(1):
                    return result_type
                if args[0] is not ERROR and args[0].kind != "int":
                    self._add(node, "core.type.arg_type", f"{name} 的数组长度必须是 int，实际为 {args[0].display()}", "先读取整数长度，例如 n = input_int(); xs = input_int_array(n)")
                return result_type
            if name in ("print_int_array", "print_float_array"):
                expected = "list[int]" if name == "print_int_array" else "list[float]"
                if self.current_func is None or self.current_func.name != "main":
                    self._add(node, "core.effect.pure_function", f"纯函数内禁止调用 {name}（输出边界只允许出现在 main 入口）", f"把 {name} 移到 main，纯函数只返回计算结果")
                if not arity(1):
                    return VOID
                if args[0] is not ERROR:
                    if args[0].kind != "list" or args[0].display() != expected:
                        self._add(node, "core.type.builtin_arg", f"{name} 需要 {expected} 参数，实际为 {args[0].display()}", f"传入 {expected} 数组")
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
            args = [self._expr(arg, env) for arg in node.args]
            for idx, arg_type in enumerate(args):
                if arg_type is LIST_ANY:
                    self._flag_untyped_list(node.args[idx])
            if name in env:
                self._add(node, "core.effect.unknown_call", f"不能调用局部变量 {name!r}（Core-1 只允许调用顶层函数）", "改为调用顶层 def 函数")
            else:
                self._add(node, "core.effect.unknown_call", f"调用了未声明的函数 {name!r}", "先定义顶层函数，或只使用白名单内置函数")
            return ERROR
        if len(node.args) != len(sig.params):
            for arg in node.args:
                self._expr(arg, env)
            self._add(node, "core.type.arity", f"函数 {name!r} 需要 {len(sig.params)} 个参数，实际 {len(node.args)} 个", "按函数定义传参")
            return sig.ret
        for arg_node, param_type in zip(node.args, sig.params):
            arg_type = self._expr(arg_node, env, expected=param_type)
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
