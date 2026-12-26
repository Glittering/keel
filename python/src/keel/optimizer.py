"""M5 optimizer: read a RunRecord/profile, pick a hotspot, recognize a numeric
reduction pattern, and explain why unsupported code stays interpreted.

This module is deliberately deterministic and never executes user code: it
only parses the entry script's AST. Compilation, verification and caching live
in sibling modules (kept separate so the analysis step is easy to test).

M5-P1 widens the recognized shapes beyond "one float accumulator over
zip/iter":
- index loops: `for i in range(len(a)): total += a[i] * b[i]`
- several accumulators updated in one loop, returned as a tuple
- richer element expressions: `x * x`, `abs(x)`, `max(x, 0)`, `x if x > 0 else 0`
- min/max reductions: `if x > m: m = x` or `m = max(m, x)`
- integer reductions: `total = 0` over int64 arrays (C int64 + overflow fallback)
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class UnsupportedPattern(ValueError):
    """A hotspot that the specializer refuses to touch."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class AccumulatorSpec:
    name: str
    kind: str  # "float" | "int"
    op: str  # "sum" | "max" | "min"
    init: float | int
    expression: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "op": self.op,
            "init": self.init,
            "expression": self.expression,
        }


@dataclass
class ReductionPattern:
    function: str
    args: list[str]
    loop_kind: str  # "zip" | "iter" | "index"
    loop_vars: list[str]
    iter_args: list[str]
    accumulators: list[AccumulatorSpec]
    index_var: str | None = None
    returns: list[str] = field(default_factory=list)

    def _simple(self) -> bool:
        return (
            len(self.accumulators) == 1
            and self.accumulators[0].kind == "float"
            and self.accumulators[0].op == "sum"
            and self.loop_kind in ("zip", "iter")
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "function": self.function,
            "args": list(self.args),
            "loop_kind": self.loop_kind,
            "loop_vars": list(self.loop_vars),
            "iter_args": list(self.iter_args),
            "accumulators": [acc.to_dict() for acc in self.accumulators],
            "returns": list(self.returns),
        }
        if self.index_var is not None:
            data["index_var"] = self.index_var
        if self._simple():
            first = self.accumulators[0]
            data["accumulator"] = first.name
            data["init_value"] = first.init
            data["expression"] = first.expression
        return data


def _skip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


_COMPARE_C = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}


def _validate_expr(
    node: ast.expr,
    allowed_names: set[str],
    *,
    arg_names: set[str] = frozenset(),
    index_var: str | None = None,
    integer_only: bool = False,
) -> None:
    if isinstance(node, ast.Name):
        if node.id not in allowed_names:
            raise UnsupportedPattern(
                f"expression references non-loop name `{node.id}` (only loop variables are supported)"
            )
        return
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise UnsupportedPattern("only numeric constants are supported in expressions")
        if integer_only and not isinstance(node.value, int):
            raise UnsupportedPattern(
                "integer accumulator requires integer-only expressions (float constants change the result type)"
            )
        return
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            raise UnsupportedPattern("only +, - and * numeric expressions are supported")
        _validate_expr(node.left, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        _validate_expr(node.right, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub)):
            raise UnsupportedPattern("only unary + / - are supported in expressions")
        _validate_expr(node.operand, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        return
    if isinstance(node, ast.Subscript):
        if (
            index_var is not None
            and isinstance(node.value, ast.Name)
            and node.value.id in arg_names
            and isinstance(node.slice, ast.Name)
            and node.slice.id == index_var
        ):
            return
        raise UnsupportedPattern(
            "subscripts are not supported in the hot loop (stays interpreted)"
        )
    if isinstance(node, ast.Call):
        if (
            integer_only
            or not isinstance(node.func, ast.Name)
            or node.func.id not in ("abs", "max", "min")
            or node.keywords
        ):
            raise UnsupportedPattern(
                "function calls are not supported in the hot loop (stays interpreted)"
            )
        expected = 1 if node.func.id == "abs" else 2
        if len(node.args) != expected:
            raise UnsupportedPattern(
                "function calls are not supported in the hot loop (stays interpreted)"
            )
        for arg in node.args:
            _validate_expr(arg, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        return
    if isinstance(node, ast.IfExp):
        if integer_only:
            raise UnsupportedPattern(
                "integer accumulator only supports +, -, * arithmetic (no conditional expression)"
            )
        test = node.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and len(test.comparators) == 1
            and type(test.ops[0]) in _COMPARE_C
        ):
            raise UnsupportedPattern(
                "conditional expressions must use a single numeric comparison"
            )
        _validate_expr(test.left, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        _validate_expr(test.comparators[0], allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        _validate_expr(node.body, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        _validate_expr(node.orelse, allowed_names, arg_names=arg_names, index_var=index_var, integer_only=integer_only)
        return
    if isinstance(node, ast.Attribute):
        raise UnsupportedPattern(
            "attribute access is not supported (dynamic attributes stay interpreted)"
        )
    raise UnsupportedPattern(
        f"unsupported expression node `{type(node).__name__}` in the hot loop"
    )


def _iterable_sources(
    iter_node: ast.expr,
    params: list[str],
    target: ast.expr,
    bounds: dict[str, str] | None = None,
):
    """Return (loop_kind, index_var, loop_vars, iter_args)."""
    if isinstance(iter_node, ast.Name):
        if iter_node.id not in params:
            raise UnsupportedPattern(
                f"loop iterable `{iter_node.id}` is not a function parameter"
            )
        if not isinstance(target, ast.Name):
            raise UnsupportedPattern("single-iterable loop must bind exactly one variable")
        return "iter", None, [target.id], [iter_node.id]

    if (
        isinstance(iter_node, ast.Call)
        and isinstance(iter_node.func, ast.Name)
        and iter_node.func.id == "zip"
        and not iter_node.keywords
        and 1 <= len(iter_node.args) <= 2
    ):
        iter_args: list[str] = []
        for arg in iter_node.args:
            if not isinstance(arg, ast.Name) or arg.id not in params:
                raise UnsupportedPattern(
                    "zip arguments must be names of function parameters"
                )
            iter_args.append(arg.id)
        if len(set(iter_args)) != len(iter_args):
            raise UnsupportedPattern("zip arguments must be distinct parameters")
        if isinstance(target, ast.Name):
            loop_vars = [target.id]
        elif isinstance(target, ast.Tuple) and all(
            isinstance(elt, ast.Name) and isinstance(elt.ctx, ast.Store)
            for elt in target.elts
        ):
            loop_vars = [elt.id for elt in target.elts]  # type: ignore[union-attr]
        else:
            raise UnsupportedPattern("only simple loop variables or tuple unpacking are supported")
        if len(loop_vars) != len(iter_args):
            raise UnsupportedPattern("zip loop must unpack one variable per iterable")
        if set(iter_args) != set(params):
            raise UnsupportedPattern(
                "zip loop must iterate over all function parameters exactly once"
            )
        return "zip", None, loop_vars, iter_args

    if (
        isinstance(iter_node, ast.Call)
        and isinstance(iter_node.func, ast.Name)
        and iter_node.func.id == "range"
        and not iter_node.keywords
        and len(iter_node.args) == 1
    ):
        bound = iter_node.args[0]
        arg_name = None
        if (
            isinstance(bound, ast.Call)
            and isinstance(bound.func, ast.Name)
            and bound.func.id == "len"
            and not bound.keywords
            and len(bound.args) == 1
            and isinstance(bound.args[0], ast.Name)
            and bound.args[0].id in params
        ):
            arg_name = bound.args[0].id
        elif isinstance(bound, ast.Name) and bounds and bound.id in bounds:
            arg_name = bounds[bound.id]
        if arg_name is not None:
            if not isinstance(target, ast.Name):
                raise UnsupportedPattern("index loop must use a single integer variable")
            return "index", target.id, [], [arg_name]

    raise UnsupportedPattern(
        "only `for x in <arg>`, `for x, y in zip(<arg>, <arg>)` and "
        "`for i in range(len(<arg>))` / `for i in range(n)` (with `n = len(<arg>)`) loops are supported"
    )


def _numeric_literal(node: ast.expr):
    """Return int/float for numeric constants, including `-1.0` / `+2`."""
    sign = 1
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        if isinstance(node.op, ast.USub):
            sign = -sign
        node = node.operand
    if (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, (int, float))
    ):
        return sign * node.value
    return None


def _parse_pre_loop(
    body: list[ast.stmt], params: list[str]
) -> tuple[dict[str, AccumulatorSpec], dict[str, str]]:
    accumulators: dict[str, AccumulatorSpec] = {}
    bounds: dict[str, str] = {}
    for stmt in body:
        if not (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            raise UnsupportedPattern(
                "function body must be: accumulator init(s), one reduction loop, return"
            )
        name = stmt.targets[0].id
        if name in params:
            raise UnsupportedPattern("accumulator name shadows a function parameter")
        value = stmt.value
        # `n = len(a)` bound helper for index loops
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "len"
            and not value.keywords
            and len(value.args) == 1
            and isinstance(value.args[0], ast.Name)
            and value.args[0].id in params
        ):
            if name in accumulators or name in bounds:
                raise UnsupportedPattern("name assigned twice before the loop")
            bounds[name] = value.args[0].id
            continue
        if name in accumulators or name in bounds:
            raise UnsupportedPattern("accumulator name assigned twice")
        literal = _numeric_literal(value)
        if literal is None:
            raise UnsupportedPattern(
                "accumulator initial value must be a numeric literal (exact semantics)"
            )
        kind = "float" if isinstance(literal, float) else "int"
        init_value = float(literal) if kind == "float" else int(literal)
        accumulators[name] = AccumulatorSpec(
            name=name, kind=kind, op="unset", init=init_value, expression=""
        )
    if not accumulators:
        raise UnsupportedPattern("first statement must assign a numeric accumulator")
    kinds = {acc.kind for acc in accumulators.values()}
    if len(kinds) > 1:
        raise UnsupportedPattern("cannot mix integer and float accumulators in one kernel")
    return accumulators, bounds


def _parse_loop_body(
    loop_body: list[ast.stmt],
    accumulators: dict[str, AccumulatorSpec],
    validate,
) -> list[str]:
    """Fill accumulator ops/expressions from loop body statements."""
    order: list[str] = []
    integer_only = all(acc.kind == "int" for acc in accumulators.values())

    def _set(acc: AccumulatorSpec, op: str, expr_node: ast.expr) -> None:
        if integer_only and op != "sum":
            raise UnsupportedPattern("integer accumulators only support `acc += expression`")
        if acc.op != "unset":
            raise UnsupportedPattern(f"accumulator `{acc.name}` is updated more than once per iteration")
        acc.op = op
        acc.expression = ast.unparse(expr_node)
        order.append(acc.name)

    for stmt in loop_body:
        if (
            isinstance(stmt, ast.AugAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.op, ast.Add)
        ):
            name = stmt.target.id
            if name not in accumulators:
                raise UnsupportedPattern(
                    f"loop updates `{name}`, which is not an initialized accumulator"
                )
            _set(accumulators[name], "sum", stmt.value)
            validate(stmt.value)
            continue

        if isinstance(stmt, ast.Assign):
            if not (
                len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Name)
                and stmt.value.func.id in ("max", "min")
                and not stmt.value.keywords
                and len(stmt.value.args) == 2
                and isinstance(stmt.value.args[0], ast.Name)
                and stmt.value.args[0].id == stmt.targets[0].id
            ):
                raise UnsupportedPattern(
                    "loop body must update accumulators with `+=`, `if x > m: m = x` or `m = max(m, x)`"
                )
            name = stmt.targets[0].id
            if name not in accumulators:
                raise UnsupportedPattern(
                    f"loop updates `{name}`, which is not an initialized accumulator"
                )
            acc = accumulators[name]
            if acc.kind != "float":
                raise UnsupportedPattern("min/max reductions require a float accumulator")
            expr_node = stmt.value.args[1]
            if isinstance(expr_node, ast.Name) and expr_node.id == name:
                raise UnsupportedPattern("min/max update cannot compare the accumulator with itself")
            validate(expr_node)
            _set(acc, stmt.value.func.id, expr_node)
            continue

        if isinstance(stmt, ast.If):
            if stmt.orelse:
                raise UnsupportedPattern("if inside the loop must not have an else branch")
            if len(stmt.body) != 1:
                raise UnsupportedPattern("if inside the loop must contain exactly one assignment")
            assign = stmt.body[0]
            if not (
                isinstance(assign, ast.Assign)
                and len(assign.targets) == 1
                and isinstance(assign.targets[0], ast.Name)
                and isinstance(stmt.test, ast.Compare)
                and len(stmt.test.ops) == 1
                and len(stmt.test.comparators) == 1
            ):
                raise UnsupportedPattern(
                    "only `if x > m: m = x` / `if x < m: m = x` min/max updates are supported"
                )
            name = assign.targets[0].id
            if name not in accumulators:
                raise UnsupportedPattern(
                    f"loop updates `{name}`, which is not an initialized accumulator"
                )
            acc = accumulators[name]
            if acc.kind != "float":
                raise UnsupportedPattern("min/max reductions require a float accumulator")
            left = stmt.test.left
            right = stmt.test.comparators[0]
            op_cls = type(stmt.test.ops[0])
            if isinstance(right, ast.Name) and right.id == name:
                # `if <expr> > m: m = <expr>` (max) or `<` (min)
                if isinstance(left, ast.Name) and left.id == name:
                    raise UnsupportedPattern("min/max update cannot compare the accumulator with itself")
                if op_cls is ast.Gt:
                    update_op = "max"
                elif op_cls is ast.Lt:
                    update_op = "min"
                else:
                    raise UnsupportedPattern("only `>` and `<` comparisons are supported in min/max if")
                expected = left
            elif isinstance(left, ast.Name) and left.id == name:
                # `if m < x: m = x` (max) or `>` (min)
                if isinstance(right, ast.Name) and right.id == name:
                    raise UnsupportedPattern("min/max update cannot compare the accumulator with itself")
                if op_cls is ast.Lt:
                    update_op = "max"
                elif op_cls is ast.Gt:
                    update_op = "min"
                else:
                    raise UnsupportedPattern("only `>` and `<` comparisons are supported in min/max if")
                expected = right
            else:
                raise UnsupportedPattern(
                    "if inside the loop must compare a loop expression with the accumulator"
                )
            if ast.unparse(assign.value) != ast.unparse(expected):
                raise UnsupportedPattern(
                    "if inside the loop must assign the compared loop expression to the accumulator"
                )
            validate(expected)
            _set(acc, update_op, expected)
            continue

        raise UnsupportedPattern(
            "loop body must be accumulator updates (`acc += ...`, `if x > m: m = x`, `m = max(m, x)`)"
        )

    return order


def extract_pattern(node: ast.FunctionDef) -> ReductionPattern:
    if node.decorator_list:
        raise UnsupportedPattern("decorated functions are not supported by the specializer")
    if not isinstance(node, ast.FunctionDef):
        raise UnsupportedPattern("only plain `def` functions are supported")

    args = node.args
    if args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs:
        raise UnsupportedPattern(
            "only simple positional parameters are supported (no *args/**kwargs/keyword-only)"
        )
    if args.defaults:
        raise UnsupportedPattern("parameters with default values are not supported")
    params = [arg.arg for arg in args.args]
    if not 1 <= len(params) <= 2:
        raise UnsupportedPattern("only 1 or 2 positional numeric arguments are supported")

    body = _skip_docstring(node.body)
    if len(body) < 3:
        raise UnsupportedPattern(
            "function body must be: accumulator init(s), one reduction loop, return accumulator"
        )
    return_stmt = body[-1]
    middle = body[:-1]
    loop_index = None
    for index, stmt in enumerate(middle):
        if isinstance(stmt, ast.For) and not stmt.orelse:
            if loop_index is not None:
                raise UnsupportedPattern("only one `for` loop is supported per function")
            loop_index = index
    if loop_index is None:
        raise UnsupportedPattern("function must contain exactly one `for` loop")
    if loop_index != len(middle) - 1:
        raise UnsupportedPattern("only accumulator inits may appear before the loop; nothing after it before return")

    init_stmts = middle[:loop_index]
    loop_stmt = middle[loop_index]
    accumulators, bounds = _parse_pre_loop(init_stmts, params)

    loop_kind, index_var, loop_vars, iter_args = _iterable_sources(
        loop_stmt.iter, params, loop_stmt.target, bounds
    )

    if loop_kind == "index":
        assert index_var is not None
        if index_var in params or index_var in accumulators or index_var in bounds:
            raise UnsupportedPattern("loop index variable must not shadow parameters or accumulators")
        allowed_names: set[str] = set()
    else:
        if len(set(loop_vars)) != len(loop_vars):
            raise UnsupportedPattern("loop variable names must be distinct")
        if any(name in params or name in accumulators for name in loop_vars):
            raise UnsupportedPattern("loop variables must not shadow parameters or accumulator")
        allowed_names = set(loop_vars)

    integer_only = all(acc.kind == "int" for acc in accumulators.values())

    def validate(expr_node: ast.expr) -> None:
        _validate_expr(
            expr_node,
            allowed_names,
            arg_names=set(params),
            index_var=index_var,
            integer_only=integer_only,
        )

    loop_body = _skip_docstring(loop_stmt.body)
    if not loop_body:
        raise UnsupportedPattern("loop body must be exactly one accumulator update (no else/extra statements)")
    _parse_loop_body(loop_body, accumulators, validate)

    for acc in accumulators.values():
        if acc.op == "unset":
            raise UnsupportedPattern(f"accumulator `{acc.name}` is never updated inside the loop")
        if acc.kind == "int" and acc.op != "sum":
            raise UnsupportedPattern("integer accumulators only support `acc += expression`")

    returns: list[str] = []
    if isinstance(return_stmt, ast.Return):
        value = return_stmt.value
        if isinstance(value, ast.Name):
            returns = [value.id]
        elif isinstance(value, ast.Tuple) and value.elts and all(
            isinstance(elt, ast.Name) for elt in value.elts
        ):
            returns = [elt.id for elt in value.elts]  # type: ignore[union-attr]
        else:
            raise UnsupportedPattern("last statement must be `return <accumulator>` or a tuple of accumulators")
    else:
        raise UnsupportedPattern("last statement must be `return <accumulator>`")
    if len(set(returns)) != len(returns) or set(returns) != set(accumulators):
        raise UnsupportedPattern(
            "return statement must return every accumulator exactly once"
        )

    return ReductionPattern(
        function=node.name,
        args=params,
        loop_kind=loop_kind,
        loop_vars=loop_vars,
        iter_args=iter_args,
        accumulators=[accumulators[name] for name in accumulators],
        index_var=index_var,
        returns=returns,
    )


def find_candidate_functions(source: str, filename: str = "<string>") -> list[tuple[ast.FunctionDef, ReductionPattern]]:
    """Top-level functions in source whose bodies match a supported kernel pattern."""
    tree = ast.parse(source, filename=filename)
    found: list[tuple[ast.FunctionDef, ReductionPattern]] = []
    seen: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name in seen:
            # Duplicate top-level definitions are ambiguous; never instrument them.
            found = [item for item in found if item[0].name != node.name]
            continue
        seen.add(node.name)
        try:
            pattern = extract_pattern(node)
        except UnsupportedPattern:
            continue
        found.append((node, pattern))
    return found


def _resolve(path_text: str | None, workspace: Path) -> Path | None:
    if not path_text:
        return None
    path = Path(path_text)
    if not path.is_absolute():
        path = workspace / path
    try:
        return path.resolve()
    except OSError:
        return path


_VENDORED_SOURCE_PARTS = {".venv", "venv", "site-packages", "dist-packages"}
_LIBRARY_SOURCE_PARTS = {"site-packages", "dist-packages"}


def _row_matches_def(row: dict[str, Any], workspace: Path) -> tuple[Path | None, Path | None]:
    func = row.get("func")
    if not isinstance(func, str) or not func or func.startswith("<"):
        return None, None
    path = _resolve(row.get("file"), workspace)
    if path is None:
        return None, None
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    try:
        tree = ast.parse(resolved.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return resolved, None
    matched = any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == func
        for node in ast.walk(tree)
    )
    return resolved, resolved if matched else None


def row_is_function_def(row: dict[str, Any], workspace: Path) -> bool:
    """True when a profile row points at a real `def` in user source.

    Filters `<module>`, `<built-in ...>`, `<listcomp>` and other synthetic
    frames that cannot be optimized as functions.
    """
    resolved, matched = _row_matches_def(row, workspace)
    if resolved is None or matched is None:
        return False
    return _is_user_source(resolved, workspace)


def _is_library_source(path: Path, workspace: Path | None = None) -> bool:
    """True for an installed third-party source file under site-packages."""
    del workspace  # library files may live inside or outside the workspace
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if not resolved.is_file():
        return False
    return any(part in _LIBRARY_SOURCE_PARTS for part in resolved.parts)


def row_is_library_function_def(row: dict[str, Any], workspace: Path) -> bool:
    """True when a profile row points at a real `def` in third-party library source."""
    resolved, matched = _row_matches_def(row, workspace)
    if resolved is None or matched is None:
        return False
    return _is_library_source(resolved)


def _is_user_source(path: Path, workspace: Path) -> bool:
    """True for a real user file inside the workspace (not stdlib/venv/builtins)."""
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    try:
        relative = resolved.relative_to(workspace)
    except ValueError:
        return False
    return not any(part in _VENDORED_SOURCE_PARTS for part in relative.parts)


def _base_result(
    status: str,
    *,
    function: str | None,
    line: int | None,
    file: str | None,
    pattern: dict[str, Any] | None,
    reason: str | None,
) -> dict[str, Any]:
    return {
        "status": status,
        "function": function,
        "line": line,
        "file": file,
        "pattern": pattern,
        "reason": reason,
    }


def analyze_record(record: dict[str, Any], *, workspace: str | Path | None = None) -> dict[str, Any]:
    """Select the hotspot and decide whether it is specializable.

    Returns a JSON-serializable dict with `status` in:
    `specializable`, `not_supported`, `no_hotspot`.

    Selection rules:
    - the first profile row that belongs to the entry script is analyzed;
    - a real user source file outside the entry script (an imported module)
      yields `not_supported` with an explicit reason;
    - a real third-party `def` under site-packages/dist-packages yields
      `not_supported` (read-only, library code is never modified) when no
      entry-script hotspot takes precedence;
    - builtin/stdlib/venv noise rows and synthetic frames are skipped;
    - if the profile has only noise rows (e.g. a tiny loop dominated by import
      time), a single matching numeric reduction in the entry script is used
      as a candidate so the benchmark can still accept or discard it.
    """
    ws = Path(workspace) if workspace is not None else Path(record.get("workspace") or ".")
    try:
        ws = ws.resolve()
    except OSError:
        pass
    profile = record.get("profile") or {}
    top = profile.get("top") or []
    if not profile.get("available") or not top:
        return _base_result(
            "no_hotspot",
            function=None,
            line=None,
            file=None,
            pattern=None,
            reason="no profile hotspots available",
        )

    entry_file = _resolve(record.get("entry"), ws)
    if entry_file is None:
        return _base_result(
            "no_hotspot",
            function=None,
            line=None,
            file=None,
            pattern=None,
            reason="no entry script recorded",
        )
    try:
        entry_resolved = entry_file.resolve()
    except OSError:
        entry_resolved = entry_file

    selected_row: dict[str, Any] | None = None
    selected_file: Path | None = None
    library_row: dict[str, Any] | None = None
    library_file: Path | None = None
    for candidate in top:
        if not isinstance(candidate, dict):
            continue
        hotspot_file = _resolve(candidate.get("file"), ws)
        if hotspot_file is None:
            continue
        try:
            resolved = hotspot_file.resolve()
        except OSError:
            resolved = hotspot_file
        if row_is_library_function_def(candidate, ws):
            if library_row is None:
                library_row = candidate
                library_file = resolved
            continue
        if not row_is_function_def(candidate, ws):
            # `<module>`, builtins and other synthetic frames are never a
            # meaningful optimization target; keep looking at real hotspots.
            continue
        if resolved == entry_resolved:
            selected_row = candidate
            selected_file = hotspot_file
            break
        if _is_user_source(resolved, ws):
            return _base_result(
                "not_supported",
                function=candidate.get("func"),
                line=candidate.get("line"),
                file=str(resolved),
                pattern=None,
                reason="hotspot is defined outside the entry script (imported modules are not supported yet)",
            )

    if selected_row is None and library_row is not None:
        return _base_result(
            "not_supported",
            function=library_row.get("func"),
            line=library_row.get("line"),
            file=str(library_file) if library_file is not None else str(library_row.get("file")),
            pattern=None,
            reason=(
                "hotspot is in a third-party library (site-packages); "
                "automatic compilation only supports entry-script functions, library code is not modified"
            ),
        )

    if selected_row is None:
        # The profile only contains builtin/stdlib/venv noise. Try the entry
        # script's own numeric reduction candidates; a single one is unambiguous.
        if not entry_file.is_file():
            return _base_result(
                "not_supported",
                function=None,
                line=None,
                file=str(entry_file),
                pattern=None,
                reason=f"entry source file not found: {entry_file}",
            )
        try:
            source = entry_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(entry_file))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            return _base_result(
                "not_supported",
                function=None,
                line=None,
                file=str(entry_file),
                pattern=None,
                reason=f"cannot parse entry source: {exc}",
            )
        candidates: list[tuple[ast.FunctionDef, ReductionPattern]] = []
        seen: set[str] = set()
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            if node.name in seen:
                candidates = [item for item in candidates if item[0].name != node.name]
                continue
            seen.add(node.name)
            try:
                candidates.append((node, extract_pattern(node)))
            except UnsupportedPattern:
                continue
        if not candidates:
            return _base_result(
                "no_hotspot",
                function=None,
                line=None,
                file=str(entry_file),
                pattern=None,
                reason="no user-code hotspot in profile and no supported numeric reduction in entry script",
            )
        if len(candidates) > 1:
            names = ", ".join(f"`{node.name}`" for node, _ in candidates)
            return _base_result(
                "not_supported",
                function=None,
                line=None,
                file=str(entry_file),
                pattern=None,
                reason=f"multiple numeric reduction candidates ({names}) without a profile hotspot; refusing to guess",
            )
        node, pattern = candidates[0]
        return _base_result(
            "specializable",
            function=node.name,
            line=node.lineno,
            file=str(entry_file),
            pattern=pattern.to_dict(),
            reason=None,
        )

    function = selected_row.get("func")
    line = selected_row.get("line")
    hotspot_file = selected_file
    base = _base_result(
        "not_supported",
        function=function if isinstance(function, str) else None,
        line=line if isinstance(line, int) and not isinstance(line, bool) else None,
        file=str(hotspot_file) if hotspot_file is not None else selected_row.get("file"),
        pattern=None,
        reason=None,
    )
    if hotspot_file is None or not hotspot_file.is_file():
        base["reason"] = f"hotspot source file not found: {hotspot_file}"
        return base
    if not isinstance(function, str) or not function:
        base["reason"] = "hotspot function name is missing"
        return base

    try:
        source = hotspot_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(hotspot_file))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        base["reason"] = f"cannot parse hotspot source: {exc}"
        return base

    defs = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == function
    ]
    if not defs:
        base["reason"] = f"function `{function}` is not a top-level def in the entry script"
        return base
    exact = [node for node in defs if node.lineno == line]
    if len(defs) > 1 and not exact:
        base["reason"] = f"multiple definitions of `{function}`; refusing to guess"
        return base
    target_node = exact[0] if exact else defs[0]
    base["line"] = target_node.lineno

    try:
        pattern = extract_pattern(target_node)
    except UnsupportedPattern as exc:
        base["reason"] = exc.reason
        return base

    return {
        **base,
        "status": "specializable",
        "pattern": pattern.to_dict(),
        "reason": None,
    }
