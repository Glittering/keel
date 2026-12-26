"""Core-1 v0 syntax validation (static AST only; never executes user code)."""

from __future__ import annotations

import ast
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

CORE_VERSION = 1

# Single source of truth for rule codes. docs/CORE1_SPEC.md must document every
# code (enforced by tests/test_m9_core_spec.py).
SYNTAX_RULE_CODES: tuple[str, ...] = (
    "core.syntax.python_syntax",
    "core.syntax.import",
    "core.syntax.class",
    "core.syntax.lambda",
    "core.syntax.comprehension",
    "core.syntax.yield",
    "core.syntax.function_signature",
    "core.syntax.function_nested",
    "core.syntax.decorator",
    "core.syntax.try",
    "core.syntax.with",
    "core.syntax.raise",
    "core.syntax.assert",
    "core.syntax.async",
    "core.syntax.dict_set",
    "core.syntax.tuple",
    "core.syntax.literal",
    "core.syntax.attribute",
    "core.syntax.banned_name",
    "core.syntax.global_nonlocal",
    "core.syntax.delete",
    "core.syntax.slice",
    "core.syntax.operator",
    "core.syntax.call",
    "core.syntax.for_iter",
    "core.syntax.else_clause",
    "core.syntax.top_level",
    "core.syntax.named_expr",
    "core.syntax.match",
    "core.syntax.statement",
    "core.syntax.type_annotation",
    "core.syntax.loop_control",
)

_ALLOWED_BIN_OPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
)
_ALLOWED_UNARY_OPS = (ast.UAdd, ast.USub, ast.Not)
_ALLOWED_COMPARE_OPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
)
_ALLOWED_AUG_OPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
)
_ALLOWED_SCALAR_TYPES = ("int", "float", "bool")
_BANNED_NAMES = {
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "eval",
    "exec",
    "getattr",
    "globals",
    "help",
    "input",
    "locals",
    "memoryview",
    "object",
    "open",
    "setattr",
    "super",
    "type",
    "vars",
}


@dataclass(frozen=True)
class Diagnostic:
    code: str
    line: int
    col: int
    reason: str
    hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _loc(node: ast.AST) -> tuple[int, int]:
    return int(getattr(node, "lineno", 1) or 1), int(getattr(node, "col_offset", 0) or 0) + 1


class _CoreSyntaxChecker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.diagnostics: list[Diagnostic] = []
        self.function_depth = 0
        self.loop_depth = 0
        self.declared_types: set[str] = set()
        self.enum_names: set[str] = set()

    def _add(self, node: ast.AST, code: str, reason: str, hint: str) -> None:
        line, col = _loc(node)
        self.diagnostics.append(Diagnostic(code=code, line=line, col=col, reason=reason, hint=hint))

    @staticmethod
    def _field_body_ok(body: list[ast.stmt], allow_pass: bool) -> bool:
        if not body:
            return False
        if allow_pass and len(body) == 1 and isinstance(body[0], ast.Pass):
            return True
        for stmt in body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is None):
                return False
        return True

    def _classify_class(self, node: ast.ClassDef) -> Optional[str]:
        if self.function_depth > 0:
            return None
        if node.decorator_list or node.bases or node.keywords:
            return None
        body = node.body
        if not body:
            return None
        if any(isinstance(stmt, ast.ClassDef) for stmt in body):
            if not all(isinstance(stmt, ast.ClassDef) for stmt in body):
                return None
            for variant in body:
                if variant.decorator_list or variant.bases or variant.keywords:
                    return None
                if not self._field_body_ok(variant.body, allow_pass=True):
                    return None
            return "enum"
        if self._field_body_ok(body, allow_pass=False):
            return "record"
        return None

    def check_module(self, module: ast.Module) -> None:
        for stmt in module.body:
            if isinstance(stmt, ast.ClassDef):
                kind = self._classify_class(stmt)
                if kind is not None:
                    self.declared_types.add(stmt.name)
                    if kind == "enum":
                        self.enum_names.add(stmt.name)
        for stmt in module.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.ClassDef)):
                # Still visit it so a more specific diagnostic (e.g. import) is
                # reported alongside the top-level rule.
                self._add(
                    stmt,
                    "core.syntax.top_level",
                    "Core-1 顶层只允许函数定义（含 main）或 record/enum 声明，不允许顶层执行语句",
                    "把顶层逻辑移入 main() 或顶层函数定义中",
                )
            self.visit(stmt)

    def visit_Import(self, node: ast.Import) -> None:
        self._add(node, "core.syntax.import", "Core-1 不允许 import 语句（M9 v0 无模块导入）", "移除 import；需要外部能力时使用规范声明的 extern 边界")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._add(node, "core.syntax.import", "Core-1 不允许 from ... import 语句（M9 v0 无模块导入）", "移除 import；需要外部能力时使用规范声明的 extern 边界")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        kind = self._classify_class(node)
        if kind is None:
            self._add(node, "core.syntax.class", "Core-1 只支持固定字段 record 或标签联合 enum 声明，不支持普通 class/继承/装饰器", "改成 class Point: x: int / y: int 形式，或 class Shape: 内嵌变体 class")
            return
        if kind == "record":
            for stmt in node.body:
                assert isinstance(stmt, ast.AnnAssign)
                self._check_name(stmt.target)
                self._visit_annotation(stmt.annotation)
            return
        for variant in node.body:
            assert isinstance(variant, ast.ClassDef)
            self._check_name(ast.Name(id=variant.name, lineno=variant.lineno, col_offset=variant.col_offset, ctx=ast.Load()))
            for stmt in variant.body:
                if isinstance(stmt, ast.Pass):
                    continue
                assert isinstance(stmt, ast.AnnAssign)
                self._check_name(stmt.target)
                self._visit_annotation(stmt.annotation)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._add(node, "core.syntax.lambda", "Core-1 不支持 lambda/闭包", "改写成顶层 def 函数并显式传参")

    def _visit_comprehension(self, node: ast.AST) -> None:
        self._add(node, "core.syntax.comprehension", "Core-1 不支持列表/字典/集合推导式和生成器表达式", "改写成显式 for/while 循环和数组操作")

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_DictComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension

    def visit_Yield(self, node: ast.Yield) -> None:
        self._add(node, "core.syntax.yield", "Core-1 不支持生成器（yield）", "返回数组/list 或用显式状态对象表达迭代")

    def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
        self.visit_Yield(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self.function_depth > 0:
            self._add(
                node,
                "core.syntax.function_nested",
                "Core-1 只允许顶层函数，不支持嵌套函数/闭包",
                "把内部函数提到顶层并显式传参",
            )
        if node.decorator_list:
            self._add(
                node,
                "core.syntax.decorator",
                "Core-1 不支持函数装饰器",
                "移除装饰器，把逻辑写进函数体",
            )
        args = node.args
        bad_signature = bool(
            getattr(args, "posonlyargs", [])
            or args.defaults
            or args.kwonlyargs
            or any(d is not None for d in args.kw_defaults)
            or args.vararg is not None
            or args.kwarg is not None
        )
        if bad_signature:
            self._add(
                node,
                "core.syntax.function_signature",
                "Core-1 函数签名只支持普通位置参数与类型标注，不支持默认参数/*args/**kwargs/仅关键字参数",
                "改为显式位置参数并在调用处传全部实参；类型缺失后续由语义检查报出",
            )
        # Annotations are optional at syntax level (M9-S2 enforces types), but
        # when present they must use the Core-1 scalar/list forms.
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None:
                self._visit_annotation(arg.annotation)
        if args.vararg is not None and args.vararg.annotation is not None:
            self._visit_annotation(args.vararg.annotation)
        if args.kwarg is not None and args.kwarg.annotation is not None:
            self._visit_annotation(args.kwarg.annotation)
        if node.returns is not None:
            self._visit_annotation(node.returns)

        self.function_depth += 1
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.function_depth -= 1

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._add(node, "core.syntax.async", "Core-1 不支持 async/await/异步函数", "把异步逻辑留在 CPython 边界；Core-1 只写同步纯计算")

    def visit_Await(self, node: ast.Await) -> None:
        self._add(node, "core.syntax.async", "Core-1 不支持 async/await/异步函数", "把异步逻辑留在 CPython 边界；Core-1 只写同步纯计算")

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._add(node, "core.syntax.async", "Core-1 不支持 async/await/异步函数", "把异步逻辑留在 CPython 边界")

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self._add(node, "core.syntax.async", "Core-1 不支持 async/await/异步函数", "把异步逻辑留在 CPython 边界")

    def visit_Try(self, node: ast.Try) -> None:
        self._add(node, "core.syntax.try", "Core-1 v0 不支持 try/except/finally", "用显式检查和 Result/错误返回表达；异常留在 CPython 边界")

    def visit_TryStar(self, node: ast.TryStar) -> None:  # Python 3.11+
        self.visit_Try(node)

    def visit_With(self, node: ast.With) -> None:
        self._add(node, "core.syntax.with", "Core-1 v0 不支持 with 语句", "把资源管理留在 CPython/FFI 边界；核心只写纯计算")

    def visit_Raise(self, node: ast.Raise) -> None:
        self._add(node, "core.syntax.raise", "Core-1 v0 不支持 raise 语句", "使用显式错误返回/Result；异常留在边界层")

    def visit_Assert(self, node: ast.Assert) -> None:
        self._add(node, "core.syntax.assert", "Core-1 不支持 assert 语句", "用 if 条件和显式错误返回表达检查")

    def visit_Global(self, node: ast.Global) -> None:
        self._add(node, "core.syntax.global_nonlocal", "Core-1 禁止 global/nonlocal 可变共享状态", "把状态作为显式参数传入并返回新值")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self._add(node, "core.syntax.global_nonlocal", "Core-1 禁止 global/nonlocal 可变共享状态", "把状态作为显式参数传入并返回新值")

    def visit_Delete(self, node: ast.Delete) -> None:
        self._add(node, "core.syntax.delete", "Core-1 不支持 del 语句", "用局部变量重新赋值或缩小作用域表达")

    def visit_Return(self, node: ast.Return) -> None:
        if self.function_depth <= 0:
            self._add(node, "core.syntax.loop_control", "return 只能出现在函数体内", "把返回逻辑放进顶层函数")
        if node.value is not None:
            self.visit(node.value)

    def visit_Break(self, node: ast.Break) -> None:
        if self.loop_depth <= 0:
            self._add(node, "core.syntax.loop_control", "break 只能出现在循环体内", "把 break 放进 while/for 循环")

    def visit_Continue(self, node: ast.Continue) -> None:
        if self.loop_depth <= 0:
            self._add(node, "core.syntax.loop_control", "continue 只能出现在循环体内", "把 continue 放进 while/for 循环")

    def visit_Assign(self, node: ast.Assign) -> None:
        if len(node.targets) != 1:
            self._add(node, "core.syntax.tuple", "Core-1 不支持链式/元组解包赋值", "拆成多次单变量赋值")
        for target in node.targets:
            self._check_target(target)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if not isinstance(node.target, ast.Name):
            self._add(node, "core.syntax.attribute", "Core-1 注解赋值只允许给局部变量（Name）标注类型", "先声明局部变量，再访问/写入数组元素")
        self._visit_annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if not isinstance(node.op, _ALLOWED_AUG_OPS):
            self._add(node, "core.syntax.operator", "Core-1 不支持该复合赋值运算符", "改用 + - * / // % 或显式表达式")
        self._check_target(node.target)
        self.visit(node.value)

    def _check_target(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self._check_name(target)
            return
        if isinstance(target, ast.Subscript):
            self.visit(target)
            return
        if isinstance(target, ast.Attribute) and self._rooted_in_name(target):
            self.visit(target)
            return
        if isinstance(target, ast.Attribute):
            self.visit(target)
            return
        self._add(target, "core.syntax.tuple", "Core-1 赋值目标只允许单个变量、数组下标或 record 字段", "拆成多次单变量/数组元素/字段赋值")

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        for stmt in [*node.body, *node.orelse]:
            self.visit(stmt)

    def visit_While(self, node: ast.While) -> None:
        if node.orelse:
            self._add(node, "core.syntax.else_clause", "Core-1 不支持 while ... else", "把循环后的逻辑移到循环外并用标志变量表达")
            for stmt in node.orelse:
                self.visit(stmt)
        self.visit(node.test)
        self.loop_depth += 1
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.loop_depth -= 1

    def visit_For(self, node: ast.For) -> None:
        if node.orelse:
            self._add(node, "core.syntax.else_clause", "Core-1 不支持 for ... else", "把循环后的逻辑移到循环外并用标志变量表达")
            for stmt in node.orelse:
                self.visit(stmt)
        if not isinstance(node.target, ast.Name):
            self._add(node, "core.syntax.tuple", "Core-1 for 循环变量必须是单个 Name", "用单变量索引并在循环体内读取数组元素")
        else:
            self._check_name(node.target)
        if not (
            isinstance(node.iter, ast.Call)
            and isinstance(node.iter.func, ast.Name)
            and node.iter.func.id == "range"
            and not node.iter.keywords
        ):
            self._add(node, "core.syntax.for_iter", "Core-1 v0 的 for 只允许 for i in range(...)", "改成 for i in range(len(xs)): 并用 xs[i] 访问数组")
        # Do not visit iter.func as a generic call (range is the only allowed
        # for-iterator); still visit range arguments for literal/name checks.
        if isinstance(node.iter, ast.Call):
            for arg in node.iter.args:
                self.visit(arg)
        self.loop_depth += 1
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self.loop_depth -= 1

    def visit_Expr(self, node: ast.Expr) -> None:
        if not isinstance(node.value, ast.Call):
            self._add(node, "core.syntax.statement", "Core-1 表达式语句只允许函数调用（如 print）", "把该表达式赋给变量或改写成显式调用")
        self.visit(node.value)

    def visit_Pass(self, node: ast.Pass) -> None:
        self._add(node, "core.syntax.statement", "Core-1 v0 不支持 pass 空语句", "用显式 no-op 表达式或删除空语句")

    def visit_Match(self, node: ast.Match) -> None:
        if not isinstance(node.subject, ast.Name):
            self._add(node, "core.syntax.match", "Core-1 match 只支持对单个变量做 enum/Result/Option 分支（subject 必须是变量名）", "先把值赋给局部变量，再写 case Shape.Circle(r): / case Ok(v): / case Nothing():")
            self.visit(node.subject)
        else:
            self._check_name(node.subject)
        if not node.cases:
            self._add(node, "core.syntax.match", "Core-1 match 至少需要一个 case", "列出 enum/Result/Option 的全部 variant 分支")
            return
        for case in node.cases:
            pat = case.pattern
            valid = False
            if case.guard is None and isinstance(pat, ast.MatchClass):
                cls = pat.cls
                if isinstance(cls, ast.Attribute) and isinstance(cls.value, ast.Name):
                    self._check_name(cls.value)
                    valid = self._rooted_in_name(cls)
                elif isinstance(cls, ast.Name) and cls.id in ("Ok", "Err", "Some", "Nothing"):
                    self._check_name(cls)
                    valid = True
                for sub in pat.patterns:
                    if isinstance(sub, ast.MatchAs) and sub.pattern is None:
                        if sub.name is not None:
                            self._check_name(ast.Name(id=sub.name, lineno=sub.lineno, col_offset=sub.col_offset, ctx=ast.Load()))
                    else:
                        valid = False
                if pat.kwd_attrs or pat.kwd_patterns:
                    valid = False
            if not valid:
                self._add(case.pattern, "core.syntax.match", "Core-1 match 只允许 case Shape.Circle(r): / case Ok(v): / case Nothing(): 这类位置模式", "移除 guard、字面量、通配 _、OR 模式，改用枚举/Result/Option 变体绑定")
            for stmt in case.body:
                self.visit(stmt)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._add(node, "core.syntax.named_expr", "Core-1 不支持海象运算符 :=", "先单独赋值给变量，再在条件中使用")

    def generic_visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.stmt):
            self._add(node, "core.syntax.statement", f"Core-1 不支持语句 {type(node).__name__}", "改写为 Core-1 支持的基础语句")
            return
        super().generic_visit(node)

    def _annotation_ok(self, annotation: ast.AST) -> bool:
        if isinstance(annotation, ast.Name):
            return annotation.id in _ALLOWED_SCALAR_TYPES or annotation.id in self.declared_types
        if isinstance(annotation, ast.Subscript) and isinstance(annotation.value, ast.Name):
            head = annotation.value.id
            if head == "list":
                sl = annotation.slice
                return isinstance(sl, ast.Name) and (sl.id in _ALLOWED_SCALAR_TYPES or sl.id in self.declared_types)
            if head == "Option":
                return self._annotation_ok(annotation.slice)
            if head == "Result":
                sl = annotation.slice
                if isinstance(sl, ast.Tuple) and len(sl.elts) == 2:
                    return self._annotation_ok(sl.elts[0]) and self._annotation_ok(sl.elts[1])
        return False

    def _visit_annotation(self, annotation: ast.AST) -> None:
        if self._annotation_ok(annotation):
            return
        self._add(
            annotation,
            "core.syntax.type_annotation",
            "Core-1 类型标注只允许 int/float/bool、已声明 record/enum、list[标量] 或 Result[T, E]/Option[T]",
            "改为受支持的类型标注；str/dict 等复杂类型留给边界层",
        )

    def visit_Name(self, node: ast.Name) -> None:
        self._check_name(node)

    def _check_name(self, node: ast.Name) -> None:
        if node.id in _BANNED_NAMES or node.id.startswith("__"):
            self._add(
                node,
                "core.syntax.banned_name",
                f"Core-1 禁止使用动态/反射/系统名称 {node.id!r}",
                "改用显式纯计算函数；I/O、反射、动态执行必须留在边界层",
            )

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if isinstance(value, bool) or isinstance(value, (int, float)):
            if isinstance(value, complex):
                self._add(node, "core.syntax.literal", "Core-1 不支持复数常量", "改用 int/float/bool 字面量")
            return
        self._add(
            node,
            "core.syntax.literal",
            f"Core-1 v0 只允许 int/float/bool 字面量，不支持 {type(value).__name__}（含 str/None/bytes）",
            "移除非数值常量；字符串/None/容器留给 M10 或边界层",
        )

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if not isinstance(node.op, _ALLOWED_BIN_OPS):
            self._add(node, "core.syntax.operator", "Core-1 只允许 + - * / // % 二元运算", "改用受支持运算符或基础函数")
        self.visit(node.left)
        self.visit(node.right)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if not isinstance(node.op, _ALLOWED_UNARY_OPS):
            self._add(node, "core.syntax.operator", "Core-1 一元运算只允许 + - not", "改用受支持一元运算")
        self.visit(node.operand)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        for value in node.values:
            self.visit(value)

    def visit_Compare(self, node: ast.Compare) -> None:
        if any(not isinstance(op, _ALLOWED_COMPARE_OPS) for op in node.ops):
            self._add(node, "core.syntax.operator", "Core-1 比较只允许 == != < <= > >=", "避免 in/is/not in 等动态比较；改用显式循环/判断")
        self.visit(node.left)
        for comparator in node.comparators:
            self.visit(comparator)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.visit(node.test)
        self.visit(node.body)
        self.visit(node.orelse)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name):
            self._check_name(node.func)
        elif isinstance(node.func, ast.Attribute) and self._rooted_in_name(node.func):
            self.visit(node.func)
        else:
            if isinstance(node.func, ast.Attribute):
                self.visit(node.func)
            self._add(node, "core.syntax.call", "Core-1 只允许调用普通函数名、record 构造器、enum 变体构造器或白名单内置函数", "改成顶层函数/record/enum 变体调用，避免其他属性动态调用")
        if node.keywords:
            self._add(node, "core.syntax.call", "Core-1 函数调用不支持关键字参数", "按位置传参")
        if any(isinstance(arg, ast.Starred) for arg in node.args):
            self._add(node, "core.syntax.call", "Core-1 函数调用不支持 *args 展开", "逐个显式传参")
        if isinstance(node.func, ast.Attribute) and not self._rooted_in_name(node.func):
            pass
        for arg in node.args:
            self.visit(arg)

    def visit_Starred(self, node: ast.Starred) -> None:
        self._add(node, "core.syntax.call", "Core-1 不支持 * 展开/解包", "改用显式变量/下标访问")

    def visit_Subscript(self, node: ast.Subscript) -> None:
        self.visit(node.value)
        self.visit(node.slice)

    def visit_Slice(self, node: ast.Slice) -> None:
        self._add(node, "core.syntax.slice", "Core-1 v0 不支持切片 xs[a:b]", "改用 for i in range(start, end) 并访问 xs[i]")

    def visit_List(self, node: ast.List) -> None:
        for elt in node.elts:
            self.visit(elt)

    def visit_Tuple(self, node: ast.Tuple) -> None:
        self._add(node, "core.syntax.tuple", "Core-1 v0 不支持元组/多返回值", "用多个标量变量、数组或固定记录表达")

    def visit_Dict(self, node: ast.Dict) -> None:
        self._add(node, "core.syntax.dict_set", "Core-1 v0 不支持 dict 字面量", "M10 才支持 typed dict；当前用数组/显式数据表达")

    def visit_Set(self, node: ast.Set) -> None:
        self._add(node, "core.syntax.dict_set", "Core-1 v0 不支持 set 字面量", "M10 才支持集合；当前用数组/显式数据表达")

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self._add(node, "core.syntax.literal", "Core-1 v0 不支持字符串/f-string", "移到边界层格式化输出，Core-1 内只传数值")

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        self._add(node, "core.syntax.literal", "Core-1 v0 不支持字符串/f-string", "移到边界层格式化输出，Core-1 内只传数值")

    def _rooted_in_name(self, node: ast.AST) -> bool:
        cur = node
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        return isinstance(cur, ast.Name)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._rooted_in_name(node):
            cur: ast.AST = node
            while isinstance(cur, ast.Attribute):
                if cur.attr.startswith("__") or cur.attr in _BANNED_NAMES:
                    self._add(cur, "core.syntax.banned_name", f"Core-1 禁止访问动态/系统属性 {cur.attr!r}", "只访问已声明 record 的固定字段或 enum 变体名")
                cur = cur.value
            assert isinstance(cur, ast.Name)
            self._check_name(cur)
            return
        self._add(node, "core.syntax.attribute", "Core-1 不支持对非变量表达式做属性访问 obj.attr", "先赋给局部变量；只允许 record 字段和 enum 变体访问")


def validate_source(source: str, filename: str = "<string>") -> list[Diagnostic]:
    """Return Core-1 syntax diagnostics; never executes source."""

    try:
        module = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        line = int(exc.lineno or 1)
        col = int(exc.offset or 1)
        return [
            Diagnostic(
                code="core.syntax.python_syntax",
                line=line,
                col=col,
                reason=f"Python 语法错误：{exc.msg}",
                hint="先修正 Python 语法，再让 keel core check 检查 Core-1 约束",
            )
        ]
    checker = _CoreSyntaxChecker()
    checker.check_module(module)
    unique: dict[tuple[str, int, int], Diagnostic] = {}
    for diag in checker.diagnostics:
        unique.setdefault((diag.code, diag.line, diag.col), diag)
    return sorted(unique.values(), key=lambda d: (d.line, d.col, d.code))


def validate_file(path: str | Path) -> list[Diagnostic]:
    p = Path(path)
    source = p.read_text(encoding="utf-8")
    return validate_source(source, filename=str(p))


def render_result(path: str | Path, diagnostics: list[Diagnostic], as_json: bool = False) -> str:
    import json

    payload = {
        "schema": "keel.m9.corecheck.v1",
        "core_version": CORE_VERSION,
        "ok": not diagnostics,
        "file": str(path),
        "diagnostics": [d.to_dict() for d in diagnostics],
    }
    if as_json:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if not diagnostics:
        return f"Core-1 检查通过：{path}"
    lines = [f"Core-1 检查失败：{path}（{len(diagnostics)} 个问题）"]
    for d in diagnostics:
        lines.append(f"  {d.line}:{d.col} [{d.code}] {d.reason}")
        lines.append(f"    改法：{d.hint}")
    return "\n".join(lines)
