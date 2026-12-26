"""M6-S6: optimization passes over typed bytecode IR (`keel.m6.ir.v1`).

The passes work on the compact CFG IR produced by `bytecode_ir.build_ir` and
stay strictly semantics-preserving: a pass may only remove/rewrite work when the
Python semantics (including exceptions/overflow fallbacks delegated to the
interpreter) are unchanged, otherwise it leaves the IR untouched.

Passes (composable, individually toggleable and idempotent):

- `copy_prop`       forward copy/constant propagation across basic blocks
- `constant_fold`   constant folding + adjacent integer constant reassociation
- `strength_reduce` integer `x * 2 -> x + x` (and simple identity reductions)
- `licm`            natural-loop invariant code motion + loop-invariant `len`
                    guard deduplication
- `hoist_guards`    bounds-check proof for `for i in range(len(xs)): xs[i]`
                    (marks `subscr.bounds_checked`, codegen drops only the
                    per-access bounds check; element-type guards remain)
- `dce`             dead-code elimination of pure, non-raising instructions

`optimize_ir(ir, passes=None)` returns a new optimized IR dict and never mutates
its input; the schema stays `keel.m6.ir.v1` (extra flags are optional and
ignored by older codegen paths that do not understand them).
"""

from __future__ import annotations

import copy
import re
from collections import deque
from typing import Any, Mapping

SCHEMA = "keel.m6.ir.v1"
PASS_NAMES = (
    "copy_prop",
    "constant_fold",
    "strength_reduce",
    "licm",
    "hoist_guards",
    "dce",
)

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
_TEMP_RE = re.compile(r"^t\d+$")

# Instruction fields that hold value operands (variable name string or
# {"const": value} mapping).
_OPERAND_FIELDS = {
    "move": ("src",),
    "binop": ("left", "right"),
    "cmp": ("left", "right"),
    "unary": ("src",),
    "len": ("src",),
    "str_len": ("src",),
    "str_char": ("container", "index"),
    "str_iter_init": ("src",),
    "subscr": ("container", "index"),
    "iter_init": ("src",),
    "field_get": ("src",),
    "enum_init": ("src",),
    "zip_init": ("src_a", "src_b"),
    "range_init": ("start", "stop"),
    "vec_repeat": ("src", "times"),
    "vec_concat": ("left", "right"),
    "vec_get": ("container", "index"),
    "vec_set": ("container", "index", "value"),
    "vec_append": ("container", "value"),
    "vec_len": ("src",),
    "int_cast": ("src",),
}


# ---------------------------------------------------------------------------
# Small IR helpers
# ---------------------------------------------------------------------------


def _is_const(op: Any) -> bool:
    return isinstance(op, Mapping) and "const" in op


def _copy_operand(op: Any) -> Any:
    if isinstance(op, Mapping):
        return copy.deepcopy(dict(op))
    return op


def _const_type(value: Any) -> str | None:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return None


def _operand_type(op: Any, vars_table: Mapping[str, str]) -> str | None:
    if _is_const(op):
        return _const_type(op["const"])
    if isinstance(op, str):
        return vars_table.get(op)
    return None


def _term_successors(term: Mapping[str, Any]) -> list[str]:
    op = term.get("op")
    if op == "jump":
        return [term["target"]]
    if op == "branch":
        return [term["if_true"], term["if_false"]]
    if op in ("iter_next", "range_next", "enum_next", "zip_next", "str_iter_next"):
        return [term["if_done"], term["continue"]]
    return []


def _term_defs(term: Mapping[str, Any]) -> set[str]:
    op = term.get("op")
    if op in ("iter_next", "range_next", "str_iter_next"):
        return {term["dst"]}
    if op == "enum_next":
        return {term["index"], term["dst"]}
    if op == "zip_next":
        return {term["dst_a"], term["dst_b"]}
    return set()


def _term_uses(term: Mapping[str, Any]) -> set[str]:
    op = term.get("op")
    uses: set[str] = set()
    if op == "branch":
        cond = term.get("cond")
        if isinstance(cond, str):
            uses.add(cond)
    elif op == "return":
        if "values" in term:
            for value in term["values"]:
                if isinstance(value, str):
                    uses.add(value)
        value = term.get("value")
        if isinstance(value, str):
            uses.add(value)
    elif op in ("iter_next", "range_next", "enum_next", "zip_next", "str_iter_next"):
        if isinstance(term.get("iter"), str):
            uses.add(term["iter"])
    return uses


def _instr_uses(instr: Mapping[str, Any]) -> set[str]:
    uses: set[str] = set()
    for field in _OPERAND_FIELDS.get(instr.get("op"), ()):
        value = instr.get(field)
        if isinstance(value, str):
            uses.add(value)
    if instr.get("op") == "vec_lit":
        for value in instr.get("items") or []:
            if isinstance(value, str):
                uses.add(value)
    if instr.get("op") == "min":
        for value in instr.get("args") or []:
            if isinstance(value, str):
                uses.add(value)
    return uses


def _instr_defs(instr: Mapping[str, Any]) -> set[str]:
    dst = instr.get("dst")
    return {dst} if isinstance(dst, str) else set()


def _cfg(ir: Mapping[str, Any]):
    blocks = list(ir.get("blocks") or [])
    by_label = {block["label"]: block for block in blocks}
    succs = {
        block["label"]: [s for s in _term_successors(block["term"]) if s in by_label]
        for block in blocks
    }
    preds: dict[str, list[str]] = {block["label"]: [] for block in blocks}
    for label, targets in succs.items():
        for target in targets:
            preds[target].append(label)
    entry = ir.get("entry")
    dom: dict[str, set[str]] = {label: set(by_label) for label in by_label}
    if entry in dom:
        dom[entry] = {entry}
    changed = True
    while changed:
        changed = False
        for label in by_label:
            if label == entry:
                continue
            ps = preds.get(label) or []
            if not ps:
                continue
            new = {label}
            if ps:
                new |= set(dom[ps[0]])
                for p in ps[1:]:
                    new &= dom[p]
            if new != dom[label]:
                dom[label] = new
                changed = True
    return blocks, by_label, succs, preds, dom


def _natural_loops(ir: Mapping[str, Any]):
    """Return natural loops as [{header, blocks, latches}] (header dominance)."""
    blocks, by_label, succs, preds, dom = _cfg(ir)
    loops: dict[str, dict[str, Any]] = {}
    for tail in by_label:
        for header in succs[tail]:
            if header not in by_label or header not in dom[tail]:
                continue
            loop = loops.setdefault(
                header, {"header": header, "blocks": set(), "latches": set()}
            )
            loop["latches"].add(tail)
            loop["blocks"].add(header)
            if tail != header:
                loop["blocks"].add(tail)
                stack = [tail]
                while stack:
                    node = stack.pop()
                    for pred in preds.get(node, []):
                        if pred not in loop["blocks"]:
                            loop["blocks"].add(pred)
                            stack.append(pred)
    return [loops[h] for h in by_label if h in loops], (blocks, by_label, succs, preds, dom)


def _replace_var_uses(ir: dict[str, Any], old: str, new: str) -> None:
    """Replace all value-operand uses of `old` with `new` (never dst fields)."""
    for block in ir["blocks"]:
        for instr in block["instrs"]:
            for field in _OPERAND_FIELDS.get(instr.get("op"), ()):
                if instr.get(field) == old:
                    instr[field] = new
        term = block["term"]
        op = term.get("op")
        if op == "branch" and term.get("cond") == old:
            term["cond"] = new
        elif op == "return":
            if "value" in term and term["value"] == old:
                term["value"] = new
            if "values" in term:
                term["values"] = [new if v == old else v for v in term["values"]]


# ---------------------------------------------------------------------------
# Pass 1: copy propagation
# ---------------------------------------------------------------------------


def _kill_copy(state: dict[str, Any], var: str) -> None:
    state.pop(var, None)
    for key in [k for k, v in state.items() if v == var]:
        state.pop(key, None)


def _substitute_instruction(
    instr: Mapping[str, Any], state: Mapping[str, Any]
) -> dict[str, Any]:
    result = copy.deepcopy(dict(instr))
    dst = result.get("dst")
    for field in _OPERAND_FIELDS.get(result.get("op"), ()):
        if field not in result:
            continue
        value = result[field]
        if isinstance(value, str) and value in state:
            replacement = state[value]
            if isinstance(replacement, str) and replacement == dst:
                continue
            result[field] = _copy_operand(replacement)
    return result


def _substitute_term(term: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(term))
    op = result.get("op")
    if op == "branch":
        cond = result.get("cond")
        if isinstance(cond, str) and cond in state:
            result["cond"] = _copy_operand(state[cond])
    elif op == "return":
        if "value" in result:
            value = result["value"]
            if isinstance(value, str) and value in state:
                result["value"] = _copy_operand(state[value])
        if "values" in result:
            result["values"] = [
                _copy_operand(state[v])
                if isinstance(v, str) and v in state
                else _copy_operand(v)
                for v in result["values"]
            ]
    return result


def _copy_step(
    instr: dict[str, Any],
    state: dict[str, Any],
    vars_table: Mapping[str, str],
) -> dict[str, Any]:
    dst = instr.get("dst")
    if isinstance(dst, str):
        _kill_copy(state, dst)
        if instr.get("op") == "move":
            src = instr.get("src")
            dst_type = instr.get("type") or vars_table.get(dst)
            src_type = _operand_type(src, vars_table)
            if (
                src_type is not None
                and dst_type == src_type
                and dst_type != "intvec"
                and src_type != "intvec"
                and not (isinstance(src, str) and src == dst)
            ):
                state[dst] = _copy_operand(src)
    return state


def _copy_out_state(
    block: Mapping[str, Any],
    in_state: Mapping[str, Any],
    vars_table: Mapping[str, str],
    *,
    apply: bool,
) -> dict[str, Any]:
    state = dict(in_state)
    new_instrs: list[dict[str, Any]] = []
    for instr in block["instrs"]:
        transformed = _substitute_instruction(instr, state)
        _copy_step(transformed, state, vars_table)
        if apply:
            new_instrs.append(transformed)
    if apply:
        block["instrs"] = new_instrs
        block["term"] = _substitute_term(block["term"], state)
    return state


def copy_prop(ir: dict[str, Any]) -> dict[str, Any]:
    vars_table = ir.get("vars") or {}
    blocks, by_label, succs, preds, dom = _cfg(ir)
    entry = ir.get("entry")
    in_states: dict[str, dict[str, Any]] = {entry: {}}
    out_states: dict[str, dict[str, Any]] = {}
    max_rounds = max(8, len(blocks) * len(blocks) + 4)
    for _ in range(max_rounds):
        changed = False
        for block in blocks:
            label = block["label"]
            if label == entry:
                new_in: dict[str, Any] = {}
            else:
                known = [
                    out_states[p] for p in preds.get(label, []) if p in out_states
                ]
                if not known:
                    continue
                new_in = {
                    key: value
                    for key, value in known[0].items()
                    if all(key in other and other[key] == value for other in known[1:])
                }
            new_out = _copy_out_state(block, new_in, vars_table, apply=False)
            if (
                in_states.get(label) != new_in
                or label not in out_states
                or out_states[label] != new_out
            ):
                in_states[label] = new_in
                out_states[label] = new_out
                changed = True
        if not changed:
            break
    for block in blocks:
        label = block["label"]
        _copy_out_state(block, in_states.get(label, {}), vars_table, apply=True)
    return ir


# ---------------------------------------------------------------------------
# Pass 2: constant folding + integer constant reassociation
# ---------------------------------------------------------------------------


def _fold_numeric(
    kind: str, left: Any, right: Any, result_type: str
) -> tuple[bool, Any]:
    """Compute a folded result; `(False, None)` means 'do not fold'."""
    if kind not in ("add", "sub", "mul", "truediv", "floordiv", "mod"):
        return False, None
    if result_type == "float":
        # Keep float folding conservative: only arithmetic known to match the
        # runtime kernel bit-for-bit (add/sub/mul; true div with non-zero rhs).
        if kind in ("add", "sub", "mul"):
            if kind == "add":
                value = left + right
            elif kind == "sub":
                value = left - right
            else:
                value = left * right
        elif kind == "truediv":
            if right == 0:
                return False, None
            value = left / right
        else:
            return False, None
        if not isinstance(value, float):
            return False, None
        return True, value
    # integer result
    if kind == "truediv":
        if right == 0:
            return False, None
        value = left / right
        if not isinstance(value, float):
            return False, None
        return True, value  # result_type would be float; kept only for typing
    if kind in ("floordiv", "mod") and right == 0:
        return False, None
    if kind == "add":
        value = left + right
    elif kind == "sub":
        value = left - right
    elif kind == "mul":
        value = left * right
    elif kind == "floordiv":
        value = left // right
    else:  # mod
        value = left % right
    if isinstance(value, bool) or not isinstance(value, int):
        return False, None
    if not (INT64_MIN <= value <= INT64_MAX):
        return False, None
    return True, value


def _fold_instr(instr: Mapping[str, Any]) -> dict[str, Any]:
    op = instr.get("op")
    if op == "binop":
        left = instr.get("left")
        right = instr.get("right")
        if not (_is_const(left) and _is_const(right)):
            return copy.deepcopy(dict(instr))
        result_type = instr.get("type")
        if result_type not in ("int", "float"):
            return copy.deepcopy(dict(instr))
        if result_type == "int" and instr.get("kind") == "truediv":
            return copy.deepcopy(dict(instr))
        ok, value = _fold_numeric(
            instr.get("kind"), left["const"], right["const"], result_type
        )
        if not ok:
            return copy.deepcopy(dict(instr))
        if result_type == "int" and (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (INT64_MIN <= value <= INT64_MAX)
        ):
            return copy.deepcopy(dict(instr))
        if result_type == "float" and not isinstance(value, float):
            return copy.deepcopy(dict(instr))
        return {
            "op": "move",
            "dst": instr["dst"],
            "src": {"const": value},
            "type": result_type,
        }
    if op == "unary":
        src = instr.get("src")
        if not _is_const(src):
            return copy.deepcopy(dict(instr))
        kind = instr.get("kind")
        value = src["const"]
        result_type = instr.get("type")
        if kind == "neg":
            new_value = -value
            if result_type == "int":
                if not isinstance(new_value, int) or isinstance(new_value, bool):
                    return copy.deepcopy(dict(instr))
                if not (INT64_MIN <= new_value <= INT64_MAX):
                    return copy.deepcopy(dict(instr))
            elif result_type == "float":
                if not isinstance(new_value, float):
                    return copy.deepcopy(dict(instr))
            else:
                return copy.deepcopy(dict(instr))
        elif kind == "not":
            new_value = not value
            if result_type != "bool":
                return copy.deepcopy(dict(instr))
        elif kind == "bool":
            new_value = bool(value)
            if result_type != "bool":
                return copy.deepcopy(dict(instr))
        else:
            return copy.deepcopy(dict(instr))
        return {
            "op": "move",
            "dst": instr["dst"],
            "src": {"const": new_value},
            "type": result_type,
        }
    return copy.deepcopy(dict(instr))


def _reassociate_int_mul(
    instr: dict[str, Any], previous: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Rewrite `t = (x * c1) * c2` -> `t = x * (c1 * c2)` for int operands."""
    if instr.get("op") != "binop" or instr.get("kind") != "mul" or instr.get("type") != "int":
        return instr
    if previous is None or previous.get("op") != "binop" or previous.get("kind") != "mul":
        return instr
    if previous.get("type") != "int":
        return instr
    left = instr.get("left")
    right = instr.get("right")
    if _is_const(left) and isinstance(right, str):
        const_op, var_op = left, right
    elif _is_const(right) and isinstance(left, str):
        const_op, var_op = right, left
    else:
        return instr
    if const_op["const"] == 0:
        return instr
    if previous.get("dst") != var_op:
        return instr
    p_left = previous.get("left")
    p_right = previous.get("right")
    if _is_const(p_left) and isinstance(p_right, str):
        p_const, p_var = p_left, p_right
    elif _is_const(p_right) and isinstance(p_left, str):
        p_const, p_var = p_right, p_left
    else:
        return instr
    c1 = p_const["const"]
    c2 = const_op["const"]
    if isinstance(c1, float) or isinstance(c2, float):
        return instr
    if isinstance(c1, bool):
        c1 = int(c1)
    if isinstance(c2, bool):
        c2 = int(c2)
    if not isinstance(c1, int) or not isinstance(c2, int):
        return instr
    product = c1 * c2
    if not (INT64_MIN <= product <= INT64_MAX):
        return instr
    # Adjacent instructions guarantee p_var was not redefined between the two
    # multiplications; integer multiplication by constants is exact/reassociable.
    if p_var == var_op:
        return instr
    instr["left"] = p_var
    instr["right"] = {"const": product}
    return instr


def constant_fold(ir: dict[str, Any]) -> dict[str, Any]:
    for block in ir["blocks"]:
        folded: list[dict[str, Any]] = []
        for instr in block["instrs"]:
            candidate = _fold_instr(instr)
            previous = folded[-1] if folded else None
            candidate = _reassociate_int_mul(candidate, previous)
            folded.append(candidate)
        block["instrs"] = folded
    return ir


# ---------------------------------------------------------------------------
# Pass 3: strength reduction
# ---------------------------------------------------------------------------


def _reduce_instr(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> dict[str, Any]:
    if instr.get("op") == "binop" and instr.get("type") == "int":
        kind = instr.get("kind")
        left = instr.get("left")
        right = instr.get("right")
        if kind == "mul":
            if _is_const(left) and isinstance(right, str):
                const, other = left["const"], right
            elif _is_const(right) and isinstance(left, str):
                const, other = right["const"], left
            else:
                const, other = None, None
            if const is not None and isinstance(other, str):
                if isinstance(const, bool):
                    const = int(const)
                if isinstance(const, int):
                    dst = instr["dst"]
                    if const == 2:
                        return {
                            "op": "binop",
                            "dst": dst,
                            "kind": "add",
                            "left": other,
                            "right": other,
                            "type": "int",
                        }
                    if const == 1 and vars_table.get(other) == "int":
                        return {
                            "op": "move",
                            "dst": dst,
                            "src": other,
                            "type": "int",
                        }
                    if const == 0:
                        return {
                            "op": "move",
                            "dst": dst,
                            "src": {"const": 0},
                            "type": "int",
                        }
                    if const == -1 and vars_table.get(other) == "int":
                        return {
                            "op": "unary",
                            "dst": dst,
                            "kind": "neg",
                            "src": other,
                            "type": "int",
                        }
        elif kind == "add":
            if _is_const(left) and isinstance(right, str):
                const, other = left["const"], right
            elif _is_const(right) and isinstance(left, str):
                const, other = right["const"], left
            else:
                const, other = None, None
            if (
                const is not None
                and isinstance(other, str)
                and not isinstance(const, bool)
                and isinstance(const, int)
                and const == 0
                and vars_table.get(other) == "int"
            ):
                return {
                    "op": "move",
                    "dst": instr["dst"],
                    "src": other,
                    "type": "int",
                }
    return copy.deepcopy(dict(instr))


def strength_reduce(ir: dict[str, Any]) -> dict[str, Any]:
    vars_table = ir.get("vars") or {}
    for block in ir["blocks"]:
        block["instrs"] = [_reduce_instr(instr, vars_table) for instr in block["instrs"]]
    return ir


# ---------------------------------------------------------------------------
# Pass 4: LICM (loop-invariant code motion) + len guard deduplication
# ---------------------------------------------------------------------------


def _is_hoistable(ir: Mapping[str, Any], def_counts: Mapping[str, int], instr: Mapping[str, Any]) -> bool:
    op = instr.get("op")
    if op not in ("binop", "cmp", "unary", "len", "subscr"):
        return False
    dst = instr.get("dst")
    if not isinstance(dst, str) or not _TEMP_RE.match(dst):
        return False
    return def_counts.get(dst, 0) == 1


def licm(ir: dict[str, Any]) -> dict[str, Any]:
    loops, (blocks, by_label, succs, preds, dom) = _natural_loops(ir)
    if not loops:
        return ir

    # Count global definitions so only single-definition temps are hoisted.
    def_counts: dict[str, int] = {}
    for block in ir["blocks"]:
        for instr in block["instrs"]:
            for d in _instr_defs(instr):
                def_counts[d] = def_counts.get(d, 0) + 1
        for d in _term_defs(block["term"]):
            def_counts[d] = def_counts.get(d, 0) + 1

    order = {block["label"]: i for i, block in enumerate(ir["blocks"])}
    # Process innermost loops first (smaller body), then outer loops so
    # hoisting composes across nesting levels.
    loops = sorted(loops, key=lambda lp: (len(lp["blocks"]), -order.get(lp["header"], 0)))
    for loop in loops:
        header = loop["header"]
        body = set(loop["blocks"])
        latches = loop["latches"]
        if header not in by_label:
            continue
        external_preds = [p for p in preds.get(header, []) if p not in body]
        if len(external_preds) != 1:
            continue
        pre_label = external_preds[0]
        pre_block = by_label.get(pre_label)
        if pre_block is None:
            continue
        if pre_block["term"].get("op") not in ("jump", "branch"):
            continue
        always = set(body)
        for latch in latches:
            always &= dom.get(latch, set())
        always &= body
        if not always:
            continue

        defs_inside: set[str] = set()
        for label in body:
            block = by_label[label]
            for instr in block["instrs"]:
                defs_inside.update(_instr_defs(instr))
            defs_inside.update(_term_defs(block["term"]))

        hoisted: list[dict[str, Any]] = []
        hoisted_dsts: set[str] = set()
        changed = True
        while changed:
            changed = False
            for label in sorted(always, key=lambda l: order.get(l, 0)):
                block = by_label[label]
                for index, instr in enumerate(list(block["instrs"])):
                    if not _is_hoistable(ir, def_counts, instr):
                        continue
                    dst = instr["dst"]
                    if dst in hoisted_dsts:
                        continue
                    operands = _instr_uses(instr)
                    if any(
                        var not in hoisted_dsts and var in defs_inside
                        for var in operands
                    ):
                        continue
                    # Hoist it.
                    block["instrs"].remove(instr)
                    defs_inside.discard(dst)
                    hoisted_dsts.add(dst)
                    changed = True
                    if instr.get("op") == "len":
                        existing = None
                        for prior in list(pre_block["instrs"]) + hoisted:
                            if (
                                prior.get("op") == "len"
                                and prior.get("src") == instr.get("src")
                            ):
                                existing = prior
                                break
                        if existing is not None:
                            _replace_var_uses(ir, dst, existing["dst"])
                            continue
                    hoisted.append(instr)
                    break
                if changed:
                    break
        if hoisted:
            pre_block["instrs"].extend(hoisted)
    return ir


# ---------------------------------------------------------------------------
# Pass 5: guard hoisting / bounds proof for range(len(xs)) indexing
# ---------------------------------------------------------------------------


def _unique_defs(ir: Mapping[str, Any]) -> dict[str, list[tuple[str, Mapping[str, Any] | None]]]:
    defs: dict[str, list[tuple[str, Mapping[str, Any] | None]]] = {}
    for block in ir["blocks"]:
        for instr in block["instrs"]:
            dst = instr.get("dst")
            if isinstance(dst, str):
                defs.setdefault(dst, []).append((block["label"], instr))
        for dst in _term_defs(block["term"]):
            defs.setdefault(dst, []).append((block["label"], None))
    return defs


def _resolve_len_container(
    defs: Mapping[str, list[tuple[str, Mapping[str, Any] | None]]],
    start: Any,
    loop_blocks: set[str],
) -> str | None:
    """Return the container variable if `start` provably equals `len(container)`."""
    if not isinstance(start, str):
        return None
    seen: set[str] = set()
    current: str | None = start
    while current is not None:
        if current in seen:
            return None
        seen.add(current)
        entries = defs.get(current) or []
        if len(entries) != 1:
            return None
        block_label, instr = entries[0]
        if instr is None or block_label in loop_blocks:
            return None
        if instr.get("op") == "len":
            src = instr.get("src")
            return src if isinstance(src, str) else None
        if instr.get("op") == "move":
            src = instr.get("src")
            if isinstance(src, str):
                current = src
                continue
            return None
        return None
    return None


def _alias_step_instr(instr: Mapping[str, Any], aliases: set[str]) -> None:
    dst = instr.get("dst")
    if isinstance(dst, str):
        aliases.discard(dst)
        if instr.get("op") == "move":
            src = instr.get("src")
            if isinstance(src, str) and src in aliases:
                aliases.add(dst)


def _mark_bounds_for_range_loop(
    ir: Mapping[str, Any],
    loop: Mapping[str, Any],
    *,
    defs: Mapping[str, list[tuple[str, Mapping[str, Any] | None]]],
    by_label: Mapping[str, dict[str, Any]],
    succs: Mapping[str, list[str]],
) -> None:
    header = loop["header"]
    body = set(loop["blocks"])
    header_block = by_label[header]
    term = header_block["term"]
    if term.get("op") != "range_next":
        return
    idx_var = term.get("dst")
    rg_var = term.get("iter")
    continue_target = term.get("continue")
    if (
        not isinstance(idx_var, str)
        or not isinstance(rg_var, str)
        or continue_target not in body
        or continue_target == header
    ):
        return
    rg_defs = defs.get(rg_var) or []
    if len(rg_defs) != 1:
        return
    rg_block_label, rg_instr = rg_defs[0]
    if rg_instr is None or rg_instr.get("op") != "range_init":
        return
    if rg_block_label in body:
        return
    container = _resolve_len_container(defs, rg_instr.get("stop"), body)
    if container is None:
        return
    # Container variable must be immutable across the whole function (only args
    # satisfy that in this IR); then len(container) and each element access see
    # the same exact list/tuple while the GIL-held kernel runs.
    if defs.get(container):
        return
    vars_table = ir.get("vars") or {}
    if vars_table.get(container) not in ("list", "tuple"):
        return
    # Must-analysis: which variables currently hold the range index?
    in_aliases: dict[str, set[str]] = {continue_target: {idx_var}}
    queue: deque[str] = deque([continue_target])
    body_blocks = body - {header}
    while queue:
        label = queue.popleft()
        aliases = set(in_aliases[label])
        block = by_label[label]
        for instr in block["instrs"]:
            _alias_step_instr(instr, aliases)
        for d in _term_defs(block["term"]):
            aliases.discard(d)
        for target in succs.get(label, []):
            if target not in body_blocks:
                continue
            if target not in in_aliases:
                in_aliases[target] = set(aliases)
                queue.append(target)
            else:
                merged = in_aliases[target] & aliases
                if merged != in_aliases[target]:
                    in_aliases[target] = merged
                    queue.append(target)
    # Second pass: mark only subscripts whose index is proven to be the range
    # index at that point on every path.
    for label in body_blocks:
        if label not in in_aliases:
            continue
        aliases = set(in_aliases[label])
        block = by_label[label]
        for instr in block["instrs"]:
            if (
                instr.get("op") == "subscr"
                and instr.get("container") == container
                and instr.get("index") in aliases
            ):
                instr["bounds_checked"] = True
            _alias_step_instr(instr, aliases)


def hoist_guards(ir: dict[str, Any]) -> dict[str, Any]:
    loops, (blocks, by_label, succs, preds, dom) = _natural_loops(ir)
    if not loops:
        return ir
    defs = _unique_defs(ir)
    for loop in loops:
        _mark_bounds_for_range_loop(
            ir, loop, defs=defs, by_label=by_label, succs=succs
        )
    return ir


# ---------------------------------------------------------------------------
# Pass 6: dead-code elimination (pure, non-raising instructions only)
# ---------------------------------------------------------------------------


def _dce_safe(instr: Mapping[str, Any]) -> bool:
    op = instr.get("op")
    if op == "move":
        return True
    if op == "binop":
        return instr.get("kind") in ("add", "sub", "mul")
    if op == "cmp":
        return True
    if op == "unary":
        return instr.get("kind") in ("neg", "not", "bool")
    if op == "len":
        return True
    return False


def _compute_liveness(ir: Mapping[str, Any]):
    blocks, by_label, succs, preds, dom = _cfg(ir)
    live_in: dict[str, set[str]] = {block["label"]: set() for block in blocks}
    live_out: dict[str, set[str]] = {block["label"]: set() for block in blocks}
    changed = True
    while changed:
        changed = False
        for block in reversed(blocks):
            label = block["label"]
            out: set[str] = set()
            for target in succs.get(label, []):
                out |= live_in.get(target, set())
            term = block["term"]
            live = _term_uses(term) | (out - _term_defs(term))
            for instr in reversed(block["instrs"]):
                live = _instr_uses(instr) | (live - _instr_defs(instr))
            if live != live_in[label] or out != live_out[label]:
                live_in[label] = live
                live_out[label] = out
                changed = True
    return live_in, live_out


def dce(ir: dict[str, Any]) -> dict[str, Any]:
    for _ in range(16):
        _, live_out = _compute_liveness(ir)
        removed_any = False
        for block in ir["blocks"]:
            label = block["label"]
            term = block["term"]
            live = _term_uses(term) | (live_out[label] - _term_defs(term))
            remove_indices: set[int] = set()
            instrs = block["instrs"]
            for i in range(len(instrs) - 1, -1, -1):
                instr = instrs[i]
                dst = instr.get("dst")
                if _dce_safe(instr) and isinstance(dst, str) and dst not in live:
                    remove_indices.add(i)
                    removed_any = True
                    continue
                live = _instr_uses(instr) | (live - _instr_defs(instr))
            if remove_indices:
                block["instrs"] = [
                    instr for i, instr in enumerate(instrs) if i not in remove_indices
                ]
        if not removed_any:
            break
    return ir


# ---------------------------------------------------------------------------
# M6-S8: vector/parallel loop analysis
# ---------------------------------------------------------------------------
#
# The analyzer returns descriptors for canonical reduction loops that codegen
# can emit as contiguous SIMD/thread-pool loops (when `generate_c(...,
# vectorize=True)` is requested).  It never mutates the IR; when a loop does
# not match exactly, it is left to the generic codegen path.

_VEC_CMP_OPS = ("<", "<=", ">", ">=", "==", "!=")
_VEC_NUMERIC_VARS = ("float", "int", "bool")


def _vec_const_ast(op: Any) -> dict[str, Any] | None:
    value = op["const"]
    ctype = _const_type(value)
    if ctype == "bool":
        return {"op": "const", "value": 1 if value else 0, "type": "int"}
    if ctype not in ("float", "int"):
        return None
    if ctype == "int" and abs(value) > 2**53:
        return None
    return {"op": "const", "value": value, "type": ctype}


def _vec_operand_ast(
    op: Any, env: Mapping[str, dict[str, Any]], vars_table: Mapping[str, str]
) -> dict[str, Any] | None:
    if _is_const(op):
        return _vec_const_ast(op)
    if isinstance(op, str):
        if op in env:
            return env[op]
        vtype = vars_table.get(op)
        if vtype in _VEC_NUMERIC_VARS:
            return {"op": "var", "name": op, "type": vtype}
        return None
    return None


def _vec_numeric_ast(node: Mapping[str, Any]) -> bool:
    op = node.get("op")
    if op == "const":
        return node.get("type") in ("float", "int")
    if op == "var":
        return node.get("type") in _VEC_NUMERIC_VARS
    if op in ("elem", "field", "subscr", "acc"):
        return node.get("type") == "float"
    if op == "binop":
        return node.get("type") == "float"
    if op == "unary":
        return node.get("type") == "float"
    return False


def _vec_expr_vars(node: Any) -> set[str]:
    found: set[str] = set()

    def walk(cur: Any) -> None:
        if not isinstance(cur, Mapping):
            return
        if cur.get("op") == "var" and isinstance(cur.get("name"), str):
            found.add(cur["name"])
        for key in ("left", "right", "src", "value"):
            child = cur.get(key)
            if isinstance(child, Mapping):
                walk(child)

    walk(node)
    return found


def _vec_expr_has(node: Any, wanted: str) -> bool:
    if not isinstance(node, Mapping):
        return False
    if node.get("op") == wanted:
        return True
    for key in ("left", "right", "src"):
        child = node.get(key)
        if isinstance(child, Mapping) and _vec_expr_has(child, wanted):
            return True
    return False


def _vec_eval_instr(
    instr: Mapping[str, Any],
    env: dict[str, dict[str, Any]],
    vars_table: Mapping[str, str],
    info: dict[str, Any],
) -> bool:
    op = instr.get("op")
    dst = instr.get("dst")
    if not isinstance(dst, str):
        return False
    if op == "move":
        ast = _vec_operand_ast(instr.get("src"), env, vars_table)
        if ast is None or not _vec_numeric_ast(ast):
            return False
        env[dst] = ast
        return True
    if op == "binop":
        if instr.get("kind") not in ("add", "sub", "mul"):
            return False
        if instr.get("type") != "float":
            return False
        left = _vec_operand_ast(instr.get("left"), env, vars_table)
        right = _vec_operand_ast(instr.get("right"), env, vars_table)
        if (
            left is None
            or right is None
            or not _vec_numeric_ast(left)
            or not _vec_numeric_ast(right)
        ):
            return False
        env[dst] = {
            "op": "binop",
            "kind": instr["kind"],
            "left": left,
            "right": right,
            "type": "float",
        }
        return True
    if op == "unary":
        if instr.get("kind") != "neg" or instr.get("type") != "float":
            return False
        src = _vec_operand_ast(instr.get("src"), env, vars_table)
        if src is None or not _vec_numeric_ast(src):
            return False
        env[dst] = {"op": "unary", "kind": "neg", "src": src, "type": "float"}
        return True
    if op == "field_get":
        if info["kind"] != "record" or instr.get("type") != "float":
            return False
        src = _vec_operand_ast(instr.get("src"), env, vars_table)
        if src is None or src.get("op") != "elem":
            return False
        if not isinstance(src.get("type"), str) or not src["type"].startswith("record<"):
            return False
        slot = instr.get("slot")
        if not isinstance(slot, int) or slot < 0:
            return False
        env[dst] = {
            "op": "field",
            "slot": slot,
            "name": instr.get("field"),
            "type": "float",
        }
        return True
    if op == "subscr":
        if info["kind"] != "range" or instr.get("elem") != "float":
            return False
        container = instr.get("container")
        if not isinstance(container, str) or vars_table.get(container) not in (
            "list",
            "tuple",
        ):
            return False
        index = _vec_operand_ast(instr.get("index"), env, vars_table)
        if index is None or index.get("op") != "index":
            return False
        if container not in info["containers"]:
            info["containers"].append(container)
        if container not in info["indexed"]:
            info["indexed"].append(container)
        env[dst] = {"op": "subscr", "container": container, "type": "float"}
        return True
    return False


def _vec_loop_info(
    term: Mapping[str, Any],
    defs: Mapping[str, list[tuple[str, Mapping[str, Any] | None]]],
    vars_table: Mapping[str, str],
    loop_blocks: set[str],
) -> dict[str, Any] | None:
    op = term.get("op")
    if op == "iter_next":
        it_var = term.get("iter")
        elem_var = term.get("dst")
        elem = term.get("elem")
        if not isinstance(it_var, str) or not isinstance(elem_var, str):
            return None
        entries = defs.get(it_var) or []
        if len(entries) != 1:
            return None
        init_block, init = entries[0]
        if init is None or init.get("op") != "iter_init" or init_block in loop_blocks:
            return None
        if init.get("elem") != elem:
            return None
        source = init.get("src")
        if not isinstance(source, str) or vars_table.get(source) not in (
            "list",
            "tuple",
        ):
            return None
        if any(block in loop_blocks for block, _ in defs.get(source) or []):
            return None
        if elem == "float":
            kind = "foreach"
        elif isinstance(elem, str) and elem.startswith("record<"):
            kind = "record"
        else:
            return None
        return {
            "kind": kind,
            "elem": elem,
            "elem_var": elem_var,
            "index_var": None,
            "iter_var": it_var,
            "source": source,
            "containers": [],
            "indexed": [],
        }
    if op == "range_next":
        idx_var = term.get("dst")
        rg_var = term.get("iter")
        if not isinstance(idx_var, str) or not isinstance(rg_var, str):
            return None
        entries = defs.get(rg_var) or []
        if len(entries) != 1:
            return None
        init_block, init = entries[0]
        if init is None or init.get("op") != "range_init" or init_block in loop_blocks:
            return None
        range_container = _resolve_len_container(
            defs, init.get("stop"), loop_blocks
        )
        if not isinstance(range_container, str) or vars_table.get(
            range_container
        ) not in ("list", "tuple"):
            return None
        if any(
            block in loop_blocks for block, _ in defs.get(range_container) or []
        ):
            return None
        return {
            "kind": "range",
            "elem": "float",
            "elem_var": None,
            "index_var": idx_var,
            "iter_var": rg_var,
            "source": range_container,
            "containers": [range_container],
            "indexed": [],
        }
    return None


def _vec_seed_env(info: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    if info["kind"] == "foreach":
        return {
            info["elem_var"]: {
                "op": "elem",
                "type": "float",
            }
        }
    if info["kind"] == "record":
        return {
            info["elem_var"]: {
                "op": "elem",
                "type": info["elem"],
            }
        }
    return {info["index_var"]: {"op": "index", "type": "int"}}


def _vec_linear_descriptor(
    header: str,
    term: Mapping[str, Any],
    block: Mapping[str, Any],
    info: dict[str, Any],
    vars_table: Mapping[str, str],
) -> dict[str, Any] | None:
    env = _vec_seed_env(info)
    assigned: set[str] = set()
    for instr in block["instrs"]:
        if not _vec_eval_instr(instr, env, vars_table, info):
            return None
        dst = instr.get("dst")
        if isinstance(dst, str):
            assigned.add(dst)
    non_temp = {name for name in assigned if not _TEMP_RE.match(name)}
    if not non_temp:
        return None
    accs: list[dict[str, Any]] = []
    for var in sorted(non_temp):
        if vars_table.get(var) != "float":
            return None
        final = env.get(var)
        if not isinstance(final, Mapping) or final.get("op") != "binop":
            return None
        if final.get("kind") != "add":
            return None
        left, right = final.get("left"), final.get("right")
        acc_node = {"op": "var", "name": var, "type": "float"}
        if left == acc_node and isinstance(right, Mapping):
            rhs = right
        elif right == acc_node and isinstance(left, Mapping):
            rhs = left
        else:
            return None
        if not _vec_numeric_ast(rhs):
            return None
        refs = _vec_expr_vars(rhs)
        if refs & non_temp:
            return None
        if _vec_expr_has(rhs, "index"):
            return None
        if not (
            _vec_expr_has(rhs, "elem")
            or _vec_expr_has(rhs, "field")
            or _vec_expr_has(rhs, "subscr")
        ):
            # A loop-carried reduction of a constant has no stream data and
            # must stay on the generic path (the fast path needs a column).
            return None
        accs.append({"var": var, "expr": rhs})
    if not accs:
        return None
    # Containers read by `subscr` are checked for loop invariance by the
    # caller (`analyze_vector_loops`).
    return {
        "header": header,
        "done": term.get("if_done"),
        "body": term.get("continue"),
        "kind": info["kind"],
        "mode": "sum",
        "elem": info["elem"],
        "elem_var": info["elem_var"],
        "index_var": info["index_var"],
        "iter_var": info["iter_var"],
        "source": info["source"],
        "containers": info["containers"],
        "indexed": info["indexed"],
        "accs": accs,
    }


def _vec_parse_int_incr(
    instrs: list[Mapping[str, Any]], count_var: str
) -> bool:
    """Match `tmp = count_var + 1; count_var = tmp` (exact int increment)."""
    if len(instrs) != 2:
        return False
    add, move = instrs
    if add.get("op") != "binop" or add.get("kind") != "add":
        return False
    if add.get("type") != "int":
        return False
    left, right = add.get("left"), add.get("right")
    one = {"const": 1}
    if not (
        (left == count_var and right == one)
        or (right == count_var and left == one)
    ):
        return False
    if move.get("op") != "move" or move.get("dst") != count_var:
        return False
    return move.get("src") == add.get("dst")


def _vec_branch_descriptor(
    header: str,
    term: Mapping[str, Any],
    blocks_in_loop: set[str],
    by_label: Mapping[str, dict[str, Any]],
    info: dict[str, Any],
    vars_table: Mapping[str, str],
    defs: Mapping[str, list[tuple[str, Mapping[str, Any] | None]]],
) -> dict[str, Any] | None:
    body_label = term.get("continue")
    if body_label not in by_label:
        return None
    body = by_label[body_label]
    bterm = body.get("term") or {}
    if bterm.get("op") != "branch":
        return None
    truthy = bterm.get("if_true")
    falsy = bterm.get("if_false")
    if (
        not isinstance(truthy, str)
        or not isinstance(falsy, str)
        or truthy not in by_label
        or falsy not in by_label
    ):
        return None
    if truthy == falsy or truthy == header or falsy == header:
        return None
    expected_blocks = {header, body_label, truthy, falsy}
    if blocks_in_loop != expected_blocks:
        return None
    for arm in (truthy, falsy):
        arm_term = by_label[arm].get("term") or {}
        if arm_term.get("op") != "jump" or arm_term.get("target") != header:
            return None
    instrs = body.get("instrs") or []
    if not instrs:
        return None
    cmp_instr = instrs[-1]
    if cmp_instr.get("op") != "cmp" or cmp_instr.get("dst") != bterm.get("cond"):
        return None
    if cmp_instr.get("kind") not in _VEC_CMP_OPS or cmp_instr.get("type") != "bool":
        return None
    env = _vec_seed_env(info)
    entry_assigned: set[str] = set()
    for instr in instrs[:-1]:
        if not _vec_eval_instr(instr, env, vars_table, info):
            return None
        dst = instr.get("dst")
        if isinstance(dst, str):
            entry_assigned.add(dst)
    left = _vec_operand_ast(cmp_instr.get("left"), env, vars_table)
    right = _vec_operand_ast(cmp_instr.get("right"), env, vars_table)
    if (
        left is None
        or right is None
        or not _vec_numeric_ast(left)
        or not _vec_numeric_ast(right)
    ):
        return None
    cond = {"cmp": cmp_instr["kind"], "left": left, "right": right}

    arms = []
    for arm in (truthy, falsy):
        instrs_arm = by_label[arm].get("instrs") or []
        if instrs_arm:
            arms.append((arm, instrs_arm))
    if len(arms) != 1:
        return None
    _, update_instrs = arms[0]

    # Conditional count: exactly one arm increments an integer by 1.
    if update_instrs and update_instrs[0].get("op") == "binop":
        add = update_instrs[0]
        if add.get("type") == "int" and add.get("kind") == "add":
            left_op, right_op = add.get("left"), add.get("right")
            candidates = []
            for v in (left_op, right_op):
                if isinstance(v, str) and vars_table.get(v) == "int":
                    candidates.append(v)
            if len(candidates) == 1:
                count_var = candidates[0]
                if _vec_parse_int_incr(update_instrs, count_var):
                    if count_var in entry_assigned or count_var in _vec_expr_vars(
                        cond
                    ):
                        return None
                    if _vec_expr_has(cond, "index") and info["kind"] != "range":
                        return None
                    if not (
                        _vec_expr_has(cond, "elem")
                        or _vec_expr_has(cond, "field")
                        or _vec_expr_has(cond, "subscr")
                    ):
                        # Constant predicates (e.g. `if 1 > 0: n += 1`) have
                        # no stream data; keep them on the generic path.
                        return None
                    # Ensure the condition is derived from loop data, not a
                    # constant predicate that could hide side effects.
                    return {
                        "header": header,
                        "done": term.get("if_done"),
                        "body": body_label,
                        "kind": info["kind"],
                        "mode": "count",
                        "elem": info["elem"],
                        "elem_var": info["elem_var"],
                        "index_var": info["index_var"],
                        "iter_var": info["iter_var"],
                        "source": info["source"],
                        "containers": info["containers"],
                        "indexed": info["indexed"],
                        "count_var": count_var,
                        "cond": cond,
                    }
            return None

    # Max/min update: `if elem > acc: acc = elem` (or the min counterpart).
    if len(arms) == 1:
        acc_var = None
        elem_ast = None
        norm_cmp = None
        if left.get("op") == "var" and right.get("op") != "var":
            cand = left.get("name")
            if (
                isinstance(cand, str)
                and vars_table.get(cand) == "float"
                and not _vec_expr_vars(right) & {cand}
                and (_vec_expr_has(right, "elem") or _vec_expr_has(right, "field") or _vec_expr_has(right, "subscr"))
            ):
                acc_var = cand
                elem_ast = right
                rev = {"<": ">", ">": "<"}
                if cmp_instr["kind"] in rev:
                    norm_cmp = rev[cmp_instr["kind"]]
        elif right.get("op") == "var" and left.get("op") != "var":
            cand = right.get("name")
            if (
                isinstance(cand, str)
                and vars_table.get(cand) == "float"
                and not _vec_expr_vars(left) & {cand}
                and (_vec_expr_has(left, "elem") or _vec_expr_has(left, "field") or _vec_expr_has(left, "subscr"))
            ):
                acc_var = cand
                elem_ast = left
                norm_cmp = cmp_instr["kind"]
        if acc_var is None or elem_ast is None or norm_cmp not in (">", "<"):
            return None
        if acc_var in entry_assigned:
            return None
        if any(
            block in {header, body_label}
            for block, _ in defs.get(acc_var) or []
        ):
            return None
        env_arm = dict(env)
        assigned_arm: set[str] = set()
        for instr in update_instrs:
            if not _vec_eval_instr(instr, env_arm, vars_table, info):
                return None
            dst = instr.get("dst")
            if isinstance(dst, str):
                assigned_arm.add(dst)
        non_temp_arm = {v for v in assigned_arm if not _TEMP_RE.match(v)}
        if non_temp_arm != {acc_var}:
            return None
        if env_arm.get(acc_var) != elem_ast:
            return None
        return {
            "header": header,
            "done": term.get("if_done"),
            "body": body_label,
            "kind": info["kind"],
            "mode": "max" if norm_cmp == ">" else "min",
            "elem": info["elem"],
            "elem_var": info["elem_var"],
            "index_var": info["index_var"],
            "iter_var": info["iter_var"],
            "source": info["source"],
            "containers": info["containers"],
            "indexed": info["indexed"],
            "acc_var": acc_var,
            "cond": {"cmp": norm_cmp, "left": elem_ast, "right": {"op": "acc", "type": "float"}},
        }
    return None


def analyze_vector_loops(ir: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return fast-loop descriptors for optimized IR (`keel.m6.ir.v1`).

    Supported canonical shapes (float-only arithmetic):
      * `for x in xs: acc += <expr(x, invariants)>` (list/tuple of float)
      * `for r in rows: acc += <expr(r["field"], ...)>` (list/tuple of dict/tuple)
      * `for i in range(len(a)): acc += <expr(a[i], b[i], ...)>`
      * `if x > threshold: cnt += 1` conditional count
      * `if x > m: m = x` / `if x < m: m = x` max/min
    Adjacent sum loops over the same sequence are fused into one descriptor.
    """
    blocks, by_label, succs, preds, dom = _cfg(ir)
    vars_table = ir.get("vars") or {}
    defs = _unique_defs(ir)
    loops, _ = _natural_loops(ir)
    descs: list[dict[str, Any]] = []
    for loop in loops:
        header = loop["header"]
        block = by_label[header]
        term = block.get("term") or {}
        if term.get("op") not in ("iter_next", "range_next"):
            continue
        loop_blocks = set(loop["blocks"])
        info = _vec_loop_info(term, defs, vars_table, loop_blocks)
        if info is None:
            continue
        body_label = term.get("continue")
        if not isinstance(body_label, str) or body_label not in by_label:
            continue
        body_block = by_label[body_label]
        body_term = body_block.get("term") or {}
        desc: dict[str, Any] | None = None
        if body_term.get("op") == "jump" and body_term.get("target") == header:
            if loop_blocks == {header, body_label}:
                desc = _vec_linear_descriptor(
                    header, term, body_block, info, vars_table
                )
                if desc is not None:
                    # Every indexed container must be loop-invariant.
                    bad = False
                    for cname in desc["indexed"]:
                        for cblock, _ in defs.get(cname) or []:
                            if cblock in loop_blocks:
                                bad = True
                                break
                        if bad:
                            break
                    if bad:
                        desc = None
        elif body_term.get("op") == "branch":
            desc = _vec_branch_descriptor(
                header,
                term,
                loop_blocks,
                by_label,
                info,
                vars_table,
                defs,
            )
        if desc is not None:
            desc["_loop_blocks"] = sorted(loop_blocks)
            descs.append(desc)

    # Nested `for x in xs: for y in ys: acc += <expr(x, y)>` reductions:
    # consume the inner loop descriptor and emit one nested descriptor driven
    # by the outer loop (inner length/float columns hoisted out of the outer
    # loop; sequential association order preserved bit-exactly).
    nested_descs: list[dict[str, Any]] = []
    nested_inner_headers: set[str] = set()
    for loop in loops:
        header = loop["header"]
        block = by_label[header]
        term = block.get("term") or {}
        if term.get("op") != "iter_next":
            continue
        loop_blocks = set(loop["blocks"])
        info = _vec_loop_info(term, defs, vars_table, loop_blocks)
        if info is None or info.get("kind") != "foreach":
            continue
        body_label = term.get("continue")
        if not isinstance(body_label, str) or body_label not in by_label:
            continue
        body_block = by_label[body_label]
        body_term = body_block.get("term") or {}
        inner_header = body_term.get("target")
        if (
            body_term.get("op") != "jump"
            or not isinstance(inner_header, str)
            or inner_header not in loop_blocks
            or inner_header == header
        ):
            continue
        # On optimized IR the outer body only re-initialises the inner
        # iterator (`move x <- t0` has been copy-propagated away); anything
        # else means this is not the canonical two-loop reduction.
        body_instrs = body_block.get("instrs") or []
        if len(body_instrs) != 1:
            continue
        init_instr = body_instrs[0]
        if (
            init_instr.get("op") != "iter_init"
            or init_instr.get("elem") != "float"
            or not isinstance(init_instr.get("dst"), str)
            or not isinstance(init_instr.get("src"), str)
            or vars_table.get(init_instr.get("src")) not in ("list", "tuple")
        ):
            continue
        outer_var = info.get("elem_var")
        inner_it = init_instr["dst"]
        inner_src = init_instr["src"]
        if not isinstance(outer_var, str) or vars_table.get(outer_var) != "float":
            continue
        inner_header_block = by_label.get(inner_header)
        if inner_header_block is None:
            continue
        inner_term = inner_header_block.get("term") or {}
        if inner_term.get("op") != "iter_next" or inner_term.get("iter") != inner_it:
            continue
        inner_loop = None
        for candidate in loops:
            if candidate["header"] == inner_header and set(candidate["blocks"]) <= loop_blocks:
                inner_loop = candidate
                break
        if inner_loop is None:
            continue
        inner_blocks = set(inner_loop["blocks"])
        inner_body_label = inner_term.get("continue")
        inner_done = inner_term.get("if_done")
        if (
            not isinstance(inner_body_label, str)
            or inner_body_label not in inner_blocks
            or not isinstance(inner_done, str)
        ):
            continue
        if inner_blocks != {inner_header, inner_body_label}:
            continue
        if loop_blocks != {
            header,
            body_label,
            inner_header,
            inner_body_label,
            inner_done,
        }:
            continue
        inner_body = by_label.get(inner_body_label)
        inner_body_term = (inner_body.get("term") or {}) if inner_body else {}
        if (
            inner_body is None
            or inner_body_term.get("op") != "jump"
            or inner_body_term.get("target") != inner_header
        ):
            continue
        done_block = by_label.get(inner_done)
        done_term = (done_block.get("term") or {}) if done_block else {}
        if (
            done_block is None
            or done_block.get("instrs")
            or done_term.get("op") != "jump"
            or done_term.get("target") != header
        ):
            continue
        inner_info = _vec_loop_info(inner_term, defs, vars_table, inner_blocks)
        if inner_info is None or inner_info.get("kind") != "foreach":
            continue
        inner_desc = _vec_linear_descriptor(
            inner_header, inner_term, inner_body, inner_info, vars_table
        )
        if inner_desc is None or inner_desc.get("mode") != "sum":
            continue
        inner_elem_var = inner_info.get("elem_var")
        if not isinstance(inner_elem_var, str) or vars_table.get(inner_elem_var) != "float":
            continue
        acc_vars = {acc["var"] for acc in inner_desc["accs"]}
        if not acc_vars or any(vars_table.get(v) != "float" for v in acc_vars):
            continue
        nested_descs.append(
            {
                "header": header,
                "done": term.get("if_done"),
                "mode": "sum",
                "kind": "nested",
                "outer_source": info["source"],
                "inner_source": inner_src,
                "outer_elem_var": outer_var,
                "inner_elem_var": inner_elem_var,
                "inner_header": inner_header,
                "accs": inner_desc["accs"],
            }
        )
        nested_inner_headers.add(inner_header)
    if nested_inner_headers:
        descs = [d for d in descs if d["header"] not in nested_inner_headers]
    descs.extend(nested_descs)

    # Fuse adjacent `for x in xs` sum loops over the same unchanged sequence.
    fused: list[dict[str, Any]] = []
    consumed: set[str] = set()
    for i, first in enumerate(descs):
        if first["header"] in consumed:
            continue
        if first.get("mode") == "sum" and first.get("kind") in ("foreach", "record"):
            done_label = first.get("done")
            done_block = by_label.get(done_label) if isinstance(done_label, str) else None
            if done_block is not None:
                for second in descs[i + 1 :]:
                    if second["header"] in consumed:
                        continue
                    if (
                        second.get("mode") != "sum"
                        or second.get("kind") != first.get("kind")
                        or second.get("source") != first.get("source")
                        or second.get("elem") != first.get("elem")
                    ):
                        continue
                    if second.get("body") == first.get("header"):
                        continue
                    # The first loop's exit block must only prepare the second
                    # loop's iterator and jump straight to its header.
                    d_instrs = done_block.get("instrs") or []
                    d_term = done_block.get("term") or {}
                    if (
                        len(d_instrs) != 1
                        or d_instrs[0].get("op") not in ("iter_init",)
                        or d_instrs[0].get("dst") != second.get("iter_var")
                        or d_instrs[0].get("src") != first.get("source")
                        or d_term.get("op") != "jump"
                        or d_term.get("target") != second["header"]
                    ):
                        continue
                    first_blocks = set(first.get("_loop_blocks") or [])
                    second_blocks = set(second.get("_loop_blocks") or [])
                    first_acc_vars = {acc["var"] for acc in first["accs"]}
                    second_acc_vars = {acc["var"] for acc in second["accs"]}
                    if first_acc_vars & second_acc_vars:
                        continue
                    if any(
                        blk in first_blocks or blk == done_label
                        for var in second_acc_vars
                        for blk, _ in defs.get(var) or []
                    ):
                        continue
                    # Second-loop accumulators must already be initialized on
                    # every path reaching the fused loop.
                    if not all(
                        any(blk in dom.get(first["header"], set()) for blk, _ in defs.get(var) or [])
                        for var in second_acc_vars
                    ):
                        continue
                    first["accs"] = list(first["accs"]) + list(second["accs"])
                    first["fused_headers"] = [first["header"], second["header"]]
                    first["fused_done"] = second["done"]
                    first["_loop_blocks"] = sorted(first_blocks | second_blocks)
                    consumed.add(second["header"])
                    break
        fused.append(first)
    for desc in fused:
        desc.pop("_loop_blocks", None)
    return fused


_PASS_FUNCTIONS = {
    "copy_prop": copy_prop,
    "constant_fold": constant_fold,
    "strength_reduce": strength_reduce,
    "licm": licm,
    "hoist_guards": hoist_guards,
    "dce": dce,
}


def optimize_ir(
    ir: Mapping[str, Any], passes: list[str] | tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Apply IR passes until a fixed point; returns a new IR dict.

    `passes=None` runs all passes in `PASS_NAMES` order; an explicit sequence
    runs only those passes in that order (empty list returns a deep copy).
    """
    if ir.get("schema") != SCHEMA:
        raise ValueError(f"unsupported IR schema {ir.get('schema')!r}")
    if ir.get("special"):
        return copy.deepcopy(dict(ir)) if "copy" in globals() else dict(ir)
    var_types = ir.get("vars") if isinstance(ir.get("vars"), Mapping) else {}
    if any(t in ("dict", "ostr", "pyobj") for t in var_types.values()):
        # M11-S4b: object-container IR has ownership/refcount semantics that
        # the scalar/vector passes do not model yet; keep the IR untouched
        # until dedicated object passes exist.
        return copy.deepcopy(dict(ir)) if "copy" in globals() else dict(ir)
    if passes is None:
        names = list(PASS_NAMES)
    else:
        names = list(passes)
    for name in names:
        if name not in _PASS_FUNCTIONS:
            raise ValueError(f"unknown IR pass {name!r}")
    work = copy.deepcopy(dict(ir))
    if not names:
        return work
    for _ in range(16):
        before = copy.deepcopy(work)
        for name in names:
            _PASS_FUNCTIONS[name](work)
        if work == before:
            break
    return work
