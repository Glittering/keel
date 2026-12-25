"""M6-S1: bytecode trace and type feedback (`keel.m6.trace.v1`).

Runs a target function under `sys.settrace` with opcode events enabled only for
that function's code object, recording:

- the executed opcode stream (bounded by `max_events`, recording stops cleanly
  without changing how the function finishes);
- the loop region: innermost backward-jump loop (header / backedge / body
  offsets / completed iterations);
- lightweight type feedback for sites whose runtime values are directly visible
  (`LOAD_FAST`, `LOAD_FAST_LOAD_FAST`, `LOAD_CONST`) plus observed local types;
- opcodes seen that are outside the current bytecode-JIT whitelist.

Tracing is strictly opt-in: nothing here runs unless `trace_function` is called.
"""

from __future__ import annotations

import dis
import hashlib
import sys
from typing import Any, Callable, Mapping

SCHEMA = "keel.m6.trace.v1"
DEFAULT_MAX_EVENTS = 20000

# Opcodes the bytecode-JIT front-end understands today (S1/S2 baseline).
SUPPORTED_OPS = frozenset(
    {
        "RESUME",
        "NOP",
        "EXTENDED_ARG",
        "CACHE",
        "LOAD_CONST",
        "LOAD_FAST",
        "LOAD_FAST_CHECK",
        "LOAD_FAST_LOAD_FAST",
        "LOAD_FAST_BORROW",
        "LOAD_FAST_BORROW_LOAD_FAST_BORROW",
        "LOAD_SMALL_INT",
        "LOAD_GLOBAL",
        "CALL",
        "BINARY_SUBSCR",
        "BUILD_TUPLE",
        "UNPACK_SEQUENCE",
        "STORE_FAST_STORE_FAST",
        "SWAP",
        "STORE_FAST",
        "STORE_FAST_STORE_FAST",
        "BINARY_OP",
        "COMPARE_OP",
        "UNARY_NEGATIVE",
        "UNARY_NOT",
        "UNARY_INVERT",
        "TO_BOOL",
        "POP_JUMP_IF_FALSE",
        "POP_JUMP_IF_TRUE",
        "POP_JUMP_IF_NONE",
        "POP_JUMP_IF_NOT_NONE",
        "JUMP_FORWARD",
        "JUMP_BACKWARD",
        "JUMP_BACKWARD_NO_INTERRUPT",
        "JUMP_ABSOLUTE",
        "FOR_ITER",
        "GET_ITER",
        "END_FOR",
        "POP_ITER",
        "NOT_TAKEN",
        "POP_TOP",
        "RETURN_VALUE",
        "RETURN_CONST",
    }
)

BACKWARD_JUMPS = frozenset(
    {"JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT", "JUMP_ABSOLUTE"}
)


def _type_name(value: Any) -> str:
    return type(value).__name__


def code_fingerprint(code) -> str:
    """Stable hash of the code object's executable content (not its address)."""
    parts = [
        code.co_code.hex() if isinstance(code.co_code, (bytes, bytearray)) else repr(code.co_code),
        repr(code.co_consts),
        repr(code.co_names),
        repr(code.co_varnames),
        repr(code.co_argcount),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8", "surrogatepass")).hexdigest()


def _instructions(fn: Callable) -> dict[int, Any]:
    return {ins.offset: ins for ins in dis.get_instructions(fn.__code__)}


def _add_type(bucket: dict[str, Any], key: str, values: list[str]) -> None:
    entry = bucket.get(key)
    if entry is None:
        entry = {"op": None, "types": []}
        bucket[key] = entry
    for value in values:
        if value not in entry["types"]:
            entry["types"].append(value)


def _detect_loop(events: list[dict[str, Any]], instrs: dict[int, Any]) -> dict[str, Any] | None:
    """Innermost backward-jump loop: smallest header..backedge span."""
    best: tuple[int, int] | None = None
    for event in events:
        if event["op"] not in BACKWARD_JUMPS:
            continue
        ins = instrs.get(event["offset"])
        target = getattr(ins, "argval", None)
        if not isinstance(target, int):
            continue
        if target >= event["offset"] or target not in instrs:
            continue
        span = (target, event["offset"])
        if best is None or (span[1] - span[0]) < (best[1] - best[0]):
            best = span
    if best is None:
        return None
    header, backedge = best
    body: set[int] = set()
    counts: dict[int, int] = {}
    op_by_offset: dict[int, str] = {}
    ops: list[str] = []
    for event in events:
        offset = event["offset"]
        if header <= offset <= backedge:
            body.add(offset)
            counts[offset] = counts.get(offset, 0) + 1
            op_by_offset[offset] = event["op"]
            op = event["op"]
            if op not in ops:
                ops.append(op)
    # "iterations" = how many times the loop body actually ran. For-loops and
    # rotated 3.13 while-loops start their body at the header; 3.14 top-tested
    # while-loops put the exit test at the header and the body after the exit
    # branch, so the test prefix (evaluated one extra time) must not be counted.
    exit_branch = None
    for offset in sorted(counts):
        if op_by_offset.get(offset, "").startswith("POP_JUMP_IF_"):
            ins = instrs.get(offset)
            target = getattr(ins, "argval", None)
            if isinstance(target, int) and (target > backedge or target < header):
                exit_branch = offset
                break
    body_start = header
    if exit_branch is not None:
        after = [
            offset
            for offset in counts
            if exit_branch < offset < backedge
            and op_by_offset.get(offset) != "NOT_TAKEN"
        ]
        if after:
            body_start = min(after)
    body_counts = [
        count
        for offset, count in counts.items()
        if offset >= body_start
        and offset != header
        and op_by_offset.get(offset) != "NOT_TAKEN"
    ]
    iterations = max(body_counts) if body_counts else 0
    return {
        "header": header,
        "backedge": backedge,
        "body_offsets": sorted(body),
        "ops": ops,
        "iterations": iterations,
    }


def trace_function(
    fn: Callable,
    args: tuple = (),
    kwargs: Mapping[str, Any] | None = None,
    *,
    max_events: int = DEFAULT_MAX_EVENTS,
) -> dict[str, Any]:
    """Trace one call of `fn(*args, **kwargs)` and return `keel.m6.trace.v1`.

    The call itself executes normally (same result / same exceptions). When more
    than `max_events` opcode events would be recorded, recording stops and
    `truncated` is set; execution continues to completion.
    """
    _result, trace = trace_call(
        fn, args, kwargs, max_events=max_events
    )
    return trace


def trace_call(
    fn: Callable,
    args: tuple = (),
    kwargs: Mapping[str, Any] | None = None,
    *,
    max_events: int = DEFAULT_MAX_EVENTS,
) -> tuple[Any, dict[str, Any]]:
    """Like `trace_function`, but also return the traced call's return value.

    Used by the cold-run runtime observer so a function is executed exactly once
    while its bytecode/type feedback is recorded.
    """
    code = getattr(fn, "__code__", None)
    if code is None:
        raise ValueError("trace_function expects a Python function with __code__")
    if kwargs is None:
        kwargs = {}
    kwargs = dict(kwargs)
    if max_events < 1:
        raise ValueError("max_events must be >= 1")

    instruction_list = list(dis.get_instructions(code))
    instrs = {ins.offset: ins for ins in instruction_list}
    instruction_offsets = set(instrs)

    events: list[dict[str, Any]] = []
    type_feedback: dict[str, dict[str, Any]] = {}
    locals_types: dict[str, list[str]] = {}
    container_elem_types: dict[str, list[str]] = {}
    unsupported: list[str] = []
    state = {"truncated": False, "budget_reached": False}

    # Initial argument types (positional + keyword).
    arg_names = list(code.co_varnames[: code.co_argcount])
    bound_types: dict[str, str] = {}
    for name, value in zip(arg_names, args):
        bound_types[name] = _type_name(value)
    for name, value in kwargs.items():
        if name in arg_names:
            bound_types[name] = _type_name(value)
    for name, type_name in bound_types.items():
        locals_types.setdefault(name, [])
        if type_name not in locals_types[name]:
            locals_types[name].append(type_name)

    def record_value_types(offset: int, opname: str, values: list[str]) -> None:
        key = str(offset)
        entry = type_feedback.get(key)
        if entry is None:
            entry = {"op": opname, "types": []}
            type_feedback[key] = entry
        for value in values:
            if value not in entry["types"]:
                entry["types"].append(value)

    def record_container(name: str, value: Any) -> None:
        # Bounded sample of container element types (used by indexed loops
        # like `xs[i]`); runtime kernels still guard every element.
        if not isinstance(value, (list, tuple)):
            return
        existing = container_elem_types.get(name)
        if existing:
            return
        found: list[str] = []
        limit = min(len(value), 16)
        for index in range(limit):
            tname = _type_name(value[index])
            if tname not in found:
                found.append(tname)
        if found:
            container_elem_types[name] = found

    def record_local_value(name: str, value: Any) -> str:
        tname = _type_name(value)
        seen = locals_types.setdefault(name, [])
        if tname not in seen:
            seen.append(tname)
        record_container(name, value)
        return tname

    def note_unsupported(opname: str) -> None:
        if opname not in SUPPORTED_OPS and opname not in unsupported:
            unsupported.append(opname)

    def local_trace(frame, event, arg):
        if event == "opcode":
            if state["budget_reached"]:
                return None
            offset = frame.f_lasti
            ins = instrs.get(offset)
            if ins is None:
                return local_trace
            if len(events) >= max_events:
                state["budget_reached"] = True
                state["truncated"] = True
                frame.f_trace_opcodes = False
                return None
            opname = ins.opname
            note_unsupported(opname)
            events.append(
                {
                    "offset": offset,
                    "op": opname,
                    "arg": ins.arg if isinstance(ins.arg, int) else None,
                    "argrepr": ins.argrepr,
                }
            )
            try:
                if opname in (
                    "LOAD_FAST",
                    "LOAD_FAST_CHECK",
                    "LOAD_FAST_BORROW",
                ):
                    name = ins.argval
                    if name in frame.f_locals:
                        tname = record_local_value(name, frame.f_locals[name])
                        record_value_types(offset, opname, [tname])
                elif opname in ("LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"):
                    names = ins.argval
                    if isinstance(names, tuple) and len(names) == 2:
                        vals = []
                        for name in names:
                            if name in frame.f_locals:
                                tname = record_local_value(name, frame.f_locals[name])
                                vals.append(tname)
                        if len(vals) == 2:
                            # keep operand positions: record each distinct pair once
                            key = str(offset)
                            entry = type_feedback.get(key)
                            if entry is None:
                                entry = {"op": opname, "types": []}
                                type_feedback[key] = entry
                            for value in vals:
                                if entry["types"].count(value) < vals.count(value):
                                    entry["types"].append(value)
                elif opname == "LOAD_CONST":
                    record_value_types(offset, opname, [_type_name(ins.argval)])
                elif opname == "LOAD_SMALL_INT":
                    record_value_types(offset, opname, ["int"])
                elif opname == "STORE_FAST":
                    # Record on next read; value is still on the stack here.
                    pass
            except Exception:
                # Type feedback is best-effort and must never alter execution.
                pass
        return local_trace

    def global_trace(frame, event, arg):
        if event == "call" and frame.f_code is code:
            frame.f_trace_opcodes = True
            frame.f_trace = local_trace
            return local_trace
        return None

    previous = sys.gettrace()
    sys.settrace(global_trace)
    try:
        result = fn(*args, **kwargs)
    finally:
        sys.settrace(previous)

    loop = _detect_loop(events, instrs)
    trace = {
        "schema": SCHEMA,
        "function": getattr(fn, "__qualname__", getattr(fn, "__name__", "<unknown>")),
        "module": getattr(fn, "__module__", None),
        "file": code.co_filename,
        "firstlineno": code.co_firstlineno,
        "code_sha": code_fingerprint(code),
        "arg_names": arg_names,
        "arg_types": [bound_types[name] for name in arg_names if name in bound_types],
        "event_count": len(events),
        "events": events,
        "loop": loop,
        "type_feedback": type_feedback,
        "locals_types": locals_types,
        "container_elem_types": container_elem_types,
        "unsupported_ops": unsupported,
        "truncated": bool(state["truncated"]),
    }
    return result, trace