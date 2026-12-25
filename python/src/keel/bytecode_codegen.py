"""M6-S3: typed bytecode IR -> native kernel (C + CPython C-API).

Generated shared library ABI (`keel-bc-v1`):

    const char* keel_bc_abi(void);        // "keel-bc-v1"
    int keel_bc_call(int64_t nargs,
                     PyObject* a0, PyObject* a1, PyObject* a2, PyObject* a3,
                     int64_t* out_tag, double* out_f, int64_t* out_i);
        returns 0 on success (out_tag: 0 float, 1 int, 2 bool)
        returns non-zero to request a safe fallback to the original Python
        function (argument type mismatch, element type mismatch, int64
        overflow, division/pow domain error, unsupported runtime case).

Locals are unboxed C scalars (double / int64_t); lists and tuples are read
in place via CPython's C-API macros while the GIL is held (ctypes.PyDLL).
"""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Any, Mapping

ABI = "keel-bc-v1"
ABI_V2 = "keel-bc-v2"
MAX_ARGS = 4
MAX_OUT = 4


class BCCompileError(RuntimeError):
    """Raised when IR cannot be lowered/compiled into a native kernel."""


_PRELUDE = r"""#include <stdint.h>
#include <math.h>
#include <Python.h>

typedef struct {
    PyObject* seq;
    Py_ssize_t len;
    Py_ssize_t idx;
    int is_tuple;
} KeelIter;

typedef struct {
    int64_t cur;
    int64_t stop;
} KeelRange;

static void keel_iter_init(KeelIter* it, PyObject* seq, int is_tuple) {
    it->seq = seq;
    it->is_tuple = is_tuple;
    it->idx = 0;
    it->len = is_tuple ? PyTuple_GET_SIZE(seq) : PyList_GET_SIZE(seq);
}

static int keel_iter_next_f(KeelIter* it, double* out) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    it->idx++;
    if (!PyFloat_CheckExact(item)) return -1;
    *out = PyFloat_AS_DOUBLE(item);
    return 1;
}

static int keel_iter_next_i(KeelIter* it, int64_t* out) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    it->idx++;
    if (!PyLong_CheckExact(item)) return -1;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(item, &overflow);
    if (overflow || (value == -1 && PyErr_Occurred())) {
        PyErr_Clear();
        return -1;
    }
    *out = (int64_t)value;
    return 1;
}

static int keel_iter_next_b(KeelIter* it, int64_t* out) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    it->idx++;
    if (!PyBool_Check(item)) return -1;
    *out = (item == Py_True) ? 1 : 0;
    return 1;
}

static int keel_truth_i(int64_t v) { return v != 0; }
static int keel_truth_f(double v) { return v != 0.0; }

static int keel_iadd(int64_t a, int64_t b, int64_t* out) {
    return !__builtin_add_overflow(a, b, out);
}
static int keel_isub(int64_t a, int64_t b, int64_t* out) {
    return !__builtin_sub_overflow(a, b, out);
}
static int keel_imul(int64_t a, int64_t b, int64_t* out) {
    return !__builtin_mul_overflow(a, b, out);
}
static int keel_ifloordiv(int64_t a, int64_t b, int64_t* out) {
    if (b == 0) return 0;
    if (a == INT64_MIN && b == -1) return 0;
    int64_t q = a / b;
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) q -= 1;
    *out = q;
    return 1;
}
static int keel_imod(int64_t a, int64_t b, int64_t* out) {
    if (b == 0) return 0;
    if (a == INT64_MIN && b == -1) {
        *out = 0;
        return 1;
    }
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) r += b;
    *out = r;
    return 1;
}
static int keel_itruediv(int64_t a, int64_t b, double* out) {
    if (b == 0) return 0;
    *out = (double)a / (double)b;
    return 1;
}
static int keel_ipow(int64_t a, int64_t b, int64_t* out) {
    (void)a;
    (void)b;
    (void)out;
    return 0;
}
static int keel_fpow(double a, double b, double* out) {
    if (a == 0.0 && b < 0.0) return 0;
    if (a < 0.0 && floor(b) != b) return 0;
    *out = pow(a, b);
    return 1;
}
static double keel_fmod_py(double a, double b) {
    double m = fmod(a, b);
    if (m != 0.0) {
        if ((m < 0.0) != (b < 0.0)) m += b;
    } else {
        m = copysign(0.0, b);
    }
    return m;
}
static int keel_ffloordiv(double a, double b, double* out) {
    if (b == 0.0) return 0;
    double m = keel_fmod_py(a, b);
    *out = floor((a - m) / b);
    return 1;
}
static int keel_fmod_py_op(double a, double b, double* out) {
    if (b == 0.0) return 0;
    *out = keel_fmod_py(a, b);
    return 1;
}


static void keel_range_init(KeelRange* r, int64_t stop) {
    r->cur = 0;
    r->stop = stop;
}
static int keel_range_next(KeelRange* r, int64_t* out) {
    if (r->cur >= r->stop) return 0;
    *out = r->cur;
    r->cur += 1;
    return 1;
}

static int keel_seq_get(PyObject* seq, int64_t idx, PyObject** out) {
    Py_ssize_t len;
    int is_tuple;
    if (PyList_CheckExact(seq)) { len = PyList_GET_SIZE(seq); is_tuple = 0; }
    else if (PyTuple_CheckExact(seq)) { len = PyTuple_GET_SIZE(seq); is_tuple = 1; }
    else return 0;
    if (idx < 0) idx += (int64_t)len;
    if (idx < 0 || idx >= (int64_t)len) return 0;
    Py_ssize_t pos = (Py_ssize_t)idx;
    *out = is_tuple ? PyTuple_GET_ITEM(seq, pos) : PyList_GET_ITEM(seq, pos);
    return 1;
}
static int keel_subscr_f(PyObject* seq, int64_t idx, double* out) {
    PyObject* item = NULL;
    if (!keel_seq_get(seq, idx, &item)) return 0;
    if (!PyFloat_CheckExact(item)) return 0;
    *out = PyFloat_AS_DOUBLE(item);
    return 1;
}
static int keel_subscr_i(PyObject* seq, int64_t idx, int64_t* out) {
    PyObject* item = NULL;
    if (!keel_seq_get(seq, idx, &item)) return 0;
    if (!PyLong_CheckExact(item)) return 0;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(item, &overflow);
    if (overflow || (value == -1 && PyErr_Occurred())) { PyErr_Clear(); return 0; }
    *out = (int64_t)value;
    return 1;
}
static int keel_subscr_b(PyObject* seq, int64_t idx, int64_t* out) {
    PyObject* item = NULL;
    if (!keel_seq_get(seq, idx, &item)) return 0;
    if (!PyBool_Check(item)) return 0;
    *out = (item == Py_True) ? 1 : 0;
    return 1;
}
static int64_t keel_len(PyObject* seq) {
    if (PyList_CheckExact(seq)) return (int64_t)PyList_GET_SIZE(seq);
    if (PyTuple_CheckExact(seq)) return (int64_t)PyTuple_GET_SIZE(seq);
    return 0;
}
/* Bounds-proven variants: `subscr.bounds_checked` is only set by
 * bytecode_passes.hoist_guards for `for i in range(len(seq)): seq[i]` where the
 * index comes from the range and the container is an immutable arg. Under the
 * held GIL the exact list/tuple length cannot change during the kernel call,
 * so the upper-bound check and negative-index adjustment can be skipped while
 * the element-type guard stays in place. */
static int keel_subscr_f_checked(PyObject* seq, int64_t idx, double* out) {
    if (idx < 0) return 0;
    PyObject* item;
    if (PyList_CheckExact(seq)) item = PyList_GET_ITEM(seq, (Py_ssize_t)idx);
    else if (PyTuple_CheckExact(seq)) item = PyTuple_GET_ITEM(seq, (Py_ssize_t)idx);
    else return 0;
    if (!PyFloat_CheckExact(item)) return 0;
    *out = PyFloat_AS_DOUBLE(item);
    return 1;
}
static int keel_subscr_i_checked(PyObject* seq, int64_t idx, int64_t* out) {
    if (idx < 0) return 0;
    PyObject* item;
    if (PyList_CheckExact(seq)) item = PyList_GET_ITEM(seq, (Py_ssize_t)idx);
    else if (PyTuple_CheckExact(seq)) item = PyTuple_GET_ITEM(seq, (Py_ssize_t)idx);
    else return 0;
    if (!PyLong_CheckExact(item)) return 0;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(item, &overflow);
    if (overflow || (value == -1 && PyErr_Occurred())) { PyErr_Clear(); return 0; }
    *out = (int64_t)value;
    return 1;
}
static int keel_subscr_b_checked(PyObject* seq, int64_t idx, int64_t* out) {
    if (idx < 0) return 0;
    PyObject* item;
    if (PyList_CheckExact(seq)) item = PyList_GET_ITEM(seq, (Py_ssize_t)idx);
    else if (PyTuple_CheckExact(seq)) item = PyTuple_GET_ITEM(seq, (Py_ssize_t)idx);
    else return 0;
    if (!PyBool_Check(item)) return 0;
    *out = (item == Py_True) ? 1 : 0;
    return 1;
}

static int keel_enum_next_f(KeelIter* it, int64_t* out_idx, double* out_val) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    if (!PyFloat_CheckExact(item)) return -1;
    *out_idx = (int64_t)it->idx;
    *out_val = PyFloat_AS_DOUBLE(item);
    it->idx++;
    return 1;
}
static int keel_enum_next_i(KeelIter* it, int64_t* out_idx, int64_t* out_val) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    if (!PyLong_CheckExact(item)) return -1;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(item, &overflow);
    if (overflow || (value == -1 && PyErr_Occurred())) { PyErr_Clear(); return -1; }
    *out_idx = (int64_t)it->idx;
    *out_val = (int64_t)value;
    it->idx++;
    return 1;
}
static int keel_enum_next_b(KeelIter* it, int64_t* out_idx, int64_t* out_val) {
    if (it->idx >= it->len) return 0;
    PyObject* item = it->is_tuple
        ? PyTuple_GET_ITEM(it->seq, it->idx)
        : PyList_GET_ITEM(it->seq, it->idx);
    if (!PyBool_Check(item)) return -1;
    *out_idx = (int64_t)it->idx;
    *out_val = (item == Py_True) ? 1 : 0;
    it->idx++;
    return 1;
}

"""


def _cname(name: str) -> str:
    return f"v_{name}"


def _literal(value: Any, type_name: str | None = None) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return f"INT64_C({value})" if value != -(2**63) else "INT64_MIN"
    if isinstance(value, float):
        if value != value:
            return "(0.0/0.0)"
        if value == float("inf"):
            return "INFINITY"
        if value == float("-inf"):
            return "(-INFINITY)"
        return repr(value)
    raise BCCompileError(f"unsupported constant {value!r}")


def _const_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    raise BCCompileError(f"unsupported constant {value!r}")


def _operand_type(operand: Any, vars_table: Mapping[str, str]) -> str:
    if isinstance(operand, Mapping) and "const" in operand:
        return _const_type(operand["const"])
    if isinstance(operand, str):
        tname = vars_table.get(operand)
        if tname is None:
            raise BCCompileError(f"unknown IR variable {operand!r}")
        return tname
    raise BCCompileError(f"invalid IR operand {operand!r}")


def _ctype(type_name: str) -> str:
    if type_name == "float":
        return "double"
    if type_name in ("int", "bool"):
        return "int64_t"
    if type_name in ("list", "tuple"):
        return "PyObject*"
    if type_name.startswith("iter<") or type_name.startswith("enum<"):
        return "KeelIter"
    if type_name == "range":
        return "KeelRange"
    raise BCCompileError(f"unsupported IR type {type_name!r}")


def _expr(operand: Any) -> str:
    if isinstance(operand, Mapping) and "const" in operand:
        return _literal(operand["const"])
    if isinstance(operand, str):
        return _cname(operand)
    raise BCCompileError(f"invalid IR operand {operand!r}")


def _is_double(operand: Any, vars_table: Mapping[str, str]) -> bool:
    return _operand_type(operand, vars_table) == "float"


def _as_double(operand: Any, vars_table: Mapping[str, str]) -> str:
    if _is_double(operand, vars_table):
        return _expr(operand)
    return f"(double)({_expr(operand)})"


def _truth(operand: Any, vars_table: Mapping[str, str]) -> str:
    if _is_double(operand, vars_table):
        return f"keel_truth_f({_expr(operand)})"
    return f"keel_truth_i({_expr(operand)})"


def _assign(dst: str, src: str, dst_type: str, src_type: str) -> str:
    if dst_type == "float" and src_type != "float":
        src = f"(double)({src})"
    elif dst_type in ("int", "bool") and src_type == "float":
        src = f"(int64_t)({src})"
    return f"    {_cname(dst)} = {src};"


def _gen_guard(index: int, arg_obj: str, name: str, type_name: str) -> list[str]:
    var = _cname(name)
    if type_name in ("list", "tuple"):
        # `for x in xs` is container-agnostic: accept exact list or exact tuple.
        return [
            f"    if (!PyList_CheckExact({arg_obj}) && !PyTuple_CheckExact({arg_obj})) return 1;",
            f"    {var} = {arg_obj};",
        ]
    if type_name == "float":
        return [
            f"    if (!PyFloat_CheckExact({arg_obj})) return 1;",
            f"    {var} = PyFloat_AS_DOUBLE({arg_obj});",
        ]
    if type_name == "int":
        return [
            f"    if (!PyLong_CheckExact({arg_obj})) return 1;",
            "    { int _ov = 0; long long _tmp = PyLong_AsLongLongAndOverflow("
            f"{arg_obj}, &_ov);",
            "      if (_ov || (_tmp == -1 && PyErr_Occurred())) { PyErr_Clear(); return 1; }",
            f"      {var} = (int64_t)_tmp; }}",
        ]
    if type_name == "bool":
        return [
            f"    if (!PyBool_Check({arg_obj})) return 1;",
            f"    {var} = ({arg_obj} == Py_True) ? 1 : 0;",
        ]
    raise BCCompileError(f"unsupported argument type {type_name!r} for {name}")


def generate_c(ir: Mapping[str, Any], *, optimize: bool = True) -> str:
    """Lower `keel.m6.ir.v1` into C source text.

    By default the S6 IR optimization passes (`bytecode_passes.optimize_ir`)
    run first; pass `optimize=False` only for pass/benchmark comparisons.
    """
    if ir.get("schema") != "keel.m6.ir.v1":
        raise BCCompileError(f"unsupported IR schema {ir.get('schema')!r}")
    if optimize:
        from . import bytecode_passes

        ir = bytecode_passes.optimize_ir(ir)
    arg_names = list(ir.get("arg_names") or [])
    arg_types = list(ir.get("arg_types") or [])
    vars_table: dict[str, str] = dict(ir.get("vars") or {})
    blocks = list(ir.get("blocks") or [])
    if len(arg_names) != len(arg_types):
        raise BCCompileError("arg_names/arg_types length mismatch")
    if len(arg_names) > MAX_ARGS:
        raise BCCompileError(f"at most {MAX_ARGS} positional args are supported")
    if not blocks:
        raise BCCompileError("IR has no blocks")

    abi = ABI_V2 if any(
        block.get("term", {}).get("type") == "tuple" for block in blocks
    ) else ABI

    lines: list[str] = [_PRELUDE]
    lines.append(f'const char* keel_bc_abi(void) {{ return "{abi}"; }}')
    lines.append("")
    if abi == ABI_V2:
        lines.append(
            "int keel_bc_call(int64_t nargs, PyObject* a0, PyObject* a1, "
            "PyObject* a2, PyObject* a3, int64_t* out_n, int64_t* out_tags, "
            "double* out_fs, int64_t* out_is) {"
        )
        lines.append("    (void)a0; (void)a1; (void)a2; (void)a3;")
        lines.append("    (void)out_n; (void)out_tags; (void)out_fs; (void)out_is;")
    else:
        lines.append(
            "int keel_bc_call(int64_t nargs, PyObject* a0, PyObject* a1, "
            "PyObject* a2, PyObject* a3, int64_t* out_tag, double* out_f, int64_t* out_i) {"
        )
        lines.append("    (void)a0; (void)a1; (void)a2; (void)a3;")
        lines.append("    (void)out_tag; (void)out_f; (void)out_i;")

    # Declare all IR variables as unboxed locals.
    for name, tname in vars_table.items():
        if tname == "float":
            lines.append(f"    double {_cname(name)} = 0.0;")
        elif tname in ("int", "bool"):
            lines.append(f"    int64_t {_cname(name)} = 0;")
        elif tname in ("list", "tuple"):
            lines.append(f"    PyObject* {_cname(name)} = NULL;")
        elif tname.startswith("iter<") or tname.startswith("enum<"):
            lines.append(
                f"    KeelIter {_cname(name)}; {_cname(name)}.seq = NULL; "
                f"{_cname(name)}.len = 0; {_cname(name)}.idx = 0; "
                f"{_cname(name)}.is_tuple = 0;"
            )
        elif tname == "range":
            lines.append(
                f"    KeelRange {_cname(name)}; {_cname(name)}.cur = 0; "
                f"{_cname(name)}.stop = 0;"
            )
        else:
            raise BCCompileError(f"unsupported variable type {tname!r} for {name!r}")

    lines.append(f"    if (nargs != {len(arg_names)}) return 1;")
    for index, (name, tname) in enumerate(zip(arg_names, arg_types)):
        lines.extend(_gen_guard(index, f"a{index}", name, tname))
    lines.append(f"    goto {ir.get('entry', 'b0')};")

    block_list = blocks
    for index, block in enumerate(block_list):
        lines.append(f"{block['label']}: ;")
        for instr in block.get("instrs") or []:
            lines.extend(_gen_instr(instr, vars_table))
        lines.extend(_gen_term(block, vars_table, index, block_list, abi))

    lines.append("    return 1;")
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def _gen_instr(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> list[str]:
    op = instr.get("op")
    if op == "move":
        dst = instr["dst"]
        dst_type = instr.get("type") or vars_table.get(dst)
        src = instr["src"]
        src_expr = _expr(src)
        src_type = _operand_type(src, vars_table)
        return [_assign(dst, src_expr, dst_type, src_type)]
    if op in ("iter_init", "enum_init"):
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    keel_iter_init(&{dst}, {src}, PyTuple_CheckExact({src}) ? 1 : 0);"
        ]
    if op == "len":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    if (!PyList_CheckExact({src}) && !PyTuple_CheckExact({src})) return 1;",
            f"    {dst} = keel_len({src});",
        ]
    if op == "range_init":
        dst = _cname(instr["dst"])
        stop = _expr(instr["stop"])
        return [f"    keel_range_init(&{dst}, {stop});"]
    if op == "subscr":
        dst = _cname(instr["dst"])
        container = _expr(instr["container"])
        index = _expr(instr["index"])
        elem = instr.get("elem")
        if instr.get("bounds_checked"):
            helper = {
                "float": "keel_subscr_f_checked",
                "int": "keel_subscr_i_checked",
                "bool": "keel_subscr_b_checked",
            }.get(elem)
        else:
            helper = {
                "float": "keel_subscr_f",
                "int": "keel_subscr_i",
                "bool": "keel_subscr_b",
            }.get(elem)
        if helper is None:
            raise BCCompileError(f"unsupported subscript element type {elem!r}")
        return [
            f"    if (!{helper}({container}, (int64_t)({index}), &{dst})) return 1;"
        ]
    if op == "binop":
        return _gen_binop(instr, vars_table)
    if op == "cmp":
        return _gen_cmp(instr, vars_table)
    if op == "unary":
        return _gen_unary(instr, vars_table)
    raise BCCompileError(f"unsupported IR instruction {op!r}")


def _gen_binop(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> list[str]:
    dst = _cname(instr["dst"])
    kind = instr["kind"]
    rtype = instr.get("type")
    left = instr["left"]
    right = instr["right"]
    if rtype == "float":
        le = _as_double(left, vars_table)
        re_ = _as_double(right, vars_table)
        if kind == "add":
            return [f"    {dst} = {le} + {re_};"]
        if kind == "sub":
            return [f"    {dst} = {le} - {re_};"]
        if kind == "mul":
            return [f"    {dst} = {le} * {re_};"]
        if kind == "truediv":
            return [
                f"    if ({re_} == 0.0) return 1;",
                f"    {dst} = {le} / {re_};",
            ]
        if kind == "floordiv":
            return [f"    if (!keel_ffloordiv({le}, {re_}, &{dst})) return 1;"]
        if kind == "mod":
            return [f"    if (!keel_fmod_py_op({le}, {re_}, &{dst})) return 1;"]
        if kind == "pow":
            return [f"    if (!keel_fpow({le}, {re_}, &{dst})) return 1;"]
        raise BCCompileError(f"unsupported float binop {kind!r}")
    # int result: both operands are int64_t (bool variables are stored as 0/1)
    le = _expr(left)
    re_ = _expr(right)
    if kind == "add":
        return [f"    if (!keel_iadd({le}, {re_}, &{dst})) return 1;"]
    if kind == "sub":
        return [f"    if (!keel_isub({le}, {re_}, &{dst})) return 1;"]
    if kind == "mul":
        return [f"    if (!keel_imul({le}, {re_}, &{dst})) return 1;"]
    if kind == "floordiv":
        return [f"    if (!keel_ifloordiv({le}, {re_}, &{dst})) return 1;"]
    if kind == "mod":
        return [f"    if (!keel_imod({le}, {re_}, &{dst})) return 1;"]
    if kind == "truediv":
        return [f"    if (!keel_itruediv({le}, {re_}, &{dst})) return 1;"]
    if kind == "pow":
        return [f"    if (!keel_ipow({le}, {re_}, &{dst})) return 1;"]
    raise BCCompileError(f"unsupported int binop {kind!r}")


def _gen_cmp(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> list[str]:
    dst = _cname(instr["dst"])
    kind = instr["kind"]
    left = instr["left"]
    right = instr["right"]
    if kind not in ("==", "!=", "<", "<=", ">", ">="):
        raise BCCompileError(f"unsupported comparison {kind!r}")
    if _is_double(left, vars_table) or _is_double(right, vars_table):
        le = _as_double(left, vars_table)
        re_ = _as_double(right, vars_table)
    else:
        le = _expr(left)
        re_ = _expr(right)
    return [f"    {dst} = (({le}) {kind} ({re_})) ? 1 : 0;"]


def _gen_unary(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> list[str]:
    dst = _cname(instr["dst"])
    kind = instr["kind"]
    src = instr["src"]
    if kind == "neg":
        if _is_double(src, vars_table):
            return [f"    {dst} = -({_expr(src)});"]
        inner = _expr(src)
        return [
            f"    if ({inner} == INT64_MIN) return 1;",
            f"    {dst} = -({inner});",
        ]
    if kind == "not":
        return [f"    {dst} = !{_truth(src, vars_table)};"]
    if kind == "bool":
        return [f"    {dst} = {_truth(src, vars_table)};"]
    raise BCCompileError(f"unsupported unary op {kind!r}")


def _gen_term(
    block: Mapping[str, Any],
    vars_table: Mapping[str, str],
    index: int,
    blocks: list[Mapping[str, Any]],
    abi: str = ABI,
) -> list[str]:
    term = block.get("term") or {}
    op = term.get("op")
    if op == "jump":
        return [f"    goto {term['target']};"]
    if op == "branch":
        cond = _truth(term["cond"], vars_table)
        return [
            f"    if ({cond}) goto {term['if_true']}; else goto {term['if_false']};"
        ]
    if op == "iter_next":
        elem = term.get("elem")
        helper = {
            "float": ("keel_iter_next_f", "double"),
            "int": ("keel_iter_next_i", "int64_t"),
            "bool": ("keel_iter_next_b", "int64_t"),
        }.get(elem)
        if helper is None:
            raise BCCompileError(f"unsupported iterator element type {elem!r}")
        fn_name, _ctype_name = helper
        it = _cname(term["iter"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("iter_next has no continue target")
        return [
            "    { int _r = " + f"{fn_name}(&{it}, &{dst}); " + "if (_r < 0) return 1; "
            f"if (_r == 0) goto {term['if_done']}; }}",
            f"    goto {cont};",
        ]
    if op == "range_next":
        it = _cname(term["iter"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("range_next has no continue target")
        return [
            f"    if (!keel_range_next(&{it}, &{dst})) goto {term['if_done']};",
            f"    goto {cont};",
        ]
    if op == "enum_next":
        elem = term.get("elem")
        helper = {
            "float": ("keel_enum_next_f", "double"),
            "int": ("keel_enum_next_i", "int64_t"),
            "bool": ("keel_enum_next_b", "int64_t"),
        }.get(elem)
        if helper is None:
            raise BCCompileError(f"unsupported enum element type {elem!r}")
        fn_name, _ctype_name = helper
        it = _cname(term["iter"])
        idx_dst = _cname(term["index"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("enum_next has no continue target")
        return [
            f"    {{ int _r = {fn_name}(&{it}, &{idx_dst}, &{dst}); "
            f"if (_r < 0) return 1; if (_r == 0) goto {term['if_done']}; }}",
            f"    goto {cont};",
        ]
    if op == "return":
        rtype = term.get("type")
        if rtype == "tuple":
            values = list(term.get("values") or [])
            types = list(term.get("types") or [])
            if len(values) != len(types) or not (1 <= len(values) <= MAX_OUT):
                raise BCCompileError("invalid tuple return")
            if abi != ABI_V2:
                raise BCCompileError("tuple return requires keel-bc-v2")
            out_lines: list[str] = []
            for slot, (value, vtype) in enumerate(zip(values, types)):
                if vtype == "float":
                    out_lines.append(
                        f"    out_tags[{slot}] = 0; out_fs[{slot}] = {_as_double(value, vars_table)};"
                    )
                elif vtype == "int":
                    out_lines.append(
                        f"    out_tags[{slot}] = 1; out_is[{slot}] = (int64_t)({_expr(value)});"
                    )
                elif vtype == "bool":
                    out_lines.append(
                        f"    out_tags[{slot}] = 2; out_is[{slot}] = ({_truth(value, vars_table)}) ? 1 : 0;"
                    )
                else:
                    raise BCCompileError(f"unsupported tuple return element type {vtype!r}")
            out_lines.append(f"    *out_n = {len(values)};")
            out_lines.append("    return 0;")
            return out_lines
        value = term["value"]
        expr = _expr(value)
        if rtype == "float":
            if abi == ABI_V2:
                return [
                    "    *out_n = 1; out_tags[0] = 0; out_fs[0] = "
                    f"{_as_double(value, vars_table)}; return 0;"
                ]
            return [
                f"    *out_tag = 0; *out_f = {_as_double(value, vars_table)}; return 0;"
            ]
        if rtype == "int":
            if abi == ABI_V2:
                return [
                    f"    *out_n = 1; out_tags[0] = 1; out_is[0] = (int64_t)({expr}); return 0;"
                ]
            return [f"    *out_tag = 1; *out_i = (int64_t)({expr}); return 0;"]
        if rtype == "bool":
            truth = _truth(value, vars_table)
            if abi == ABI_V2:
                return [
                    f"    *out_n = 1; out_tags[0] = 2; out_is[0] = ({truth}) ? 1 : 0; return 0;"
                ]
            return [
                "    *out_tag = 2; *out_i = (" + truth + ") ? 1 : 0; return 0;"
            ]
        raise BCCompileError(f"unsupported return type {rtype!r}")
    raise BCCompileError(f"unsupported terminator {op!r}")


def _python_include() -> str:
    candidates = []
    override = os.environ.get("KEEL_PYTHON_INCLUDE")
    if override:
        candidates.append(override)
    paths = sysconfig.get_paths()
    for key in ("include", "platinclude"):
        value = paths.get(key)
        if value:
            candidates.append(value)
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, "Python.h")):
            return candidate
    raise BCCompileError(
        "Python.h not found (set KEEL_PYTHON_INCLUDE to the Python include directory)"
    )


def _compiler() -> str:
    from . import codegen

    compiler = codegen.find_compiler()
    if not compiler:
        raise BCCompileError(
            "no C compiler found (looked for cc/clang; set KEEL_CC to override)"
        )
    return compiler


def compile_ir(
    ir: Mapping[str, Any],
    out_dir: str | Path,
    *,
    cc: str | None = None,
    optimize: bool = True,
) -> Path:
    """Generate C from IR, compile it to a shared library, return its path."""
    source_text = generate_c(ir, optimize=optimize)
    compiler = cc if cc is not None else _compiler()
    if os.path.sep in compiler and not os.path.isfile(compiler):
        raise BCCompileError(f"C compiler not found: {compiler}")
    include = _python_include()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    source_path = out / "bytecode_kernel.c"
    source_path.write_text(source_text, encoding="utf-8")
    ext = "dylib" if sys.platform == "darwin" else "so"
    library_path = out / f"bytecode_kernel.{ext}"
    if library_path.exists():
        library_path.unlink()

    flags = [
        "-O3",
        "-fPIC",
        "-fno-strict-aliasing",
        "-ffp-contract=off",
        f"-I{include}",
    ]
    if sys.platform == "darwin":
        flags.extend(["-dynamiclib", "-undefined", "dynamic_lookup"])
    else:
        flags.extend(["-shared"])
    cmd = [compiler, *flags, "-o", str(library_path), str(source_path), "-lm"]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(out),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BCCompileError(f"C compiler failed to run ({compiler}): {exc}") from exc
    if completed.returncode != 0 or not library_path.is_file():
        detail = (completed.stderr or completed.stdout or "").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        raise BCCompileError(
            f"C compiler failed (exit {completed.returncode}): "
            f"{detail or 'no output'}"
        )
    return library_path


class BytecodeKernel:
    """Loaded native bytecode kernel (`keel-bc-v1` or `keel-bc-v2`)."""

    def __init__(self, path: str | Path):
        import ctypes

        self.path = str(path)
        # PyDLL keeps the GIL held while C reads PyObject containers.
        try:
            self.lib = ctypes.PyDLL(self.path)
        except OSError as exc:
            raise BCCompileError(f"failed to load bytecode kernel: {exc}") from exc
        try:
            abi_fn = self.lib.keel_bc_abi
        except AttributeError as exc:
            raise BCCompileError("bytecode kernel has no keel_bc_abi") from exc
        abi_fn.argtypes = []
        abi_fn.restype = ctypes.c_char_p
        raw = abi_fn()
        self.abi = raw.decode("utf-8") if raw else ""
        if self.abi not in (ABI, ABI_V2):
            raise BCCompileError(
                f"unsupported bytecode kernel ABI {self.abi!r} "
                f"(expected {ABI!r} or {ABI_V2!r})"
            )
        try:
            call = self.lib.keel_bc_call
        except AttributeError as exc:
            raise BCCompileError("bytecode kernel has no keel_bc_call") from exc
        if self.abi == ABI_V2:
            call.argtypes = [
                ctypes.c_int64,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.POINTER(ctypes.c_int64),
                ctypes.POINTER(ctypes.c_int64),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_int64),
            ]
        else:
            call.argtypes = [
                ctypes.c_int64,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.POINTER(ctypes.c_int64),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_int64),
            ]
        call.restype = ctypes.c_int
        self._call = call
        self._ctypes = ctypes

    def call(self, *args: Any) -> tuple[bool, Any]:
        """Call the kernel. Returns (ok, value); ok=False means "fall back"."""
        if len(args) > MAX_ARGS:
            return False, None
        ctypes = self._ctypes
        padded = list(args) + [None] * (MAX_ARGS - len(args))
        if self.abi == ABI_V2:
            out_n = ctypes.c_int64(0)
            out_tags = (ctypes.c_int64 * MAX_OUT)()
            out_fs = (ctypes.c_double * MAX_OUT)()
            out_is = (ctypes.c_int64 * MAX_OUT)()
            status = self._call(
                len(args),
                padded[0],
                padded[1],
                padded[2],
                padded[3],
                ctypes.byref(out_n),
                out_tags,
                out_fs,
                out_is,
            )
            if status != 0:
                return False, None
            count = int(out_n.value)
            if count < 0 or count > MAX_OUT:
                return False, None
            values = []
            for slot in range(count):
                tag = int(out_tags[slot])
                if tag == 0:
                    values.append(float(out_fs[slot]))
                elif tag == 1:
                    values.append(int(out_is[slot]))
                elif tag == 2:
                    values.append(bool(out_is[slot]))
                else:
                    return False, None
            if count == 0:
                return True, None
            if count == 1:
                return True, values[0]
            return True, tuple(values)
        tag = ctypes.c_int64(0)
        f_out = ctypes.c_double(0.0)
        i_out = ctypes.c_int64(0)
        status = self._call(
            len(args),
            padded[0],
            padded[1],
            padded[2],
            padded[3],
            ctypes.byref(tag),
            ctypes.byref(f_out),
            ctypes.byref(i_out),
        )
        if status != 0:
            return False, None
        if tag.value == 0:
            return True, float(f_out.value)
        if tag.value == 1:
            return True, int(i_out.value)
        if tag.value == 2:
            return True, bool(i_out.value)
        return False, None


def load_kernel(path: str | Path) -> BytecodeKernel:
    return BytecodeKernel(path)