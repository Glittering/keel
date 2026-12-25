"""M2 optimizer: read a RunRecord/profile, pick a hotspot, recognize a numeric
reduction pattern, and explain why unsupported code stays interpreted.

This module is deliberately deterministic and never executes user code: it
only parses the entry script's AST. Compilation, verification and caching live
in sibling modules (kept separate so the analysis step is easy to test).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class UnsupportedPattern(ValueError):
    """A hotspot that the M2 numeric-reduction specializer refuses to touch."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class ReductionPattern:
    function: str
    args: list[str]
    accumulator: str
    init_value: float
    loop_kind: str  # "zip" | "iter"
    loop_vars: list[str]
    iter_args: list[str]
    expression: str
    ast_expression: ast.expr = None  # type: ignore[assignment]

    def to_dict(self) -> dict[str, Any]:
        return {
            "function": self.function,
            "args": list(self.args),
            "accumulator": self.accumulator,
            "init_value": self.init_value,
            "loop_kind": self.loop_kind,
            "loop_vars": list(self.loop_vars),
            "iter_args": list(self.iter_args),
            "expression": self.expression,
        }


def _skip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _validate_expr(node: ast.expr, allowed_names: set[str]) -> None:
    if isinstance(node, ast.Name):
        if node.id not in allowed_names:
            raise UnsupportedPattern(
                f"expression references non-loop name `{node.id}` (only loop variables are supported)"
            )
        return
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise UnsupportedPattern("only numeric constants are supported in expressions")
        return
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            raise UnsupportedPattern(
                "only +, - and * numeric expressions are supported"
            )
        _validate_expr(node.left, allowed_names)
        _validate_expr(node.right, allowed_names)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub)):
            raise UnsupportedPattern("only unary + / - are supported in expressions")
        _validate_expr(node.operand, allowed_names)
        return
    if isinstance(node, ast.Attribute):
        raise UnsupportedPattern(
            "attribute access is not supported (dynamic attributes stay interpreted)"
        )
    if isinstance(node, ast.Call):
        raise UnsupportedPattern(
            "function calls are not supported in the hot loop (stays interpreted)"
        )
    if isinstance(node, ast.Subscript):
        raise UnsupportedPattern(
            "subscripts are not supported in the hot loop (stays interpreted)"
        )
    raise UnsupportedPattern(
        f"unsupported expression node `{type(node).__name__}` in the hot loop"
    )


def _iterable_sources(iter_node: ast.expr, params: list[str]) -> tuple[str, list[str], list[str]]:
    """Return (loop_kind, loop_vars, iter_args) for `for <target> in <iter>`."""
    if isinstance(iter_node, ast.Name):
        if iter_node.id not in params:
            raise UnsupportedPattern(
                f"loop iterable `{iter_node.id}` is not a function parameter"
            )
        return "iter", [], [iter_node.id]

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
        return "zip", [], iter_args

    raise UnsupportedPattern(
        "only `for x in <arg>` and `for x, y in zip(<arg>, <arg>)` loops are supported"
    )


def extract_pattern(node: ast.FunctionDef) -> ReductionPattern:
    if node.decorator_list:
        raise UnsupportedPattern("decorated functions are not supported by the M2 specializer")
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
    if len(body) != 3:
        raise UnsupportedPattern(
            "function body must be: float accumulator init, one reduction loop, return accumulator"
        )
    init_stmt, loop_stmt, return_stmt = body

    if not (
        isinstance(init_stmt, ast.Assign)
        and len(init_stmt.targets) == 1
        and isinstance(init_stmt.targets[0], ast.Name)
    ):
        raise UnsupportedPattern("first statement must assign a numeric accumulator")
    if not isinstance(init_stmt.value, ast.Constant) or not isinstance(
        init_stmt.value.value, float
    ):
        raise UnsupportedPattern(
            "accumulator initial value must be a float literal (exact semantics)"
        )
    accumulator = init_stmt.targets[0].id
    init_value = float(init_stmt.value.value)
    if accumulator in params:
        raise UnsupportedPattern("accumulator name shadows a function parameter")

    if not isinstance(loop_stmt, ast.For):
        raise UnsupportedPattern("second statement must be a single `for` loop")
    loop_kind, target_vars, iter_args = _iterable_sources(loop_stmt.iter, params)

    target = loop_stmt.target
    if isinstance(target, ast.Name):
        loop_vars = [target.id]
    elif isinstance(target, ast.Tuple) and all(
        isinstance(elt, ast.Name) and isinstance(elt.ctx, ast.Store) for elt in target.elts
    ):
        loop_vars = [elt.id for elt in target.elts]  # type: ignore[union-attr]
    else:
        raise UnsupportedPattern("only simple loop variables or tuple unpacking are supported")

    if loop_kind == "zip":
        if len(loop_vars) != len(iter_args):
            raise UnsupportedPattern(
                "zip loop must unpack one variable per iterable"
            )
        if set(iter_args) != set(params):
            raise UnsupportedPattern(
                "zip loop must iterate over all function parameters exactly once"
            )
    else:
        if len(loop_vars) != 1:
            raise UnsupportedPattern("single-iterable loop must bind exactly one variable")
        if set(iter_args) != set(params):
            raise UnsupportedPattern(
                "loop iterable must be the function's only parameter"
            )

    if len(set(loop_vars)) != len(loop_vars):
        raise UnsupportedPattern("loop variable names must be distinct")
    if any(name in params or name == accumulator for name in loop_vars):
        raise UnsupportedPattern("loop variables must not shadow parameters or accumulator")

    loop_body = _skip_docstring(loop_stmt.body)
    if len(loop_body) != 1 or loop_stmt.orelse:
        raise UnsupportedPattern(
            "loop body must be exactly one accumulator update (no else/extra statements)"
        )
    update = loop_body[0]
    if not (
        isinstance(update, ast.AugAssign)
        and isinstance(update.target, ast.Name)
        and update.target.id == accumulator
        and isinstance(update.op, ast.Add)
    ):
        raise UnsupportedPattern(
            "loop body must be exactly `accumulator += <numeric expression>`"
        )

    allowed_names = set(loop_vars)
    _validate_expr(update.value, allowed_names)

    if not (
        isinstance(return_stmt, ast.Return)
        and isinstance(return_stmt.value, ast.Name)
        and return_stmt.value.id == accumulator
    ):
        raise UnsupportedPattern("last statement must be `return <accumulator>`")

    return ReductionPattern(
        function=node.name,
        args=params,
        accumulator=accumulator,
        init_value=init_value,
        loop_kind=loop_kind,
        loop_vars=loop_vars,
        iter_args=iter_args,
        expression=ast.unparse(update.value),
        ast_expression=update.value,
    )


def find_candidate_functions(source: str, filename: str = "<string>") -> list[tuple[ast.FunctionDef, ReductionPattern]]:
    """Top-level functions in source whose bodies match the M2 reduction pattern."""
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


def row_is_function_def(row: dict[str, Any], workspace: Path) -> bool:
    """True when a profile row points at a real `def` in user source.

    Filters `<module>`, `<built-in ...>`, `<listcomp>` and other synthetic
    frames that cannot be optimized as functions.
    """
    func = row.get("func")
    if not isinstance(func, str) or not func or func.startswith("<"):
        return False
    path = _resolve(row.get("file"), workspace)
    if path is None:
        return False
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if not _is_user_source(resolved, workspace):
        return False
    try:
        tree = ast.parse(resolved.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == func
        for node in ast.walk(tree)
    )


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
    - builtin/stdlib/site-packages/venv noise rows are skipped;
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
