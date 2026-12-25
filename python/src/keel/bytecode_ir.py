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

import copy
import dis
import heapq
import types
from typing import Any, Callable, Mapping

SCHEMA = "keel.m6.ir.v1"

NUMERIC_TYPES = frozenset({"int", "float", "bool"})
ALLOWED_GLOBALS = frozenset({"len", "range", "enumerate"})
MAX_TUPLE = 4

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

LOAD_FASTS = frozenset({"LOAD_FAST", "LOAD_FAST_CHECK", "LOAD_FAST_BORROW"})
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


def _var_types_from_trace(trace: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(trace, Mapping):
        raise NotCompilable("missing type trace (pass trace=trace_function(...))")
    var_types: dict[str, str] = {}
    for name, types in (trace.get("locals_types") or {}).items():
        unique = list(dict.fromkeys(types or []))
        if not unique:
            continue
        if len(unique) > 1:
            raise NotCompilable(f"unstable type for local {name!r}: {unique}")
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


def build_ir(fn: Any, trace: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Lower `fn`'s bytecode into `keel.m6.ir.v1` using S1 type feedback.

    `fn` may be a Python function or a bare code object (the parent optimizer
    compiles the entry source and extracts the code object without executing
    user code).
    """
    if isinstance(fn, types.CodeType):
        code = fn
        display_name = getattr(code, "co_qualname", code.co_name)
    else:
        code = getattr(fn, "__code__", None)
        if code is None:
            raise ValueError("build_ir expects a Python function or code object")
        display_name = getattr(fn, "__qualname__", getattr(fn, "__name__", "<unknown>"))

    var_types = _var_types_from_trace(trace)
    arg_names = list(code.co_varnames[: code.co_argcount])
    for name in arg_names:
        if name not in var_types:
            raise NotCompilable(f"missing type feedback for arg {name!r}")
    arg_types = [var_types[name] for name in arg_names]
    container_elems = _container_elems_from_trace(trace)
    container_layouts = _container_layouts_from_trace(trace)

    instructions = list(dis.get_instructions(code))
    if not instructions:
        raise NotCompilable("empty code object")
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

    counters = {"t": 0, "it": 0, "rg": 0, "en": 0}
    vars_table: dict[str, str] = dict(var_types)

    def new_temp(prefix: str, type_name: str) -> str:
        name = f"{prefix}{counters[prefix]}"
        counters[prefix] += 1
        vars_table[name] = type_name
        return name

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
            else:
                if vtype == "str" or vtype == "dict":
                    raise NotCompilable(
                        f"unsupported local type {vtype!r} for {name!r} at offset {offset}"
                    )
                tname = var_types.get(name) or vtype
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

            if op in ("RESUME", "NOP", "EXTENDED_ARG", "CACHE", "NOT_TAKEN"):
                idx += 1
                continue

            if op == "LOAD_CONST":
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
                stack.append({"builtin": name, "type": "builtin"})
            elif op == "CALL":
                nargs = ins.arg if isinstance(ins.arg, int) else ins.argval
                if nargs != 1:
                    raise NotCompilable(
                        f"unsupported CALL with {nargs} args at offset {offset}"
                    )
                arg = pop(offset)
                target = pop(offset)
                builtin = target.get("builtin") if target.get("type") == "builtin" else None
                if builtin not in ALLOWED_GLOBALS:
                    raise NotCompilable(
                        f"unsupported CALL to {builtin!r} at offset {offset}"
                    )
                if builtin == "len":
                    if arg.get("type") not in ("list", "tuple") or "values" in arg:
                        raise NotCompilable(
                            f"len() expects list/tuple at offset {offset}: {arg.get('type')!r}"
                        )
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
            elif op == "STORE_FAST":
                value = pop(offset)
                store_local(ins.argval, value, offset)
            elif op == "STORE_FAST_STORE_FAST":
                names = ins.argval
                if not isinstance(names, tuple) or len(names) != 2:
                    raise NotCompilable(f"unexpected STORE_FAST_STORE_FAST at {offset}")
                first = pop(offset)
                second = pop(offset)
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
            elif op == "BINARY_OP":
                kind = BINARY_KINDS.get(ins.argrepr)
                if kind is None:
                    raise NotCompilable(
                        f"unsupported binary op {ins.argrepr!r} at offset {offset}"
                    )
                right = pop(offset)
                left = pop(offset)
                left_op = operand(left, offset)
                right_op = operand(right, offset)
                rtype = _result_type(kind, left["type"], right["type"], offset)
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
                if left["type"] not in NUMERIC_TYPES or right["type"] not in NUMERIC_TYPES:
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
                        "left": operand(left, offset),
                        "right": operand(right, offset),
                        "type": "bool",
                    }
                )
                stack.append({"name": dst, "type": "bool"})
            elif op in UNARY_OPS:
                value = pop(offset)
                kind = UNARY_OPS[op]
                if "values" in value or "builtin" in value:
                    raise NotCompilable(f"unsupported unary operand at offset {offset}")
                if kind == "neg":
                    if value["type"] not in NUMERIC_TYPES:
                        raise NotCompilable(
                            f"non-numeric unary neg at offset {offset}: {value['type']}"
                        )
                    rtype = "float" if value["type"] == "float" else "int"
                else:
                    if value["type"] not in NUMERIC_TYPES:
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
                if isinstance(itype, str) and itype.startswith("iter<") and itype.endswith(">"):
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
                else:
                    raise NotCompilable(f"FOR_ITER on non-iterator at offset {offset}")
                break
            elif op == "BUILD_TUPLE":
                count = ins.arg if isinstance(ins.arg, int) else ins.argval
                if not isinstance(count, int) or count < 1 or count > MAX_TUPLE:
                    raise NotCompilable(f"unsupported BUILD_TUPLE size {count!r} at {offset}")
                items = [pop(offset) for _ in range(count)][::-1]
                elem_types: list[str] = []
                values: list[Any] = []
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
                if cond.get("type") not in ("bool", "int", "float"):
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
                if ctype not in NUMERIC_TYPES:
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
                    if value["type"] not in NUMERIC_TYPES:
                        raise NotCompilable(
                            f"unsupported return type {value['type']!r} at offset {offset}"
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

    if "values" in container or "builtin" in container or "name" not in container:
        raise NotCompilable(f"subscript requires a list/tuple variable at offset {offset}")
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
