"""M6-S2: Python bytecode CFG -> typed three-address IR (`keel.m6.ir.v1`).

The front-end is a small symbolic executor over `dis.get_instructions`:
- types come from the S1 trace (`locals_types`, one observed type per local);
- every supported bytecode is lowered to typed IR instructions with fresh SSA
  temporaries for expressions and stable named variables for locals (so loops
  merge without phi nodes);
- basic blocks are keyed by their starting bytecode offset (`b<offset>`) and
  end in an explicit terminator: `jump`, `branch`, `iter_next` or `return`;
- anything outside the whitelist raises `NotCompilable` with the opcode name and
  offset — never a partial IR.
"""

from __future__ import annotations

import dis
import heapq
import types
from typing import Any, Callable, Mapping

SCHEMA = "keel.m6.ir.v1"

NUMERIC_TYPES = frozenset({"int", "float", "bool"})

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


class NotCompilable(Exception):
    """Raised when a function's bytecode is outside the supported subset."""


def _type_of_const(value: Any, offset: int) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    raise NotCompilable(
        f"unsupported constant type {type(value).__name__} at offset {offset}"
    )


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


def _operand(value: Mapping[str, Any]):
    if "const" in value:
        return {"const": value["const"]}
    return value["name"]


def _stack_key(stack: list[dict[str, Any]]) -> tuple:
    key = []
    for item in stack:
        if "const" in item:
            key.append(("const", item["const"], item["type"]))
        else:
            key.append(("var", item["name"], item["type"]))
    return tuple(key)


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

    counters = {"t": 0, "it": 0}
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

        def finish_jump(target: int) -> None:
            nonlocal term
            term = {"op": "jump", "target": label(target)}
            enqueue(target, stack)

        def finish_branch(cond: dict[str, Any], if_true: int, if_false: int) -> None:
            nonlocal term
            term = {
                "op": "branch",
                "cond": _operand(cond),
                "if_true": label(if_true),
                "if_false": label(if_false),
            }

        while idx < len(instructions):
            ins = instructions[idx]
            offset = ins.offset
            if idx > by_offset[start] and offset in leaders:
                finish_jump(offset)
                break
            op = ins.opname
            next_offset = instructions[idx + 1].offset if idx + 1 < len(instructions) else None

            if op in ("RESUME", "NOP", "EXTENDED_ARG", "CACHE"):
                idx += 1
                continue

            if op == "LOAD_CONST":
                ctype = _type_of_const(ins.argval, offset)
                stack.append({"const": ins.argval, "type": ctype})
            elif op in ("LOAD_FAST", "LOAD_FAST_CHECK"):
                name = ins.argval
                tname = var_types.get(name)
                if tname is None:
                    raise NotCompilable(
                        f"missing type feedback for local {name!r} at offset {offset}"
                    )
                stack.append({"name": name, "type": tname})
            elif op == "LOAD_FAST_LOAD_FAST":
                names = ins.argval
                if not isinstance(names, tuple) or len(names) != 2:
                    raise NotCompilable(f"unexpected LOAD_FAST_LOAD_FAST operands at {offset}")
                for name in names:
                    tname = var_types.get(name)
                    if tname is None:
                        raise NotCompilable(
                            f"missing type feedback for local {name!r} at offset {offset}"
                        )
                    stack.append({"name": name, "type": tname})
            elif op == "STORE_FAST":
                value = pop(offset)
                name = ins.argval
                tname = var_types.get(name) or value["type"]
                var_types[name] = tname
                vars_table.setdefault(name, tname)
                instrs_out.append(
                    {"op": "move", "dst": name, "src": _operand(value), "type": tname}
                )
            elif op == "BINARY_OP":
                kind = BINARY_KINDS.get(ins.argrepr)
                if kind is None:
                    raise NotCompilable(
                        f"unsupported binary op {ins.argrepr!r} at offset {offset}"
                    )
                right = pop(offset)
                left = pop(offset)
                rtype = _result_type(kind, left["type"], right["type"], offset)
                dst = new_temp("t", rtype)
                instrs_out.append(
                    {
                        "op": "binop",
                        "dst": dst,
                        "kind": kind,
                        "left": _operand(left),
                        "right": _operand(right),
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
                        "left": _operand(left),
                        "right": _operand(right),
                        "type": "bool",
                    }
                )
                stack.append({"name": dst, "type": "bool"})
            elif op in UNARY_OPS:
                value = pop(offset)
                kind = UNARY_OPS[op]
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
                        "src": _operand(value),
                        "type": rtype,
                    }
                )
                stack.append({"name": dst, "type": rtype})
            elif op == "POP_TOP":
                if stack:
                    pop(offset)
                # empty stack here is the CPython loop-exit bookkeeping POP_TOP
            elif op == "END_FOR":
                if stack:
                    pop(offset)
            elif op == "GET_ITER":
                container = pop(offset)
                ctype = container["type"]
                if ctype not in ("list", "tuple"):
                    raise NotCompilable(
                        f"unsupported iterator container type {ctype!r} at offset {offset}"
                    )
                # Look ahead: FOR_ITER followed by STORE_FAST <loop var>
                if idx + 1 >= len(instructions) or instructions[idx + 1].opname != "FOR_ITER":
                    raise NotCompilable(
                        f"unsupported loop shape after GET_ITER at offset {offset}"
                    )
                after = instructions[idx + 2] if idx + 2 < len(instructions) else None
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
                        "src": _operand(container),
                        "elem": elem,
                        "container": ctype,
                    }
                )
                stack.append({"name": it_name, "type": f"iter<{elem}>"})
            elif op == "FOR_ITER":
                iterator = pop(offset)
                itype = iterator["type"]
                if not (isinstance(itype, str) and itype.startswith("iter<") and itype.endswith(">")):
                    raise NotCompilable(f"FOR_ITER on non-iterator at offset {offset}")
                elem = itype[5:-1]
                target = ins.argval
                if not isinstance(target, int):
                    raise NotCompilable(f"invalid FOR_ITER target at offset {offset}")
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
                break
            elif op in BRANCHES:
                cond = pop(offset)
                if cond["type"] not in ("bool", "int", "float"):
                    raise NotCompilable(
                        f"non-numeric branch condition at offset {offset}: {cond['type']}"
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
                term = {"op": "return", "value": {"const": ins.argval}, "type": ctype}
                if any(
                    not str(item.get("type", "")).startswith("iter<") for item in stack
                ):
                    raise NotCompilable(
                        f"unexpected values left on stack at return offset {offset}"
                    )
                break
            elif op == "RETURN_VALUE":
                value = pop(offset)
                term = {"op": "return", "value": _operand(value), "type": value["type"]}
                # `return` inside a for-loop leaves the loop iterator on
                # CPython's stack; in IR the iterator is a local handle and is
                # simply dropped. Anything else left over is still an error.
                if any(
                    not str(item.get("type", "")).startswith("iter<") for item in stack
                ):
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
        "vars": vars_table,
        "entry": label(instructions[0].offset),
        "blocks": ordered_blocks,
    }