"""Reference interpreter for Core-1 typed CFG IR."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional, Union

from .ir import CoreFunction, CoreModule, Inst

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1

RUNTIME_ERROR_CODES = (
    "core.runtime.overflow",
    "core.runtime.div_zero",
    "core.runtime.index_oob",
    "core.runtime.range_step_zero",
    "core.runtime.invalid_cast",
    "core.runtime.step_limit",
    "core.runtime.readonly_write",
    "core.runtime.invalid_tag",
    "core.runtime.input_error",
)


class CoreRuntimeError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


@dataclass
class InterpResult:
    value: Any
    output: list[str]


class _ListVal:
    __slots__ = ("items", "elem", "readonly")

    def __init__(self, items: list[Any], elem: str, readonly: bool = False):
        self.items = items
        self.elem = elem
        self.readonly = readonly


@dataclass
class _RecordVal:
    type_name: str
    fields: dict[str, Any]


@dataclass
class _VariantVal:
    type_str: str
    variant: str
    tag: int
    fields: list[Any]


def _copy_value(value: Any) -> Any:
    if isinstance(value, _RecordVal):
        return _RecordVal(value.type_name, {k: _copy_value(v) for k, v in value.fields.items()})
    if isinstance(value, _VariantVal):
        return _VariantVal(value.type_str, value.variant, value.tag, [_copy_value(v) for v in value.fields])
    return value


def _variant_names(module: CoreModule, type_str: str) -> list[str]:
    if type_str.startswith("enum:"):
        ename = type_str[len("enum:") :]
        decl = module.enums.get(ename)
        if decl is None:
            raise RuntimeError(f"interp: unknown enum {ename}")
        return [v.name for v in decl.variants]
    if type_str.startswith("Result["):
        return ["Ok", "Err"]
    if type_str.startswith("Option["):
        return ["Some", "Nothing"]
    raise RuntimeError(f"interp: not a variant type {type_str}")


Scalar = Union[int, float, bool]


def _overflow(msg: str) -> CoreRuntimeError:
    return CoreRuntimeError("core.runtime.overflow", msg)


def _div_zero(msg: str = "除数为零") -> CoreRuntimeError:
    return CoreRuntimeError("core.runtime.div_zero", msg)


def _checked_add(a: int, b: int) -> int:
    r = a + b
    if r < INT64_MIN or r > INT64_MAX:
        raise _overflow("int64 加法溢出")
    return r


def _checked_sub(a: int, b: int) -> int:
    r = a - b
    if r < INT64_MIN or r > INT64_MAX:
        raise _overflow("int64 减法溢出")
    return r


def _checked_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    r = a * b
    if r < INT64_MIN or r > INT64_MAX:
        raise _overflow("int64 乘法溢出")
    return r


def _checked_floor_div(a: int, b: int) -> int:
    if b == 0:
        raise _div_zero("整数整除除数为零")
    if a == INT64_MIN and b == -1:
        raise _overflow("INT64_MIN // -1 溢出")
    return a // b


def _checked_mod(a: int, b: int) -> int:
    if b == 0:
        raise _div_zero("整数取模除数为零")
    if a == INT64_MIN and b == -1:
        return 0
    return a % b


def _checked_neg(a: int) -> int:
    if a == INT64_MIN:
        raise _overflow("INT64_MIN 取负溢出")
    return -a


def _checked_abs(a: int) -> int:
    if a == INT64_MIN:
        raise _overflow("INT64_MIN 绝对值溢出")
    return abs(a)


def _float_result(value: float) -> float:
    return float(value)


def _cast_value(value: Any, src_type: str, target: str) -> Any:
    if src_type == target:
        return value
    if target == "float":
        if src_type in ("int", "bool"):
            return float(value)
    elif target == "int":
        if src_type == "bool":
            return 1 if value else 0
        if src_type == "float":
            if not math.isfinite(value):
                raise CoreRuntimeError("core.runtime.invalid_cast", "非有限 float 不能转换为 int")
            if value < -9223372036854775808.0 or value >= 9223372036854775808.0:
                raise CoreRuntimeError("core.runtime.invalid_cast", "float 超出 int64 范围，不能转换为 int")
            r = int(value)
            if r < INT64_MIN or r > INT64_MAX:
                raise CoreRuntimeError("core.runtime.invalid_cast", "float 超出 int64 范围，不能转换为 int")
            return r
    elif target == "bool":
        if src_type in ("int", "float"):
            return bool(value)
    raise CoreRuntimeError("core.runtime.invalid_cast", f"不支持的转换 {src_type} -> {target}")


def _to_str(value: Any) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return str(value)


def _normalize_index(base: _ListVal, idx: int) -> int:
    n = len(base.items)
    pos = idx + n if idx < 0 else idx
    if pos < 0 or pos >= n:
        raise CoreRuntimeError("core.runtime.index_oob", f"下标越界：{idx}（长度 {n}）")
    return pos


def _eval_binop(op: str, a: Any, b: Any, a_type: str, b_type: str, result_type: str) -> Any:
    if result_type == "int":
        assert isinstance(a, int) and isinstance(b, int)
        if op == "add":
            return _checked_add(a, b)
        if op == "sub":
            return _checked_sub(a, b)
        if op == "mul":
            return _checked_mul(a, b)
        if op == "floordiv":
            return _checked_floor_div(a, b)
        if op == "mod":
            return _checked_mod(a, b)
        raise RuntimeError(f"interp: invalid int binop {op}")
    # float result
    if op == "div" and a_type == "int" and b_type == "int":
        if b == 0:
            raise _div_zero("整数真除除数为零")
        try:
            return _float_result(a / b)
        except OverflowError:
            return math.copysign(float("inf"), a) if (a > 0) == (b > 0) else float("-inf")
    fa = float(a) if a_type in ("int", "bool") else float(a)
    fb = float(b) if b_type in ("int", "bool") else float(b)
    if op == "div":
        if fb == 0.0:
            raise _div_zero("浮点除法除数为零")
        return _float_result(fa / fb)
    if op == "floordiv":
        if fb == 0.0:
            raise _div_zero("浮点整除除数为零")
        return _float_result(fa // fb)
    if op == "mod":
        if fb == 0.0:
            raise _div_zero("浮点取模除数为零")
        return _float_result(fa % fb)
    if op == "add":
        return _float_result(fa + fb)
    if op == "sub":
        return _float_result(fa - fb)
    if op == "mul":
        return _float_result(fa * fb)
    raise RuntimeError(f"interp: invalid float binop {op}")


def _compare(op: str, a: Any, b: Any) -> bool:
    if op == "eq":
        return a == b
    if op == "ne":
        return a != b
    if op == "lt":
        return a < b
    if op == "le":
        return a <= b
    if op == "gt":
        return a > b
    if op == "ge":
        return a >= b
    raise RuntimeError(f"interp: invalid compare op {op}")


def _is_composite_type(type_str: str) -> bool:
    return type_str.startswith(("record:", "enum:", "Result[", "Option["))


def _adapt_param(value: Any, type_str: str) -> Any:
    if type_str.startswith("list["):
        elem = type_str[5:-1]
        if isinstance(value, _ListVal):
            return _ListVal(list(value.items) if value.readonly else value.items, elem, readonly=True)
        if isinstance(value, (list, tuple)):
            return _ListVal(list(value), elem, readonly=True)
        raise CoreRuntimeError("core.runtime.invalid_cast", f"参数期望 {type_str}")
    if _is_composite_type(type_str):
        return _copy_value(value)
    return value


class _Interpreter:
    def __init__(self, module: CoreModule, step_limit: int, stdin_text: str = ""):
        self.module = module
        self.step_limit = int(step_limit)
        self.steps = 0
        self.output: list[str] = []
        self.stdin_lines = stdin_text.splitlines()
        self.stdin_pos = 0

    def _tick(self) -> None:
        self.steps += 1
        if self.steps > self.step_limit:
            raise CoreRuntimeError("core.runtime.step_limit", f"超过步数上限 {self.step_limit}")

    def call(self, name: str, args: tuple[Any, ...]) -> Any:
        try:
            return self._exec_function(name, args)
        except RecursionError:
            raise CoreRuntimeError("core.runtime.step_limit", "递归过深/超过步数上限") from None

    def _exec_function(self, name: str, args: tuple[Any, ...]) -> Any:
        fn: Optional[CoreFunction] = self.module.functions.get(name)
        if fn is None:
            raise RuntimeError(f"interp: unknown function {name}")
        if len(args) != len(fn.params):
            raise RuntimeError(f"interp: arity mismatch for {name}")
        regs: list[Any] = [None] * len(fn.reg_types)
        for preg, value in zip(fn.params, args):
            regs[preg] = _adapt_param(value, fn.reg_types[preg])
        blocks = {b.id: b for b in fn.blocks}
        bid = fn.entry
        while True:
            block = blocks[bid]
            for inst in block.insts:
                self._tick()
                self._exec_inst(inst, regs, fn)
            term = block.term
            if term is None:
                raise RuntimeError(f"interp: block {bid} missing terminator")
            if term.op == "jump":
                assert term.target is not None
                bid = term.target
            elif term.op == "branch":
                cond = regs[term.args[0]]
                bid = term.targets[0] if cond else term.targets[1]
            elif term.op == "return":
                return _copy_value(regs[term.args[0]])
            elif term.op == "fail":
                code = term.target or "core.runtime.invalid_tag"
                raise CoreRuntimeError(code, f"Core-1 运行时错误：{code}")
            else:
                raise RuntimeError(f"interp: unknown terminator {term.op}")

    def _exec_inst(self, inst: Inst, regs: list[Any], fn: CoreFunction) -> None:
        op = inst.op
        if op == "const":
            regs[inst.dst] = inst.value
            return
        if op == "copy":
            val = regs[inst.args[0]]
            dst_type = inst.type or fn.reg_types[inst.dst]
            regs[inst.dst] = _copy_value(val) if _is_composite_type(dst_type) else val
            return
        if op == "binop":
            a = regs[inst.args[0]]
            b = regs[inst.args[1]]
            a_type = fn.reg_types[inst.args[0]]
            b_type = fn.reg_types[inst.args[1]]
            regs[inst.dst] = _eval_binop(inst.value, a, b, a_type, b_type, inst.type or "int")
            return
        if op == "unop":
            a = regs[inst.args[0]]
            if inst.value == "not":
                regs[inst.dst] = not bool(a)
            elif inst.value == "neg":
                if inst.type == "int":
                    regs[inst.dst] = _checked_neg(a)
                else:
                    regs[inst.dst] = -float(a)
            elif inst.value == "pos":
                if inst.type == "int":
                    regs[inst.dst] = a
                else:
                    regs[inst.dst] = +float(a)
            else:
                raise RuntimeError(f"interp: unknown unop {inst.value}")
            return
        if op == "cmp":
            regs[inst.dst] = _compare(inst.value, regs[inst.args[0]], regs[inst.args[1]])
            return
        if op == "cast":
            src = regs[inst.args[0]]
            src_type = fn.reg_types[inst.args[0]]
            regs[inst.dst] = _cast_value(src, src_type, inst.type or src_type)
            return
        if op == "abs":
            a = regs[inst.args[0]]
            if inst.type == "int":
                regs[inst.dst] = _checked_abs(a)
            else:
                regs[inst.dst] = abs(float(a))
            return
        if op == "len":
            base = regs[inst.args[0]]
            if not isinstance(base, _ListVal):
                raise RuntimeError(f"interp: len on non-list")
            regs[inst.dst] = len(base.items)
            return
        if op == "index":
            base = regs[inst.args[0]]
            idx = regs[inst.args[1]]
            if not isinstance(base, _ListVal):
                raise RuntimeError(f"interp: index on non-list")
            regs[inst.dst] = base.items[_normalize_index(base, idx)]
            return
        if op == "setindex":
            base = regs[inst.args[0]]
            idx = regs[inst.args[1]]
            val = regs[inst.args[2]]
            if not isinstance(base, _ListVal):
                raise RuntimeError(f"interp: setindex on non-list")
            if base.readonly:
                raise CoreRuntimeError("core.runtime.readonly_write", "只读数组不可写入")
            base.items[_normalize_index(base, idx)] = val
            return
        if op == "list":
            elem = (inst.type or "list[int]")[5:-1]
            regs[inst.dst] = _ListVal([regs[a] for a in inst.args], elem=elem, readonly=False)
            return
        if op == "range_check":
            if regs[inst.args[0]] == 0:
                raise CoreRuntimeError("core.runtime.range_step_zero", "range 步长不能为 0")
            return
        if op == "print":
            self.output.append(_to_str(regs[inst.args[0]]))
            return
        if op == "call":
            callee = inst.value
            callee_fn = self.module.functions[callee]
            raw_args = [regs[a] for a in inst.args]
            adapted = tuple(_adapt_param(v, callee_fn.reg_types[p]) for v, p in zip(raw_args, callee_fn.params))
            regs[inst.dst] = _copy_value(self._exec_function(callee, adapted))
            return
        if op == "record_new":
            name = str(inst.value)
            decl = self.module.records[name]
            vals = {}
            for field, arg in zip(decl.fields, inst.args):
                vals[field.name] = _copy_value(regs[arg])
            regs[inst.dst] = _RecordVal(name, vals)
            return
        if op == "field_get":
            base = regs[inst.args[0]]
            if not isinstance(base, _RecordVal):
                raise RuntimeError("interp: field_get on non-record")
            regs[inst.dst] = _copy_value(base.fields[inst.value])
            return
        if op == "field_set":
            base = regs[inst.args[0]]
            if not isinstance(base, _RecordVal):
                raise RuntimeError("interp: field_set on non-record")
            base.fields[inst.value] = _copy_value(regs[inst.args[1]])
            return
        if op == "variant_new":
            type_str = inst.type or fn.reg_types[inst.dst]
            vname = str(inst.value)
            names = _variant_names(self.module, type_str)
            if vname not in names:
                raise CoreRuntimeError("core.runtime.invalid_tag", f"未知标签 {vname!r}（{type_str}）")
            tag = names.index(vname)
            payload = [_copy_value(regs[a]) for a in inst.args]
            regs[inst.dst] = _VariantVal(type_str, vname, tag, payload)
            return
        if op == "variant_tag":
            base = regs[inst.args[0]]
            if not isinstance(base, _VariantVal):
                raise RuntimeError("interp: variant_tag on non-variant")
            type_str = fn.reg_types[inst.args[0]]
            names = _variant_names(self.module, type_str)
            if base.variant not in names or base.tag < 0 or base.tag >= len(names):
                raise CoreRuntimeError("core.runtime.invalid_tag", f"未知标签 {base.variant!r}（{type_str}）")
            regs[inst.dst] = base.tag
            return
        if op == "variant_get":
            base = regs[inst.args[0]]
            if not isinstance(base, _VariantVal):
                raise RuntimeError("interp: variant_get on non-variant")
            vname, idx_s = str(inst.value).split(":", 1)
            idx = int(idx_s)
            if base.variant != vname or idx < 0 or idx >= len(base.fields):
                raise CoreRuntimeError("core.runtime.invalid_tag", f"未知标签/字段 {inst.value!r}")
            regs[inst.dst] = _copy_value(base.fields[idx])
            return
        if op == "extern":
            name = str(inst.value)
            if name in ("print_int", "print_float", "print_bool"):
                self.output.append(_to_str(regs[inst.args[0]]))
                return
            if name in ("input_int_array", "input_float_array"):
                n = regs[inst.args[0]]
                if not isinstance(n, int) or n < 0:
                    raise CoreRuntimeError("core.runtime.input_error", f"数组长度非法：{n!r}")
                if self.stdin_pos >= len(self.stdin_lines):
                    raise CoreRuntimeError("core.runtime.input_error", "读取输入失败：EOF")
                line = self.stdin_lines[self.stdin_pos]
                self.stdin_pos += 1
                tokens = line.split()
                if len(tokens) != n:
                    raise CoreRuntimeError("core.runtime.input_error", f"数组元素数量不符：期望 {n}，实际 {len(tokens)}")
                items: list[Any] = []
                for tok in tokens:
                    if name == "input_int_array":
                        body = tok[1:] if tok[:1] in "+-" else tok
                        if not body.isdigit():
                            raise CoreRuntimeError("core.runtime.input_error", f"读取整数失败：{tok!r}")
                        try:
                            v = int(tok)
                        except ValueError:
                            raise CoreRuntimeError("core.runtime.input_error", f"读取整数失败：{tok!r}") from None
                        if v < INT64_MIN or v > INT64_MAX:
                            raise CoreRuntimeError("core.runtime.input_error", f"读取整数超出 int64 范围：{tok!r}")
                        items.append(v)
                    else:
                        if "_" in tok:
                            raise CoreRuntimeError("core.runtime.input_error", f"读取浮点数失败：{tok!r}")
                        try:
                            items.append(_float_result(float(tok)))
                        except ValueError:
                            raise CoreRuntimeError("core.runtime.input_error", f"读取浮点数失败：{tok!r}") from None
                regs[inst.dst] = _ListVal(items, "int" if name == "input_int_array" else "float", readonly=False)
                return
            if name in ("print_int_array", "print_float_array"):
                base = regs[inst.args[0]]
                if not isinstance(base, _ListVal):
                    raise RuntimeError("interp: array print on non-list")
                self.output.append(" ".join(_to_str(x) for x in base.items))
                return
            if name in ("input_int", "input_float"):
                if self.stdin_pos >= len(self.stdin_lines):
                    raise CoreRuntimeError("core.runtime.input_error", "读取输入失败：EOF")
                raw = self.stdin_lines[self.stdin_pos].strip()
                self.stdin_pos += 1
                if name == "input_int":
                    if not raw:
                        raise CoreRuntimeError("core.runtime.input_error", "读取整数失败：空输入")
                    body = raw[1:] if raw[0] in "+-" else raw
                    if not body.isdigit():
                        raise CoreRuntimeError("core.runtime.input_error", f"读取整数失败：{raw!r}")
                    try:
                        v = int(raw)
                    except ValueError:
                        raise CoreRuntimeError("core.runtime.input_error", f"读取整数失败：{raw!r}") from None
                    if v < INT64_MIN or v > INT64_MAX:
                        raise CoreRuntimeError("core.runtime.input_error", f"读取整数超出 int64 范围：{raw!r}")
                    regs[inst.dst] = v
                    return
                if not raw or "_" in raw:
                    raise CoreRuntimeError("core.runtime.input_error", f"读取浮点数失败：{raw!r}")
                try:
                    regs[inst.dst] = _float_result(float(raw))
                except ValueError:
                    raise CoreRuntimeError("core.runtime.input_error", f"读取浮点数失败：{raw!r}") from None
                return
            raise RuntimeError(f"interp: unknown extern {name}")
        raise RuntimeError(f"interp: unknown inst {op}")


def interpret(
    module: CoreModule,
    entry: str = "main",
    args: tuple[Any, ...] = (),
    step_limit: int = 1_000_000,
    stdin_text: str = "",
) -> InterpResult:
    """Execute Core-1 IR with Python-reference semantics and deterministic errors."""

    interp = _Interpreter(module, step_limit, stdin_text)
    value = interp.call(entry, tuple(args))
    return InterpResult(value=value, output=interp.output)
