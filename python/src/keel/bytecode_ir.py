"""M6-S2/S5: Python bytecode CFG -> typed three-address IR (`keel.m6.ir.v1`).

The front-end is a small symbolic executor over `dis.get_instructions`:
- types come from the S1 trace (`locals_types`, one observed type per local);
- every supported bytecode is lowered to typed IR instructions with fresh SSA
  temporaries for expressions and stable named variables for locals (so loops
  merge without phi nodes);
- basic blocks are keyed by their starting bytecode offset (`b<offset>`) and
  end in an explicit terminator: `jump`, `branch`, `iter_next`, `range_next`,
  `enum_next` or `return`;
- anything outside the whitelist raises `NotCompilable` with the opcode name and
  offset — never a partial IR.

S5 adds while/if-else control flow, indexing (`xs[i]`), `len(xs)`, `range(n)`,
`enumerate(xs)`, tuple building/unpacking, multiple returns and tuple returns.
Opcode aliases from newer CPython versions (`LOAD_FAST_BORROW`, `POP_ITER`,
`NOT_TAKEN`, `LOAD_SMALL_INT`, `BINARY_OP "[]"`) are normalized here.
"""

from __future__ import annotations

import ast
import copy
import dis
import heapq
import inspect
import types
from typing import Any, Callable, Mapping

SCHEMA = "keel.m6.ir.v1"

NUMERIC_TYPES = frozenset({"int", "float", "bool"})
ALLOWED_GLOBALS = frozenset({"len", "range", "enumerate", "zip", "min", "int"})
OBJECT_GLOBALS = frozenset({"math.log"})
MAX_TUPLE = 4
MAX_INLINE_DEPTH = 3
MAX_HELPER_INSTRS = 64
MAX_TOTAL_INLINE_INSNS = 512

BINARY_KINDS = {
    "+": "add",
    "+=": "add",
    "-": "sub",
    "-=": "sub",
    "*": "mul",
    "*=": "mul",
    "/": "truediv",
    "/=": "truediv",
    "//": "floordiv",
    "//=": "floordiv",
    "%": "mod",
    "%=": "mod",
    "**": "pow",
    "**=": "pow",
}

COMPARE_KINDS = {"==", "!=", "<", "<=", ">", ">="}

UNARY_OPS = {
    "UNARY_NEGATIVE": "neg",
    "UNARY_NOT": "not",
    "TO_BOOL": "bool",
}

JUMPS = frozenset(
    {"JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP_ABSOLUTE"}
)

BRANCHES = {
    "POP_JUMP_IF_FALSE": False,
    "POP_JUMP_IF_TRUE": True,
}

LOAD_FASTS = frozenset({"LOAD_FAST", "LOAD_FAST_CHECK", "LOAD_FAST_BORROW", "LOAD_DEREF"})
LOAD_FAST_PAIRS = frozenset({"LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"})


class NotCompilable(Exception):
    """Raised when a function's bytecode is outside the supported subset."""


def _type_of_const(value: Any, offset: int) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if value is None:
        return "none"
    if isinstance(value, types.CodeType):
        raise NotCompilable(
            f"unsupported generator expression (code object constant) at offset {offset}"
        )
    raise NotCompilable(
        f"unsupported constant type {type(value).__name__} at offset {offset}"
    )


def _record_type(fields: list[tuple[str, str]]) -> str:
    return "record<" + ",".join(f"{name}:{ftype}" for name, ftype in fields) + ">"


def _parse_record_type(type_name: Any) -> list[tuple[str, str]] | None:
    if not isinstance(type_name, str):
        return None
    if not (type_name.startswith("record<") and type_name.endswith(">")):
        return None
    body = type_name[7:-1]
    if not body:
        return None
    fields: list[tuple[str, str]] = []
    for part in body.split(","):
        name, sep, ftype = part.partition(":")
        if not sep or not name or ftype not in NUMERIC_TYPES:
            return None
        fields.append((name, ftype))
    return fields


def _result_type(kind: str, left: str, right: str, offset: int) -> str:
    if left not in NUMERIC_TYPES or right not in NUMERIC_TYPES:
        raise NotCompilable(
            f"non-numeric operands for {kind} at offset {offset}: {left}, {right}"
        )
    if kind == "truediv":
        return "float"
    if left == "float" or right == "float":
        return "float"
    return "int"


def _is_iter_type(type_name: Any) -> bool:
    if not isinstance(type_name, str):
        return False
    return (
        (type_name.startswith("iter<") and type_name.endswith(">"))
        or type_name == "range"
        or (type_name.startswith("enum<") and type_name.endswith(">"))
        or (type_name.startswith("zip<") and type_name.endswith(">"))
        or type_name in ("str_iter", "obj_iter")
    )


def _operand(value: Mapping[str, Any]) -> dict[str, Any]:
    if "const" in value:
        return {"const": value["const"]}
    if "name" in value:
        return value["name"]
    raise NotCompilable(f"expected a value operand, got {value.get('type')!r}")


def _item_key(item: Mapping[str, Any]) -> tuple:
    if "values" in item:
        operands = []
        for value in item["values"]:
            if isinstance(value, Mapping) and "const" in value:
                operands.append(("const", value["const"]))
            else:
                operands.append(("var", value))
        return ("tuple", tuple(operands))
    if "builtin" in item:
        return ("builtin", item["builtin"])
    if "method" in item:
        if item.get("type") == "bound_callable":
            return ("bound_callable", item.get("receiver"), item.get("attr"))
        return ("method", item["method"], item.get("container"))
    if "const" in item:
        return ("const", item["const"], item["type"])
    return ("var", item["name"], item["type"])


def _stack_key(stack: list[dict[str, Any]]) -> tuple:
    return tuple(_item_key(item) for item in stack)


def _clean_stack(stack: list[dict[str, Any]], offset: int) -> None:
    for item in stack:
        if not _is_iter_type(item.get("type")):
            raise NotCompilable(
                f"unexpected values left on stack at return offset {offset}"
            )


def _var_types_from_trace(
    trace: Mapping[str, Any] | None,
    arg_names: tuple[str, ...] | list[str] = (),
    container_layouts: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    if not isinstance(trace, Mapping):
        raise NotCompilable("missing type trace (pass trace=trace_function(...))")
    args = set(arg_names)
    layouts = container_layouts or {}
    var_types: dict[str, str] = {}
    for name, types in (trace.get("locals_types") or {}).items():
        unique = list(dict.fromkeys(types or []))
        if not unique:
            continue
        layout = layouts.get(name)
        elem = layout.get("elem") if isinstance(layout, Mapping) else None
        if len(unique) > 1:
            if (
                name not in args
                and set(unique) <= {"range", "list", "NoneType"}
                and ("range" in unique or "list" in unique)
                and elem in (None, "empty", "int", "bool")
            ):
                var_types[name] = "intvec"
                continue
            raise NotCompilable(f"unstable type for local {name!r}: {unique}")
        if unique[0] == "range" and name not in args:
            var_types[name] = "intvec"
            continue
        if unique[0] == "list" and name not in args and elem in (None, "empty", "int", "bool"):
            var_types[name] = "intvec"
            continue
        var_types[name] = unique[0]
    return var_types


def _container_elems_from_trace(trace: Mapping[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, types in (trace.get("container_elem_types") or {}).items():
        unique = list(dict.fromkeys(types or []))
        if len(unique) == 1 and unique[0] in NUMERIC_TYPES:
            result[name] = unique[0]
    return result


def _container_layouts_from_trace(trace: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    raw = trace.get("container_layouts") or {}
    if not isinstance(raw, Mapping):
        return {}
    layouts: dict[str, dict[str, Any]] = {}
    for name, layout in raw.items():
        if isinstance(name, str) and isinstance(layout, Mapping):
            layouts[name] = copy.deepcopy(dict(layout))
    return layouts


def _record_layout_fields(
    layout: Mapping[str, Any], container_name: str, offset: int
) -> list[dict[str, Any]]:
    """Validate and normalize a dict/tuple container layout into IR fields."""
    elem = layout.get("elem")
    if elem == "dict":
        fields = layout.get("fields")
        if not isinstance(fields, Mapping) or not fields:
            raise NotCompilable(
                f"missing or empty dict field layout for container {container_name!r} "
                f"at offset {offset}"
            )
        normalized: list[dict[str, Any]] = []
        for name in sorted(str(k) for k in fields):
            ftype = fields.get(name)
            if ftype not in NUMERIC_TYPES:
                raise NotCompilable(
                    f"unstable or unsupported field type for container "
                    f"{container_name!r}: {name}={ftype!r} at offset {offset}"
                )
            normalized.append({"name": name, "type": ftype})
        return normalized
    if elem == "tuple":
        fields = layout.get("fields")
        if not isinstance(fields, list) or not fields or len(fields) > MAX_TUPLE:
            raise NotCompilable(
                f"unsupported tuple container layout for {container_name!r} "
                f"at offset {offset}: {fields!r}"
            )
        normalized = []
        for index, ftype in enumerate(fields):
            if ftype not in NUMERIC_TYPES:
                raise NotCompilable(
                    f"unstable or unsupported field type for container "
                    f"{container_name!r}: [{index}]={ftype!r} at offset {offset}"
                )
            normalized.append({"name": str(index), "type": ftype})
        return normalized
    raise NotCompilable(
        f"unsupported {elem!r} container layout for {container_name!r} "
        f"at offset {offset}"
    )


class _SyntheticIns:
    """Minimal dis.Instruction stand-in for rewritten loops."""

    __slots__ = ("offset", "opname", "arg", "argval", "argrepr", "payload")

    def __init__(
        self,
        opname: str,
        offset: int,
        *,
        arg: int | None = None,
        argval: Any = None,
        argrepr: str = "",
        payload: Any = None,
    ) -> None:
        self.opname = opname
        self.offset = offset
        self.arg = arg
        self.argval = argval
        self.argrepr = argrepr
        self.payload = payload


def _skip_not_taken(instructions: list[Any], idx: int) -> int:
    while idx < len(instructions) and instructions[idx].opname in ("NOT_TAKEN", "NOP"):
        idx += 1
    return idx


def _rewrite_inline_comprehensions(instructions: list[Any]) -> list[Any]:
    """Fuse `for v in [expr for x in xs if cond]: body` (PEP 709 inline).

    CPython 3.12+ inlines a list comprehension into the surrounding bytecode
    as a temporary list builder loop followed by the consumer `for` loop.  For
    the common reduction shape where that list is immediately consumed by a
    straightforward for-loop body, materializing the list is pure overhead and
    can be fused into one loop over the source container.  The rewrite is
    semantics-preserving for the supported pure numeric subset; any shape that
    does not match exactly is left untouched so the normal IR builder reports
    the original unsupported loop with a clear reason.
    """
    if not instructions:
        return instructions

    result: list[Any] = []
    idx = 0
    max_offset = max(ins.offset for ins in instructions)
    next_offset = max_offset + 32
    by_original_offset = {ins.offset: i for i, ins in enumerate(instructions)}

    def fresh() -> int:
        nonlocal next_offset
        off = next_offset
        next_offset += 2
        return off

    while idx < len(instructions):
        ins = instructions[idx]
        if ins.opname != "GET_ITER":
            result.append(ins)
            idx += 1
            continue

        # Look for the PEP 709 inline-comprehension prologue immediately after
        # the source GET_ITER.
        look = idx + 1
        if look >= len(instructions) or instructions[look].opname != "LOAD_FAST_AND_CLEAR":
            result.append(ins)
            idx += 1
            continue
        comp_var = instructions[look].argval
        j = look + 1
        if not (
            j + 3 < len(instructions)
            and instructions[j].opname == "SWAP"
            and instructions[j].argval == 2
            and instructions[j + 1].opname == "BUILD_LIST"
            and instructions[j + 1].argval == 0
            and instructions[j + 2].opname == "SWAP"
            and instructions[j + 2].argval == 2
        ):
            result.append(ins)
            idx += 1
            continue
        j += 3
        if j < len(instructions) and instructions[j].opname == "GET_ITER":
            j += 1
        if j >= len(instructions) or instructions[j].opname != "FOR_ITER":
            result.append(ins)
            idx += 1
            continue
        comp_for_idx = j
        comp_for_offset = instructions[comp_for_idx].offset
        comp_done_offset = instructions[comp_for_idx].argval
        if not isinstance(comp_done_offset, int) or comp_done_offset not in by_original_offset:
            result.append(ins)
            idx += 1
            continue
        j += 1
        if j < len(instructions) and instructions[j].opname == "STORE_FAST_LOAD_FAST":
            stf_names = instructions[j].argval
            if not isinstance(stf_names, tuple) or len(stf_names) != 2 or stf_names[0] != comp_var:
                result.append(ins)
                idx += 1
                continue
            j += 1
        elif (
            j + 1 < len(instructions)
            and instructions[j].opname == "STORE_FAST"
            and instructions[j].argval == comp_var
            and instructions[j + 1].opname == "LOAD_FAST"
            and instructions[j + 1].argval == comp_var
        ):
            # Python 3.12 emits STORE_FAST x; LOAD_FAST x instead of the fused
            # STORE_FAST_LOAD_FAST; the first load is the loop variable use.
            j += 2
        else:
            result.append(ins)
            idx += 1
            continue

        # Find LIST_APPEND ending the comprehension body before the comp loop
        # header target.
        la_idx = None
        k = j
        while k < len(instructions):
            off = instructions[k].offset
            if off == comp_done_offset:
                break
            op = instructions[k].opname
            if op == "LIST_APPEND":
                la_idx = k
                break
            if op in ("FOR_ITER", "END_FOR", "RETURN_VALUE", "RETURN_CONST", "RERAISE"):
                break
            k += 1
        if la_idx is None:
            result.append(ins)
            idx += 1
            continue

        # Parse optional single filter branch inside the comprehension body.
        branch_positions = [
            kk
            for kk in range(j, la_idx)
            if instructions[kk].opname in BRANCHES
        ]
        if len(branch_positions) > 1:
            result.append(ins)
            idx += 1
            continue
        has_filter = bool(branch_positions)
        cond_ins: list[Any] = []
        expr_ins: list[Any] = []
        parsed = False
        if not has_filter:
            body_ins = [
                instructions[kk]
                for kk in range(j, la_idx)
                if instructions[kk].opname not in ("NOT_TAKEN", "NOP")
            ]
            if all(
                ii.opname not in JUMPS
                and ii.opname not in BRANCHES
                and ii.opname != "FOR_ITER"
                for ii in body_ins
            ):
                expr_ins = body_ins
                parsed = True
        else:
            b_pos = branch_positions[0]
            branch = instructions[b_pos]
            cond_candidate = [
                instructions[kk]
                for kk in range(j, b_pos)
                if instructions[kk].opname not in ("NOT_TAKEN", "NOP")
            ]
            if all(
                ii.opname not in JUMPS
                and ii.opname not in BRANCHES
                and ii.opname != "FOR_ITER"
                for ii in cond_candidate
            ):
                # Branch successors: true/false target and fallthrough.
                next_off = instructions[b_pos + 1].offset if b_pos + 1 < len(instructions) else None
                target_off = branch.argval
                if isinstance(target_off, int) and next_off is not None and target_off in by_original_offset:
                    truth = BRANCHES[branch.opname]
                    true_off, false_off = (target_off, next_off) if truth else (next_off, target_off)
                    expr_start = None
                    skip_ok = False
                    for succ_off in (true_off, false_off):
                        if not isinstance(succ_off, int) or succ_off not in by_original_offset:
                            continue
                        kk = _skip_not_taken(instructions, by_original_offset[succ_off])
                        if kk >= len(instructions):
                            continue
                        if instructions[kk].opname in JUMPS:
                            if (
                                instructions[kk].opname in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")
                                and instructions[kk].argval == comp_for_offset
                            ):
                                skip_ok = True
                            continue
                        # Candidate expression arm: linear instructions up to
                        # LIST_APPEND, no control flow.
                        arm: list[Any] = []
                        kk2 = kk
                        saw_append = False
                        while kk2 < len(instructions):
                            op2 = instructions[kk2].opname
                            if op2 in ("NOT_TAKEN", "NOP"):
                                kk2 += 1
                                continue
                            if op2 == "LIST_APPEND":
                                saw_append = True
                                break
                            if (
                                op2 in JUMPS
                                or op2 in BRANCHES
                                or op2 in ("FOR_ITER", "END_FOR", "RETURN_VALUE", "RETURN_CONST", "RERAISE")
                            ):
                                break
                            arm.append(instructions[kk2])
                            kk2 += 1
                        if saw_append and kk2 == la_idx:
                            expr_start = arm
                    if expr_start is not None and skip_ok:
                        cond_ins = cond_candidate
                        expr_ins = expr_start
                        parsed = True
        if not parsed:
            result.append(ins)
            idx += 1
            continue

        # Verify the LIST_APPEND is followed by a jump back to the comp header.
        after_la = _skip_not_taken(instructions, la_idx + 1)
        if (
            after_la >= len(instructions)
            or instructions[after_la].opname not in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")
            or instructions[after_la].argval != comp_for_offset
        ):
            result.append(ins)
            idx += 1
            continue

        # Parse comprehension epilogue + consumer for-loop header.
        comp_done_idx = by_original_offset[comp_done_offset]
        if instructions[comp_done_idx].opname != "END_FOR":
            result.append(ins)
            idx += 1
            continue
        e = _skip_not_taken(instructions, comp_done_idx + 1)
        if e < len(instructions) and instructions[e].opname in ("POP_TOP", "POP_ITER"):
            e += 1
        e = _skip_not_taken(instructions, e)
        if not (
            e < len(instructions)
            and instructions[e].opname == "SWAP"
            and instructions[e].argval == 2
        ):
            result.append(ins)
            idx += 1
            continue
        e += 1
        e = _skip_not_taken(instructions, e)
        if not (
            e < len(instructions)
            and instructions[e].opname == "STORE_FAST"
            and instructions[e].argval == comp_var
        ):
            result.append(ins)
            idx += 1
            continue
        e += 1
        e = _skip_not_taken(instructions, e)
        if e < len(instructions) and instructions[e].opname == "GET_ITER":
            e += 1
        if e >= len(instructions) or instructions[e].opname != "FOR_ITER":
            result.append(ins)
            idx += 1
            continue
        cons_for_idx = e
        cons_for_offset = instructions[cons_for_idx].offset
        cons_done_offset = instructions[cons_for_idx].argval
        e += 1
        if e >= len(instructions) or instructions[e].opname != "STORE_FAST":
            result.append(ins)
            idx += 1
            continue
        cons_var = instructions[e].argval
        if not isinstance(cons_done_offset, int) or cons_done_offset not in by_original_offset:
            result.append(ins)
            idx += 1
            continue
        cons_body_start = e + 1

        # Support straight-line consumer body (no inner control flow), ending
        # in JUMP_BACKWARD back to the consumer header.
        cons_body: list[Any] = []
        kk = cons_body_start
        body_end_idx = None
        while kk < len(instructions):
            op2 = instructions[kk].opname
            if op2 in ("NOT_TAKEN", "NOP"):
                kk += 1
                continue
            if op2 in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT"):
                if instructions[kk].argval == cons_for_offset:
                    body_end_idx = kk
                break
            if (
                op2 in JUMPS
                or op2 in BRANCHES
                or op2 in ("FOR_ITER", "END_FOR", "RETURN_VALUE", "RETURN_CONST", "RERAISE")
            ):
                break
            cons_body.append(instructions[kk])
            kk += 1
        if body_end_idx is None:
            result.append(ins)
            idx += 1
            continue

        # Build fused loop: xs iterator -> filter -> comprehension expr ->
        # consumer loop variable -> consumer body.
        result.append(ins)  # original GET_ITER on the source container
        loop_off = fresh()
        store_x_off = fresh()
        load_x_off = fresh()
        store_cons_off = fresh()
        jump_off = fresh()
        branch_off = fresh() if has_filter else None
        result.append(
            _SyntheticIns("FOR_ITER", loop_off, argval=int(cons_done_offset))
        )
        result.append(_SyntheticIns("STORE_FAST", store_x_off, argval=comp_var))
        result.append(_SyntheticIns("LOAD_FAST", load_x_off, argval=comp_var))
        if has_filter:
            result.extend(cond_ins)
            assert branch_off is not None
            result.append(
                _SyntheticIns(
                    "POP_JUMP_IF_FALSE",
                    branch_off,
                    argval=loop_off,
                )
            )
        result.extend(expr_ins)
        result.append(_SyntheticIns("STORE_FAST", store_cons_off, argval=cons_var))
        result.extend(cons_body)
        result.append(
            _SyntheticIns(
                "JUMP_BACKWARD",
                jump_off,
                argval=loop_off,
            )
        )
        # Continue after consumer loop's JUMP_BACKWARD; the original consumer
        # END_FOR bookkeeping and rest of function remain unchanged.
        idx = body_end_idx + 1
    return result



def _feedback_entry(name: str, module_globals: Any) -> dict[str, Any] | None:
    import builtins
    import math

    value: Any = None
    found = False
    if isinstance(module_globals, Mapping) and name in module_globals:
        value = module_globals[name]
        found = True
    elif hasattr(builtins, name):
        value = getattr(builtins, name)
        found = True
    if not found:
        return {"name": name, "type": "missing"}
    if value is math.log:
        return {"name": name, "type": "builtin_function_or_method", "module_func": "math.log"}
    for bname in ("len", "range", "enumerate", "zip", "min", "max", "int", "str", "float", "bool"):
        if value is getattr(builtins, bname, None):
            return {"name": name, "type": type(value).__name__, "builtin": bname}
    return {"name": name, "type": type(value).__name__}


def _rewrite_genexpr_max(
    instructions: list[Any],
    module_globals: Any,
) -> tuple[list[Any], dict[str, str], dict[str, dict[str, Any]], bool]:
    """Inline ``max(<generator expression>)`` into a native object loop.

    This covers the reduction shape emitted by CPython for
    ``max(log(...) - logtotal + route[x + 1][0], x) for x in DAG[idx])``:
    a closure tuple + generator code object, one loop over the iterable and a
    tuple-valued maximum reduction.  Anything outside this exact shape is left
    untouched so the normal front-end reports the original opcode.
    """
    if not instructions:
        return instructions, {}, {}, False
    max_offset = max(ins.offset for ins in instructions)
    next_offset = max_offset + 32

    def fresh() -> int:
        nonlocal next_offset
        off = next_offset
        next_offset += 2
        return off

    result: list[Any] = []
    extra_locals: dict[str, str] = {}
    extra_feedback: dict[str, dict[str, Any]] = {}
    rewritten = False
    idx = 0
    while idx < len(instructions):
        ins = instructions[idx]
        if not (ins.opname == "LOAD_GLOBAL" and ins.argval == "max"):
            result.append(ins)
            idx += 1
            continue
        # Match: max; <closure value loads>; BUILD_TUPLE k;
        # LOAD_CONST <genexpr>; MAKE_FUNCTION [closure flag inline on 3.12
        # or via SET_FUNCTION_ATTRIBUTE 8 on 3.13+];
        # <iterable>; GET_ITER; CALL 0; CALL 1.
        j = idx + 1
        closure_names: list[str] = []
        while j < len(instructions) and instructions[j].opname in (
            "LOAD_FAST",
            "LOAD_DEREF",
            "LOAD_CLOSURE",
            "LOAD_FAST_BORROW",
        ):
            closure_names.append(instructions[j].argval)
            j += 1
        if (
            j + 3 >= len(instructions)
            or instructions[j].opname != "BUILD_TUPLE"
            or instructions[j + 1].opname != "LOAD_CONST"
            or not isinstance(instructions[j + 1].argval, types.CodeType)
            or instructions[j + 2].opname != "MAKE_FUNCTION"
        ):
            result.append(ins)
            idx += 1
            continue
        k_tuple = instructions[j].argval
        gen_code = instructions[j + 1].argval
        if (
            not isinstance(k_tuple, int)
            or k_tuple != len(closure_names)
            or k_tuple != len(gen_code.co_freevars)
            or gen_code.co_name != "<genexpr>"
        ):
            result.append(ins)
            idx += 1
            continue
        after_make = j + 3
        make_fn = instructions[j + 2]
        has_closure_flag = isinstance(make_fn.arg, int) and bool(make_fn.arg & 8)
        if after_make < len(instructions) and instructions[after_make].opname == "SET_FUNCTION_ATTRIBUTE":
            if instructions[after_make].arg != 8:
                result.append(ins)
                idx += 1
                continue
            has_closure_flag = True
            after_make += 1
        if not has_closure_flag:
            result.append(ins)
            idx += 1
            continue
        free_map = dict(zip(gen_code.co_freevars, closure_names))
        j = after_make
        iter_start = j
        while j < len(instructions) and instructions[j].opname != "GET_ITER":
            if instructions[j].opname in JUMPS or instructions[j].opname in BRANCHES:
                break
            j += 1
        if (
            j + 2 >= len(instructions)
            or instructions[j].opname != "GET_ITER"
            or instructions[j + 1].opname != "CALL" or instructions[j + 1].arg not in (0, None)
            or instructions[j + 2].opname != "CALL" or instructions[j + 2].arg != 1
        ):
            result.append(ins)
            idx += 1
            continue
        iterable = instructions[iter_start:j]

        # Locate the single FOR_ITER in the nested generator and its body up
        # to YIELD_VALUE.
        gen_ins = list(dis.get_instructions(gen_code))
        for_idx = None
        for gi, g in enumerate(gen_ins):
            if g.opname == "FOR_ITER":
                for_idx = gi
                break
        if for_idx is None or for_idx + 2 >= len(gen_ins):
            result.append(ins)
            idx += 1
            continue
        g_store = gen_ins[for_idx + 1]
        if g_store.opname == "STORE_FAST_LOAD_FAST":
            g_names = g_store.argval
            if not isinstance(g_names, tuple) or len(g_names) != 2:
                result.append(ins)
                idx += 1
                continue
            loop_var = g_names[0]
            body_start = for_idx + 1
            body_prefix = [g_store]
        elif g_store.opname == "STORE_FAST":
            loop_var = g_store.argval
            body_start = for_idx + 2
            body_prefix = []
        else:
            result.append(ins)
            idx += 1
            continue
        yield_idx = None
        for gi in range(body_start, len(gen_ins)):
            if gen_ins[gi].opname == "YIELD_VALUE":
                yield_idx = gi
                break
            if gen_ins[gi].opname in ("RETURN_VALUE", "RETURN_CONST"):
                break
        if yield_idx is None:
            result.append(ins)
            idx += 1
            continue
        body = gen_ins[body_start:yield_idx]
        # If loop var was stored+loaded fused, skip the fused load too; the
        # prefix instruction is replaced by a plain STORE_FAST later.
        body_clean: list[Any] = []
        for b in body:
            if b is g_store:
                continue
            body_clean.append(b)
        if g_store.opname == "STORE_FAST_LOAD_FAST":
            # STORE_FAST_LOAD_FAST stores then loads loop var: our loop body
            # starts with LOAD_FAST hidden_x in the first expression, so keep
            # the load semantics by prepending it.
            if body_clean:
                body_clean.insert(0, _SyntheticIns("LOAD_FAST", fresh(), argval=loop_var))
        # Find simple `x or default` branch sequence in the body.
        processed_body: list[Any] = []
        bi = 0
        while bi < len(body_clean):
            b = body_clean[bi]
            if b.opname == "COPY":
                bp = bi + 1
                if bp < len(body_clean) and body_clean[bp].opname == "TO_BOOL":
                    bp += 1
                if bp < len(body_clean) and body_clean[bp].opname == "POP_JUMP_IF_TRUE":
                    q = bp + 1
                    while q < len(body_clean) and body_clean[q].opname in ("NOT_TAKEN", "NOP"):
                        q += 1
                    if (
                        q + 1 < len(body_clean)
                        and body_clean[q].opname == "POP_TOP"
                        and body_clean[q + 1].opname in ("LOAD_CONST", "LOAD_SMALL_INT")
                    ):
                        target = body_clean[bp].argval
                        default_const = body_clean[q + 1].argval
                        # Find target index (instruction after target offset).
                        target_pos = None
                        for bj in range(q + 2, len(body_clean)):
                            if body_clean[bj].offset == target:
                                target_pos = bj
                                break
                        if target_pos is not None:
                            processed_body.append(
                                _SyntheticIns("KEEL_OBJ_OR", fresh(), payload=default_const)
                            )
                            bi = target_pos
                            continue
            if b.opname in ("NOT_TAKEN", "NOP"):
                bi += 1
                continue
            processed_body.append(b)
            bi += 1

        # Build hidden locals and emitted bytecode.
        serial = next_offset
        acc_name = f"__keel_max_acc_{serial}"
        x_name = f"__keel_max_x_{serial}"
        x_obj_name = f"__keel_max_xobj_{serial}"
        has_str_iterable = any(
            it.opname == "LOAD_CONST" and isinstance(it.argval, str) for it in iterable
        )
        use_int_loop = not has_str_iterable
        extra_locals[acc_name] = "pobj"
        if use_int_loop:
            extra_locals[x_obj_name] = "pobj"
            extra_locals[x_name] = "int"
        else:
            extra_locals[x_name] = "pobj"
        header_off = fresh()
        done_off = fresh()

        # Re-emit iterable expression with fresh offsets (no closure semantics
        # needed in parent after normalization handled in main builder).
        for it in iterable:
            result.append(
                _SyntheticIns(
                    it.opname, fresh(), arg=it.arg if isinstance(it.arg, int) else None,
                    argval=it.argval, argrepr=getattr(it, "argrepr", ""),
                )
            )
        result.append(_SyntheticIns("KEEL_NULL", fresh(), argval=acc_name))
        result.append(_SyntheticIns("GET_ITER", fresh()))
        result.append(_SyntheticIns("FOR_ITER", header_off, argval=done_off))
        if use_int_loop:
            result.append(_SyntheticIns("STORE_FAST", fresh(), argval=x_obj_name))
            result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=x_obj_name))
            result.append(_SyntheticIns("KEEL_TO_INT", fresh()))
            result.append(_SyntheticIns("STORE_FAST", fresh(), argval=x_name))
        else:
            result.append(_SyntheticIns("STORE_FAST", fresh(), argval=x_name))
        pair_tail = (
            bool(processed_body)
            and processed_body[-1].opname == "BUILD_TUPLE"
            and getattr(processed_body[-1], "arg", None) == 2
        )
        body_to_emit = processed_body[:-1] if pair_tail else processed_body
        for b in body_to_emit:
            if b.opname == "LOAD_DEREF":
                result.append(_SyntheticIns("LOAD_DEREF", fresh(), argval=free_map.get(b.argval, b.argval)))
            elif b.opname in ("LOAD_FAST", "LOAD_FAST_BORROW"):
                nm = b.argval
                if nm in free_map:
                    # Free variables are parent locals in the inlined loop.
                    result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=free_map[nm]))
                elif nm == loop_var:
                    result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=x_name))
                elif nm == ".0":
                    result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=x_name))
                else:
                    result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=nm))
            elif b.opname in ("LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"):
                names = b.argval
                if not isinstance(names, tuple) or len(names) != 2:
                    raise NotCompilable(f"unsupported fused load inside generator at {b.offset}")
                for nm in names:
                    mapped = free_map.get(nm, nm)
                    if mapped == loop_var:
                        mapped = x_name
                    result.append(_SyntheticIns("LOAD_FAST", fresh(), argval=mapped))
            elif b.opname == "LOAD_GLOBAL":
                off = fresh()
                entry = _feedback_entry(b.argval, module_globals)
                extra_feedback[str(off)] = entry
                result.append(_SyntheticIns("LOAD_GLOBAL", off, argval=b.argval))
            elif b.opname == "KEEL_OBJ_OR":
                result.append(_SyntheticIns("KEEL_OBJ_OR", fresh(), payload=b.payload))
            elif b.opname == "BINARY_SLICE" and False:
                pass
            else:
                result.append(
                    _SyntheticIns(
                        b.opname, fresh(), arg=b.arg if isinstance(b.arg, int) else None,
                        argval=b.argval, argrepr=getattr(b, "argrepr", ""),
                    )
                )
        if pair_tail:
            result.append(_SyntheticIns("KEEL_MAX_PAIR_UPDATE", fresh(), argval=acc_name))
        else:
            result.append(_SyntheticIns("KEEL_MAX_UPDATE", fresh(), argval=acc_name))
        result.append(_SyntheticIns("JUMP_BACKWARD", fresh(), argval=header_off))
        result.append(_SyntheticIns("END_FOR", done_off))
        result.append(_SyntheticIns("KEEL_MAX_RESULT", fresh(), argval=acc_name))
        rewritten = True
        idx = j + 3
    return result, extra_locals, extra_feedback, rewritten


def build_pipeline_ir(
    source_path: "str | Path", function: str, line: int
) -> dict[str, Any] | None:
    """Recognize the batch text-line parse/aggregate pipeline shape.

    Exact supported shape (M8-S5):
        def f(lines):
            total = 0.0
            for line in lines:
                text = line.strip()
                if text:
                    total += float(text)
            return total

    Returns a self-describing IR carrying `special="line_parse_sum"`; the
    codegen lowers it to a guarded native C loop that parses ASCII lines with
    CPython's own float parser and falls back on any unsupported input.
    """
    import os
    from pathlib import Path as _Path

    path = _Path(os.fspath(source_path))
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return None
    fn = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function and node.lineno == line:
            fn = node
            break
    if fn is None:
        return None
    args = fn.args
    if (
        len(args.args) != 1
        or args.posonlyargs
        or args.kwonlyargs
        or args.vararg is not None
        or args.kwarg is not None
        or args.defaults
    ):
        return None
    param = args.args[0].arg
    body = [stmt for stmt in fn.body if not isinstance(stmt, ast.Expr)]
    if len(body) != 3:
        return None
    init, loop, ret = body
    if not (
        isinstance(init, ast.Assign)
        and len(init.targets) == 1
        and isinstance(init.targets[0], ast.Name)
        and isinstance(init.value, ast.Constant)
        and isinstance(init.value.value, (int, float))
        and not isinstance(init.value.value, bool)
        and init.value.value == 0
    ):
        return None
    acc = init.targets[0].id
    if not (
        isinstance(ret, ast.Return)
        and isinstance(ret.value, ast.Name)
        and ret.value.id == acc
    ):
        return None
    if not (
        isinstance(loop, ast.For)
        and isinstance(loop.target, ast.Name)
        and isinstance(loop.iter, ast.Name)
        and loop.iter.id == param
        and not loop.orelse
        and len(loop.body) == 2
    ):
        return None
    line_var = loop.target.id
    assign, check = loop.body
    if not (
        isinstance(assign, ast.Assign)
        and len(assign.targets) == 1
        and isinstance(assign.targets[0], ast.Name)
        and isinstance(assign.value, ast.Call)
        and isinstance(assign.value.func, ast.Attribute)
        and assign.value.func.attr == "strip"
        and isinstance(assign.value.func.value, ast.Name)
        and assign.value.func.value.id == line_var
        and not assign.value.args
        and not assign.value.keywords
    ):
        return None
    text_var = assign.targets[0].id
    if not (
        isinstance(check, ast.If)
        and isinstance(check.test, ast.Name)
        and check.test.id == text_var
        and not check.orelse
        and len(check.body) == 1
    ):
        return None
    aug = check.body[0]
    if not (
        isinstance(aug, ast.AugAssign)
        and isinstance(aug.target, ast.Name)
        and aug.target.id == acc
        and isinstance(aug.op, ast.Add)
        and isinstance(aug.value, ast.Call)
        and isinstance(aug.value.func, ast.Name)
        and aug.value.func.id == "float"
        and len(aug.value.args) == 1
        and not aug.value.keywords
        and isinstance(aug.value.args[0], ast.Name)
        and aug.value.args[0].id == text_var
    ):
        return None
    return {
        "schema": SCHEMA,
        "special": "line_parse_sum",
        "arg_names": [param],
        "arg_types": ["list"],
        "container_elem": {param: "str"},
        "container_layouts": {},
        "vars": {param: "list"},
        "entry": "b0",
        "blocks": [
            {
                "label": "b0",
                "instrs": [],
                "term": {
                    "op": "return",
                    "value": {"const": 0.0},
                    "type": "float",
                },
            }
        ],
        "inlined_helpers": [],
        "pipeline": {
            "kind": "line_parse_sum",
            "strip": True,
            "skip_empty": True,
            "parse": "float",
            "accumulator": "float",
        },
        "source": {"function": function, "line": line},
    }


def build_ir(
    fn: Any,
    trace: Mapping[str, Any] | None = None,
    *,
    helpers: Mapping[str, Any] | None = None,
    module_globals: Mapping[str, Any] | None = None,
    library_method: Mapping[str, Any] | None = None,
    _active_helpers: set[str] | None = None,
    _inline_depth: int = 0,
) -> dict[str, Any]:
    """Lower `fn`'s bytecode into `keel.m6.ir.v1` using S1 type feedback.

    `fn` may be a Python function or a bare code object (the parent optimizer
    compiles the entry source and extracts the code object without executing
    user code). Pure leaf helpers (parameters/constants/arithmetic, single
    return) referenced from the entry module are inlined into the caller IR;
    their code fingerprints are recorded in `inlined_helpers`.
    """
    if isinstance(fn, types.CodeType):
        code = fn
        display_name = getattr(code, "co_qualname", code.co_name)
    else:
        code = getattr(fn, "__code__", None)
        if code is None:
            raise ValueError("build_ir expects a Python function or code object")
        display_name = getattr(fn, "__qualname__", getattr(fn, "__name__", "<unknown>"))
        if module_globals is None:
            module_globals = getattr(fn, "__globals__", None)

    active_helpers = set(_active_helpers or ())
    active_helpers.add(code.co_name)
    inline_depth = int(_inline_depth)
    inlined_meta: list[dict[str, Any]] = []
    inline_budget = {"used": 0}

    def _resolve_helper_code(name: str) -> types.CodeType | None:
        obj: Any = None
        found = False
        if helpers is not None and name in helpers:
            obj = helpers[name]
            found = True
        elif isinstance(module_globals, Mapping) and name in module_globals:
            obj = module_globals[name]
            found = True
        if not found:
            return None
        if isinstance(obj, types.CodeType):
            return obj
        if callable(obj):
            candidate = getattr(obj, "__code__", None)
            if isinstance(candidate, types.CodeType):
                return candidate
        return None

    arg_names = list(code.co_varnames[: code.co_argcount])
    container_layouts = _container_layouts_from_trace(trace)
    var_types = _var_types_from_trace(trace, arg_names, container_layouts)
    for name in arg_names:
        if name not in var_types:
            raise NotCompilable(f"missing type feedback for arg {name!r}")
    if library_method is not None:
        if not arg_names:
            raise NotCompilable("library method has no self argument")
        self_name = arg_names[0]
        observed = var_types.get(self_name)
        expected_class = library_method.get("class")
        if not isinstance(expected_class, str) or observed != expected_class:
            raise NotCompilable(
                f"library method self type mismatch: observed {observed!r}, expected {expected_class!r}"
            )
        attrs = library_method.get("attrs")
        attr_types = library_method.get("attr_types")
        if attrs is None:
            attrs = {}
        if attr_types is None:
            attr_types = {}
        if not isinstance(attrs, Mapping) or not isinstance(attr_types, Mapping):
            raise NotCompilable("library method self specialization has malformed attrs metadata")
        if not attrs and not attr_types:
            raise NotCompilable("library method self specialization requires attrs metadata")
        var_types[self_name] = "self"
    arg_types = [var_types[name] for name in arg_names]
    container_elems = _container_elems_from_trace(trace)
    global_feedback = trace.get("global_feedback") if isinstance(trace, Mapping) else None
    if not isinstance(global_feedback, Mapping):
        global_feedback = {}
    global_guards: list[dict[str, Any]] = []

    instructions = list(dis.get_instructions(code))
    if not instructions:
        raise NotCompilable("empty code object")
    instructions = _rewrite_inline_comprehensions(instructions)
    instructions, extra_obj_locals, extra_obj_fb, generic_tuples = _rewrite_genexpr_max(
        instructions, module_globals
    )
    if extra_obj_locals:
        var_types.update(extra_obj_locals)
    if extra_obj_fb:
        global_feedback = dict(global_feedback)
        global_feedback.update(extra_obj_fb)
    # Locals that receive a string slice must hold a real Python str object
    # (not an int32 codepoint), because slices can flow into dict keys /
    # membership tests and other Python object operations.
    for _idx, _ins in enumerate(instructions):
        if (
            _ins.opname == "BINARY_SLICE"
            and _idx + 1 < len(instructions)
            and instructions[_idx + 1].opname == "STORE_FAST"
        ):
            _target = instructions[_idx + 1].argval
            if var_types.get(_target) == "str":
                var_types[_target] = "ostr"
    by_offset = {ins.offset: idx for idx, ins in enumerate(instructions)}
    offsets = [ins.offset for ins in instructions]
    instruction_offsets = set(offsets)

    # ---- basic block leaders ------------------------------------------------
    leaders: set[int] = {instructions[0].offset}
    for idx, ins in enumerate(instructions):
        op = ins.opname
        target = ins.argval
        if (op in JUMPS or op in BRANCHES or op == "FOR_ITER") and isinstance(
            target, int
        ) and target in instruction_offsets:
            leaders.add(target)
        if op in JUMPS or op in BRANCHES or op in ("FOR_ITER", "RETURN_VALUE", "RETURN_CONST"):
            if idx + 1 < len(instructions):
                leaders.add(instructions[idx + 1].offset)

    def label(offset: int) -> str:
        return f"b{offset}"

    counters = {"t": 0, "it": 0, "rg": 0, "en": 0, "zp": 0}
    vars_table: dict[str, str] = dict(var_types)
    self_dict_cache: dict[tuple[str, str], str] = {}

    def new_temp(prefix: str, type_name: str) -> str:
        if prefix not in counters:
            counters[prefix] = 0
        name = f"{prefix}{counters[prefix]}"
        counters[prefix] += 1
        vars_table[name] = type_name
        return name

    def self_dict_cache_var(receiver: str, attr: str) -> str:
        key = (receiver, attr)
        if key not in self_dict_cache:
            self_dict_cache[key] = new_temp("sd", "self_dict_cache")
        return self_dict_cache[key]

    def _simple_operand(item: Mapping[str, Any], offset: int) -> Any:
        if (
            "values" in item
            or "builtin" in item
            or "helper" in item
            or ("const" not in item and "name" not in item)
        ):
            raise NotCompilable(
                f"unsupported helper argument ({item.get('type')!r}) at offset {offset}"
            )
        if "const" in item:
            return {"const": item["const"]}
        return item["name"]

    def _map_helper_operand(value: Any, mapping: Mapping[str, str]) -> Any:
        if isinstance(value, str):
            return mapping.get(value, value)
        if isinstance(value, dict):
            return dict(value)
        return value

    def _inline_helper_call(
        helper_name: str,
        helper_code: types.CodeType,
        args: list[dict[str, Any]],
        instrs_out: list[dict[str, Any]],
        stack: list[dict[str, Any]],
        offset: int,
    ) -> None:
        if helper_name in active_helpers:
            raise NotCompilable(
                f"helper {helper_name!r} 不可内联：递归调用（recursive helper call）"
            )
        if inline_depth + 1 > MAX_INLINE_DEPTH:
            raise NotCompilable(
                f"helper {helper_name!r} exceeds inline depth budget {MAX_INLINE_DEPTH}（超过内联深度预算）"
            )
        if (
            helper_code.co_kwonlyargcount
            or helper_code.co_flags
            & (
                inspect.CO_VARARGS
                | inspect.CO_VARKEYWORDS
                | inspect.CO_GENERATOR
                | inspect.CO_COROUTINE
                | inspect.CO_ASYNC_GENERATOR
            )
        ):
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：仅支持普通位置参数函数）"
            )
        h_args = list(helper_code.co_varnames[: helper_code.co_argcount])
        if len(args) != len(h_args):
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：调用参数个数不匹配）"
            )
        arg_operands: list[Any] = []
        arg_types: list[str] = []
        for arg in args:
            atype = arg.get("type")
            if atype not in ("int", "float"):
                raise NotCompilable(
                    f"helper {helper_name!r} is not inlinable（辅助函数不可内联：参数类型 {atype!r} 只支持 int/float）"
                )
            arg_operands.append(_simple_operand(arg, offset))
            arg_types.append(atype)
        synthetic_trace = {
            "arg_names": h_args,
            "arg_types": list(arg_types),
            "locals_types": {n: [t] for n, t in zip(h_args, arg_types)},
            "container_elem_types": {},
            "container_layouts": {},
        }
        try:
            helper_ir = build_ir(
                helper_code,
                synthetic_trace,
                helpers=helpers,
                module_globals=module_globals,
                _active_helpers=active_helpers | {helper_name},
                _inline_depth=inline_depth + 1,
            )
        except NotCompilable as exc:
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：仅支持只含参数/常量/算术运算和单一 return 的直线函数）: {exc}"
            ) from exc
        hblocks = helper_ir.get("blocks") or []
        if len(hblocks) != 1:
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：只支持没有分支/循环的直线函数）"
            )
        hterm = hblocks[0].get("term") or {}
        if hterm.get("op") != "return":
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：只支持单一 return 的直线函数）"
            )
        h_instrs = hblocks[0].get("instrs") or []
        if len(h_instrs) > MAX_HELPER_INSTRS:
            raise NotCompilable(
                f"helper {helper_name!r} exceeds inline size budget {MAX_HELPER_INSTRS} instructions（辅助函数过大，超过内联大小预算）"
            )
        inline_budget["used"] += len(h_instrs) + 1
        if inline_budget["used"] > MAX_TOTAL_INLINE_INSNS:
            raise NotCompilable(
                f"inlined helpers exceed total size budget {MAX_TOTAL_INLINE_INSNS} instructions（内联总大小预算超限）"
            )
        for hi in h_instrs:
            if hi.get("op") not in ("binop", "unary", "move"):
                raise NotCompilable(
                    f"helper {helper_name!r} is not inlinable（辅助函数不可内联：只支持参数/常量/算术和单一 return）: unsupported helper op {hi.get('op')!r}"
                )
        ret_type = hterm.get("type")
        if ret_type not in ("int", "float"):
            raise NotCompilable(
                f"helper {helper_name!r} is not inlinable（辅助函数不可内联：返回值必须为 int/float 数值）: return type {ret_type!r}"
            )
        mapping: dict[str, str] = {}
        for vname, vtype in (helper_ir.get("vars") or {}).items():
            mapping[vname] = new_temp("h", vtype)
        for pname, arg_op, atype in zip(h_args, arg_operands, arg_types):
            instrs_out.append(
                {
                    "op": "move",
                    "dst": mapping[pname],
                    "src": arg_op,
                    "type": atype,
                }
            )
        for hi in h_instrs:
            hop = hi["op"]
            if hop == "move":
                instrs_out.append(
                    {
                        "op": "move",
                        "dst": mapping[hi["dst"]],
                        "src": _map_helper_operand(hi["src"], mapping),
                        "type": hi["type"],
                    }
                )
            elif hop == "binop":
                instrs_out.append(
                    {
                        "op": "binop",
                        "dst": mapping[hi["dst"]],
                        "kind": hi["kind"],
                        "left": _map_helper_operand(hi["left"], mapping),
                        "right": _map_helper_operand(hi["right"], mapping),
                        "type": hi["type"],
                    }
                )
            else:
                instrs_out.append(
                    {
                        "op": "unary",
                        "dst": mapping[hi["dst"]],
                        "kind": hi["kind"],
                        "src": _map_helper_operand(hi["src"], mapping),
                        "type": hi["type"],
                    }
                )
        result_temp = new_temp("t", ret_type)
        instrs_out.append(
            {
                "op": "move",
                "dst": result_temp,
                "src": _map_helper_operand(hterm.get("value"), mapping),
                "type": ret_type,
            }
        )
        stack.append({"name": result_temp, "type": ret_type})

        from .bytecode_trace import code_fingerprint

        direct = {
            "name": helper_name,
            "code_sha": code_fingerprint(helper_code),
            "params": list(h_args),
            "line": int(helper_code.co_firstlineno),
        }
        for entry in [direct, *(helper_ir.get("inlined_helpers") or [])]:
            key = (entry.get("name"), entry.get("code_sha"))
            if all((x.get("name"), x.get("code_sha")) != key for x in inlined_meta):
                inlined_meta.append(entry)

    # offset -> (entry stack, processed flag)
    states: dict[int, list[dict[str, Any]]] = {}
    processed: set[int] = set()
    blocks: dict[int, dict[str, Any]] = {}
    pending: list[int] = []

    def enqueue(offset: int, stack: list[dict[str, Any]]) -> None:
        if offset not in instruction_offsets:
            raise NotCompilable(f"jump target {offset} is not an instruction boundary")
        if offset not in leaders:
            raise NotCompilable(f"internal error: jump target {offset} is not a block leader")
        if offset in states:
            if _stack_key(states[offset]) != _stack_key(stack):
                raise NotCompilable(
                    f"incompatible stack merge at offset {offset}: "
                    f"{_stack_key(states[offset])} vs {_stack_key(stack)}"
                )
            return
        states[offset] = [dict(item) for item in stack]
        heapq.heappush(pending, offset)

    enqueue(instructions[0].offset, [])

    while pending:
        start = heapq.heappop(pending)
        if start in processed:
            continue
        processed.add(start)
        stack: list[dict[str, Any]] = [dict(item) for item in states[start]]
        instrs_out: list[dict[str, Any]] = []
        term: dict[str, Any] | None = None
        idx = by_offset[start]

        def pop(offset: int) -> dict[str, Any]:
            if not stack:
                raise NotCompilable(f"stack underflow at offset {offset}")
            return stack.pop()

        def operand(item: Mapping[str, Any], offset: int) -> Any:
            if "values" in item or "builtin" in item or ("const" not in item and "name" not in item):
                raise NotCompilable(
                    f"unsupported value ({item.get('type')!r}) at offset {offset}"
                )
            return _operand(item)

        def store_local(name: str, value: Mapping[str, Any], offset: int) -> None:
            if "values" in value or "builtin" in value:
                raise NotCompilable(
                    f"unsupported store to local {name!r} at offset {offset}"
                )
            vtype = value.get("type")
            if isinstance(vtype, str) and vtype.startswith("record<"):
                tname = vtype
            elif vtype == "char":
                if var_types.get(name) == "ostr":
                    var_types[name] = "ostr"
                    vars_table[name] = "ostr"
                    instrs_out.append(
                        {
                            "op": "char_to_str",
                            "dst": name,
                            "src": operand(value, offset),
                            "type": "ostr",
                        }
                    )
                    return
                tname = "char"
            elif vtype == "ostr":
                tname = "ostr"
            elif vtype == "dict":
                if "name" not in value:
                    raise NotCompilable(
                        f"unsupported dict store to local {name!r} at offset {offset}"
                    )
                tname = "dict"
            elif vtype == "none":
                tname = var_types.get(name)
                if tname not in ("intvec", "dict", "ostr", "pobj", "pyobj"):
                    raise NotCompilable(
                        f"unsupported local type {vtype!r} for {name!r} at offset {offset}"
                    )
            else:
                if vtype == "str":
                    raise NotCompilable(
                        f"unsupported local type {vtype!r} for {name!r} at offset {offset}"
                    )
                tname = var_types.get(name) or vtype
                if tname == "intvec" and vtype == "list":
                    raise NotCompilable(
                        f"aliasing a Python list into numeric local {name!r} is not supported at offset {offset}"
                    )
            var_types[name] = tname
            vars_table[name] = tname
            instrs_out.append(
                {
                    "op": "move",
                    "dst": name,
                    "src": operand(value, offset),
                    "type": tname,
                }
            )

        def finish_jump(target: int) -> None:
            nonlocal term
            term = {"op": "jump", "target": label(target)}
            enqueue(target, stack)

        def finish_branch(cond: dict[str, Any], if_true: int, if_false: int) -> None:
            nonlocal term
            term = {
                "op": "branch",
                "cond": operand(cond, instructions[by_offset[start]].offset),
                "if_true": label(if_true),
                "if_false": label(if_false),
            }

        skip_pop_top = False
        while idx < len(instructions):
            ins = instructions[idx]
            offset = ins.offset
            if idx > by_offset[start] and offset in leaders:
                finish_jump(offset)
                break
            op = ins.opname
            next_offset = instructions[idx + 1].offset if idx + 1 < len(instructions) else None

            if skip_pop_top:
                skip_pop_top = False
                if op == "POP_TOP":
                    idx += 1
                    continue

            if op in ("RESUME", "NOP", "EXTENDED_ARG", "CACHE", "NOT_TAKEN", "MAKE_CELL"):
                idx += 1
                continue

            if op == "KEEL_NULL":
                instrs_out.append({"op": "obj_null_set", "dst": ins.argval, "type": "none"})
                idx += 1
                continue
            if op == "KEEL_TO_INT":
                src = pop(offset)
                dst = new_temp("t", "int")
                instrs_out.append(
                    {
                        "op": "obj_to_int",
                        "dst": dst,
                        "src": operand(src, offset),
                        "type": "int",
                    }
                )
                stack.append({"name": dst, "type": "int"})
                idx += 1
                continue
            if op == "KEEL_OBJ_OR":
                src = pop(offset)
                if src.get("type") in ("int", "float", "bool") and "name" in src:
                    # numeric truthiness can be resolved natively in codegen;
                    # object path is the generic fallback
                    pass
                dst = new_temp("t", "pobj")
                instrs_out.append(
                    {
                        "op": "obj_or_default",
                        "dst": dst,
                        "src": operand(src, offset),
                        "src_type": src.get("type"),
                        "default": ins.payload,
                        "type": "pobj",
                    }
                )
                stack.append({"name": dst, "type": "pobj"})
                idx += 1
                continue
            if op == "KEEL_MAX_UPDATE":
                val = pop(offset)
                instrs_out.append(
                    {
                        "op": "obj_max_update",
                        "acc": ins.argval,
                        "val": operand(val, offset),
                        "val_type": val.get("type"),
                        "type": "none",
                    }
                )
                idx += 1
                continue
            if op == "KEEL_MAX_PAIR_UPDATE":
                second = pop(offset)
                first = pop(offset)
                t1, t2 = first.get("type"), second.get("type")
                if t1 in ("int", "float", "bool") and t2 in ("int", "float", "bool"):
                    instrs_out.append(
                        {
                            "op": "obj_max_update_pair",
                            "acc": ins.argval,
                            "a": operand(first, offset),
                            "b": operand(second, offset),
                            "a_type": t1,
                            "b_type": t2,
                            "type": "none",
                        }
                    )
                else:
                    tmp = new_temp("t", "pobj")
                    instrs_out.append(
                        {
                            "op": "obj_tuple_new",
                            "dst": tmp,
                            "args": [operand(first, offset), operand(second, offset)],
                            "arg_types": [t1, t2],
                            "type": "pobj",
                        }
                    )
                    instrs_out.append(
                        {
                            "op": "obj_max_update",
                            "acc": ins.argval,
                            "val": {"name": tmp},
                            "val_type": "pobj",
                            "type": "none",
                        }
                    )
                idx += 1
                continue
            if op == "KEEL_MAX_RESULT":
                stack.append({"name": ins.argval, "type": "pobj"})
                idx += 1
                continue

            if op == "LOAD_CONST":
                if isinstance(ins.argval, tuple) and 1 <= len(ins.argval) <= MAX_TUPLE:
                    args_ops = []
                    obj_arg_types = []
                    for elem in ins.argval:
                        et = _type_of_const(elem, offset)
                        if et not in NUMERIC_TYPES and et != "str":
                            raise NotCompilable(f"unsupported tuple constant element {et!r} at offset {offset}")
                        args_ops.append({"const": elem})
                        obj_arg_types.append(et)
                    dst = new_temp("t", "pobj")
                    instrs_out.append(
                        {
                            "op": "obj_tuple_new",
                            "dst": dst,
                            "args": args_ops,
                            "arg_types": obj_arg_types,
                            "type": "pobj",
                        }
                    )
                    stack.append({"name": dst, "type": "pobj"})
                else:
                    ctype = _type_of_const(ins.argval, offset)
                    stack.append({"const": ins.argval, "type": ctype})
            elif op == "LOAD_SMALL_INT":
                value = ins.argval if isinstance(ins.argval, int) else ins.arg
                ctype = _type_of_const(value, offset)
                stack.append({"const": value, "type": ctype})
            elif op in LOAD_FASTS:
                name = ins.argval
                tname = var_types.get(name)
                if tname is None:
                    raise NotCompilable(
                        f"missing type feedback for local {name!r} at offset {offset}"
                    )
                stack.append({"name": name, "type": tname})
            elif op in LOAD_FAST_PAIRS:
                names = ins.argval
                if not isinstance(names, tuple) or len(names) != 2:
                    raise NotCompilable(f"unexpected {op} operands at {offset}")
                for name in names:
                    tname = var_types.get(name)
                    if tname is None:
                        raise NotCompilable(
                            f"missing type feedback for local {name!r} at offset {offset}"
                        )
                    stack.append({"name": name, "type": tname})
            elif op == "LOAD_GLOBAL":
                name = ins.argval
                if _resolve_helper_code(name) is not None:
                    stack.append({"helper": name, "name": name, "type": "helper"})
                elif name in ALLOWED_GLOBALS or library_method is None:
                    stack.append({"builtin": name, "type": "builtin"})
                else:
                    feedback = global_feedback.get(str(offset))
                    if (
                        isinstance(feedback, Mapping)
                        and feedback.get("name") == name
                        and feedback.get("type") == "NoneType"
                    ):
                        guard = {"name": name, "kind": "none"}
                        if guard not in global_guards:
                            global_guards.append(guard)
                        stack.append({"const": None, "type": "none"})
                    elif (
                        isinstance(feedback, Mapping)
                        and feedback.get("name") == name
                        and isinstance(feedback.get("builtin"), str)
                        and feedback.get("builtin") in ALLOWED_GLOBALS
                    ):
                        builtin_name = feedback["builtin"]
                        guard = {"name": name, "kind": "builtin", "builtin": builtin_name}
                        if guard not in global_guards:
                            global_guards.append(guard)
                        stack.append({"builtin": builtin_name, "type": "builtin"})
                    elif (
                        isinstance(feedback, Mapping)
                        and feedback.get("name") == name
                        and feedback.get("module_func") == "math.log"
                    ):
                        guard = {"name": name, "kind": "module_func", "module": "math", "attr": "log"}
                        if guard not in global_guards:
                            global_guards.append(guard)
                        stack.append({"builtin": "math.log", "type": "builtin"})
                    else:
                        inferred = _feedback_entry(name, module_globals)
                        if inferred and inferred.get("module_func") == "math.log":
                            guard = {"name": name, "kind": "module_func", "module": "math", "attr": "log"}
                            if guard not in global_guards:
                                global_guards.append(guard)
                            stack.append({"builtin": "math.log", "type": "builtin"})
                        else:
                            raise NotCompilable(
                                f"unsupported global {name!r} at offset {offset}"
                            )
            elif op == "CALL":
                nargs = ins.arg if isinstance(ins.arg, int) else ins.argval
                if not isinstance(nargs, int) or nargs < 0 or nargs > 4:
                    raise NotCompilable(
                        f"unsupported CALL with {nargs} args at offset {offset}"
                    )
                args = [pop(offset) for _ in range(nargs)][::-1]
                target = pop(offset)
                if target.get("type") == "self_method":
                    attr = target.get("attr")
                    if nargs != 0:
                        raise NotCompilable(
                            f"unsupported self.{attr} call shape at offset {offset}"
                        )
                    if (
                        attr not in (attrs or {})
                        or target.get("receiver") != arg_names[0]
                    ):
                        raise NotCompilable(
                            f"unsupported self method {attr!r} at offset {offset}"
                        )
                    if not (
                        idx + 1 < len(instructions)
                        and instructions[idx + 1].opname == "POP_TOP"
                    ):
                        raise NotCompilable(
                            f"self.{attr} result must be discarded at offset {offset}"
                        )
                    instrs_out.append(
                        {
                            "op": "call_self_method",
                            "receiver": target.get("receiver"),
                            "attr": attr,
                            "type": "none",
                        }
                    )
                    stack.append({"const": None, "type": "none"})
                    idx += 1
                    continue
                if target.get("type") == "bound_callable":
                    if target.get("attr") != "test_func" or nargs != 2:
                        raise NotCompilable(
                            f"unsupported self.test_func call shape at offset {offset}"
                        )
                    left_arg, right_arg = args
                    if (
                        left_arg.get("type") != "char"
                        or right_arg.get("type") != "char"
                    ):
                        raise NotCompilable(
                            f"self.test_func specialization expects char args at offset {offset}: "
                            f"{left_arg.get('type')!r}, {right_arg.get('type')!r}"
                        )
                    dst = new_temp("t", "bool")
                    instrs_out.append(
                        {
                            "op": "cmp",
                            "dst": dst,
                            "kind": "==",
                            "left": operand(left_arg, offset),
                            "right": operand(right_arg, offset),
                            "type": "bool",
                        }
                    )
                    stack.append({"name": dst, "type": "bool"})
                    idx += 1
                    continue
                if target.get("type") == "vec_method":
                    if target.get("method") == "append":
                        if nargs != 1:
                            raise NotCompilable(
                                f"list.append() expects 1 argument at offset {offset}"
                            )
                        arg = args[0]
                        if arg.get("type") not in ("int", "bool"):
                            raise NotCompilable(
                                f"list.append() value must be int/bool at offset {offset}: {arg.get('type')!r}"
                            )
                        name = target.get("container")
                        instrs_out.append(
                            {
                                "op": "vec_append",
                                "dst": name,
                                "container": name,
                                "value": operand(arg, offset),
                                "type": "none",
                            }
                        )
                        stack.append({"const": None, "type": "none"})
                        idx += 1
                        continue
                    raise NotCompilable(
                        f"unsupported list method {target.get('method')!r} at offset {offset}"
                    )
                if target.get("type") == "helper":
                    helper_name = target.get("helper")
                    helper_code = _resolve_helper_code(helper_name)
                    if helper_code is None:
                        raise NotCompilable(
                            f"helper {helper_name!r} is not inlinable（辅助函数不可内联：找不到函数定义）"
                        )
                    _inline_helper_call(
                        helper_name, helper_code, args, instrs_out, stack, offset
                    )
                    idx += 1
                    continue
                if target.get("type") == "obj_method":
                    method = target.get("method")
                    if method not in ("get", "append") or nargs not in (0, 1, 2):
                        raise NotCompilable(
                            f"unsupported object method {method!r}/{nargs} at offset {offset}"
                        )
                    args_ops = [operand(arg, offset) for arg in args]
                    obj_arg_types = [arg.get("type") for arg in args]
                    dst = new_temp("t", "pobj")
                    instrs_out.append(
                        {
                            "op": "obj_method_call",
                            "dst": dst,
                            "receiver": target.get("receiver"),
                            "receiver_type": target.get("receiver_type"),
                            "method": method,
                            "args": args_ops,
                            "arg_types": obj_arg_types,
                            "type": "pobj",
                        }
                    )
                    stack.append({"name": dst, "type": "pobj"})
                    idx += 1
                    continue
                if nargs < 1 or nargs > 4:
                    raise NotCompilable(
                        f"unsupported CALL with {nargs} args at offset {offset}"
                    )
                builtin = target.get("builtin") if target.get("type") == "builtin" else None
                if builtin == "math.log":
                    if nargs != 1:
                        raise NotCompilable(f"math.log expects 1 argument at offset {offset}")
                    dst = new_temp("t", "float")
                    instrs_out.append(
                        {
                            "op": "math_log",
                            "dst": dst,
                            "src": operand(args[0], offset),
                            "src_type": args[0].get("type"),
                            "type": "float",
                        }
                    )
                    stack.append({"name": dst, "type": "float"})
                    idx += 1
                    continue
                if builtin not in ALLOWED_GLOBALS:
                    raise NotCompilable(
                        f"unsupported CALL to {builtin!r} at offset {offset}"
                    )
                if builtin == "min":
                    if nargs < 2:
                        raise NotCompilable(
                            f"min() expects at least 2 arguments at offset {offset}"
                        )
                    arg_types_min = [arg.get("type") for arg in args]
                    if all(t in ("int", "bool") for t in arg_types_min):
                        min_type = "int"
                    elif all(t == "float" for t in arg_types_min):
                        min_type = "float"
                    else:
                        raise NotCompilable(
                            f"min() arguments must share numeric type at offset {offset}: {arg_types_min}"
                        )
                    operands: list[Any] = []
                    for arg in args:
                        if "values" in arg or "builtin" in arg:
                            raise NotCompilable(
                                f"unsupported min() argument at offset {offset}"
                            )
                        operands.append(operand(arg, offset))
                    dst = new_temp("t", min_type)
                    instrs_out.append(
                        {
                            "op": "min",
                            "dst": dst,
                            "args": operands,
                            "types": arg_types_min,
                            "type": min_type,
                        }
                    )
                    stack.append({"name": dst, "type": min_type})
                    idx += 1
                    continue
                if builtin == "int":
                    if nargs != 1:
                        raise NotCompilable(f"int() expects 1 argument at offset {offset}")
                    arg = args[0]
                    if arg.get("type") not in ("int", "bool", "float"):
                        raise NotCompilable(
                            f"int() expects numeric argument at offset {offset}: {arg.get('type')!r}"
                        )
                    if "values" in arg or "builtin" in arg:
                        raise NotCompilable(f"unsupported int() argument at offset {offset}")
                    dst = new_temp("t", "int")
                    instrs_out.append(
                        {
                            "op": "int_cast",
                            "dst": dst,
                            "src": operand(arg, offset),
                            "src_type": arg.get("type"),
                            "type": "int",
                        }
                    )
                    stack.append({"name": dst, "type": "int"})
                    idx += 1
                    continue
                if builtin == "zip":
                    if nargs != 2:
                        raise NotCompilable(
                            f"zip() expects 2 arguments at offset {offset}"
                        )
                    arg_a, arg_b = args
                    for arg in (arg_a, arg_b):
                        if arg.get("type") not in ("list", "tuple") or "values" in arg:
                            raise NotCompilable(
                                f"zip() expects list/tuple at offset {offset}: "
                                f"{arg.get('type')!r}"
                            )
                        if "name" not in arg:
                            raise NotCompilable(
                                f"zip() expects a container variable at offset {offset}"
                            )
                    ea = container_elems.get(arg_a["name"])
                    eb = container_elems.get(arg_b["name"])
                    if ea is None or eb is None:
                        raise NotCompilable(
                            f"missing or unstable container element type for zip() "
                            f"at offset {offset}"
                        )
                    ztype = f"zip<{ea},{eb}>"
                    dst = new_temp("zp", ztype)
                    instrs_out.append(
                        {
                            "op": "zip_init",
                            "dst": dst,
                            "src_a": operand(arg_a, offset),
                            "src_b": operand(arg_b, offset),
                            "elem_a": ea,
                            "elem_b": eb,
                            "container_a": arg_a["type"],
                            "container_b": arg_b["type"],
                            "type": ztype,
                        }
                    )
                    stack.append({"name": dst, "type": ztype})
                elif builtin == "range" and nargs in (2, 3):
                    range_start, range_stop = args[0], args[1]
                    range_step = args[2] if nargs == 3 else None
                    check_args = [range_start, range_stop] + ([range_step] if range_step is not None else [])
                    for arg in check_args:
                        if arg.get("type") not in ("int", "bool") or "values" in arg or "builtin" in arg:
                            raise NotCompilable(
                                f"range() expects int arguments at offset {offset}: {arg.get('type')!r}"
                            )
                    if range_step is not None and range_step.get("const") == 0:
                        raise NotCompilable(f"range() step cannot be zero at offset {offset}")
                    dst = new_temp("rg", "range")
                    range_instr = {
                        "op": "range_init",
                        "dst": dst,
                        "start": operand(range_start, offset),
                        "stop": operand(range_stop, offset),
                        "type": "range",
                    }
                    if range_step is not None:
                        range_instr["step"] = operand(range_step, offset)
                    instrs_out.append(range_instr)
                    stack.append({"name": dst, "type": "range"})
                elif nargs != 1:
                    raise NotCompilable(
                        f"unsupported CALL with {nargs} args at offset {offset}"
                    )
                else:
                    arg = args[0]
                    if builtin == "len":
                        if arg.get("type") == "intvec":
                            if "values" in arg or "builtin" in arg:
                                raise NotCompilable(
                                    f"len() expects a list variable at offset {offset}"
                                )
                            dst = new_temp("t", "int")
                            instrs_out.append(
                                {
                                    "op": "vec_len",
                                    "dst": dst,
                                    "src": operand(arg, offset),
                                    "type": "int",
                                }
                            )
                            stack.append({"name": dst, "type": "int"})
                        elif arg.get("type") == "str":
                            if "values" in arg or "builtin" in arg:
                                raise NotCompilable(
                                    f"len() expects a string variable at offset {offset}"
                                )
                            dst = new_temp("t", "int")
                            instrs_out.append(
                                {
                                    "op": "str_len",
                                    "dst": dst,
                                    "src": operand(arg, offset),
                                    "container": "str",
                                    "type": "int",
                                }
                            )
                            stack.append({"name": dst, "type": "int"})
                        elif arg.get("type") in ("list", "tuple") and "values" not in arg:
                            dst = new_temp("t", "int")
                            instrs_out.append(
                                {
                                    "op": "len",
                                    "dst": dst,
                                    "src": operand(arg, offset),
                                    "container": arg["type"],
                                    "type": "int",
                                }
                            )
                            stack.append({"name": dst, "type": "int"})
                        else:
                            raise NotCompilable(
                                f"len() expects list/tuple/str at offset {offset}: {arg.get('type')!r}"
                            )
                    elif builtin == "range":
                        if arg.get("type") not in ("int", "bool") or "values" in arg or "builtin" in arg:
                            raise NotCompilable(
                                f"range() expects an int argument at offset {offset}: {arg.get('type')!r}"
                            )
                        dst = new_temp("rg", "range")
                        instrs_out.append(
                            {
                                "op": "range_init",
                                "dst": dst,
                                "stop": operand(arg, offset),
                                "type": "range",
                            }
                        )
                        stack.append({"name": dst, "type": "range"})
                    else:  # enumerate
                        if arg.get("type") not in ("list", "tuple") or "values" in arg:
                            raise NotCompilable(
                                f"enumerate() expects list/tuple at offset {offset}: {arg.get('type')!r}"
                            )
                        if "name" not in arg:
                            raise NotCompilable(
                                f"enumerate() expects a container variable at offset {offset}"
                            )
                        elem = container_elems.get(arg["name"])
                        if elem is None:
                            raise NotCompilable(
                                f"missing or unstable container element type for enumerate() "
                                f"at offset {offset}"
                            )
                        dst = new_temp("en", f"enum<{elem}>")
                        instrs_out.append(
                            {
                                "op": "enum_init",
                                "dst": dst,
                                "src": operand(arg, offset),
                                "elem": elem,
                                "container": arg["type"],
                            }
                        )
                        stack.append({"name": dst, "type": f"enum<{elem}>"})
            elif op in ("STORE_FAST", "STORE_DEREF"):
                value = pop(offset)
                dst_name = ins.argval
                # Python 3.12 emits separate STORE_FAST instructions for
                # `prev, cur = cur, new` (3.13+ uses STORE_FAST_STORE_FAST).
                # If the old intvec value is still pending on the stack, snapshot
                # it before overwriting the destination so later stores (e.g.
                # `prev = old_cur`) copy the old value, not the new one.
                if var_types.get(dst_name) == "intvec" and any(
                    isinstance(item, Mapping)
                    and item.get("name") == dst_name
                    and item.get("type") == "intvec"
                    for item in stack
                ):
                    tmp = new_temp("t", "intvec")
                    instrs_out.append(
                        {
                            "op": "move",
                            "dst": tmp,
                            "src": dst_name,
                            "type": "intvec",
                        }
                    )
                    for stack_index, item in enumerate(stack):
                        if (
                            isinstance(item, Mapping)
                            and item.get("name") == dst_name
                            and item.get("type") == "intvec"
                        ):
                            stack[stack_index] = {"name": tmp, "type": "intvec"}
                store_local(dst_name, value, offset)
            elif op == "STORE_FAST_STORE_FAST":
                names = ins.argval
                if not isinstance(names, tuple) or len(names) != 2:
                    raise NotCompilable(f"unexpected STORE_FAST_STORE_FAST at {offset}")
                first = pop(offset)
                second = pop(offset)
                for slot, item in enumerate((first, second)):
                    if (
                        isinstance(item, Mapping)
                        and item.get("name") in names
                        and item.get("type") == "intvec"
                    ):
                        tmp = new_temp("t", "intvec")
                        instrs_out.append(
                            {
                                "op": "move",
                                "dst": tmp,
                                "src": item["name"],
                                "type": "intvec",
                            }
                        )
                        item = {"name": tmp, "type": "intvec"}
                        if slot == 0:
                            first = item
                        else:
                            second = item
                store_local(names[0], first, offset)
                store_local(names[1], second, offset)
            elif op == "BINARY_OP" and ins.argrepr == "[]":
                # Python 3.14 folds BINARY_SUBSCR into BINARY_OP "[]".
                index = pop(offset)
                container = pop(offset)
                _lower_subscr(instrs_out, stack, container, index, offset, container_elems, new_temp, container_layouts)
            elif op == "BINARY_SUBSCR":
                index = pop(offset)
                container = pop(offset)
                _lower_subscr(instrs_out, stack, container, index, offset, container_elems, new_temp, container_layouts)
            elif op == "BINARY_SLICE":
                slice_stop = pop(offset)
                slice_start = pop(offset)
                slice_container = pop(offset)
                ctype = slice_container.get("type")
                if ctype not in ("str", "ostr"):
                    raise NotCompilable(
                        f"BINARY_SLICE requires str container at offset {offset}: {ctype!r}"
                    )
                if slice_start.get("type") not in ("int", "bool") or slice_stop.get("type") not in ("int", "bool"):
                    raise NotCompilable(
                        f"BINARY_SLICE bounds must be int at offset {offset}: "
                        f"{slice_start.get('type')!r}, {slice_stop.get('type')!r}"
                    )
                if "values" in slice_container or "builtin" in slice_container:
                    raise NotCompilable(f"unsupported BINARY_SLICE container at offset {offset}")
                dst = new_temp("t", "ostr")
                instrs_out.append(
                    {
                        "op": "str_slice",
                        "dst": dst,
                        "src": operand(slice_container, offset),
                        "start": operand(slice_start, offset),
                        "stop": operand(slice_stop, offset),
                        "type": "ostr",
                    }
                )
                stack.append({"name": dst, "type": "ostr"})
            elif op == "CONTAINS_OP":
                right = pop(offset)
                left = pop(offset)
                invert = bool(ins.arg) if isinstance(ins.arg, int) else (ins.argrepr.strip() == "not in")
                rtype = right.get("type")
                ltype = left.get("type")
                if rtype in ("self_dict", "dict") and "name" in right:
                    if ltype not in ("ostr", "str", "int", "bool"):
                        raise NotCompilable(
                            f"dict membership key unsupported at offset {offset}: {ltype!r}"
                        )
                    dst = new_temp("t", "bool")
                    instrs_out.append(
                        {
                            "op": "dict_contains",
                            "dst": dst,
                            "container": right.get("name"),
                            "key": operand(left, offset),
                            "key_type": ltype,
                            "invert": invert,
                            "type": "bool",
                        }
                    )
                    stack.append({"name": dst, "type": "bool"})
                else:
                    raise NotCompilable(
                        f"unsupported CONTAINS_OP container at offset {offset}: {rtype!r}"
                    )
            elif op == "BINARY_OP":
                kind = BINARY_KINDS.get(ins.argrepr)
                if kind is None:
                    raise NotCompilable(
                        f"unsupported binary op {ins.argrepr!r} at offset {offset}"
                    )
                right = pop(offset)
                left = pop(offset)
                lt, rt = left.get("type"), right.get("type")
                if lt == "intvec" or rt == "intvec":
                    if kind == "mul" and lt == "intvec" and rt in ("int", "bool"):
                        src_item, times_item = left, right
                    elif kind == "mul" and rt == "intvec" and lt in ("int", "bool"):
                        src_item, times_item = right, left
                    elif kind == "add" and lt == "intvec" and rt == "intvec":
                        src_item, times_item = None, None
                    else:
                        raise NotCompilable(
                            f"unsupported numeric list binary op {kind!r} at offset {offset}"
                        )
                    dst = new_temp("t", "intvec")
                    if kind == "add":
                        instrs_out.append(
                            {
                                "op": "vec_concat",
                                "dst": dst,
                                "left": operand(left, offset),
                                "right": operand(right, offset),
                                "type": "intvec",
                            }
                        )
                    else:
                        assert src_item is not None and times_item is not None
                        instrs_out.append(
                            {
                                "op": "vec_repeat",
                                "dst": dst,
                                "src": operand(src_item, offset),
                                "times": operand(times_item, offset),
                                "type": "intvec",
                            }
                        )
                    stack.append({"name": dst, "type": "intvec"})
                else:
                    target_t = "float" if (lt == "float" or rt == "float") else "int"
                    if lt in ("pobj", "pyobj"):
                        if "name" not in left:
                            raise NotCompilable(f"object operand requires a local at offset {offset}")
                        cvt = new_temp("t", target_t)
                        instrs_out.append(
                            {
                                "op": "obj_to_float" if target_t == "float" else "obj_to_int",
                                "dst": cvt,
                                "src": left["name"],
                                "type": target_t,
                            }
                        )
                        left = {"name": cvt, "type": target_t}
                        lt = target_t
                    if rt in ("pobj", "pyobj"):
                        if "name" not in right:
                            raise NotCompilable(f"object operand requires a local at offset {offset}")
                        cvt = new_temp("t", target_t)
                        instrs_out.append(
                            {
                                "op": "obj_to_float" if target_t == "float" else "obj_to_int",
                                "dst": cvt,
                                "src": right["name"],
                                "type": target_t,
                            }
                        )
                        right = {"name": cvt, "type": target_t}
                        rt = target_t
                    left_op = operand(left, offset)
                    right_op = operand(right, offset)
                    rtype = _result_type(kind, lt, rt, offset)
                    dst = new_temp("t", rtype)
                    instrs_out.append(
                        {
                            "op": "binop",
                            "dst": dst,
                            "kind": kind,
                            "left": left_op,
                            "right": right_op,
                            "type": rtype,
                        }
                    )
                    stack.append({"name": dst, "type": rtype})
            elif op == "COMPARE_OP":
                kind = ins.argval if isinstance(ins.argval, str) else ins.argrepr
                if kind.startswith("bool(") and kind.endswith(")"):
                    kind = kind[5:-1]
                if kind not in COMPARE_KINDS:
                    raise NotCompilable(
                        f"unsupported comparison {kind!r} at offset {offset}"
                    )
                right = pop(offset)
                left = pop(offset)
                left_op = operand(left, offset)
                right_op = operand(right, offset)
                ltype = left["type"]
                rtype = right["type"]
                if ltype == "char" and rtype == "str":
                    const = right.get("const")
                    if "const" not in right or not isinstance(const, str) or len(const) != 1:
                        raise NotCompilable(
                            f"string comparison requires single-character constant at "
                            f"offset {offset}: {const!r}"
                        )
                    right_op = {"const": ord(const)}
                    rtype = "char"
                elif rtype == "char" and ltype == "str":
                    const = left.get("const")
                    if "const" not in left or not isinstance(const, str) or len(const) != 1:
                        raise NotCompilable(
                            f"string comparison requires single-character constant at "
                            f"offset {offset}: {const!r}"
                        )
                    left_op = {"const": ord(const)}
                    ltype = "char"
                if not (
                    (ltype in NUMERIC_TYPES and rtype in NUMERIC_TYPES)
                    or (ltype == "char" and rtype == "char")
                ):
                    raise NotCompilable(
                        f"non-numeric comparison at offset {offset}: "
                        f"{left['type']}, {right['type']}"
                    )
                dst = new_temp("t", "bool")
                instrs_out.append(
                    {
                        "op": "cmp",
                        "dst": dst,
                        "kind": kind,
                        "left": left_op,
                        "right": right_op,
                        "type": "bool",
                    }
                )
                stack.append({"name": dst, "type": "bool"})
            elif op in UNARY_OPS:
                value = pop(offset)
                kind = UNARY_OPS[op]
                if "values" in value or "builtin" in value:
                    raise NotCompilable(f"unsupported unary operand at offset {offset}")
                if (
                    kind in ("bool", "not")
                    and "const" in value
                    and "name" not in value
                    and value.get("type") in ("none", "bool", "int", "float")
                ):
                    truth = bool(value["const"])
                    result_bool = truth if kind == "bool" else (not truth)
                    stack.append({"const": result_bool, "type": "bool"})
                    idx += 1
                    continue
                if kind == "neg":
                    if value["type"] not in NUMERIC_TYPES:
                        raise NotCompilable(
                            f"non-numeric unary neg at offset {offset}: {value['type']}"
                        )
                    rtype = "float" if value["type"] == "float" else "int"
                else:
                    if value["type"] not in NUMERIC_TYPES and value["type"] not in (
                        "intvec",
                        "pyobj",
                        "ostr",
                        "dict",
                    ):
                        raise NotCompilable(
                            f"non-numeric unary {kind} at offset {offset}: {value['type']}"
                        )
                    rtype = "bool"
                dst = new_temp("t", rtype)
                instrs_out.append(
                    {
                        "op": "unary",
                        "dst": dst,
                        "kind": kind,
                        "src": operand(value, offset),
                        "type": rtype,
                    }
                )
                stack.append({"name": dst, "type": rtype})
            elif op == "POP_TOP":
                if stack:
                    pop(offset)
                # empty stack here is CPython's loop-exit bookkeeping POP_TOP
            elif op == "END_FOR":
                # CPython's loop-exit marker; the IR already dropped the iterator
                # on the iter_next done edge. In 3.13 a bookkeeping POP_TOP
                # follows; skip it too so nested loops keep outer iterators.
                skip_pop_top = True
            elif op == "POP_ITER":
                # Python 3.14 loop-exit bookkeeping; iterator already dropped.
                pass
            elif op == "SWAP":
                depth = ins.arg if isinstance(ins.arg, int) else ins.argval
                if depth != 2 or len(stack) < 2:
                    raise NotCompilable(f"unsupported SWAP at offset {offset}")
                top_item = pop(offset)
                second_item = pop(offset)
                stack.append(top_item)
                stack.append(second_item)
            elif op == "GET_ITER":
                container = pop(offset)
                ctype = container.get("type")
                if _is_iter_type(ctype):
                    stack.append(container)
                elif ctype == "str":
                    if idx + 1 >= len(instructions) or instructions[idx + 1].opname != "FOR_ITER":
                        raise NotCompilable(
                            f"unsupported loop shape after GET_ITER at offset {offset}"
                        )
                    it_name = new_temp("it", "str_iter")
                    instrs_out.append(
                        {
                            "op": "str_iter_init",
                            "dst": it_name,
                            "src": operand(container, offset),
                            "container": "str",
                            "type": "str_iter",
                        }
                    )
                    stack.append({"name": it_name, "type": "str_iter"})
                elif ctype in ("list", "tuple"):
                    # Look ahead: FOR_ITER followed by STORE_FAST <loop var>
                    # (or UNPACK_SEQUENCE for `for a, b in rows`).
                    if idx + 1 >= len(instructions) or instructions[idx + 1].opname != "FOR_ITER":
                        raise NotCompilable(
                            f"unsupported loop shape after GET_ITER at offset {offset}"
                        )
                    after = instructions[idx + 2] if idx + 2 < len(instructions) else None
                    cname = container.get("name")
                    layout = container_layouts.get(cname) if isinstance(cname, str) else None
                    layout_elem = layout.get("elem") if isinstance(layout, Mapping) else None
                    if layout_elem in ("dict", "tuple"):
                        if after is None or after.opname not in ("STORE_FAST", "UNPACK_SEQUENCE"):
                            raise NotCompilable(
                                f"loop variable must be stored or unpacked at offset {offset}"
                            )
                        fields = _record_layout_fields(layout, str(cname), offset)
                        record_type = _record_type(
                            [(f["name"], f["type"]) for f in fields]
                        )
                        elem = record_type
                        it_name = new_temp("it", f"iter<{elem}>")
                        instrs_out.append(
                            {
                                "op": "iter_init",
                                "dst": it_name,
                                "src": operand(container, offset),
                                "elem": elem,
                                "container": ctype,
                                "layout": {
                                    "kind": "dict" if layout_elem == "dict" else "tuple",
                                    "fields": fields,
                                },
                            }
                        )
                        stack.append({"name": it_name, "type": f"iter<{elem}>"})
                    else:
                        if isinstance(layout, Mapping) and layout.get("elem") == "mixed":
                            raise NotCompilable(
                                f"mixed or unstable container layout for {cname!r} "
                                f"at offset {offset}"
                            )
                        if after is None or after.opname != "STORE_FAST":
                            raise NotCompilable(
                                f"loop variable must be stored with STORE_FAST at offset {offset}"
                            )
                        elem = var_types.get(after.argval)
                        if elem is None or elem not in NUMERIC_TYPES:
                            raise NotCompilable(
                                f"unsupported loop element type {elem!r} at offset {offset}"
                            )
                        it_name = new_temp("it", f"iter<{elem}>")
                        instrs_out.append(
                            {
                                "op": "iter_init",
                                "dst": it_name,
                                "src": operand(container, offset),
                                "elem": elem,
                                "container": ctype,
                            }
                        )
                        stack.append({"name": it_name, "type": f"iter<{elem}>"})
                elif ctype in ("pobj", "pyobj"):
                    if idx + 1 >= len(instructions) or instructions[idx + 1].opname != "FOR_ITER":
                        raise NotCompilable(
                            f"unsupported loop shape after GET_ITER at offset {offset}"
                        )
                    if "name" not in container:
                        raise NotCompilable(
                            f"object loop requires a local container at offset {offset}"
                        )
                    it_name = new_temp("it", "obj_iter")
                    instrs_out.append(
                        {
                            "op": "obj_iter_init",
                            "dst": it_name,
                            "src": operand(container, offset),
                            "type": "obj_iter",
                        }
                    )
                    stack.append({"name": it_name, "type": "obj_iter"})
                else:
                    raise NotCompilable(
                        f"unsupported iterator container type {ctype!r} at offset {offset}"
                    )
            elif op == "FOR_ITER":
                iterator = pop(offset)
                itype = iterator.get("type")
                target = ins.argval
                if not isinstance(target, int) or next_offset is None:
                    raise NotCompilable(f"invalid FOR_ITER target at offset {offset}")
                if itype == "str_iter":
                    dst = new_temp("t", "char")
                    term = {
                        "op": "str_iter_next",
                        "dst": dst,
                        "iter": iterator["name"],
                        "if_done": label(target),
                        "continue": label(next_offset),
                        "elem": "char",
                    }
                    elem_value = {"name": dst, "type": "char"}
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), elem_value])
                elif isinstance(itype, str) and itype.startswith("iter<") and itype.endswith(">"):
                    elem = itype[5:-1]
                    dst = new_temp("t", elem)
                    term = {
                        "op": "iter_next",
                        "dst": dst,
                        "iter": iterator["name"],
                        "if_done": label(target),
                        "continue": label(next_offset),
                        "elem": elem,
                    }
                    elem_value = {"name": dst, "type": elem}
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), elem_value])
                elif itype == "obj_iter":
                    dst = new_temp("t", "pobj")
                    term = {
                        "op": "obj_iter_next",
                        "dst": dst,
                        "iter": iterator["name"],
                        "if_done": label(target),
                        "continue": label(next_offset),
                        "elem": "pobj",
                    }
                    elem_value = {"name": dst, "type": "pobj"}
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), elem_value])
                elif itype == "range":
                    dst = new_temp("t", "int")
                    term = {
                        "op": "range_next",
                        "dst": dst,
                        "iter": iterator["name"],
                        "if_done": label(target),
                        "continue": label(next_offset),
                        "elem": "int",
                    }
                    elem_value = {"name": dst, "type": "int"}
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), elem_value])
                elif isinstance(itype, str) and itype.startswith("enum<") and itype.endswith(">"):
                    elem = itype[5:-1]
                    idx_dst = new_temp("t", "int")
                    elem_dst = new_temp("t", elem)
                    term = {
                        "op": "enum_next",
                        "index": idx_dst,
                        "dst": elem_dst,
                        "iter": iterator["name"],
                        "if_done": label(target),
                        "continue": label(next_offset),
                        "elem": elem,
                    }
                    pair = {
                        "values": [idx_dst, elem_dst],
                        "types": ["int", elem],
                        "type": "pair",
                    }
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), pair])
                elif isinstance(itype, str) and itype.startswith("zip<") and itype.endswith(">"):
                    inner = itype[4:-1]
                    parts = inner.split(",")
                    if len(parts) != 2 or parts[0] not in NUMERIC_TYPES or parts[1] not in NUMERIC_TYPES:
                        raise NotCompilable(f"malformed zip iterator type {itype!r} at offset {offset}")
                    ea, eb = parts
                    dst_a = new_temp("t", ea)
                    dst_b = new_temp("t", eb)
                    term = {
                        "op": "zip_next",
                        "dst_a": dst_a,
                        "dst_b": dst_b,
                        "iter": iterator["name"],
                        "elem_a": ea,
                        "elem_b": eb,
                        "if_done": label(target),
                        "continue": label(next_offset),
                    }
                    pair = {
                        "values": [dst_a, dst_b],
                        "types": [ea, eb],
                        "type": "pair",
                    }
                    enqueue(target, list(stack))
                    enqueue(next_offset, list(stack) + [dict(iterator), pair])
                else:
                    raise NotCompilable(f"FOR_ITER on non-iterator at offset {offset}")
                break
            elif op == "BUILD_MAP":
                count = ins.arg if isinstance(ins.arg, int) else ins.argval
                if count != 0:
                    raise NotCompilable(
                        f"only empty dict literal is supported at offset {offset}: size={count!r}"
                    )
                dst = new_temp("t", "dict")
                instrs_out.append(
                    {
                        "op": "dict_new",
                        "dst": dst,
                        "type": "dict",
                    }
                )
                stack.append({"name": dst, "type": "dict"})
            elif op == "BUILD_LIST":
                count = ins.arg if isinstance(ins.arg, int) else ins.argval
                if not isinstance(count, int) or count < 0 or count > 8:
                    raise NotCompilable(f"unsupported BUILD_LIST size {count!r} at {offset}")
                items = [pop(offset) for _ in range(count)][::-1]
                operands: list[Any] = []
                for item in items:
                    if item.get("type") not in ("int", "bool") or "values" in item or "builtin" in item:
                        raise NotCompilable(
                            f"numeric list item must be int/bool, got {item.get('type')!r} at offset {offset}"
                        )
                    operands.append(operand(item, offset))
                dst = new_temp("t", "intvec")
                instrs_out.append(
                    {
                        "op": "vec_lit",
                        "dst": dst,
                        "items": operands,
                        "type": "intvec",
                    }
                )
                stack.append({"name": dst, "type": "intvec"})
            elif op == "STORE_SUBSCR":
                index = pop(offset)
                container = pop(offset)
                value = pop(offset)
                if container.get("type") == "dict" and "name" in container:
                    itype = index.get("type")
                    vtype = value.get("type")
                    if itype not in ("int", "bool", "ostr", "str"):
                        raise NotCompilable(
                            f"dict store key must be int/str at offset {offset}: {itype!r}"
                        )
                    if vtype not in ("intvec", "ostr", "str", "int", "bool", "pobj", "pyobj"):
                        raise NotCompilable(
                            f"unsupported dict store value at offset {offset}: {vtype!r}"
                        )
                    if "values" in index or "values" in value or "builtin" in value:
                        raise NotCompilable(f"unsupported dict store operand at offset {offset}")
                    if vtype == "intvec" and "name" not in value:
                        raise NotCompilable(f"dict store intvec requires local at offset {offset}")
                    instrs_out.append(
                        {
                            "op": "dict_set",
                            "container": container["name"],
                            "key": operand(index, offset),
                            "key_type": itype,
                            "value": operand(value, offset),
                            "value_type": vtype,
                            "type": "none",
                        }
                    )
                    idx += 1
                    continue
                if container.get("type") != "intvec" or "name" not in container:
                    raise NotCompilable(
                        f"STORE_SUBSCR requires numeric local list at offset {offset}: {container.get('type')!r}"
                    )
                if index.get("type") not in ("int", "bool"):
                    raise NotCompilable(
                        f"STORE_SUBSCR index must be int at offset {offset}: {index.get('type')!r}"
                    )
                if value.get("type") not in ("int", "bool"):
                    raise NotCompilable(
                        f"STORE_SUBSCR value must be int/bool at offset {offset}: {value.get('type')!r}"
                    )
                name = container["name"]
                instrs_out.append(
                    {
                        "op": "vec_set",
                        "dst": name,
                        "container": name,
                        "index": operand(index, offset),
                        "value": operand(value, offset),
                        "type": "none",
                    }
                )
            elif op == "BUILD_TUPLE":
                count = ins.arg if isinstance(ins.arg, int) else ins.argval
                if not isinstance(count, int) or count < 1 or count > MAX_TUPLE:
                    raise NotCompilable(f"unsupported BUILD_TUPLE size {count!r} at {offset}")
                items = [pop(offset) for _ in range(count)][::-1]
                make_object_tuple = generic_tuples or any(
                    (item.get("type") not in NUMERIC_TYPES) or "values" in item for item in items
                )
                if make_object_tuple:
                    args_ops = []
                    obj_arg_types = []
                    for item in items:
                        if (
                            "values" in item
                            or "builtin" in item
                            or "helper" in item
                            or ("const" not in item and "name" not in item)
                        ):
                            raise NotCompilable(
                                f"unsupported object tuple element ({item.get('type')!r}) at {offset}"
                            )
                        args_ops.append(_operand(item))
                        obj_arg_types.append(item.get("type"))
                    dst = new_temp("t", "pobj")
                    instrs_out.append(
                        {
                            "op": "obj_tuple_new",
                            "dst": dst,
                            "args": args_ops,
                            "arg_types": obj_arg_types,
                            "type": "pobj",
                        }
                    )
                    stack.append({"name": dst, "type": "pobj"})
                else:
                    elem_types = []
                    values = []
                    for item in items:
                        if (
                            "values" in item
                            or "builtin" in item
                            or ("const" not in item and "name" not in item)
                            or item.get("type") not in NUMERIC_TYPES
                        ):
                            raise NotCompilable(
                                f"unsupported tuple element type {item.get('type')!r} at {offset}"
                            )
                        elem_types.append(item["type"])
                        values.append(_operand(item))
                    stack.append(
                        {
                            "values": values,
                            "types": elem_types,
                            "type": "tuple<" + ",".join(elem_types) + ">",
                        }
                    )
            elif op == "UNPACK_SEQUENCE":
                count = ins.arg if isinstance(ins.arg, int) else ins.argval
                seq = pop(offset)
                seq_type = seq.get("type")
                if isinstance(seq_type, str) and seq_type.startswith("record<"):
                    fields = _parse_record_type(seq_type)
                    if fields is None or len(fields) != count or "name" not in seq:
                        raise NotCompilable(
                            f"unsupported record UNPACK_SEQUENCE at offset {offset}"
                        )
                    unpacked: list[dict[str, Any]] = []
                    for slot, (fname, ftype) in enumerate(fields):
                        dst = new_temp("t", ftype)
                        instrs_out.append(
                            {
                                "op": "field_get",
                                "dst": dst,
                                "src": seq["name"],
                                "field": fname,
                                "slot": slot,
                                "type": ftype,
                            }
                        )
                        unpacked.append({"name": dst, "type": ftype})
                    for item in reversed(unpacked):
                        stack.append(item)
                elif "values" not in seq or len(seq["values"]) != count:
                    raise NotCompilable(f"unsupported UNPACK_SEQUENCE at offset {offset}")
                else:
                    for value, vtype in reversed(list(zip(seq["values"], seq["types"]))):
                        if isinstance(value, Mapping) and "const" in value:
                            stack.append({"const": value["const"], "type": vtype})
                        else:
                            stack.append({"name": value, "type": vtype})
            elif op in BRANCHES:
                cond = pop(offset)
                const_cond = (
                    "const" in cond
                    and "name" not in cond
                    and cond.get("type") in ("none", "bool", "int", "float")
                )
                if not const_cond and cond.get("type") in ("intvec", "pyobj", "pobj", "ostr", "dict"):
                    if "values" in cond or "builtin" in cond:
                        raise NotCompilable(f"unsupported branch operand at offset {offset}")
                    dst = new_temp("t", "bool")
                    instrs_out.append(
                        {
                            "op": "unary",
                            "dst": dst,
                            "kind": "bool",
                            "src": operand(cond, offset),
                            "type": "bool",
                        }
                    )
                    cond = {"name": dst, "type": "bool"}
                if not const_cond and cond.get("type") not in ("bool", "int", "float"):
                    raise NotCompilable(
                        f"non-numeric branch condition at offset {offset}: {cond.get('type')}"
                    )
                target = ins.argval
                if not isinstance(target, int) or next_offset is None:
                    raise NotCompilable(f"invalid branch target at offset {offset}")
                if BRANCHES[op]:
                    if_true, if_false = target, next_offset
                else:
                    if_true, if_false = next_offset, target
                if const_cond:
                    chosen = if_true if bool(cond["const"]) else if_false
                    finish_jump(chosen)
                    break
                finish_branch(cond, if_true, if_false)
                enqueue(if_true, list(stack))
                enqueue(if_false, list(stack))
                break
            elif op in JUMPS:
                target = ins.argval
                if not isinstance(target, int):
                    raise NotCompilable(f"invalid jump target at offset {offset}")
                finish_jump(target)
                break
            elif op == "RETURN_CONST":
                ctype = _type_of_const(ins.argval, offset)
                if ctype not in NUMERIC_TYPES and ctype != "none":
                    raise NotCompilable(
                        f"unsupported return type {ctype!r} at offset {offset}"
                    )
                term = {"op": "return", "value": {"const": ins.argval}, "type": ctype}
                if any(not _is_iter_type(item.get("type")) for item in stack):
                    raise NotCompilable(
                        f"unexpected values left on stack at return offset {offset}"
                    )
                break
            elif op == "RETURN_VALUE":
                value = pop(offset)
                if "values" in value:
                    term = {
                        "op": "return",
                        "values": [dict(item) if isinstance(item, Mapping) else item for item in value["values"]],
                        "types": list(value["types"]),
                        "type": "tuple",
                    }
                else:
                    if "builtin" in value:
                        raise NotCompilable(
                            f"unsupported return value at offset {offset}"
                        )
                    if value["type"] not in NUMERIC_TYPES and value["type"] not in (
                        "dict",
                        "ostr",
                        "pobj",
                        "none",
                    ):
                        raise NotCompilable(
                            f"unsupported return type {value['type']!r} at offset {offset}"
                        )
                    if value["type"] in ("dict", "ostr", "pobj") and "name" not in value:
                        raise NotCompilable(
                            f"object return requires a local at offset {offset}"
                        )
                    term = {
                        "op": "return",
                        "value": operand(value, offset),
                        "type": value["type"],
                    }
                # `return` inside a for-loop leaves the loop iterator on
                # CPython's stack; in IR the iterator is a local handle and is
                # simply dropped. Anything else left over is still an error.
                if any(not _is_iter_type(item.get("type")) for item in stack):
                    raise NotCompilable(
                        f"unexpected values left on stack at return offset {offset}"
                    )
                break
            elif op in ("LOAD_ATTR", "LOAD_METHOD"):
                attr_name = ins.argval if isinstance(ins.argval, str) else ins.argrepr
                if stack and stack[-1].get("type") == "str":
                    raise NotCompilable(
                        f"unsupported string method {attr_name}() "
                        f"({op}) at offset {offset}"
                    )
                if stack and stack[-1].get("type") in ("dict", "self_dict", "pobj", "pyobj") and attr_name in ("get", "append"):
                    receiver = pop(offset)
                    if "name" not in receiver:
                        raise NotCompilable(
                            f"object method {attr_name} requires a local receiver at offset {offset}"
                        )
                    if attr_name == "append" and receiver.get("type") not in ("pobj", "pyobj"):
                        raise NotCompilable(f"unsupported append receiver at offset {offset}")
                    if attr_name == "get" and receiver.get("type") == "pobj" and receiver.get("type") != "dict":
                        pass
                    stack.append(
                        {
                            "type": "obj_method",
                            "method": attr_name,
                            "receiver": receiver["name"],
                            "receiver_type": receiver.get("type"),
                        }
                    )
                    idx += 1
                    continue
                if stack and stack[-1].get("type") == "intvec" and attr_name == "append":
                    container = pop(offset)
                    if "name" not in container:
                        raise NotCompilable(
                            f"list.append requires a local list at offset {offset}"
                        )
                    stack.append(
                        {
                            "type": "vec_method",
                            "method": "append",
                            "container": container["name"],
                        }
                    )
                    idx += 1
                    continue
                if stack and stack[-1].get("type") == "self":
                    receiver = pop(offset)
                    if library_method is None or receiver.get("name") != arg_names[0]:
                        raise NotCompilable(
                            f"unsupported self attribute {attr_name!r} at offset {offset}"
                        )
                    if attr_name == "test_func" and attr_name in (attrs or {}):
                        stack.append(
                            {
                                "type": "bound_callable",
                                "receiver": receiver.get("name"),
                                "attr": attr_name,
                                "method": attr_name,
                            }
                        )
                    elif attr_name in (attrs or {}):
                        stack.append(
                            {
                                "type": "self_method",
                                "receiver": receiver.get("name"),
                                "attr": attr_name,
                                "method": attr_name,
                            }
                        )
                    elif (attr_types or {}).get(attr_name) in ("int", "float"):
                        nt = (attr_types or {})[attr_name]
                        dst = new_temp("t", nt)
                        instrs_out.append(
                            {
                                "op": "self_attr_get",
                                "dst": dst,
                                "receiver": receiver.get("name"),
                                "attr": attr_name,
                                "type": nt,
                            }
                        )
                        stack.append({"name": dst, "type": nt})
                    elif (attr_types or {}).get(attr_name) == "dict":
                        cvar = self_dict_cache_var(receiver.get("name"), attr_name)
                        instrs_out.append(
                            {
                                "op": "self_dict_bind",
                                "dst": cvar,
                                "receiver": receiver.get("name"),
                                "attr": attr_name,
                                "type": "self_dict_cache",
                            }
                        )
                        stack.append(
                            {
                                "type": "self_dict",
                                "receiver": receiver.get("name"),
                                "attr": attr_name,
                                "name": cvar,
                            }
                        )
                    else:
                        raise NotCompilable(
                            f"unsupported self attribute {attr_name!r} at offset {offset}"
                        )
                    idx += 1
                    continue
                raise NotCompilable(f"unsupported opcode {op} at offset {offset}")
            else:
                raise NotCompilable(f"unsupported opcode {op} at offset {offset}")

            idx += 1

        if term is None:
            if idx >= len(instructions):
                raise NotCompilable("control flow falls off the end of the function")
            raise NotCompilable(f"block b{start} has no terminator")

        blocks[start] = {"label": label(start), "offset": start, "instrs": instrs_out, "term": term}

    ordered_blocks = [blocks[offset] for offset in sorted(blocks)]
    return {
        "schema": SCHEMA,
        "function": display_name,
        "file": code.co_filename,
        "firstlineno": code.co_firstlineno,
        "arg_names": arg_names,
        "arg_types": arg_types,
        "container_elem": container_elems,
        "container_layouts": container_layouts,
        "vars": vars_table,
        "entry": label(instructions[0].offset),
        "blocks": ordered_blocks,
        "inlined_helpers": inlined_meta,
        "global_guards": global_guards,
        "library_method": (
            {"self_name": arg_names[0], "self_spec": dict(library_method)}
            if library_method is not None
            else None
        ),
    }


def _lower_subscr(
    instrs_out: list[dict[str, Any]],
    stack: list[dict[str, Any]],
    container: Mapping[str, Any],
    index: Mapping[str, Any],
    offset: int,
    container_elems: Mapping[str, str],
    new_temp: Callable[[str, str], str],
    container_layouts: Mapping[str, Any] | None = None,
) -> None:
    ctype = container.get("type")
    if isinstance(ctype, str) and ctype.startswith("record<"):
        if "name" not in container:
            raise NotCompilable(
                f"record subscript requires a record variable at offset {offset}"
            )
        fields = _parse_record_type(ctype)
        if not fields:
            raise NotCompilable(
                f"malformed record type {ctype!r} at offset {offset}"
            )
        key = index.get("const") if "const" in index else None
        if isinstance(key, str):
            names = [name for name, _ in fields]
            if key not in names:
                raise NotCompilable(
                    f"unknown field {key!r} on record at offset {offset}"
                )
            slot = names.index(key)
            ftype = fields[slot][1]
            field_name = key
        elif isinstance(key, int) and not isinstance(key, bool):
            slot = key
            if slot < 0:
                slot += len(fields)
            if slot < 0 or slot >= len(fields):
                raise NotCompilable(
                    f"record tuple index {key!r} out of range at offset {offset}"
                )
            field_name = str(key)
            ftype = fields[slot][1]
        else:
            raise NotCompilable(
                f"record subscript requires a constant field key at offset {offset}"
            )
        dst = new_temp("t", ftype)
        instrs_out.append(
            {
                "op": "field_get",
                "dst": dst,
                "src": container["name"],
                "field": field_name,
                "slot": slot,
                "type": ftype,
            }
        )
        stack.append({"name": dst, "type": ftype})
        return

    if ctype in ("dict", "self_dict"):
        key_type = index.get("type")
        if key_type not in ("ostr", "str", "int", "bool"):
            raise NotCompilable(
                f"dict subscript key must be str/int at offset {offset}: {key_type!r}"
            )
        if "values" in index or "builtin" in index:
            raise NotCompilable(f"unsupported dict subscript key at offset {offset}")
        if "name" not in container:
            raise NotCompilable(f"dict subscript requires a dict local at offset {offset}")
        dst = new_temp("t", "pyobj")
        instr: dict[str, Any] = {
            "op": "dict_get",
            "dst": dst,
            "container": container["name"],
            "key": _operand(index),
            "key_type": key_type,
            "type": "pyobj",
        }
        instrs_out.append(instr)
        stack.append({"name": dst, "type": "pyobj"})
        return
    if ctype in ("pobj", "pyobj"):
        if "name" not in container or "values" in index or "builtin" in index:
            raise NotCompilable(f"object subscript requires a local container at offset {offset}")
        if index.get("type") not in ("int", "bool", "str", "ostr"):
            raise NotCompilable(f"object subscript key unsupported at offset {offset}: {index.get('type')!r}")
        dst = new_temp("t", "pobj")
        instrs_out.append(
            {
                "op": "obj_get_item",
                "dst": dst,
                "container": container["name"],
                "key": _operand(index),
                "key_type": index.get("type"),
                "type": "pobj",
            }
        )
        stack.append({"name": dst, "type": "pobj"})
        return
    if "values" in container or "builtin" in container or "name" not in container:
        raise NotCompilable(f"subscript requires a list/tuple/str variable at offset {offset}")
    if container.get("type") == "intvec":
        if "values" in index or "builtin" in index or index.get("type") not in ("int", "bool"):
            raise NotCompilable(
                f"numeric list subscript index must be int at offset {offset}: {index.get('type')!r}"
            )
        dst = new_temp("t", "int")
        instrs_out.append(
            {
                "op": "vec_get",
                "dst": dst,
                "container": container["name"],
                "index": _operand(index),
                "type": "int",
            }
        )
        stack.append({"name": dst, "type": "int"})
        return
    if container.get("type") == "str":
        if "values" in index or "builtin" in index or index.get("type") not in ("int", "bool"):
            raise NotCompilable(
                f"string subscript index must be int, got {index.get('type')!r} at offset {offset}"
            )
        dst = new_temp("t", "char")
        instrs_out.append(
            {
                "op": "str_char",
                "dst": dst,
                "container": container["name"],
                "index": _operand(index),
                "type": "char",
            }
        )
        stack.append({"name": dst, "type": "char"})
        return
    if container.get("type") not in ("list", "tuple"):
        raise NotCompilable(
            f"subscript requires list/tuple, got {container.get('type')!r} at offset {offset}"
        )
    if "values" in index or "builtin" in index or index.get("type") not in ("int", "bool"):
        raise NotCompilable(
            f"subscript index must be int, got {index.get('type')!r} at offset {offset}"
        )
    elem = container_elems.get(container["name"])
    if elem is None:
        layout = (container_layouts or {}).get(container["name"])
        if isinstance(layout, Mapping) and layout.get("elem") in ("dict", "tuple"):
            raise NotCompilable(
                f"numeric subscript not supported on record container {container['name']!r} "
                f"at offset {offset}"
            )
        if isinstance(layout, Mapping) and layout.get("elem") == "mixed":
            raise NotCompilable(
                f"mixed container layout for {container['name']!r} at offset {offset}"
            )
        raise NotCompilable(
            f"missing or unstable container element type for {container['name']!r} "
            f"at offset {offset}"
        )
    dst = new_temp("t", elem)
    instrs_out.append(
        {
            "op": "subscr",
            "dst": dst,
            "container": container["name"],
            "index": _operand(index),
            "elem": elem,
            "container_type": container["type"],
            "type": elem,
        }
    )
    stack.append({"name": dst, "type": elem})
