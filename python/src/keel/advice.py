"""M5 advice engine: pick real hotspots and explain (in plain Chinese) what to do.

Pure, offline and deterministic: this module only parses the user's source and
looks at a RunRecord. It never executes user code, never calls an LLM and never
modifies files.

The result is stored on the RunRecord under `advice` (schema
`keel.m5.advice.v1`) and rendered by `report.py`:

    {
      "schema": "keel.m5.advice.v1",
      "available": bool,               # profile present and baseline ok
      "accelerated": [ {...}, ... ],   # kernels used / written this run
      "not_accelerated": [ {...}, ... ],  # hotspots with reason + suggestion
    }

Each `not_accelerated` entry:

    {"function", "file", "line", "self_ms", "share", "calls",
     "category", "reason",            # plain Chinese explanation
     "internal_reason",               # raw optimizer message for debugging
     "suggestion": {"summary", "before", "after", "est_gain"} | None}
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

SCHEMA = "keel.m5.advice.v1"
DEFAULT_TOP_N = 5

# Internal optimizer messages -> plain Chinese explanation.
_REASON_ZH: list[tuple[str, str]] = [
    ("decorated functions are not supported", "函数上有装饰器（@...），目前只编译没有装饰器的普通函数"),
    ("only plain `def` functions", "只支持普通的 def 函数"),
    ("only simple positional parameters", "函数参数里有 *args / **kwargs / 仅关键字参数，目前只支持普通位置参数"),
    ("parameters with default values", "函数参数带默认值，目前只支持没有默认值的 def f(a, b)"),
    ("only 1 or 2 positional numeric arguments", "函数参数不是 1~2 个，目前只支持 1 个或 2 个参数的数值循环"),
    ("function body must be", "函数体必须是「float 累加器初始化 + 一个 for 循环 + return 累加器」三句，当前写法不符合"),
    ("first statement must assign a numeric accumulator", "函数第一句不是「累加器 = 0.0」这样的初始化"),
    ("accumulator initial value must be a float literal", "累加器初值必须是浮点字面量（比如 0.0；写 0 是整数，C 内核无法保证结果完全一致）"),
    ("accumulator name shadows", "累加器变量名和函数参数重名了"),
    ("second statement must be a single `for` loop", "函数第二句不是一个单独的 for 循环"),
    ("zip loop must unpack one variable per iterable", "zip 循环的解包变量个数和参数个数对不上"),
    ("zip loop must iterate over all function parameters exactly once", "zip 必须把函数的每个参数各迭代一次"),
    ("single-iterable loop must bind exactly one variable", "单参数循环只能用一个循环变量"),
    ("loop iterable must be the function's only parameter", "循环的对象必须是函数的参数"),
    ("loop variable names must be distinct", "循环变量重名了"),
    ("loop variables must not shadow", "循环变量名和参数或累加器重名了"),
    ("loop body must be exactly one accumulator update", "循环体里只能有一条「累加器 += 表达式」语句（不能有 if、多条语句或 else）"),
    ("loop body must be exactly `accumulator += <numeric expression>`", "循环体必须是「累加器 += 数值表达式」的形式"),
    ("last statement must be `return <accumulator>`", "函数最后一句必须是 return 累加器"),
    ("loop body is empty", "循环体是空的"),
    ("expression references non-loop name", "循环里的表达式引用了循环变量以外的变量（比如外部常量），C 内核暂时不支持"),
    ("only numeric constants are supported", "表达式里有非数字常量（如字符串），无法编译"),
    ("only +, - and * numeric expressions", "表达式里有 + - * 以外的运算（如 /、**），目前不支持"),
    ("only unary + / - are supported", "表达式里有不支持的运算符"),
    ("attribute access is not supported", "循环里有对象属性访问（如 x.attr），C 内核无法保证与 Python 完全一致"),
    ("function calls are not supported in the hot loop", "循环里每圈都在调用函数，C 内核无法安全内联任意 Python 函数调用"),
    ("subscripts are not supported in the hot loop", "循环里有下标查找（如 a[i] 或 r[\"key\"]），C 内核无法保证与 Python 完全一致"),
    ("unsupported expression node", "循环表达式里有当前不支持的语法结构"),
    ("loop iterable", "for 循环的对象不是函数参数"),
    ("zip arguments must be", "zip 的参数必须是函数参数"),
]


def translate_reason(reason: str | None) -> str:
    """Map an internal (English) optimizer message to plain Chinese."""
    if not reason:
        return "没有记录具体原因"
    text = str(reason)
    lowered = text.lower()
    for needle, zh in _REASON_ZH:
        if needle.lower() in lowered:
            return zh
    return f"当前写法不符合可自动编译的模式（内部原因：{text}）"


# ---------------------------------------------------------------------------
# Hotspot selection
# ---------------------------------------------------------------------------


def _resolve(path_text: Any, workspace: Path) -> Path | None:
    if not isinstance(path_text, str) or not path_text:
        return None
    path = Path(path_text)
    if not path.is_absolute():
        path = workspace / path
    try:
        return path.resolve()
    except OSError:
        return path


def _workspace(record: dict[str, Any], workspace: str | Path | None) -> Path:
    if workspace is not None:
        ws = Path(workspace)
    elif record.get("workspace"):
        ws = Path(record["workspace"])
    else:
        ws = Path.cwd()
    try:
        return ws.resolve()
    except OSError:
        return ws


def select_hotspots(
    record: dict[str, Any],
    *,
    workspace: str | Path | None = None,
    top_n: int = DEFAULT_TOP_N,
) -> list[dict[str, Any]]:
    """Return real user-code function hotspots from the profile, in order.

    Drops `<module>`, builtins, stdlib/venv frames and anything that is not an
    actual `def` in user source.
    """
    ws = _workspace(record, workspace)
    profile = record.get("profile") or {}
    top = profile.get("top") or []
    total_ms = float(profile.get("total_ms") or 0.0)
    picked: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    for row in top:
        if not isinstance(row, dict):
            continue
        from .optimizer import row_is_function_def, row_is_library_function_def

        if row_is_function_def(row, ws):
            scope = "user"
        elif row_is_library_function_def(row, ws):
            scope = "library"
        else:
            continue
        resolved = _resolve(row.get("file"), ws)
        if resolved is None:
            continue
        line = row.get("line") if isinstance(row.get("line"), int) else 0
        key = (str(resolved), str(row.get("func")), int(line))
        if key in seen:
            continue
        seen.add(key)
        self_ms = float(row.get("self_ms") or 0.0)
        share = row.get("share")
        if not isinstance(share, (int, float)) or share <= 0:
            share = (self_ms / total_ms) if total_ms > 0 else 0.0
        picked.append(
            {
                "function": row.get("func"),
                "file": str(resolved),
                "line": int(line),
                "calls": int(row.get("calls") or 0),
                "self_ms": round(self_ms, 3),
                "cum_ms": round(float(row.get("cum_ms") or 0.0), 3),
                "share": round(float(share), 4),
                "scope": scope,
            }
        )
        if len(picked) >= top_n:
            break
    return picked


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _find_def(tree: ast.Module, name: str, line: int) -> ast.FunctionDef | None:
    matches: list[ast.FunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            matches.append(node)
    if not matches:
        return None
    for node in matches:
        if node.lineno == line:
            return node
    return matches[0]


def _source_segment(source: str, node: ast.AST) -> str:
    try:
        segment = ast.get_source_segment(source, node)
    except Exception:
        segment = None
    if segment:
        return segment
    lines = source.splitlines()
    start = getattr(node, "lineno", 1) - 1
    end = getattr(node, "end_lineno", None) or start + 1
    return "\n".join(lines[start:end])


def _valid_after(text: str | None) -> str | None:
    if not text:
        return None
    try:
        ast.parse(text)
    except SyntaxError:
        return None
    return text


def _ident(text: str) -> str:
    cleaned = re.sub(r"\W", "_", text)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"col_{cleaned}"
    return cleaned


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _param_names(node: ast.FunctionDef) -> list[str]:
    return [arg.arg for arg in node.args.args]


def _function_lines(source: str, node: ast.FunctionDef) -> list[str]:
    lines = source.splitlines()
    return lines[node.lineno - 1 : node.end_lineno]


def _loop_in(node: ast.FunctionDef) -> ast.For | None:
    for stmt in _strip_docstring(node.body):
        if isinstance(stmt, ast.For):
            return stmt
    return None


def _loop_var_names(loop: ast.For) -> list[str]:
    target = loop.target
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple):
        return [elt.id for elt in target.elts if isinstance(elt, ast.Name)]
    return []


def _loop_iter_params(loop: ast.For, params: list[str]) -> list[str]:
    iter_node = loop.iter
    if isinstance(iter_node, ast.Name) and iter_node.id in params:
        return [iter_node.id]
    if (
        isinstance(iter_node, ast.Call)
        and isinstance(iter_node.func, ast.Name)
        and iter_node.func.id == "zip"
    ):
        out = []
        for arg in iter_node.args:
            if isinstance(arg, ast.Name) and arg.id in params:
                out.append(arg.id)
        return out
    return []


def _update_expr(loop: ast.For) -> ast.AugAssign | None:
    body = _strip_docstring(loop.body)
    if len(body) == 1 and isinstance(body[0], ast.AugAssign):
        return body[0]
    return None


# ---------------------------------------------------------------------------
# Suggestion builders (deterministic code rewrites)
# ---------------------------------------------------------------------------


def _suggestion(
    summary: str, *, before: str, after: str | None, est_gain: str
) -> dict[str, Any]:
    return {
        "summary": summary,
        "before": before,
        "after": _valid_after(after) or "",
        "est_gain": est_gain,
    }


def _rewrite_generator_example(source: str) -> str:
    """Rewrite simple `(expr for var in iterable)` into a list comprehension."""
    return re.sub(
        r"\(\s*([^()\n]+?)\s+for\s+([A-Za-z_]\w*)\s+in\s+([^()\n]+?)\s*\)",
        lambda m: f"[{m.group(1).strip()} for {m.group(2)} in {m.group(3).strip()}]",
        source,
    )


def _int_accumulator_advice(node: ast.FunctionDef, source: str) -> dict[str, Any]:
    before = _source_segment(source, node)
    body = _strip_docstring(node.body)
    first = body[0] if body else None
    after: str | None = None
    if (
        isinstance(first, ast.Assign)
        and len(first.targets) == 1
        and isinstance(first.targets[0], ast.Name)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, int)
        and not isinstance(first.value.value, bool)
    ):
        acc = first.targets[0].id
        value = first.value.value
        lines = before.splitlines()
        pattern = re.compile(rf"(\b{re.escape(acc)}\s*=\s*){value}\b")
        rewritten = []
        for line in lines:
            new_line, count = pattern.subn(rf"\g<1>{float(value)}", line, count=1)
            rewritten.append(new_line if count else line)
        after = "\n".join(rewritten)
    return _suggestion(
        "累加器初值写成整数 0 了，C 内核要求浮点初值：把 `= 0` 改成 `= 0.0` 就能自动加速。",
        before=before,
        after=after,
        est_gain="高",
    )


class _ReplaceLoopSubscript(ast.NodeTransformer):
    """Replace `a[i]` / `b[i]` (loop index) with named loop variables."""

    def __init__(self, index_name: str) -> None:
        self.index_name = index_name
        self.names: list[str] = []
        self.by_base: dict[str, str] = {}

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        self.generic_visit(node)
        base = node.value
        index = node.slice
        if (
            isinstance(base, ast.Name)
            and isinstance(index, ast.Name)
            and index.id == self.index_name
            and base.id not in self.by_base
        ):
            name = f"{_ident(base.id)}_val"
            self.by_base[base.id] = name
            self.names.append(name)
            return ast.copy_location(ast.Name(id=name, ctx=ast.Load()), node)
        if (
            isinstance(base, ast.Name)
            and isinstance(index, ast.Name)
            and index.id == self.index_name
        ):
            return ast.copy_location(
                ast.Name(id=self.by_base[base.id], ctx=ast.Load()), node
            )
        return node


def _index_loop_advice(node: ast.FunctionDef, source: str, loop: ast.For) -> dict[str, Any] | None:
    if not (
        isinstance(loop.iter, ast.Call)
        and isinstance(loop.iter.func, ast.Name)
        and loop.iter.func.id == "range"
    ):
        return None
    update = _update_expr(loop)
    if update is None:
        return None
    loop_vars = _loop_var_names(loop)
    params = _param_names(node)
    if len(loop_vars) != 1:
        return None
    index_name = loop_vars[0]

    transformer = _ReplaceLoopSubscript(index_name)
    new_expr = transformer.visit(ast.parse(ast.unparse(update.value), mode="eval").body)
    if not transformer.names:
        return None
    bases = [b for b in params if b in transformer.by_base]
    if not bases or len(bases) != len(transformer.by_base):
        return None
    expr_text = ast.unparse(new_expr)
    if len(bases) == 1:
        header = f"for {transformer.names[0]} in {bases[0]}:"
    else:
        header = f"for {', '.join(transformer.names)} in zip({', '.join(bases)}):"
    loop_line = source.splitlines()[loop.lineno - 1]
    indent = loop_line[: len(loop_line) - len(loop_line.lstrip())]
    new_loop = [f"{indent}{header}", f"{indent}    {update.target.id} += {expr_text}"]
    before = _source_segment(source, node)
    func_lines = _function_lines(source, node)
    rel_start = loop.lineno - node.lineno
    rel_end = (loop.end_lineno or loop.lineno) - node.lineno
    rewritten = func_lines[:rel_start] + new_loop + func_lines[rel_end + 1 :]
    return _suggestion(
        "这是下标循环 `for i in range(...)`：改写成 `for x, y in zip(a, b)` 的标准累加循环即可自动编译（前提是传入 numpy 连续 float64 数组）。",
        before=before,
        after="\n".join(rewritten),
        est_gain="高",
    )


class _ReplaceRowField(ast.NodeTransformer):
    """Replace `r["price"]` / `r.price` with a column name (no loop variable)."""

    def __init__(self, loop_var: str, column_names: dict[tuple[str, str], str], columns: list[tuple[str, str, str]]):
        self.loop_var = loop_var
        self.column_names = column_names
        self.columns = columns  # (column name, accessor source, dtype note)

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        self.generic_visit(node)
        base, key = node.value, node.slice
        if (
            isinstance(base, ast.Name)
            and base.id == self.loop_var
            and isinstance(key, ast.Constant)
            and isinstance(key.value, (str, int))
            and not isinstance(key.value, bool)
        ):
            ident_key = ("key", str(key.value))
            if ident_key not in self.column_names:
                name = _ident(str(key.value))
                self.column_names[ident_key] = name
                self.columns.append((name, f'{self.loop_var}[{key.value!r}]', "float64"))
            return ast.copy_location(
                ast.Name(id=self.column_names[ident_key], ctx=ast.Load()), node
            )
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self.generic_visit(node)
        base = node.value
        if isinstance(base, ast.Name) and base.id == self.loop_var:
            ident_key = ("attr", node.attr)
            if ident_key not in self.column_names:
                name = _ident(node.attr)
                self.column_names[ident_key] = name
                self.columns.append((name, f"{self.loop_var}.{node.attr}", "float64"))
            return ast.copy_location(
                ast.Name(id=self.column_names[ident_key], ctx=ast.Load()), node
            )
        return node


def _field_access_advice(node: ast.FunctionDef, source: str, loop: ast.For) -> dict[str, Any] | None:
    update = _update_expr(loop)
    loop_vars = _loop_var_names(loop)
    if update is None or len(loop_vars) != 1:
        return None
    params = _loop_iter_params(loop, _param_names(node))
    if len(params) != 1:
        return None
    loop_var = loop_vars[0]
    column_names: dict[tuple[str, str], str] = {}
    columns: list[tuple[str, str, str]] = []
    transformer = _ReplaceRowField(loop_var, column_names, columns)
    expr = transformer.visit(ast.parse(ast.unparse(update.value), mode="eval").body)
    if not columns:
        return None
    body = _strip_docstring(node.body)
    if not (isinstance(body[-1], ast.Return) and isinstance(body[-1].value, ast.Name)):
        return None
    acc = body[-1].value.id
    if update.target.id != acc or not isinstance(update.op, ast.Add):
        return None

    prelude = [
        f"    {name} = np.asarray([{accessor} for {loop_var} in {params[0]}], dtype=np.float64)"
        for name, accessor, _dtype in columns
    ]
    ret = f"    return float(np.sum({ast.unparse(expr)}))"
    signature = f"def {node.name}({', '.join(_param_names(node))}):"
    after = "\n".join(["import numpy as np", "", signature, *prelude, ret])
    before = _source_segment(source, node)
    return _suggestion(
        "循环里在按字段/属性取值（例如 r[\"price\"]），C 内核无法保证等价。"
        "把字段先提成 numpy 数组（最好让数据一开始就是 numpy 数组，避免转换成本），再把循环改成整列计算。",
        before=before,
        after=after,
        est_gain="高（数据已是 numpy 数组时）",
    )


def _call_in_loop_advice(node: ast.FunctionDef, source: str, loop: ast.For) -> dict[str, Any] | None:
    update = _update_expr(loop)
    loop_vars = _loop_var_names(loop)
    if update is None or len(loop_vars) != 1:
        return None
    params = _loop_iter_params(loop, _param_names(node))
    if len(params) != 1:
        return None
    call_names: list[str] = []
    for sub in ast.walk(update.value):
        if isinstance(sub, ast.Call):
            call_names.append(ast.unparse(sub.func))
    if not call_names:
        return None
    body = _strip_docstring(node.body)
    if not (isinstance(body[-1], ast.Return) and isinstance(body[-1].value, ast.Name)):
        return None
    acc = body[-1].value.id
    if update.target.id != acc or not isinstance(update.op, ast.Add):
        return None

    np_map = {"math.sqrt": "np.sqrt", "math.exp": "np.exp", "math.log": "np.log",
              "math.sin": "np.sin", "math.cos": "np.cos", "math.fabs": "np.abs"}
    after: str | None = None
    if len(call_names) == 1 and call_names[0] in np_map:
        fn = np_map[call_names[0]]
        expr = ast.unparse(update.value)
        expr = expr.replace(f"{call_names[0]}(", f"{fn}(")
        after = "\n".join(
            [
                "import numpy as np",
                "",
                f"def {node.name}({', '.join(_param_names(node))}):",
                f"    arr = np.asarray({params[0]}, dtype=np.float64)",
                f"    return float({expr.replace(loop_vars[0], 'arr')}.sum())",
            ]
        )
    before = _source_segment(source, node)
    names = "、".join(sorted(set(call_names)))
    return _suggestion(
        f"循环里每圈都调用 `{names}`，C 内核无法安全内联任意 Python 调用。"
        "能换成 numpy 的等价的整列计算（如 np.sqrt），或把不变的计算提到循环外。",
        before=before,
        after=after,
        est_gain="中",
    )


def _group_aggregation_advice(node: ast.FunctionDef, source: str) -> dict[str, Any] | None:
    """Detect dynamic dict grouping shapes and give a concrete Chinese rewrite."""
    body = _strip_docstring(node.body)
    if not body:
        return None
    # A dict result or a subscript store inside the loop means "group by key
    # -> dict" grouping, which the scalar bytecode ABI cannot return safely.
    has_dict_return = False
    for stmt in body:
        if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
            has_dict_return = True
        if isinstance(stmt, ast.Assign) and any(
            isinstance(target, ast.Name)
            and isinstance(stmt.value, ast.Dict)
            and not stmt.value.keys
            for target in stmt.targets
        ):
            has_dict_return = True
    has_subscript_store = any(
        isinstance(sub, ast.Subscript)
        and isinstance(getattr(sub, "ctx", None), ast.Store)
        for sub in ast.walk(node)
    )
    if not (has_dict_return or has_subscript_store):
        return None
    before = _source_segment(source, node)
    after = (
        "def best_price(rows):\n"
        "    best = 0.0\n"
        "    for row in rows:\n"
        "        if row[\"price\"] > best:\n"
        "            best = row[\"price\"]\n"
        "    return best"
    )
    return _suggestion(
        "当前写法用字典做动态分组（`dict[key] += ...` / `.get(...)`），"
        "字节码内核目前只返回标量（float/int/bool）或固定数量标量元组，不能安全返回新建 dict。"
        "改法：1) 只需要一个汇总值时，改成单累加器（或 `if row[\"price\"] > best: best = row[\"price\"]` 求最大值），"
        "就能自动编译；2) 固定少量分组时，为每组用独立标量累加器并 return 元组；"
        "3) 必须返回动态字典时保留纯 Python，把热点改成各分组上的标量汇总调用。",
        before=before,
        after=after,
        est_gain="中",
    )


def _generic_advice(reason_zh: str) -> dict[str, Any]:
    return {
        "summary": reason_zh,
        "before": "",
        "after": "",
        "est_gain": "—",
    }


# ---------------------------------------------------------------------------
# Third-party library hotspot inspection (read-only)
# ---------------------------------------------------------------------------


def _iter_code_objects(code):
    import types

    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _iter_code_objects(const)


def _static_unsupported_ops(path: Path, function: str, line: int) -> list[str]:
    """Statically disassemble a def and list opnames outside the current IR whitelist."""
    try:
        import warnings

        source = path.read_text(encoding="utf-8")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            module_code = compile(source, str(path), "exec")
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return []
    candidates = [code for code in _iter_code_objects(module_code) if code.co_name == function]
    if not candidates:
        return []
    exact = [code for code in candidates if code.co_firstlineno == line]
    code = exact[0] if exact else candidates[0]
    try:
        import dis

        from .bytecode_trace import SUPPORTED_OPS
    except Exception:
        return []
    ops: list[str] = []
    try:
        for instruction in dis.get_instructions(code):
            opname = instruction.opname
            if opname not in SUPPORTED_OPS and opname not in ops:
                ops.append(opname)
    except Exception:
        return []
    return ops


_LIBRARY_BLOCKER_GROUPS: dict[str, dict[str, Any]] = {
    "closure_generator": {
        "title": "闭包/生成器表达式",
        "ops": {
            "MAKE_CELL",
            "LOAD_DEREF",
            "STORE_DEREF",
            "LOAD_CLASSDEREF",
            "MAKE_FUNCTION",
            "SET_FUNCTION_ATTRIBUTE",
            "LOAD_FAST_AND_CLEAR",
            "COPY_FREE_VARS",
        },
        "suggestion": (
            "检测到闭包/生成器表达式（如 `max((f(x), x) for x in xs)`）："
            "当前 IR 不编译嵌套代码对象；可先改写为显式 for 循环并手动维护最优值，"
            "让热循环变成直线/分支循环后再交给 Keel 编译。"
        ),
        "before": "route[idx] = max((score(x), x) for x in items)",
        "after": (
            "best = None\n"
            "for x in items:\n"
            "    item = (score(x), x)\n"
            "    if best is None or item > best:\n"
            "        best = item\n"
            "route[idx] = best"
        ),
        "est_gain": "高（改写后可由当前后端编译）",
    },
    "dict_container": {
        "title": "字典/成员测试/下标写入",
        "ops": {
            "BUILD_MAP",
            "MAP_ADD",
            "CONTAINS_OP",
            "STORE_SUBSCR",
            "DELETE_SUBSCR",
            "DICT_UPDATE",
            "DICT_MERGE",
            "BUILD_CONST_KEY_MAP",
        },
        "suggestion": (
            "检测到尚未覆盖的 Python 字典操作（如 `del d[k]`、字典解包合并）：M11-S4b 已覆盖字典构造、"
            "成员测试和下标读写，剩余删除/合并等操作仍保持解释执行。可把删除改成重建字典或移出热循环后再编译。"
        ),
        "before": "",
        "after": "",
        "est_gain": "中（避开未覆盖的字典操作后可自动编译）",
    },
    "string_slice": {
        "title": "字符串切片",
        "ops": {"BINARY_SLICE", "SLICE"},
        "suggestion": (
            "检测到字符串切片：M11-S4b 对象 IR 已覆盖 `s[a:b]` 形式的切片；若该热点仍阻塞，"
            "通常是切片与其他未覆盖 opcode 组合所致，可先单独编译小函数或改写为逐字符循环定位阻塞。"
        ),
        "before": "",
        "after": "",
        "est_gain": "中（单切片已可由对象 IR 编译）",
    },
    "text_format": {
        "title": "字符串格式化",
        "ops": {"CONVERT_VALUE", "FORMAT_SIMPLE", "FORMAT_WITH_SPEC", "BUILD_STRING", "FORMAT_VALUE"},
        "suggestion": "检测到字符串格式化（f-string / % 格式化）：当前 IR 不编译格式化操作，建议移到热点循环外。",
        "before": "",
        "after": "",
        "est_gain": "中",
    },
    "exception_control": {
        "title": "异常/上下文控制",
        "ops": {
            "PUSH_EXC_INFO",
            "CHECK_EXC_MATCH",
            "POP_EXCEPT",
            "RERAISE",
            "RAISE_VARARGS",
            "WITH_EXCEPT_START",
        },
        "suggestion": "检测到异常处理/上下文控制指令：当前 IR 要求直线或可静态裁剪的控制流，建议把异常检查移出热循环。",
        "before": "",
        "after": "",
        "est_gain": "中",
    },
    "generator_yield": {
        "title": "生成器 yield",
        "ops": {"YIELD_VALUE", "RETURN_GENERATOR", "SEND", "END_SEND", "CLEANUP_THROW"},
        "suggestion": "检测到生成器 yield/SEND：当前 IR 不编译生成器状态机，建议改为返回列表或显式回调循环。",
        "before": "",
        "after": "",
        "est_gain": "中",
    },
    "other": {
        "title": "其他字节码",
        "ops": set(),
        "suggestion": "这些字节码尚未被当前后端覆盖，Keel 会保持解释执行以保证结果一致。",
        "before": "",
        "after": "",
        "est_gain": "—",
    },
}

_OP_TO_LIBRARY_BLOCKER: dict[str, str] = {}
for _kind, _meta in _LIBRARY_BLOCKER_GROUPS.items():
    if _kind == "other":
        continue
    for _op in _meta["ops"]:
        _OP_TO_LIBRARY_BLOCKER.setdefault(_op, _kind)


def classify_library_blockers(ops: list[str]) -> list[dict[str, Any]]:
    """Group unsupported library bytecode ops into ordered, actionable blockers."""
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    for raw in ops or []:
        op = str(raw)
        if not op:
            continue
        kind = _OP_TO_LIBRARY_BLOCKER.get(op, "other")
        if kind not in grouped:
            grouped[kind] = []
            order.append(kind)
        if op not in grouped[kind]:
            grouped[kind].append(op)
    blockers: list[dict[str, Any]] = []
    for kind in order:
        meta = _LIBRARY_BLOCKER_GROUPS[kind]
        blockers.append(
            {
                "kind": kind,
                "title": meta["title"],
                "ops": list(grouped[kind]),
                "suggestion": meta["suggestion"],
                "before": meta["before"],
                "after": meta["after"],
                "est_gain": meta["est_gain"],
            }
        )
    return blockers


def _library_trace_for(
    bytecode_traces: list[dict[str, Any]] | None,
    path: Path,
    function: str,
    line: int,
    ws: Path,
) -> dict[str, Any] | None:
    if not isinstance(bytecode_traces, list):
        return None
    try:
        target = path.resolve()
    except OSError:
        target = path
    best: dict[str, Any] | None = None
    for job in bytecode_traces:
        if not isinstance(job, dict) or job.get("function") != function:
            continue
        trace = job.get("trace")
        if not isinstance(trace, dict):
            continue
        trace_file = _resolve(trace.get("file"), ws)
        if trace_file is None:
            continue
        try:
            trace_resolved = trace_file.resolve()
        except OSError:
            trace_resolved = trace_file
        if trace_resolved != target:
            continue
        lines = {job.get("line"), trace.get("firstlineno")}
        if line in lines:
            return trace
        if best is None:
            best = trace
    return best


def _explain_library_hotspot(
    base: dict[str, Any],
    *,
    path: Path,
    function: str,
    line: int,
    ws: Path,
    bytecode_traces: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    base["scope"] = "library"
    base["category"] = "third_party_library"
    static_ops = _static_unsupported_ops(path, function, line)
    trace = _library_trace_for(bytecode_traces, path, function, line, ws)
    ops: list[str] = []
    if trace is not None:
        raw_ops = trace.get("unsupported_ops")
        if isinstance(raw_ops, list):
            ops.extend(str(op) for op in raw_ops if isinstance(op, str) and op)
    for op in static_ops:
        if op not in ops:
            ops.append(op)
    base["unsupported_ops"] = ops
    truncated = bool(trace.get("truncated")) if trace is not None else None
    base["trace_truncated"] = truncated
    reason = (
        f"热点在第三方库（{path.parent.name}/{path.name}，site-packages）里，"
        "当前自动编译只支持入口脚本内的函数，不会改写或编译库代码"
    )
    if ops:
        reason += "；该函数字节码包含当前后端不支持的操作：" + "、".join(ops)
    if truncated is True:
        reason += (
            "；本次字节码追踪只采集到部分事件（truncated=true），未覆盖完整执行路径"
        )
    elif truncated is False:
        reason += "；本次字节码追踪已覆盖完整执行（truncated=false）"
    base["reason"] = reason
    blockers = classify_library_blockers(ops)
    base["blockers"] = blockers
    summary = (
        "这是第三方库代码，Keel 只读分析、不会修改库文件；"
        "可用 `--observe-lib <模块或文件>` 显式只读追踪库函数热点，"
        "或把需要加速的热点逻辑移到入口脚本内，等后续 IR 覆盖这些字节码操作后再自动编译。"
    )
    example_before = ""
    example_after = ""
    est_gain = "—"
    if blockers:
        summary += " 阻塞分类：" + "、".join(b["title"] for b in blockers) + "。"
        details = [b["suggestion"] for b in blockers if b.get("suggestion")]
        if details:
            summary += "；".join(details)
        for blocker in blockers:
            if blocker.get("before") and blocker.get("after"):
                example_before = blocker["before"]
                example_after = blocker["after"]
                break
        est_gain = blockers[0].get("est_gain", "—")
    base["suggestion"] = {
        "summary": summary,
        "before": example_before,
        "after": example_after,
        "est_gain": est_gain,
    }
    return base


# ---------------------------------------------------------------------------
# Per-hotspot explanation
# ---------------------------------------------------------------------------


def _explain_hotspot(
    hotspot: dict[str, Any],
    record: dict[str, Any],
    *,
    ws: Path,
    opt: dict[str, Any] | None,
    bytecode_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    function = str(hotspot["function"])
    file_text = str(hotspot["file"])
    line = int(hotspot["line"])
    base: dict[str, Any] = {
        "function": function,
        "file": file_text,
        "line": line,
        "self_ms": hotspot.get("self_ms", 0.0),
        "share": hotspot.get("share", 0.0),
        "calls": hotspot.get("calls", 0),
        "scope": hotspot.get("scope", "user"),
        "category": "unknown",
        "reason": "",
        "internal_reason": None,
        "suggestion": None,
        "unsupported_ops": [],
        "blockers": [],
        "trace_truncated": None,
    }

    from .optimizer import _is_library_source

    path = Path(file_text)
    if _is_library_source(path, ws):
        return _explain_library_hotspot(
            base,
            path=path,
            function=function,
            line=line,
            ws=ws,
            bytecode_traces=bytecode_traces,
        )

    internal = (opt or {}).get("reason")
    base["internal_reason"] = internal

    entry_resolved = _resolve(record.get("entry"), ws)
    if entry_resolved is not None and path.resolve() != entry_resolved:
        base["category"] = "other_module"
        base["reason"] = f"热点在另一个文件（{path.name}）里，目前只支持编译入口脚本内的顶级函数"
        base["suggestion"] = {
            "summary": "把这个热点函数移到入口脚本里（或让入口脚本直接调用可编译的累加循环），就能被自动加速。",
            "before": "",
            "after": "",
            "est_gain": "中",
        }
        return base

    tree = _parse(path)
    node = _find_def(tree, function, line) if tree is not None else None
    if tree is None or node is None:
        base["category"] = "unparsed"
        base["reason"] = "无法解析热点函数的源码，因此给不出自动建议"
        base["suggestion"] = _generic_advice(base["reason"])
        return base

    source = path.read_text(encoding="utf-8")
    before = _source_segment(source, node)

    lowered = (internal or "").lower()
    if any(
        marker in lowered
        for marker in (
            "unsupported opcode",
            "unsupported call",
            "unsupported binary op",
            "unsupported comparison",
            "unsupported builtin",
            "range() expects",
            "enumerate() expects",
            "unsupported generator expression",
            "unsupported constant type code",
            "unsupported string method",
            "zip() expects",
            "accumulator initial value must be a numeric literal",
        )
    ):
        base["category"] = "unsupported_bytecode"
        base["reason"] = (
            "函数里有字节码后端目前不支持的操作（内部原因："
            + str(internal).strip()
            + "），为保证结果与纯 Python 一致，没有生成特化内核"
        )
        group_advice = _group_aggregation_advice(node, source)
        if group_advice is not None:
            base["category"] = "group_aggregation"
            base["reason"] = (
                "函数用字典做动态分组聚合（内部原因："
                + str(internal).strip()
                + "）；当前字节码内核只支持标量/固定元组返回值，不能安全返回新建 dict，为保证结果一致未编译"
            )
            base["suggestion"] = group_advice
            return base
        if "not inlinable" in lowered or "不可内联" in lowered:
            suggestion_text = (
                "辅助函数目前只能自动内联只含参数、常量和算术运算并单一 return 的直线函数；"
                "把辅助函数里的属性访问、额外函数调用或分支循环改写成内联表达式/移到循环外，"
                "再跑一次 keel build 就能生成内核。"
            )
        elif "generator expression" in lowered or "constant type code" in lowered:
            suggestion_text = (
                "把生成器表达式 `(x for x in xs)` 改写成列表推导 `[x for x in xs]` "
                "或普通 for 循环（当前支持直接消费的结果循环），再跑一次 keel build。"
            )
            rewritten = _rewrite_generator_example(before)
            if rewritten and rewritten != before:
                example_before, example_after = before, rewritten
            else:
                example_before = (
                    "for value in (x * x for x in xs):\n    total += value"
                )
                example_after = (
                    "for value in [x * x for x in xs]:\n    total += value"
                )
            base["suggestion"] = _suggestion(
                suggestion_text,
                before=example_before,
                after=example_after,
                est_gain="高",
            )
            return base
        elif "unsupported string method" in lowered:
            suggestion_text = (
                "字符串方法（如 split/replace）目前不进入内核；把需要的逐字符判断改写成 "
                "`for ch in text:` 里的比较（支持单字符常量 ==/!=/</<=/>/>= 与 len(text)、text[i]），"
                "或先把字符串方法的结果移到循环外/预处理后再跑 keel build。"
            )
        elif "unsupported call" in lowered:
            suggestion_text = (
                "把循环里的函数调用（如 abs()/sum()）改写成内联表达式或移到循环外，"
                "再跑一次 keel build 就能尝试生成内核。"
            )
        else:
            suggestion_text = (
                "把热点循环里不支持的调用/属性访问/容器操作移到循环外，或先用纯 Python 保留这段；"
                "支持范围会随版本扩大。"
            )
        base["suggestion"] = _generic_advice(suggestion_text)
        return base
    if "unstable type" in lowered:
        base["category"] = "unstable_type"
        base["reason"] = (
            "同一个变量在运行中被观测到多种类型（内部原因："
            + str(internal).strip()
            + "），为了保证结果完全一致，没有生成特化内核"
        )
        base["suggestion"] = _generic_advice(
            "统一输入元素和局部变量的类型（例如列表里全部用 float，不要 int/float 混用），"
            "再跑一次 keel build 就能生成字节码内核。"
        )
        return base
    if "truncated" in lowered:
        base["category"] = "trace_truncated"
        base["reason"] = (
            "函数太大或循环事件超过追踪预算（内部原因："
            + str(internal).strip()
            + "），没有拿到完整的类型反馈，为保证安全未加速"
        )
        base["suggestion"] = _generic_advice(
            "把热点函数拆小（一个函数只做一件事），或把最内层循环单独提成函数，"
            "再跑一次 keel build 就能继续优化。"
        )
        return base

    from .optimizer import UnsupportedPattern, extract_pattern

    try:
        extract_pattern(node)
        compilable = True
    except UnsupportedPattern:
        compilable = False

    if compilable:
        # The function matches the compilable pattern but the run did not use a kernel.
        lowered = (internal or "").lower()
        if not internal:
            try:
                pattern_dict = extract_pattern(node).to_dict()
            except Exception:
                pattern_dict = {}
            accs = pattern_dict.get("accumulators") or []
            if any(isinstance(a, dict) and a.get("kind") == "int" for a in accs):
                base["category"] = "int_accumulator"
                base["reason"] = (
                    "累加器初值是整数（如 s = 0）：浮点数组请把初值改成 0.0；"
                    "如果数据本来就是整数，转成 np.int64 连续数组就能直接编译"
                )
                advice = _int_accumulator_advice(node, source)
                advice["summary"] = (
                    "浮点数据求和把 `= 0` 改成 `= 0.0` 就能自动加速；"
                    "如果数据本来就是整数，转成 np.int64 连续数组也能直接编译。"
                )
                base["suggestion"] = advice
                return base
            base["category"] = "not_selected"
            base["reason"] = (
                "这个函数本身符合编译条件，但一次 keel build 只优化耗时最高的那个热点；"
                "再跑一次 keel build 就会继续编译它"
            )
            base["suggestion"] = _suggestion(
                "再运行一次 keel build（或把它的调用占比提上来），就会自动编译成 C 内核。",
                before=before,
                after=before,
                est_gain="高",
            )
            return base
        if "int64" in lowered and "dtype" in lowered:
            try:
                pattern_dict = extract_pattern(node).to_dict()
            except Exception:
                pattern_dict = {}
            accs = pattern_dict.get("accumulators") or []
            if any(isinstance(a, dict) and a.get("kind") == "int" for a in accs):
                base["category"] = "int_accumulator"
                base["reason"] = (
                    "累加器初值是整数（如 s = 0），但传进来的是浮点数组："
                    "浮点求和请把初值改成 0.0；如果数据本来就是整数，转成 int64 连续数组也能直接编译"
                )
                advice = _int_accumulator_advice(node, source)
                advice["summary"] = (
                    "浮点数据求和把 `= 0` 改成 `= 0.0` 就能自动加速；"
                    "如果数据本来就是整数，转成 np.int64 连续数组也能直接编译。"
                )
                base["suggestion"] = advice
                return base
        if "no observed call" in lowered:
            base["category"] = "input_not_eligible"
            base["reason"] = "热点函数可以编译，但基线运行里没有观察到它的实际调用，无法确定输入形状"
            base["suggestion"] = _suggestion(
                "确保脚本正常调用这个函数（或在真实数据路径上跑一次），Keel 才能按实际输入生成内核。",
                before=before,
                after=before,
                est_gain="高",
            )
            return base
        base["category"] = "input_not_eligible"
        base["reason"] = (
            "热点函数可以编译，但本次运行传进来的输入不符合内核要求"
            "（只接受 numpy 连续（C-contiguous）一维 float64 数组；整数累加器要 int64 数组）"
        )
        base["suggestion"] = _suggestion(
            "调用前把输入转成 numpy 连续数组：浮点写法用 np.ascontiguousarray(a, dtype=np.float64)，"
            "整数写法用 np.ascontiguousarray(a, dtype=np.int64)，再调用即可命中 C 内核。",
            before=before,
            after=before,
            est_gain="高",
        )
        return base

    loop = _loop_in(node)
    if loop is not None:
        update = _update_expr(loop)
        # 1. index loop `for i in range(...)` (checked before field access, since
        #    `a[i]` is a Subscript too but means indexing, not field access)
        if (
            isinstance(loop.iter, ast.Call)
            and isinstance(loop.iter.func, ast.Name)
            and loop.iter.func.id == "range"
        ):
            advice = _index_loop_advice(node, source, loop)
            base["category"] = "index_loop"
            base["reason"] = "下标循环 `for i in range(...)` 目前还不会被编译（P1 计划支持）"
            if advice is not None:
                base["suggestion"] = advice
            else:
                base["suggestion"] = _generic_advice(
                    "把 `for i in range(len(a))` 循环改写成 `for x, y in zip(a, b)` 形式即可自动编译。"
                )
            return base

        # 2. dict / attribute access inside the loop
        has_field_access = False
        if update is not None:
            for sub in ast.walk(update.value):
                if isinstance(sub, (ast.Subscript, ast.Attribute)):
                    has_field_access = True
                    break
        if has_field_access:
            advice = _field_access_advice(node, source, loop)
            base["category"] = "field_access_in_loop"
            base["reason"] = "循环里在按字段/属性取值（如 r[\"price\"] 或 obj.x），C 内核无法保证与 Python 完全一致"
            base["suggestion"] = advice or _generic_advice(
                "把字段先提成 numpy 数组（或让数据一开始就是 numpy 数组），再把整个循环改成 numpy 整列计算。"
            )
            return base

        # 3. function calls inside the loop
        has_call = update is not None and any(
            isinstance(sub, ast.Call) for sub in ast.walk(update.value)
        )
        if has_call:
            advice = _call_in_loop_advice(node, source, loop)
            base["category"] = "call_in_loop"
            base["reason"] = "循环里每圈都在调用函数，C 内核无法安全内联任意 Python 调用"
            base["suggestion"] = advice or _generic_advice(
                "把能向量化的函数换成 numpy 整列计算，或把不变的计算提到循环外。"
            )
            return base

    # 4. int accumulator (common near-miss)
    body = _strip_docstring(node.body)
    first = body[0] if body else None
    if (
        isinstance(first, ast.Assign)
        and len(first.targets) == 1
        and isinstance(first.targets[0], ast.Name)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, int)
        and not isinstance(first.value.value, bool)
    ):
        base["category"] = "int_accumulator"
        base["reason"] = "累加器初值是整数（如 s = 0），目前只支持浮点初值（s = 0.0）；整数写法的结果语义不同，C 内核不能替换"
        base["suggestion"] = _int_accumulator_advice(node, source)
        return base

    # 5. generic fallback: translate the optimizer's internal reason
    base["category"] = "pattern_mismatch"
    base["reason"] = translate_reason(internal)
    base["suggestion"] = _generic_advice(
        "把循环改写成「一个 float 累加器 + 一条 for 循环 + acc += 单条表达式 + return acc」的标准形式；"
        "当前可自动编译的写法见 README「能自动加速的写法」。"
    )
    return base


# ---------------------------------------------------------------------------
# Top-level advice builder (stored on every RunRecord)
# ---------------------------------------------------------------------------


def _optimization_file(record: dict[str, Any], ws: Path, hotspots: list[dict[str, Any]], opt: dict[str, Any]) -> str | None:
    func = opt.get("function")
    line = opt.get("line")
    for h in hotspots:
        if h["function"] == func and (line is None or h["line"] == line):
            return str(h["file"])
    entry = _resolve(record.get("entry"), ws)
    return str(entry) if entry is not None else None


def _trace_not_compilable_reason(
    bytecode_traces: list[dict[str, Any]] | None,
    record: dict[str, Any],
    ws: Path,
    function: str,
    line: int,
) -> str | None:
    """Best-effort bytecode NotCompilable reason for a non-selected hotspot."""
    if not isinstance(bytecode_traces, list):
        return None
    job = None
    for candidate in bytecode_traces:
        if not isinstance(candidate, dict) or candidate.get("function") != function:
            continue
        trace = candidate.get("trace")
        if not isinstance(trace, dict):
            continue
        lines = {candidate.get("line"), trace.get("firstlineno")}
        if line in lines:
            job = candidate
            break
    if job is None:
        return None
    entry = _resolve(record.get("entry"), ws)
    if entry is None:
        return None
    try:
        from . import bytecode_ir, bytecode_opt

        code = bytecode_opt._function_code(entry, function, line)
        bytecode_ir.build_ir(code, job["trace"])
    except Exception as exc:
        if type(exc).__name__ == "NotCompilable":
            return f"bytecode not compilable: {exc}; stays interpreted"
    return None


def build_advice(
    record: dict[str, Any],
    *,
    workspace: str | Path | None = None,
    top_n: int = DEFAULT_TOP_N,
    bytecode_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the structured advice attached to a RunRecord."""
    ws = _workspace(record, workspace)
    profile = record.get("profile") or {}
    baseline_ok = record.get("status") == "ok"
    optimization = record.get("optimization")
    opt = optimization if isinstance(optimization, dict) else {}
    opt_status = opt.get("status")
    opt_func = opt.get("function")
    # M5-P1: a warm run that hit a cached plan skips cProfile, so there may be
    # no profile rows; the optimization record itself is enough for advice.
    warm_result = bool(opt) and opt_status in (
        "prepared",
        "applied",
        "fallback",
        "discarded",
        "not_supported",
        "error",
    )
    available = baseline_ok and (bool(profile.get("available")) or warm_result)
    advice: dict[str, Any] = {
        "schema": SCHEMA,
        "available": available,
        "hotspot_source": record.get("hotspot_source"),
        "accelerated": [],
        "not_accelerated": [],
    }
    if not available:
        return advice

    hotspots = select_hotspots(record, workspace=ws, top_n=top_n) if profile.get("available") else []

    # Which hotspot (if any) the optimizer acted on.
    opt_hotspot: dict[str, Any] | None = None
    for h in hotspots:
        if h["function"] == opt_func and (
            opt.get("line") in (None, h["line"]) or h["line"] == opt.get("line")
        ):
            opt_hotspot = h
            break
    if opt_hotspot is None and isinstance(opt_func, str) and opt_func:
        file_guess = _optimization_file(record, ws, hotspots, opt)
        opt_hotspot = {
            "function": opt_func,
            "file": file_guess or str(record.get("entry")),
            "line": int(opt.get("line") or 0),
            "self_ms": 0.0,
            "share": 0.0,
            "calls": 0,
        }

    if opt_status in ("prepared", "applied") and opt_hotspot is not None:
        bench = opt.get("benchmark") if isinstance(opt.get("benchmark"), dict) else {}
        cache_info = opt.get("cache") if isinstance(opt.get("cache"), dict) else {}
        advice["accelerated"].append(
            {
                "function": opt_hotspot["function"],
                "file": opt_hotspot["file"],
                "line": opt_hotspot["line"],
                "status": opt_status,
                "speedup": bench.get("speedup"),
                "baseline_ms": bench.get("baseline_median_ms"),
                "kernel_ms": bench.get("kernel_median_ms"),
                "cache": "hit" if cache_info.get("hit") else "written",
                "self_ms": opt_hotspot.get("self_ms", 0.0),
                "share": opt_hotspot.get("share", 0.0),
                "inlined_helpers": list(
                    (opt.get("pattern") or {}).get("inlined_helpers") or []
                ),
            }
        )

    opt_consumed = opt_status in ("prepared", "applied")

    for h in hotspots:
        if opt_consumed and opt_hotspot is not None and h is opt_hotspot:
            continue
        if opt_consumed and opt_hotspot is not None and h["function"] == opt_hotspot["function"] and h["line"] == opt_hotspot["line"]:
            continue
        is_opt_target = (
            not opt_consumed
            and opt_hotspot is not None
            and h["function"] == opt_hotspot["function"]
            and (opt_hotspot["line"] in (0, h["line"]) or opt_hotspot.get("line") in (None, h["line"]))
        )
        if is_opt_target:
            entry = _explain_against_optimization(
                h, record, opt, ws=ws, bytecode_traces=bytecode_traces
            )
        else:
            trace_reason = _trace_not_compilable_reason(
                bytecode_traces, record, ws, h["function"], h["line"]
            )
            if trace_reason and opt.get("backend") == "bytecode-c":
                entry = _explain_against_optimization(
                    h,
                    record,
                    {
                        "status": "not_supported",
                        "function": h["function"],
                        "line": h["line"],
                        "backend": "bytecode-c",
                        "reason": trace_reason,
                    },
                    ws=ws,
                    bytecode_traces=bytecode_traces,
                )
            else:
                entry = _explain_hotspot(
                    h, record, ws=ws, opt=None, bytecode_traces=bytecode_traces
                )
        advice["not_accelerated"].append(entry)

    # Optimization outcome whose function is not among the hotspots (e.g. the
    # profile row was filtered): still surface it so nothing disappears.
    if opt_hotspot is not None and not any(
        e["function"] == opt_hotspot["function"] and e["line"] == opt_hotspot["line"]
        for e in advice["not_accelerated"]
    ) and not any(
        a["function"] == opt_hotspot["function"] for a in advice["accelerated"]
    ):
        entry = _explain_against_optimization(
            opt_hotspot, record, opt, ws=ws, bytecode_traces=bytecode_traces
        )
        if entry is not None:
            advice["not_accelerated"].append(entry)

    advice["not_accelerated"].sort(key=lambda e: (-float(e.get("self_ms") or 0.0), e["function"]))
    return advice


def _explain_against_optimization(
    hotspot: dict[str, Any],
    record: dict[str, Any],
    opt: dict[str, Any],
    *,
    ws: Path,
    bytecode_traces: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    status = opt.get("status")
    internal = opt.get("reason")
    if status in ("prepared", "applied"):
        # Should not be called for these; return a safe placeholder.
        return _explain_hotspot(
            hotspot, record, ws=ws, opt=None, bytecode_traces=bytecode_traces
        )

    if status == "fallback":
        entry = _explain_hotspot(
            hotspot, record, ws=ws, opt=None, bytecode_traces=bytecode_traces
        )
        entry["category"] = "guard_fallback"
        runtime = opt.get("runtime") if isinstance(opt.get("runtime"), dict) else {}
        reasons = runtime.get("reasons") or {}
        detail = "、".join(str(k) for k in sorted(reasons)) if isinstance(reasons, dict) else str(reasons)
        entry["reason"] = (
            "已经编译过内核，但这次传入的输入被守卫拒绝了（"
            + (detail or "dtype/形状/类型不匹配")
            + "），已自动退回纯 Python，计算结果正确"
        )
        entry["internal_reason"] = detail or internal
        before = entry.get("suggestion", {}).get("before", "") if isinstance(entry.get("suggestion"), dict) else ""
        if opt.get("backend") == "bytecode-c":
            entry["suggestion"] = _suggestion(
                "保持传入的容器和元素类型与第一次运行一致（例如列表里全部是 float，"
                "不要把 int/字符串混进来），就能继续命中字节码内核。",
                before=before,
                after=before,
                est_gain="高",
            )
        else:
            entry["suggestion"] = _suggestion(
                "保持输入类型与内核要求一致、且为 numpy 一维连续数组（浮点：np.ascontiguousarray(a, dtype=np.float64)；整数：dtype=np.int64），就能继续命中 C 内核。",
                before=before,
                after=before,
                est_gain="高",
            )
        return entry

    if status == "discarded":
        entry = _explain_hotspot(
            hotspot, record, ws=ws, opt=None, bytecode_traces=bytecode_traces
        )
        verification = opt.get("verification") if isinstance(opt.get("verification"), dict) else {}
        if verification.get("kind") == "below_threshold" and verification.get("outputs_equal"):
            entry["category"] = "below_threshold"
            entry["reason"] = "内核编译和结果一致性都通过了，但实测加速比没达到 1.2 倍，所以没有启用（继续用纯 Python）"
            entry["suggestion"] = None
        else:
            entry["category"] = "verification_failed"
            entry["reason"] = "生成的 C 内核没有通过结果一致性/守卫验证，已丢弃（保证结果与纯 Python 一致）"
            entry["suggestion"] = None
        entry["internal_reason"] = internal
        return entry

    if status in ("not_supported", "skipped", "error", None):
        return _explain_hotspot(
            hotspot, record, ws=ws, opt=opt, bytecode_traces=bytecode_traces
        )

    return _explain_hotspot(
        hotspot, record, ws=ws, opt=opt, bytecode_traces=bytecode_traces
    )