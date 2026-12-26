"""Conservative IR optimizer: constant folding, copy/DCE, and LICM."""

from __future__ import annotations

import copy
from typing import Any, Optional

from .interp import (
    INT64_MAX,
    INT64_MIN,
    _cast_value,
    _checked_abs,
    _checked_add,
    _checked_mul,
    _checked_neg,
    _checked_sub,
    _compare,
    _eval_binop,
)
from .ir import BasicBlock, CoreFunction, CoreModule, Inst
from .interp import CoreRuntimeError


def _const_eval_inst(inst: Inst, consts: dict[int, tuple[str, Any]], reg_types: list[str]) -> Optional[tuple[str, Any]]:
    src_type = lambda idx: reg_types[idx]  # noqa: E731
    try:
        if inst.op == "copy":
            if inst.args[0] in consts:
                return consts[inst.args[0]]
            return None
        if inst.op in ("binop",):
            if inst.args[0] in consts and inst.args[1] in consts:
                _, a = consts[inst.args[0]]
                _, b = consts[inst.args[1]]
                at = src_type(inst.args[0])
                bt = src_type(inst.args[1])
                if inst.type not in ("int", "float"):
                    return None
                val = _eval_binop(inst.value, a, b, at, bt, inst.type)
                return inst.type, val
            return None
        if inst.op == "unop":
            if inst.args[0] not in consts:
                return None
            _, a = consts[inst.args[0]]
            if inst.value == "not":
                return "bool", not bool(a)
            if inst.value == "neg":
                if inst.type == "int":
                    return "int", _checked_neg(a)
                return "float", -float(a)
            if inst.value == "pos":
                if inst.type == "int":
                    return "int", a
                return "float", +float(a)
            return None
        if inst.op == "cmp":
            if inst.args[0] in consts and inst.args[1] in consts:
                _, a = consts[inst.args[0]]
                _, b = consts[inst.args[1]]
                return "bool", _compare(inst.value, a, b)
            return None
        if inst.op == "cast":
            if inst.args[0] in consts:
                t, a = consts[inst.args[0]]
                val = _cast_value(a, t, inst.type or t)
                return inst.type or t, val
            return None
        if inst.op == "abs":
            if inst.args[0] not in consts or inst.type not in ("int", "float"):
                return None
            _, a = consts[inst.args[0]]
            if inst.type == "int":
                return "int", _checked_abs(a)
            return "float", abs(float(a))
    except (CoreRuntimeError, ZeroDivisionError, OverflowError, ValueError):
        return None
    return None


def _fold_block(fn: CoreFunction, block: BasicBlock) -> None:
    consts: dict[int, tuple[str, Any]] = {}
    out: list[Inst] = []
    for inst in block.insts:
        if inst.op == "const":
            val = inst.value
            if inst.type == "bool":
                val = bool(val)
            elif inst.type == "int":
                val = int(val)
            elif inst.type == "float":
                val = float(val)
            consts[inst.dst] = (inst.type, val)
            out.append(inst)
            continue
        evaluated = _const_eval_inst(inst, consts, fn.reg_types)
        if evaluated is not None and inst.dst is not None:
            ftype, fval = evaluated
            new_inst = Inst("const", dst=inst.dst, type=inst.type or ftype, value=fval)
            out.append(new_inst)
            consts[inst.dst] = (new_inst.type, fval)
            continue
        if inst.dst is not None:
            consts.pop(inst.dst, None)
        out.append(inst)
    block.insts = out


def _used_regs(fn: CoreFunction) -> set[int]:
    used: set[int] = set()
    for block in fn.blocks:
        for inst in block.insts:
            used.update(inst.args)
        if block.term is not None:
            used.update(block.term.args)
    return used


def _dce(fn: CoreFunction) -> None:
    removable = {"const", "copy"}
    changed = True
    while changed:
        changed = False
        used = _used_regs(fn)
        for block in fn.blocks:
            kept: list[Inst] = []
            for inst in block.insts:
                if inst.op in removable and inst.dst is not None and inst.dst not in used:
                    changed = True
                    continue
                kept.append(inst)
            block.insts = kept


def _predecessors(fn: CoreFunction) -> dict[str, list[str]]:
    preds: dict[str, list[str]] = {b.id: [] for b in fn.blocks}
    for block in fn.blocks:
        term = block.term
        if term is None:
            continue
        if term.op == "jump" and term.target is not None:
            preds[term.target].append(block.id)
        elif term.op == "branch":
            for t in term.targets:
                preds[t].append(block.id)
    return preds


def _dominators(fn: CoreFunction, preds: dict[str, list[str]]) -> dict[str, set[str]]:
    ids = {b.id for b in fn.blocks}
    dom: dict[str, set[str]] = {b.id: set(ids) for b in fn.blocks}
    dom[fn.entry] = {fn.entry}
    changed = True
    while changed:
        changed = False
        for block in fn.blocks:
            bid = block.id
            if bid == fn.entry:
                continue
            ps = preds.get(bid, [])
            if not ps:
                new = {bid}
            else:
                inter = set(ids)
                for p in ps:
                    inter &= dom.get(p, set(ids))
                new = inter | {bid}
            if new != dom[bid]:
                dom[bid] = new
                changed = True
    return dom


def _licm(fn: CoreFunction) -> None:
    block_map = fn.block_map()
    preds = _predecessors(fn)
    dom = _dominators(fn, preds)
    loops_by_header: dict[str, tuple[set[str], str]] = {}
    for block in fn.blocks:
        term = block.term
        if term is None:
            continue
        succs: list[str] = []
        if term.op == "jump" and term.target is not None:
            succs = [term.target]
        elif term.op == "branch":
            succs = list(term.targets)
        for h in succs:
            if h in dom.get(block.id, set()) and h in block_map:
                loop_nodes = {h}
                work = [block.id]
                while work:
                    n = work.pop()
                    if n in loop_nodes:
                        continue
                    loop_nodes.add(n)
                    for p in preds.get(n, []):
                        if p not in loop_nodes:
                            work.append(p)
                existing = loops_by_header.get(h)
                if existing is None:
                    loops_by_header[h] = (loop_nodes, h)
                else:
                    existing[0].update(loop_nodes)
    # find unique outside preheader for each loop
    loops: list[tuple[set[str], str, str]] = []
    for header, (nodes, _) in loops_by_header.items():
        outside_preds = [p for p in preds.get(header, []) if p not in nodes]
        if len(outside_preds) != 1:
            continue
        pre = outside_preds[0]
        pre_block = block_map.get(pre)
        if pre_block is None or pre_block.term is None:
            continue
        if pre_block.term.op != "jump" or pre_block.term.target != header:
            continue
        loops.append((nodes, header, pre))
    loops.sort(key=lambda item: len(item[0]))

    def def_counts() -> dict[int, int]:
        counts: dict[int, int] = {}
        for b in fn.blocks:
            for ins in b.insts:
                if ins.dst is not None:
                    counts[ins.dst] = counts.get(ins.dst, 0) + 1
        return counts

    params = set(fn.params)
    pure_ops = {"const", "copy", "binop", "unop", "cmp", "cast", "abs"}
    for nodes, header, pre in loops:
        loop_blocks = [b for b in fn.blocks if b.id in nodes]
        counts = def_counts()
        defs_in_loop: set[int] = set()
        for b in loop_blocks:
            for ins in b.insts:
                if ins.dst is not None:
                    defs_in_loop.add(ins.dst)
        # Mark invariant instructions iteratively.
        invariant_ids: set[int] = set()
        ordered_insts: list[tuple[BasicBlock, int, Inst]] = []
        for b in loop_blocks:
            for i, ins in enumerate(b.insts):
                ordered_insts.append((b, i, ins))
        changed = True
        while changed:
            changed = False
            for b, i, ins in ordered_insts:
                if id(ins) in invariant_ids:
                    continue
                if ins.op not in pure_ops or ins.dst is None:
                    continue
                if ins.dst in params or counts.get(ins.dst, 0) != 1:
                    continue
                ok = True
                for a in ins.args:
                    if a in defs_in_loop:
                        defining = None
                        # find instruction defining a inside loop; it must be invariant
                        inv = False
                        for bb, ii, other in ordered_insts:
                            if other.dst == a:
                                defining = other
                                break
                        if defining is None or id(defining) not in invariant_ids:
                            inv = False
                        else:
                            inv = True
                        if not inv:
                            ok = False
                            break
                if ok:
                    invariant_ids.add(id(ins))
                    changed = True
        if not invariant_ids:
            continue
        # Build hoist order with dependencies.
        pending = [(b, i, ins) for b, i, ins in ordered_insts if id(ins) in invariant_ids]
        hoisted: list[Inst] = []
        hoisted_ids: set[int] = set()
        hoisted_defs: set[int] = set()
        progress = True
        while pending and progress:
            progress = False
            remaining = []
            for b, i, ins in pending:
                ready = True
                for a in ins.args:
                    if a in defs_in_loop and a not in hoisted_defs:
                        ready = False
                        break
                if ready:
                    hoisted.append(ins)
                    hoisted_ids.add(id(ins))
                    hoisted_defs.add(ins.dst)
                    progress = True
                else:
                    remaining.append((b, i, ins))
            pending = remaining
        if not hoisted:
            continue
        # Remove hoisted instructions from loop blocks.
        for b in loop_blocks:
            b.insts = [ins for ins in b.insts if id(ins) not in hoisted_ids]
        # Insert before preheader terminator (preheader term is an unconditional jump).
        pre_block = block_map[pre]
        pre_block.insts.extend(hoisted)


def optimize_ir(module: CoreModule) -> CoreModule:
    """Return an optimized copy of Core-1 IR (constant folding, DCE, LICM)."""

    optimized = copy.deepcopy(module)
    for fn in optimized.functions.values():
        for block in fn.blocks:
            _fold_block(fn, block)
        _dce(fn)
        _licm(fn)
        _dce(fn)
    return optimized
