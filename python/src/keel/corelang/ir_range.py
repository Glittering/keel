"""Conservative interval analysis for Core-1 IR used by the C backend.

The analysis never changes program semantics.  It only records facts that are
provable for every successful execution of a function:

- ``no_overflow``: an int64 arithmetic operation cannot overflow;
- ``int_direct``: Python floor-div/floor-mod can use C's ``/``/``%`` directly
  because the divisor is non-zero and both operands are guaranteed to have the
  same sign (so C truncation and Python floor semantics agree);
- ``safe_index``: a list read/write index is a non-negative in-range integer
  for a list whose length is known statically;
- ``c_mod_safe``: Python floor ``%`` may use C's truncating ``%`` for its
  value (divisor non-zero, no ``INT64_MIN % -1``); ``int_direct`` may be added
  later when the result is only tested against zero (where signedness does not
  matter).

Anything uncertain is simply omitted.  Unknown calls/parameters are top values,
so the analysis is conservative across program boundaries.
"""

from __future__ import annotations

from typing import Any, Hashable, Optional

from .interp import INT64_MAX, INT64_MIN
from .ir import BasicBlock, CoreFunction, CoreModule, Inst

Interval = tuple[int, int]
Value = tuple[Any, ...]

_FLAG_NO_OVERFLOW = "no_overflow"
_FLAG_INT_DIRECT = "int_direct"
_FLAG_SAFE_INDEX = "safe_index"
_FLAG_C_MOD_SAFE = "c_mod_safe"


def _full() -> Interval:
    return (INT64_MIN, INT64_MAX)


def _int_val(lo: int, hi: int) -> Value:
    if lo < INT64_MIN:
        lo = INT64_MIN
    if hi > INT64_MAX:
        hi = INT64_MAX
    return ("int", lo, hi)


def _is_int(v: Value) -> bool:
    return v[0] == "int"


def _is_list(v: Value) -> bool:
    return v[0] == "list"


def _float_val() -> Value:
    return ("float",)


def _hull(a: Interval, b: Interval) -> Interval:
    return (min(a[0], b[0]), max(a[1], b[1]))


def _clamp_interval(lo: int, hi: int) -> Optional[Interval]:
    if lo > hi:
        return None
    return (max(lo, INT64_MIN), min(hi, INT64_MAX))


def _elem_full(elem_type: str) -> Interval:
    if elem_type == "bool":
        return (0, 1)
    if elem_type == "int":
        return _full()
    return _full()


class _State:
    __slots__ = ("env", "mem")

    def __init__(self, env: dict[int, Value], mem: dict[Hashable, Interval]):
        self.env = env
        self.mem = mem

    def copy(self) -> "_State":
        return _State(dict(self.env), dict(self.mem))


def _list_elem_type(ltype: str) -> str:
    if ltype == "list[int]":
        return "int"
    if ltype == "list[float]":
        return "float"
    if ltype == "list[bool]":
        return "bool"
    raise ValueError(f"not a list type: {ltype}")


def _top_for_type(t: str, reg: int, fn_name: str, param: bool = False) -> Value:
    if t == "int":
        return _int_val(*_full())
    if t == "bool":
        return _int_val(0, 1)
    if t == "float":
        return _float_val()
    if t in ("list[int]", "list[float]", "list[bool]"):
        list_id: Hashable = ("param", fn_name, reg) if param else ("top", reg)
        return ("list", list_id, None)
    # Records/enums/Result/Option are opaque to numeric range analysis.
    if t.startswith(("record:", "enum:", "Result[", "Option[")):
        return ("other", -1)
    raise ValueError(f"unknown Core-1 type {t!r}")


def _success_range(lo: int, hi: int) -> Value:
    clipped = _clamp_interval(lo, hi)
    if clipped is None:
        # No successful result is possible; keep a conservative value so the
        # rest of the analysis cannot exploit an empty interval.
        return _int_val(*_full())
    return _int_val(clipped[0], clipped[1])


def _binop_int(
    op: str,
    a: Interval,
    b: Interval,
) -> tuple[Value, set[str]]:
    al, ah = a
    bl, bh = b
    flags: set[str] = set()
    if op == "add":
        lo, hi = al + bl, ah + bh
        if lo >= INT64_MIN and hi <= INT64_MAX:
            flags.add(_FLAG_NO_OVERFLOW)
        return _success_range(lo, hi), flags
    if op == "sub":
        lo, hi = al - bh, ah - bl
        if lo >= INT64_MIN and hi <= INT64_MAX:
            flags.add(_FLAG_NO_OVERFLOW)
        return _success_range(lo, hi), flags
    if op == "mul":
        corners = (al * bl, al * bh, ah * bl, ah * bh)
        lo, hi = min(corners), max(corners)
        if lo >= INT64_MIN and hi <= INT64_MAX:
            flags.add(_FLAG_NO_OVERFLOW)
        return _success_range(lo, hi), flags
    if op in ("floordiv", "mod"):
        if bl > 0 or bh < 0:
            can_min_div_minus_one = (al <= INT64_MIN and bl <= -1 <= bh)
            if op == "floordiv":
                if not can_min_div_minus_one:
                    corners = (al // bl, al // bh, ah // bl, ah // bh)
                    lo, hi = min(corners), max(corners)
                    flags.add(_FLAG_NO_OVERFLOW)
                    flags.add("no_div_zero")
                    if (al >= 0 and bl > 0) or (ah <= 0 and bh < 0):
                        if not (al <= INT64_MIN and bl <= -1 <= bh):
                            flags.add(_FLAG_INT_DIRECT)
                    return _success_range(lo, hi), flags
                # Could hit INT64_MIN // -1 on some inputs; success range is
                # still bounded by the clipped extreme values.
                lo = min(al // bl if not (al == INT64_MIN and bl == -1) else INT64_MIN,
                         al // bh if not (al == INT64_MIN and bh == -1) else INT64_MIN)
                hi = max(ah // bl if not (ah == INT64_MIN and bl == -1) else INT64_MAX,
                         ah // bh if not (ah == INT64_MIN and bh == -1) else INT64_MAX)
                flags.add("no_div_zero")
                return _success_range(lo, hi), flags
            # floor mod
            flags.add("no_div_zero")
            if bl > 0:
                lo, hi = 0, min(bh - 1, max(0, bh - 1))
                if al >= 0:
                    hi = min(hi, ah)
                if not can_min_div_minus_one:
                    flags.add(_FLAG_C_MOD_SAFE)
                    if al >= 0 and bl > 0:
                        flags.add(_FLAG_INT_DIRECT)
                flags.add(_FLAG_NO_OVERFLOW)
                return _int_val(lo, hi), flags
            # bh < 0
            lo, hi = bl + 1, 0
            if not can_min_div_minus_one:
                flags.add(_FLAG_C_MOD_SAFE)
                if ah <= 0 and bh < 0:
                    flags.add(_FLAG_INT_DIRECT)
            flags.add(_FLAG_NO_OVERFLOW)
            return _int_val(lo, hi), flags
        # divisor interval includes zero: may fail at runtime
        return _int_val(*_full()), flags
    # div yields float
    return _float_val(), flags


def _unop_int(op: str, a: Interval) -> tuple[Value, set[str]]:
    al, ah = a
    flags: set[str] = set()
    if op == "neg":
        if al > INT64_MIN:
            flags.add(_FLAG_NO_OVERFLOW)
        return _success_range(-ah, -al), flags
    if op == "abs":
        if al > INT64_MIN:
            flags.add(_FLAG_NO_OVERFLOW)
        if al >= 0:
            return _int_val(al, ah), flags
        if ah <= 0:
            return _success_range(-ah, -al), flags
        return _success_range(0, max(-al, ah)), flags
    return _int_val(*_full()), flags


def _apply_inst(
    inst: Inst,
    fn: CoreFunction,
    state: _State,
    flags_out: Optional[dict[int, set[str]]] = None,
) -> None:
    op = inst.op
    env = state.env
    mem = state.mem

    def mark(flag: str) -> None:
        if flags_out is not None:
            flags_out.setdefault(id(inst), set()).add(flag)

    if op == "const":
        if inst.dst is None:
            return
        t = inst.type or fn.reg_types[inst.dst]
        if t == "int":
            v = int(inst.value)
            env[inst.dst] = _int_val(v, v)
        elif t == "bool":
            v = 1 if bool(inst.value) else 0
            env[inst.dst] = _int_val(v, v)
        else:
            env[inst.dst] = _float_val()
        return
    if op == "copy":
        env[inst.dst] = env[inst.args[0]]
        return
    if op == "binop":
        dst = inst.dst
        assert dst is not None
        dst_t = inst.type or fn.reg_types[dst]
        a = env[inst.args[0]]
        b = env[inst.args[1]]
        if dst_t == "int":
            if _is_int(a) and _is_int(b):
                val, flags = _binop_int(inst.value, (a[1], a[2]), (b[1], b[2]))
            else:
                val, flags = _int_val(*_full()), set()
            env[dst] = val
            for f in flags:
                if f in (_FLAG_NO_OVERFLOW, _FLAG_INT_DIRECT, _FLAG_C_MOD_SAFE):
                    mark(f)
        elif dst_t == "float":
            env[dst] = _float_val()
        elif dst_t == "bool":
            env[dst] = _int_val(0, 1)
        else:
            env[dst] = _top_for_type(dst_t, dst, fn.name)
        return
    if op == "unop":
        dst = inst.dst
        assert dst is not None
        dst_t = inst.type or fn.reg_types[dst]
        a = env[inst.args[0]]
        if inst.value == "not":
            env[dst] = _int_val(0, 1)
        elif dst_t == "int":
            if _is_int(a):
                val, flags = _unop_int(inst.value, (a[1], a[2]))
            else:
                val, flags = _int_val(*_full()), set()
            env[dst] = val
            if _FLAG_NO_OVERFLOW in flags:
                mark(_FLAG_NO_OVERFLOW)
        elif dst_t == "float":
            env[dst] = _float_val()
        else:
            env[dst] = _top_for_type(dst_t, dst, fn.name)
        return
    if op == "cmp":
        dst = inst.dst
        assert dst is not None
        a = env[inst.args[0]]
        b = env[inst.args[1]]
        result = _int_val(0, 1)
        if _is_int(a) and _is_int(b):
            al, ah = a[1], a[2]
            bl, bh = b[1], b[2]
            known: Optional[bool] = None
            if inst.value == "lt":
                if ah < bl:
                    known = True
                elif al >= bh:
                    known = False
            elif inst.value == "le":
                if ah <= bl:
                    known = True
                elif al > bh:
                    known = False
            elif inst.value == "gt":
                if al > bh:
                    known = True
                elif ah <= bl:
                    known = False
            elif inst.value == "ge":
                if al >= bh:
                    known = True
                elif ah < bl:
                    known = False
            elif inst.value == "eq":
                if al == ah == bl == bh:
                    known = True
                elif ah < bl or bh < al:
                    known = False
            elif inst.value == "ne":
                if al == ah == bl == bh:
                    known = False
                elif ah < bl or bh < al:
                    known = True
            if known is True:
                result = _int_val(1, 1)
            elif known is False:
                result = _int_val(0, 0)
        env[dst] = result
        return
    if op == "cast":
        dst = inst.dst
        assert dst is not None
        target = inst.type or fn.reg_types[dst]
        src_t = fn.reg_types[inst.args[0]]
        src = env[inst.args[0]]
        if target == "float":
            env[dst] = _float_val()
        elif target == "bool":
            if _is_int(src) and src[1] == src[2]:
                env[dst] = _int_val(1 if src[1] != 0 else 0, 1 if src[1] != 0 else 0)
            else:
                env[dst] = _int_val(0, 1)
        elif target == "int":
            if src_t == "bool" and _is_int(src):
                env[dst] = _int_val(src[1], src[2])
            else:
                env[dst] = _int_val(*_full())
        else:
            env[dst] = _top_for_type(target, dst, fn.name)
        return
    if op == "abs":
        dst = inst.dst
        assert dst is not None
        a = env[inst.args[0]]
        t = inst.type or fn.reg_types[dst]
        if t == "int" and _is_int(a):
            val, flags = _unop_int("abs", (a[1], a[2]))
            env[dst] = val
            if _FLAG_NO_OVERFLOW in flags:
                mark(_FLAG_NO_OVERFLOW)
        elif t == "float":
            env[dst] = _float_val()
        else:
            env[dst] = _int_val(*_full())
        return
    if op == "len":
        dst = inst.dst
        assert dst is not None
        base = env[inst.args[0]]
        if _is_list(base) and base[2] is not None:
            n = int(base[2])
            env[dst] = _int_val(n, n)
        else:
            env[dst] = _int_val(0, INT64_MAX)
        return
    if op == "index":
        dst = inst.dst
        assert dst is not None
        base = env[inst.args[0]]
        idx = env[inst.args[1]]
        idx_i: Optional[Interval] = (idx[1], idx[2]) if _is_int(idx) else None
        if _is_list(base):
            list_id = base[1]
            length = base[2]
            if idx_i is not None and length is not None:
                if idx_i[0] >= 0 and idx_i[1] < length:
                    mark(_FLAG_SAFE_INDEX)
            base_t = fn.reg_types[inst.args[0]]
            elem = _list_elem_type(base_t)
            if elem == "int":
                interval = mem.get(list_id, _full())
                env[dst] = _int_val(interval[0], interval[1])
            elif elem == "bool":
                env[dst] = _int_val(0, 1)
            else:
                env[dst] = _float_val()
        else:
            env[dst] = _top_for_type(fn.reg_types[dst], dst, fn.name)
        return
    if op == "setindex":
        base = env[inst.args[0]]
        idx = env[inst.args[1]]
        val = env[inst.args[2]]
        idx_i: Optional[Interval] = (idx[1], idx[2]) if _is_int(idx) else None
        if _is_list(base):
            list_id = base[1]
            length = base[2]
            if idx_i is not None and length is not None:
                if idx_i[0] >= 0 and idx_i[1] < length:
                    mark(_FLAG_SAFE_INDEX)
            base_t = fn.reg_types[inst.args[0]]
            elem = _list_elem_type(base_t)
            if elem == "int" and _is_int(val):
                incoming = (val[1], val[2])
                old = mem.get(list_id, _full())
                mem[list_id] = _hull(old, incoming)
            elif elem == "bool":
                old = mem.get(list_id, (0, 1))
                mem[list_id] = (min(old[0], 0), max(old[1], 1))
        return
    if op == "list":
        dst = inst.dst
        assert dst is not None
        ltype = inst.type or fn.reg_types[dst]
        elem = _list_elem_type(ltype)
        list_id: Hashable = ("inst", id(inst))
        n = len(inst.args)
        env[dst] = ("list", list_id, n)
        if n == 0:
            mem[list_id] = _elem_full(elem)
        elif elem == "int":
            lo = INT64_MAX
            hi = INT64_MIN
            for a in inst.args:
                v = env[a]
                if _is_int(v):
                    lo = min(lo, v[1])
                    hi = max(hi, v[2])
                else:
                    lo, hi = INT64_MIN, INT64_MAX
                    break
            if lo > hi:
                lo, hi = INT64_MIN, INT64_MAX
            mem[list_id] = (lo, hi)
        elif elem == "bool":
            mem[list_id] = (0, 1)
        else:
            mem[list_id] = _full()
        return
    if op == "call":
        dst = inst.dst
        if dst is None:
            return
        t = fn.reg_types[dst]
        if t in ("list[int]", "list[float]", "list[bool]"):
            list_id: Hashable = ("call", id(inst))
            env[dst] = ("list", list_id, None)
            if t == "list[int]":
                mem[list_id] = _full()
        else:
            env[dst] = _top_for_type(t, dst, fn.name)
        return
    if op == "variant_tag":
        dst = inst.dst
        assert dst is not None
        env[dst] = _int_val(*_full())
        return
    if op in ("record_new", "field_get", "variant_new", "variant_get", "call"):
        dst = inst.dst
        if dst is None:
            return
        env[dst] = _top_for_type(fn.reg_types[dst], dst, fn.name)
        return
    if op == "extern":
        dst = inst.dst
        if dst is None:
            return
        t = inst.type or fn.reg_types[dst]
        env[dst] = _float_val() if t == "float" else _int_val(*_full())
        return
    if op in ("field_set", "print", "range_check"):
        return
    raise ValueError(f"range analysis does not support IR op {op!r}")


def _resolve_cmp(block: BasicBlock, cond_reg: int) -> tuple[Optional[Inst], bool]:
    """Return (cmp instruction, inverted) for a branch condition register."""
    defs = {ins.dst: ins for ins in block.insts if ins.dst is not None}
    inverted = False
    seen: set[Inst] = set()
    reg = cond_reg
    while True:
        ins = defs.get(reg)
        if ins is None or ins in seen:
            return None, inverted
        seen.add(ins)
        if ins.op == "copy":
            reg = ins.args[0]
            continue
        if ins.op == "unop" and ins.value == "not":
            inverted = not inverted
            reg = ins.args[0]
            continue
        if ins.op == "cmp":
            if inverted:
                inv_map = {"eq": "ne", "ne": "eq", "lt": "ge", "le": "gt", "gt": "le", "ge": "lt"}
                ins = Inst("cmp", dst=ins.dst, args=ins.args, type=ins.type, value=inv_map[ins.value])
            return ins, False
        return None, inverted


def _refine(
    state: _State,
    cmp_inst: Optional[Inst],
    cond_interval: Optional[Interval],
    take_true: bool,
) -> Optional[_State]:
    # Constant branch feasibility.
    if cond_interval is not None:
        lo, hi = cond_interval
        if take_true and hi == 0:
            return None
        if not take_true and lo >= 1:
            return None
    if cmp_inst is None:
        return state.copy()
    env = state.env
    a_reg, b_reg = cmp_inst.args
    a = env.get(a_reg)
    b = env.get(b_reg)
    if a is None or b is None or not _is_int(a) or not _is_int(b):
        return state.copy()
    al, ah = a[1], a[2]
    bl, bh = b[1], b[2]
    op = cmp_inst.value
    if a_reg == b_reg:
        if op in ("lt", "gt", "ne"):
            result_const = not take_true
        else:
            result_const = take_true
        return state.copy() if result_const else None
    if not take_true:
        inv = {"eq": "ne", "ne": "eq", "lt": "ge", "le": "gt", "gt": "le", "ge": "lt"}[op]
        op = inv
    # Apply constraint twice to tighten both sides.
    for _ in range(2):
        if op == "lt":
            ah2 = min(ah, bh - 1)
            bl2 = max(bl, al + 1)
            if ah2 < al or bl2 > bh or al >= bh:
                return None
            al, ah, bl, bh = al, ah2, bl2, bh
        elif op == "le":
            ah2 = min(ah, bh)
            bl2 = max(bl, al)
            if ah2 < al or bl2 > bh or al > bh:
                return None
            al, ah, bl, bh = al, ah2, bl2, bh
        elif op == "gt":
            al2 = max(al, bl + 1)
            bh2 = min(bh, ah - 1)
            if al2 > ah or bh2 < bl or ah <= bl:
                return None
            al, ah, bl, bh = al2, ah, bl, bh2
        elif op == "ge":
            al2 = max(al, bl)
            bh2 = min(bh, ah)
            if al2 > ah or bh2 < bl or ah < bl:
                return None
            al, ah, bl, bh = al2, ah, bl, bh2
        elif op == "eq":
            lo, hi = max(al, bl), min(ah, bh)
            if lo > hi:
                return None
            al, ah, bl, bh = lo, hi, lo, hi
        elif op == "ne":
            if al == ah == bl == bh and al == bl:
                return None
            # No hole in an interval; only detect definitely-true/false cases.
            break
    new = state.copy()
    new.env[a_reg] = _int_val(al, ah)
    new.env[b_reg] = _int_val(bl, bh)
    return new


def _successors(block: BasicBlock) -> list[str]:
    term = block.term
    if term is None:
        return []
    if term.op == "jump" and term.target is not None:
        return [term.target]
    if term.op == "branch":
        return list(term.targets)
    return []


def _dominators(fn: CoreFunction) -> dict[str, set[str]]:
    ids = {b.id for b in fn.blocks}
    preds: dict[str, list[str]] = {b.id: [] for b in fn.blocks}
    for b in fn.blocks:
        for s in _successors(b):
            if s in preds:
                preds[s].append(b.id)
    dom: dict[str, set[str]] = {bid: set(ids) for bid in ids}
    dom[fn.entry] = {fn.entry}
    changed = True
    while changed:
        changed = False
        for b in fn.blocks:
            bid = b.id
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


def _loop_headers(fn: CoreFunction) -> set[str]:
    dom = _dominators(fn)
    headers: set[str] = set()
    for b in fn.blocks:
        for s in _successors(b):
            if s in dom.get(b.id, set()):
                headers.add(s)
    return headers


def _widen_upper(incoming_hi: int, old_hi: int, thresholds: list[int]) -> int:
    if incoming_hi <= old_hi:
        return old_hi
    for t in thresholds:
        if t >= incoming_hi:
            return t
    return INT64_MAX


def _widen_lower(incoming_lo: int, old_lo: int, thresholds: list[int]) -> int:
    if incoming_lo >= old_lo:
        return old_lo
    for t in reversed(thresholds):
        if t <= incoming_lo:
            return t
    return INT64_MIN


def _join_val(
    va: Value,
    vb: Value,
    reg_type: str,
    sa: _State,
    sb: _State,
    widen: bool,
    thresholds: list[int],
) -> tuple[Value, dict[Hashable, Interval]]:
    mem_updates: dict[Hashable, Interval] = {}
    if va[0] != vb[0]:
        return _top_for_type(reg_type, -1, ""), mem_updates
    if va[0] == "int":
        al, ah = va[1], va[2]
        bl, bh = vb[1], vb[2]
        if widen:
            lo = _widen_lower(bl, al, thresholds)
            hi = _widen_upper(bh, ah, thresholds)
        else:
            lo, hi = min(al, bl), max(ah, bh)
        return _int_val(lo, hi), mem_updates
    if va[0] == "float":
        return _float_val(), mem_updates
    if va[0] == "other":
        return ("other", -1), mem_updates
    # list values
    ida, lena = va[1], va[2]
    idb, lenb = vb[1], vb[2]
    if ida == idb:
        length = lena if lena == lenb else None
        return ("list", ida, length), mem_updates
    ia = sa.mem.get(ida, _full())
    ib = sb.mem.get(idb, _full())
    merged_id: Hashable = ("merge", frozenset((ida, idb)))
    hull = _hull(ia, ib)
    mem_updates[merged_id] = hull
    length = lena if lena is not None and lena == lenb else None
    return ("list", merged_id, length), mem_updates


def _join_states(
    old: _State,
    incoming: _State,
    fn: CoreFunction,
    widen: bool,
    thresholds: list[int],
) -> tuple[_State, bool]:
    env: dict[int, Value] = {}
    mem: dict[Hashable, Interval] = {}
    changed = False
    for reg, t in enumerate(fn.reg_types):
        va = old.env.get(reg)
        vb = incoming.env.get(reg)
        if va is None:
            va = _top_for_type(t, reg, fn.name)
        if vb is None:
            vb = _top_for_type(t, reg, fn.name)
        if va == vb:
            env[reg] = va
            continue
        jv, updates = _join_val(va, vb, t, old, incoming, widen, thresholds)
        env[reg] = jv
        mem.update(updates)
        changed = True
    for list_id in set(old.mem) | set(incoming.mem):
        if list_id in mem:
            continue
        if list_id in old.mem and list_id in incoming.mem:
            ia = old.mem[list_id]
            ib = incoming.mem[list_id]
            mem[list_id] = _hull(ia, ib)
        elif list_id in old.mem:
            mem[list_id] = old.mem[list_id]
        else:
            mem[list_id] = incoming.mem[list_id]
    new_state = _State(env, mem)
    changed = new_state.env != old.env or new_state.mem != old.mem
    return new_state, changed


def _thresholds(fn: CoreFunction) -> list[int]:
    """Finite set of integer thresholds used by loop widening."""
    const_vals: dict[int, int] = {}
    for block in fn.blocks:
        for inst in block.insts:
            if inst.op == "const" and inst.dst is not None and inst.type == "int":
                const_vals[inst.dst] = int(inst.value)
    values: set[int] = {0, INT64_MIN, INT64_MAX}
    relevant_ops = {"binop", "unop", "cmp", "abs", "cast", "range_check", "index", "setindex"}
    for block in fn.blocks:
        for inst in block.insts:
            if inst.op in relevant_ops:
                for a in inst.args:
                    if a in const_vals:
                        values.add(const_vals[a])
            if inst.op == "list":
                values.add(len(inst.args))
        if block.term is not None:
            for a in block.term.args:
                if a in const_vals:
                    values.add(const_vals[a])
    return sorted(values)


def _entry_state(fn: CoreFunction) -> _State:
    env: dict[int, Value] = {}
    mem: dict[Hashable, Interval] = {}
    params = set(fn.params)
    for reg, t in enumerate(fn.reg_types):
        env[reg] = _top_for_type(t, reg, fn.name, param=reg in params)
        if reg in params and t in ("list[int]", "list[bool]", "list[float]"):
            val = env[reg]
            assert _is_list(val)
            mem[val[1]] = _elem_full(_list_elem_type(t))
    return _State(env, mem)


def _natural_loop_blocks(fn: CoreFunction, dom: dict[str, set[str]]) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
    blocks = fn.block_map()
    preds: dict[str, list[str]] = {b.id: [] for b in fn.blocks}
    for block in fn.blocks:
        for succ in _successors(block):
            if succ in preds:
                preds[succ].append(block.id)
    loops: dict[str, set[str]] = {}
    for block in fn.blocks:
        for succ in _successors(block):
            if succ not in blocks or succ not in dom.get(block.id, set()):
                continue
            body = loops.setdefault(succ, {succ})
            body.add(succ)
            body.add(block.id)
            work = [block.id]
            while work:
                node = work.pop()
                if node == succ:
                    continue
                for pred in preds.get(node, []):
                    if pred not in body:
                        body.add(pred)
                        work.append(pred)
    return loops, preds


def _loop_tree(
    loops: dict[str, set[str]],
) -> tuple[dict[str, Optional[str]], dict[str, list[str]], set[str]]:
    headers = list(loops)
    invalid: set[str] = set()
    for h in headers:
        for other in headers:
            if other == h:
                continue
            if loops[h] & loops[other]:
                if not (loops[h] <= loops[other] or loops[other] <= loops[h]):
                    invalid.add(h)
                    invalid.add(other)
    parent: dict[str, Optional[str]] = {}
    children: dict[str, list[str]] = {h: [] for h in headers}
    for h in headers:
        candidates = [o for o in headers if o != h and h in loops[o] and loops[h] <= loops[o]]
        if candidates:
            p = min(candidates, key=lambda o: len(loops[o]))
            parent[h] = p
            children[p].append(h)
        else:
            parent[h] = None
    return parent, children, invalid


def _direct_blocks(
    header: str, loops: dict[str, set[str]], children: dict[str, list[str]]
) -> set[str]:
    nested: set[str] = set()
    for child in children.get(header, []):
        nested |= loops[child]
    return loops[header] - nested


def _has_cycle_in_blocks(blocks: dict[str, BasicBlock], bids: set[str], ignore_target: Optional[str] = None) -> bool:
    state: dict[str, int] = {}

    def visit(bid: str) -> bool:
        state[bid] = 1
        for succ in _successors(blocks[bid]):
            if succ not in bids or succ == ignore_target:
                continue
            st = state.get(succ, 0)
            if st == 1:
                return True
            if st == 0 and visit(succ):
                return True
        state[bid] = 2
        return False

    for bid in bids:
        if state.get(bid, 0) == 0 and visit(bid):
            return True
    return False


def _const_int_reg(reg: int, defs_all: dict[int, list[Inst]]) -> Optional[int]:
    defs = defs_all.get(reg, [])
    if len(defs) != 1:
        return None
    d = defs[0]
    if d.op != "const" or d.type != "int":
        return None
    try:
        return int(d.value)
    except (TypeError, ValueError):
        return None


def _trip_bounds(
    fn: CoreFunction,
    blocks: dict[str, BasicBlock],
    loops: dict[str, set[str]],
    states_in: dict[str, Optional[_State]],
    defs_all: dict[int, list[Inst]],
) -> dict[str, int]:
    """Conservative iteration-count upper bounds for counted loops.

    A loop is counted only when it has a single latch which updates one integer
    induction variable by a non-zero constant step and is the only write to
    that register inside the loop.  The widened header interval already bounds
    every reachable header value, so width/|step|+1 is a sound iteration bound.
    """

    bounds: dict[str, int] = {}
    for header, body in loops.items():
        latches = [bid for bid in body if header in _successors(blocks[bid])]
        if len(latches) != 1:
            continue
        latch = blocks[latches[0]]
        header_state = states_in.get(header)
        if header_state is None:
            continue
        for ins in latch.insts:
            if ins.op != "copy" or ins.dst is None or len(ins.args) != 1:
                continue
            iv = ins.dst
            src_defs = defs_all.get(ins.args[0], [])
            if len(src_defs) != 1:
                continue
            src = src_defs[0]
            if src.op != "binop" or src.value not in ("add", "sub") or len(src.args) != 2:
                continue
            if src.value == "add":
                if src.args[0] == iv:
                    other = src.args[1]
                elif src.args[1] == iv:
                    other = src.args[0]
                else:
                    continue
                step = _const_int_reg(other, defs_all)
            else:
                if src.args[0] != iv:
                    continue
                c = _const_int_reg(src.args[1], defs_all)
                step = None if c is None else -c
            if step is None or step == 0:
                continue
            write_sites = [
                inst
                for bid in body
                for inst in blocks[bid].insts
                if inst.dst == iv
            ]
            if len(write_sites) != 1 or write_sites[0] is not ins:
                continue
            val = header_state.env.get(iv)
            if val is None or not _is_int(val):
                continue
            lo, hi = val[1], val[2]
            if hi < lo:
                continue
            bounds[header] = (hi - lo) // abs(step) + 1
            break
    return bounds


def _annotate_bounded_accumulator_overflows(
    fn: CoreFunction,
    blocks: dict[str, BasicBlock],
    dom: dict[str, set[str]],
    states_in: dict[str, Optional[_State]],
    flags: dict[int, set[str]],
) -> None:
    """Prove simple bounded loop accumulators cannot overflow.

    Soundness: for a counted loop with iteration bound ``N``, every write to an
    accumulator ``A`` in one iteration adds/subtracts a bounded value whose
    absolute magnitude sum is ``D`` (including nested counted loops multiplied
    by their own bounds).  If ``A``'s entry interval plus ``N*D`` stays inside
    int64, every intermediate value also stays inside int64, so the checked add
    can be lowered to plain C arithmetic.  Uncounted loops, unexpected writes,
    cycles among direct blocks or non-constant/unbounded deltas are simply left
    unannotated.
    """

    loops, preds = _natural_loop_blocks(fn, dom)
    if not loops:
        return
    parent, children, invalid = _loop_tree(loops)
    defs_all: dict[int, list[Inst]] = {}
    block_of_inst: dict[int, str] = {}
    for block in fn.blocks:
        for inst in block.insts:
            if inst.dst is not None:
                defs_all.setdefault(inst.dst, []).append(inst)
            block_of_inst[id(inst)] = block.id
    trip = _trip_bounds(fn, blocks, loops, states_in, defs_all)

    def state_before(inst: Inst, bid: str) -> Optional[_State]:
        entry = states_in.get(bid)
        if entry is None:
            return None
        st = entry.copy()
        for candidate in blocks[bid].insts:
            if candidate is inst:
                return st
            _apply_inst(candidate, fn, st)
        return None

    cycle_cache: dict[str, bool] = {}

    def direct_has_cycle(header: str) -> bool:
        if header not in cycle_cache:
            cycle_cache[header] = _has_cycle_in_blocks(blocks, _direct_blocks(header, loops, children), ignore_target=header)
        return cycle_cache[header]

    def classify_direct(header: str, acc: int) -> Optional[tuple[int, list[Inst]]]:
        direct = _direct_blocks(header, loops, children)
        if direct_has_cycle(header):
            return None
        total_abs = 0
        updates: list[Inst] = []
        for bid in direct:
            for ins in blocks[bid].insts:
                if ins.dst != acc:
                    continue
                if ins.op != "copy" or len(ins.args) != 1:
                    return None
                src_defs = defs_all.get(ins.args[0], [])
                if len(src_defs) != 1:
                    return None
                binop = src_defs[0]
                if binop.op != "binop" or binop.value not in ("add", "sub") or len(binop.args) != 2:
                    return None
                if binop.value == "add":
                    if acc not in binop.args:
                        return None
                    other = binop.args[1] if binop.args[0] == acc else binop.args[0]
                else:
                    if binop.args[0] != acc:
                        return None
                    other = binop.args[1]
                bid_b = block_of_inst.get(id(binop))
                if bid_b is None:
                    return None
                st = state_before(binop, bid_b)
                if st is None:
                    return None
                val = st.env.get(other)
                if val is None or not _is_int(val):
                    return None
                dlo, dhi = val[1], val[2]
                if binop.value == "sub":
                    dlo, dhi = -dhi, -dlo
                total_abs += max(abs(dlo), abs(dhi))
                updates.append(binop)
        return total_abs, updates

    def loop_summary(header: str, acc: int, memo: dict[tuple[str, int], Optional[tuple[int, list[Inst]]]]) -> Optional[tuple[int, list[Inst]]]:
        key = (header, acc)
        if key in memo:
            return memo[key]
        body = loops[header]
        has_write = any(inst.dst == acc for bid in body for inst in blocks[bid].insts)
        if not has_write:
            memo[key] = (0, [])
            return memo[key]
        if header in invalid:
            memo[key] = None
            return None
        outside_preds = [p for p in preds.get(header, []) if p not in body]
        if len(outside_preds) != 1:
            memo[key] = None
            return None
        nb = trip.get(header)
        if nb is None:
            memo[key] = None
            return None
        direct_res = classify_direct(header, acc)
        if direct_res is None:
            memo[key] = None
            return None
        direct_abs, direct_updates = direct_res
        per_iter_abs = direct_abs
        updates = list(direct_updates)
        for child in children.get(header, []):
            child_res = loop_summary(child, acc, memo)
            if child_res is None:
                memo[key] = None
                return None
            child_total_abs, child_updates = child_res
            per_iter_abs += child_total_abs
            updates.extend(child_updates)
        memo[key] = (nb * per_iter_abs, updates)
        return memo[key]

    memo: dict[tuple[str, int], Optional[tuple[int, list[Inst]]]] = {}
    for header in loops:
        if parent.get(header) is not None or header in invalid:
            continue
        body = loops[header]
        outside_preds = [
            p for p in preds.get(header, []) if p not in body and states_in.get(p) is not None
        ]
        if not outside_preds:
            continue
        candidates: set[int] = set()
        for bid in body:
            for inst in blocks[bid].insts:
                if inst.dst is not None:
                    candidates.add(inst.dst)
        for acc in sorted(candidates):
            summary = loop_summary(header, acc, memo)
            if summary is None:
                continue
            total_abs, updates = summary
            if not updates:
                continue
            init_lo: Optional[int] = None
            init_hi: Optional[int] = None
            ok = True
            for p in outside_preds:
                st = states_in[p]
                assert st is not None
                end = st.copy()
                for inst in blocks[p].insts:
                    _apply_inst(inst, fn, end)
                val = end.env.get(acc)
                if val is None or not _is_int(val):
                    ok = False
                    break
                lo, hi = val[1], val[2]
                init_lo = lo if init_lo is None else min(init_lo, lo)
                init_hi = hi if init_hi is None else max(init_hi, hi)
            if not ok or init_lo is None or init_hi is None:
                continue
            if init_lo - total_abs < INT64_MIN or init_hi + total_abs > INT64_MAX:
                continue
            for update in updates:
                flags.setdefault(id(update), set()).add(_FLAG_NO_OVERFLOW)


def _analyze_function(fn: CoreFunction) -> dict[int, set[str]]:
    blocks = fn.block_map()
    dom = _dominators(fn)
    headers = {s for b in fn.blocks for s in _successors(b) if s in dom.get(b.id, set())}
    entry_state = _entry_state(fn)
    thresholds = _thresholds(fn)
    states_in: dict[str, Optional[_State]] = {b.id: None for b in fn.blocks}
    states_in[fn.entry] = entry_state

    # Worklist fixpoint.
    work = [fn.entry]
    total = 0
    while work and total < 5000:
        total += 1
        bid = work.pop(0)
        state = states_in.get(bid)
        if state is None:
            continue
        block = blocks[bid]
        st = state.copy()
        for inst in block.insts:
            # If an op can fail, successful executions continue with the
            # transferred abstract state; failures terminate the program.
            _apply_inst(inst, fn, st)
        term = block.term
        if term is None:
            continue
        if term.op == "jump" and term.target is not None:
            succs = [(term.target, st)]
        elif term.op == "branch":
            cond_reg = term.args[0]
            cond_val = st.env.get(cond_reg)
            cond_interval: Optional[Interval] = None
            if cond_val is not None and _is_int(cond_val):
                cond_interval = (cond_val[1], cond_val[2])
            cmp_inst, _ = _resolve_cmp(block, cond_reg)
            succs = []
            for i, target in enumerate(term.targets):
                take_true = i == 0
                refined = _refine(st, cmp_inst, cond_interval, take_true)
                if refined is not None:
                    succs.append((target, refined))
        else:
            succs = []
        for target, edge_state in succs:
            if target not in blocks:
                continue
            old = states_in[target]
            if old is None:
                states_in[target] = edge_state.copy()
                work.append(target)
                continue
            widen = target in headers and target in dom.get(bid, set())
            joined, changed = _join_states(old, edge_state, fn, widen, thresholds)
            if changed:
                states_in[target] = joined
                if target not in work:
                    work.append(target)

    if work and total >= 5000:
        # Analysis did not converge: emit no optimization flags.
        return {}

    flags: dict[int, set[str]] = {}
    for block in fn.blocks:
        state = states_in.get(block.id)
        if state is None:
            continue
        st = state.copy()
        for inst in block.insts:
            _apply_inst(inst, fn, st, flags)

    _annotate_bounded_accumulator_overflows(fn, blocks, dom, states_in, flags)

    # Special case: ``x % k`` used only in an ``== 0`` / ``!= 0`` test can use
    # C's truncating remainder even when the dividend may be negative, because
    # zero-ness is invariant between Python floor-mod and C remainder.
    defs_count: dict[int, int] = {}
    defs: dict[int, Inst] = {}
    for block in fn.blocks:
        for inst in block.insts:
            if inst.dst is not None:
                defs_count[inst.dst] = defs_count.get(inst.dst, 0) + 1
                defs[inst.dst] = inst
    zero_regs: set[int] = set()
    for reg, cnt in defs_count.items():
        if cnt == 1:
            d = defs[reg]
            if d.op == "const" and d.type == "int" and int(d.value) == 0:
                zero_regs.add(reg)
    uses: dict[int, list[tuple[str, Optional[Inst], tuple[int, ...]]]] = {}
    for block in fn.blocks:
        for inst in block.insts:
            for a in inst.args:
                uses.setdefault(a, []).append(("inst", inst, inst.args))
        if block.term is not None:
            for a in block.term.args:
                uses.setdefault(a, []).append(("term", None, block.term.args))
    for block in fn.blocks:
        for inst in block.insts:
            if inst.op != "binop" or inst.value != "mod" or inst.dst is None:
                continue
            fs = flags.get(id(inst))
            if not fs or _FLAG_C_MOD_SAFE not in fs:
                continue
            if _FLAG_INT_DIRECT in fs:
                continue
            uses_of_result = uses.get(inst.dst, [])
            if not uses_of_result:
                continue
            ok = True
            for kind, user, args in uses_of_result:
                if kind != "inst" or user is None:
                    ok = False
                    break
                if user.op != "cmp" or user.value not in ("eq", "ne"):
                    ok = False
                    break
                other = None
                if len(args) == 2 and args[0] == inst.dst:
                    other = args[1]
                elif len(args) == 2 and args[1] == inst.dst:
                    other = args[0]
                if other is None or other not in zero_regs:
                    ok = False
                    break
            if ok:
                fs.add(_FLAG_INT_DIRECT)
    return flags


def analyze_safety(module: CoreModule) -> dict[int, set[str]]:
    """Analyze every function and return per-instruction safety flags keyed by id(inst)."""

    flags: dict[int, set[str]] = {}
    for fn in module.functions.values():
        for inst_id, fs in _analyze_function(fn).items():
            if fs:
                flags.setdefault(inst_id, set()).update(fs)
    return flags
