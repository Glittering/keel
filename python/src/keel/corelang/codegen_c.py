"""Core-1 typed CFG IR to self-contained C11 source generation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from .ir import BasicBlock, CoreFunction, CoreModule, Inst, Term
from .ir_range import analyze_safety
from .typerep import CoreType, parse_ir_type

_C_TYPE = {
    "int": "int64_t",
    "float": "double",
    "bool": "uint8_t",
    "list[int]": "CoreListI",
    "list[float]": "CoreListF",
    "list[bool]": "CoreListB",
}

_C_INIT = {
    "int": "0",
    "float": "0.0",
    "bool": "0",
    "list[int]": "{NULL, 0}",
    "list[float]": "{NULL, 0}",
    "list[bool]": "{NULL, 0}",
}

_CMP_OP = {"eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}


def _c_type(type_str: str) -> str:
    try:
        return _C_TYPE[type_str]
    except KeyError as exc:
        raise ValueError(f"unsupported Core-1 C type: {type_str}") from exc


def _list_elem(type_str: str) -> str:
    if type_str == "list[int]":
        return "int"
    if type_str == "list[float]":
        return "float"
    if type_str == "list[bool]":
        return "bool"
    raise ValueError(f"not a Core-1 list type: {type_str}")


def _list_suffix(type_str: str) -> str:
    return {"int": "i", "float": "f", "bool": "b"}[_list_elem(type_str)]


def _int_literal(value: int) -> str:
    if value == -(1 << 63):
        return "INT64_MIN"
    if value == (1 << 63) - 1:
        return "INT64_MAX"
    if value < 0:
        return f"(-INT64_C({-value}))"
    return f"INT64_C({value})"


def _float_literal(value: float) -> str:
    if math.isnan(value):
        return "NAN"
    if math.isinf(value):
        return "-INFINITY" if value < 0 else "INFINITY"
    if value == 0.0:
        return "-0.0" if math.copysign(1.0, value) < 0 else "0.0"
    return value.hex()


_RUNTIME_PRELUDE = r'''
#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <math.h>
#include <setjmp.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    int64_t *data;
    int64_t len;
} CoreListI;

typedef struct {
    double *data;
    int64_t len;
} CoreListF;

typedef struct {
    uint8_t *data;
    int64_t len;
} CoreListB;

typedef struct CoreAlloc {
    void *ptr;
    struct CoreAlloc *next;
} CoreAlloc;

typedef struct CoreCallCtx {
    jmp_buf jmp;
    const char *err_code;
    const char *err_msg;
    CoreAlloc *allocs;
} CoreCallCtx;

static _Thread_local CoreCallCtx core_ctx;
static _Thread_local int core_ctx_active = 0;
static _Thread_local const char *core_last_err_code = NULL;
static _Thread_local const char *core_last_err_msg = "";

static void core_set_last_error(const char *code, const char *msg) {
    core_last_err_code = code;
    core_last_err_msg = msg ? msg : "";
}

static _Noreturn void core_fail(const char *code, const char *msg) {
    if (!core_ctx_active) {
        fprintf(stderr, "%s: %s\n", code ? code : "core.runtime.unknown", msg ? msg : "");
        abort();
    }
    core_ctx.err_code = code;
    core_ctx.err_msg = msg;
    longjmp(core_ctx.jmp, 1);
}

static void *core_alloc(size_t bytes) {
    void *p = calloc(bytes == 0 ? 1 : bytes, 1);
    if (p == NULL) {
        core_fail("core.runtime.alloc_failed", "内存分配失败");
    }
    CoreAlloc *node = (CoreAlloc *)malloc(sizeof(CoreAlloc));
    if (node == NULL) {
        free(p);
        core_fail("core.runtime.alloc_failed", "内存分配失败");
    }
    node->ptr = p;
    if (!core_ctx_active) {
        free(node);
        core_fail("core.runtime.internal", "Core-1 运行时上下文未初始化");
    }
    node->next = core_ctx.allocs;
    core_ctx.allocs = node;
    return p;
}

static void core_cleanup(void) {
    if (!core_ctx_active) {
        return;
    }
    CoreAlloc *node = core_ctx.allocs;
    while (node != NULL) {
        CoreAlloc *next = node->next;
        free(node->ptr);
        free(node);
        node = next;
    }
    core_ctx.allocs = NULL;
}

static inline int64_t core_add_i(int64_t a, int64_t b) {
    int64_t r;
    if (__builtin_expect(__builtin_add_overflow(a, b, &r), 0)) {
        core_fail("core.runtime.overflow", "int64 加法溢出");
    }
    return r;
}

static inline int64_t core_sub_i(int64_t a, int64_t b) {
    int64_t r;
    if (__builtin_expect(__builtin_sub_overflow(a, b, &r), 0)) {
        core_fail("core.runtime.overflow", "int64 减法溢出");
    }
    return r;
}

static inline int64_t core_mul_i(int64_t a, int64_t b) {
    int64_t r;
    if (__builtin_expect(__builtin_mul_overflow(a, b, &r), 0)) {
        core_fail("core.runtime.overflow", "int64 乘法溢出");
    }
    return r;
}

static inline int64_t core_neg_i(int64_t a) {
    if (__builtin_expect(a == INT64_MIN, 0)) {
        core_fail("core.runtime.overflow", "INT64_MIN 取负溢出");
    }
    return -a;
}

static inline int64_t core_abs_i(int64_t a) {
    if (__builtin_expect(a == INT64_MIN, 0)) {
        core_fail("core.runtime.overflow", "INT64_MIN 绝对值溢出");
    }
    return a < 0 ? -a : a;
}

static inline int64_t core_floordiv_i(int64_t a, int64_t b) {
    if (__builtin_expect(b == 0, 0)) {
        core_fail("core.runtime.div_zero", "整数整除除数为零");
    }
    if (__builtin_expect(a == INT64_MIN && b == -1, 0)) {
        core_fail("core.runtime.overflow", "INT64_MIN // -1 溢出");
    }
    int64_t q = a / b;
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) {
        q -= 1;
    }
    return q;
}

static inline int64_t core_mod_i(int64_t a, int64_t b) {
    if (__builtin_expect(b == 0, 0)) {
        core_fail("core.runtime.div_zero", "整数取模除数为零");
    }
    if (__builtin_expect(a == INT64_MIN && b == -1, 0)) {
        return 0;
    }
    int64_t r = a % b;
    if (r != 0 && ((r < 0) != (b < 0))) {
        r += b;
    }
    return r;
}

static inline double core_div_ii_to_f(int64_t a, int64_t b) {
    if (__builtin_expect(b == 0, 0)) {
        core_fail("core.runtime.div_zero", "整数真除除数为零");
    }
    long double q = (long double)a / (long double)b;
    return (double)q;
}

static inline double core_div_f(double a, double b) {
    if (__builtin_expect(b == 0.0, 0)) {
        core_fail("core.runtime.div_zero", "浮点除法除数为零");
    }
    return a / b;
}

static inline double core_floordiv_f(double a, double b) {
    if (__builtin_expect(b == 0.0, 0)) {
        core_fail("core.runtime.div_zero", "浮点整除除数为零");
    }
    if (isnan(a) || isnan(b) || isinf(a)) {
        return (double)NAN;
    }
    return floor(a / b);
}

static inline double core_mod_f(double a, double b) {
    if (__builtin_expect(b == 0.0, 0)) {
        core_fail("core.runtime.div_zero", "浮点取模除数为零");
    }
    if (isnan(a) || isnan(b) || isinf(a)) {
        return (double)NAN;
    }
    double r = fmod(a, b);
    if (r != 0.0) {
        if ((r < 0.0) != (b < 0.0)) {
            r += b;
        }
    } else {
        r = copysign(0.0, b);
    }
    return r;
}

static inline int64_t core_f_to_i(double a) {
    if (__builtin_expect(!isfinite(a) || a < -9223372036854775808.0 || a >= 9223372036854775808.0, 0)) {
        core_fail("core.runtime.invalid_cast", "float 超出 int64 范围或非有限，不能转换为 int");
    }
    return (int64_t)a;
}

static inline CoreListI core_new_list_i(int64_t n, const int64_t *items) {
    CoreListI out;
    out.len = n;
    out.data = NULL;
    if (n == 0) {
        return out;
    }
    out.data = (int64_t *)core_alloc((size_t)n * sizeof(int64_t));
    if (items != NULL) {
        memcpy(out.data, items, (size_t)n * sizeof(int64_t));
    }
    return out;
}

static inline CoreListI core_borrow_list_i(const int64_t *items, int64_t n) {
    CoreListI out;
    out.data = (int64_t *)items;
    out.len = n;
    return out;
}

static inline CoreListF core_borrow_list_f(const double *items, int64_t n) {
    CoreListF out;
    out.data = (double *)items;
    out.len = n;
    return out;
}

static inline CoreListB core_borrow_list_b(const uint8_t *items, int64_t n) {
    CoreListB out;
    out.data = (uint8_t *)items;
    out.len = n;
    return out;
}

static inline CoreListF core_new_list_f(int64_t n, const double *items) {
    CoreListF out;
    out.len = n;
    out.data = NULL;
    if (n == 0) {
        return out;
    }
    out.data = (double *)core_alloc((size_t)n * sizeof(double));
    if (items != NULL) {
        memcpy(out.data, items, (size_t)n * sizeof(double));
    }
    return out;
}

static inline CoreListB core_new_list_b(int64_t n, const uint8_t *items) {
    CoreListB out;
    out.len = n;
    out.data = NULL;
    if (n == 0) {
        return out;
    }
    out.data = (uint8_t *)core_alloc((size_t)n * sizeof(uint8_t));
    if (items != NULL) {
        memcpy(out.data, items, (size_t)n * sizeof(uint8_t));
    }
    return out;
}

static inline int64_t core_norm_index(int64_t idx, int64_t n) {
    if (__builtin_expect(idx < 0, 0)) {
        idx += n;
    }
    return idx;
}

static inline int64_t core_index_i(CoreListI l, int64_t idx) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    return l.data[p];
}

static inline double core_index_f(CoreListF l, int64_t idx) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    return l.data[p];
}

static inline uint8_t core_index_b(CoreListB l, int64_t idx) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    return l.data[p];
}

static inline void core_setindex_i(CoreListI l, int64_t idx, int64_t val) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    l.data[p] = val;
}

static inline void core_setindex_f(CoreListF l, int64_t idx, double val) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    l.data[p] = val;
}

static inline void core_setindex_b(CoreListB l, int64_t idx, uint8_t val) {
    int64_t p = core_norm_index(idx, l.len);
    if (__builtin_expect((uint64_t)p >= (uint64_t)l.len, 0)) {
        core_fail("core.runtime.index_oob", "下标越界");
    }
    l.data[p] = val;
}

static void core_print_i(int64_t v) {
    printf("%" PRId64 "\n", v);
}

static void core_print_b(uint8_t v) {
    printf("%s\n", v ? "True" : "False");
}

static void core_format_double(double v, char *out, size_t cap) {
    if (isnan(v)) {
        snprintf(out, cap, "nan");
        return;
    }
    if (isinf(v)) {
        snprintf(out, cap, v < 0 ? "-inf" : "inf");
        return;
    }
    if (v == 0.0) {
        snprintf(out, cap, signbit(v) ? "-0.0" : "0.0");
        return;
    }
    int neg = signbit(v) != 0;
    double a = neg ? -v : v;
    char buf[64];
    int prec = 17;
    for (int p = 1; p <= 17; p++) {
        snprintf(buf, sizeof(buf), "%.*e", p - 1, a);
        if (strtod(buf, NULL) == a) {
            prec = p;
            break;
        }
    }
    snprintf(buf, sizeof(buf), "%.*e", prec - 1, a);
    char digits[32];
    int nd = 0;
    char *ep = strchr(buf, 'e');
    if (ep == NULL) {
        snprintf(out, cap, "%s", buf);
        return;
    }
    int e = atoi(ep + 1);
    for (char *p = buf; p < ep; p++) {
        if (*p >= '0' && *p <= '9') {
            digits[nd++] = *p;
        }
    }
    while (nd > 1 && digits[nd - 1] == '0') {
        nd--;
    }
    digits[nd] = '\0';
    char tmp[80];
    int pos = 0;
    if (neg) {
        tmp[pos++] = '-';
    }
    if (e < -4 || e >= 16) {
        tmp[pos++] = digits[0];
        if (nd > 1) {
            tmp[pos++] = '.';
            for (int i = 1; i < nd; i++) {
                tmp[pos++] = digits[i];
            }
        }
        pos += snprintf(tmp + pos, sizeof(tmp) - (size_t)pos, "e%+03d", e);
    } else if (e >= 0) {
        int intlen = e + 1;
        if (nd <= intlen) {
            for (int i = 0; i < nd; i++) {
                tmp[pos++] = digits[i];
            }
            for (int i = nd; i < intlen; i++) {
                tmp[pos++] = '0';
            }
            tmp[pos++] = '.';
            tmp[pos++] = '0';
        } else {
            for (int i = 0; i < intlen; i++) {
                tmp[pos++] = digits[i];
            }
            tmp[pos++] = '.';
            for (int i = intlen; i < nd; i++) {
                tmp[pos++] = digits[i];
            }
        }
    } else {
        tmp[pos++] = '0';
        tmp[pos++] = '.';
        for (int i = 0; i < -e - 1; i++) {
            tmp[pos++] = '0';
        }
        for (int i = 0; i < nd; i++) {
            tmp[pos++] = digits[i];
        }
    }
    tmp[pos] = '\0';
    snprintf(out, cap, "%s", tmp);
}

static void core_print_f(double v) {
    char buf[96];
    core_format_double(v, buf, sizeof(buf));
    printf("%s\n", buf);
}

static void core_input_line(char *buf, size_t cap) {
    if (fgets(buf, (int)cap, stdin) == NULL) {
        core_fail("core.runtime.input_error", "读取输入失败：EOF");
    }
    size_t n = strlen(buf);
    if (n > 0 && buf[n - 1] == '\n') {
        buf[n - 1] = '\0';
    }
}

static int64_t core_input_i(void) {
    char buf[256];
    core_input_line(buf, sizeof(buf));
    char *p = buf;
    while (*p != '\0' && isspace((unsigned char)*p)) p++;
    if (*p == '\0') {
        core_fail("core.runtime.input_error", "读取整数失败：空输入");
    }
    errno = 0;
    char *end = NULL;
    long long v = strtoll(p, &end, 10);
    if (end == p || errno == ERANGE) {
        core_fail("core.runtime.input_error", "读取整数失败或超出 int64 范围");
    }
    while (*end != '\0' && isspace((unsigned char)*end)) end++;
    if (*end != '\0') {
        core_fail("core.runtime.input_error", "读取整数失败：存在多余字符");
    }
    return (int64_t)v;
}

static double core_input_f(void) {
    char buf[256];
    core_input_line(buf, sizeof(buf));
    char *p = buf;
    while (*p != '\0' && isspace((unsigned char)*p)) p++;
    if (*p == '\0') {
        core_fail("core.runtime.input_error", "读取浮点数失败：空输入");
    }
    errno = 0;
    char *end = NULL;
    double v = strtod(p, &end);
    if (end == p || errno == ERANGE) {
        core_fail("core.runtime.input_error", "读取浮点数失败或超出范围");
    }
    while (*end != '\0' && isspace((unsigned char)*end)) end++;
    if (*end != '\0') {
        core_fail("core.runtime.input_error", "读取浮点数失败：存在多余字符");
    }
    return v;
}

static char *core_read_line_dyn(void) {
    size_t cap = 256, len = 0;
    char *buf = (char *)malloc(cap);
    if (buf == NULL) core_fail("core.runtime.alloc_failed", "内存分配失败");
    int ch;
    while ((ch = fgetc(stdin)) != EOF && ch != '\n') {
        if (len + 2 > cap) {
            cap *= 2;
            char *nb = (char *)realloc(buf, cap);
            if (nb == NULL) { free(buf); core_fail("core.runtime.alloc_failed", "内存分配失败"); }
            buf = nb;
        }
        buf[len++] = (char)ch;
    }
    if (ch == EOF && len == 0) {
        free(buf);
        core_fail("core.runtime.input_error", "读取输入失败：EOF");
    }
    buf[len] = '\0';
    return buf;
}

static CoreListI core_input_int_array(int64_t n) {
    if (n < 0) core_fail("core.runtime.input_error", "数组长度不能为负");
    char *line = core_read_line_dyn();
    CoreListI out = core_new_list_i(n, NULL);
    char *p = line;
    int64_t count = 0;
    for (;;) {
        while (*p != '\0' && isspace((unsigned char)*p)) p++;
        if (*p == '\0') break;
        if (count >= n) { free(line); core_fail("core.runtime.input_error", "数组元素数量超出长度"); }
        errno = 0;
        char *end = NULL;
        long long v = strtoll(p, &end, 10);
        if (end == p || errno == ERANGE) { free(line); core_fail("core.runtime.input_error", "读取整数失败或超出 int64 范围"); }
        if (*end != '\0' && !isspace((unsigned char)*end)) { free(line); core_fail("core.runtime.input_error", "读取整数失败：存在非法字符"); }
        out.data[count++] = (int64_t)v;
        p = end;
    }
    free(line);
    if (count != n) core_fail("core.runtime.input_error", "数组元素数量不符");
    return out;
}

static CoreListF core_input_float_array(int64_t n) {
    if (n < 0) core_fail("core.runtime.input_error", "数组长度不能为负");
    char *line = core_read_line_dyn();
    CoreListF out = core_new_list_f(n, NULL);
    char *p = line;
    int64_t count = 0;
    for (;;) {
        while (*p != '\0' && isspace((unsigned char)*p)) p++;
        if (*p == '\0') break;
        if (count >= n) { free(line); core_fail("core.runtime.input_error", "数组元素数量超出长度"); }
        errno = 0;
        char *end = NULL;
        double v = strtod(p, &end);
        if (end == p || errno == ERANGE) { free(line); core_fail("core.runtime.input_error", "读取浮点数失败或超出范围"); }
        if (*end != '\0' && !isspace((unsigned char)*end)) { free(line); core_fail("core.runtime.input_error", "读取浮点数失败：存在非法字符"); }
        out.data[count++] = v;
        p = end;
    }
    free(line);
    if (count != n) core_fail("core.runtime.input_error", "数组元素数量不符");
    return out;
}

static void core_print_int_array(CoreListI xs) {
    for (int64_t i = 0; i < xs.len; i++) {
        if (i > 0) putchar(' ');
        printf("%" PRId64, xs.data[i]);
    }
    putchar('\n');
}

static void core_print_float_array(CoreListF xs) {
    for (int64_t i = 0; i < xs.len; i++) {
        if (i > 0) putchar(' ');
        char buf[96];
        core_format_double(xs.data[i], buf, sizeof(buf));
        fputs(buf, stdout);
    }
    putchar('\n');
}

static void core_write_result_int(int64_t v) {
    const char *path = getenv("KEEL_CORE1_RESULT_FILE");
    if (path == NULL) {
        return;
    }
    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        return;
    }
    fprintf(f, "%" PRId64 "\n", v);
    fclose(f);
}

static void core_write_result_bool(uint8_t v) {
    const char *path = getenv("KEEL_CORE1_RESULT_FILE");
    if (path == NULL) {
        return;
    }
    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        return;
    }
    fprintf(f, "%d\n", v ? 1 : 0);
    fclose(f);
}

static void core_write_result_float(double v) {
    const char *path = getenv("KEEL_CORE1_RESULT_FILE");
    if (path == NULL) {
        return;
    }
    uint64_t bits = 0;
    memcpy(&bits, &v, sizeof(bits));
    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        return;
    }
    fprintf(f, "%016" PRIx64 "\n", bits);
    fclose(f);
}
'''


class _TypeEnv:
    """Maps Core-1 IR type strings to deterministic fixed-layout C typedefs."""

    def __init__(self, module: CoreModule):
        self.module = module
        self.typedefs: list[str] = []
        self.record_typedefs: list[str] = []
        self._emitted: set[str] = set()
        self._record_order: list[str] = []
        visiting: list[str] = []
        def visit_record(name: str) -> None:
            if name in self._record_order:
                return
            if name in visiting:
                raise ValueError(f"recursive record layout: {name}")
            visiting.append(name)
            for field in module.records[name].fields:
                ft = parse_ir_type(field.type)
                if ft.kind == "record" and ft.name:
                    visit_record(ft.name)
            visiting.pop()
            self._record_order.append(name)
        for name in module.records:
            visit_record(name)
        for name in self._record_order:
            self._emit_record(module.records[name])
        for name in sorted(module.enums):
            self._emit_enum(module.enums[name])
        # Collect all concrete Result/Option type strings from function regs,
        # params and return types (records/enums payload types are already
        # scalar/record, so no deeper generic recursion is needed).
        for fn in module.functions.values():
            for t in [*fn.reg_types, fn.ret_type]:
                self._ensure_generic(parse_ir_type(t))
        for rec in module.records.values():
            for field in rec.fields:
                self._ensure_generic(parse_ir_type(field.type))
        for en in module.enums.values():
            for v in en.variants:
                for field in v.fields:
                    self._ensure_generic(parse_ir_type(field.type))

    def _mangle(self, t: CoreType) -> str:
        if t.kind in ("int", "float", "bool"):
            return {"int": "i", "float": "f", "bool": "b"}[t.kind]
        if t.kind == "record":
            return "r_" + (t.name or "x")
        if t.kind == "enum":
            return "e_" + (t.name or "x")
        if t.kind == "result":
            return "res_" + self._mangle(t.args[0]) + "_" + self._mangle(t.args[1])
        if t.kind == "option":
            return "opt_" + self._mangle(t.args[0])
        raise ValueError(f"unsupported composite C type: {t.display()}")

    def name(self, type_str: str) -> str:
        return "CoreT_" + self._mangle(parse_ir_type(type_str))

    def c_type(self, type_str: str) -> str:
        if type_str in _C_TYPE:
            return _C_TYPE[type_str]
        t = parse_ir_type(type_str)
        if t.kind in ("record", "enum", "result", "option"):
            return self.name(type_str)
        raise ValueError(f"unsupported Core-1 C type: {type_str}")

    def init(self, type_str: str) -> str:
        if type_str in _C_INIT:
            return _C_INIT[type_str]
        return "{0}"

    def _emit_record(self, decl) -> None:
        cname = self.name(f"record:{decl.name}")
        if cname in self._emitted:
            return
        self._emitted.add(cname)
        lines = [f"typedef struct {cname} {{"]
        if decl.fields:
            for field in decl.fields:
                lines.append(f"    {self.c_type(field.type)} {field.name};")
        else:
            lines.append("    int _dummy;")
        lines.append(f"}} {cname};")
        text = "\n".join(lines)
        self.record_typedefs.append(text)
        self.typedefs.append(text)

    def _emit_enum(self, decl) -> None:
        cname = self.name(f"enum:{decl.name}")
        if cname in self._emitted:
            return
        self._emitted.add(cname)
        payloads = [v for v in decl.variants if v.fields]
        lines = [f"typedef struct {cname} {{", "    int32_t tag;", "    union {"]
        if payloads:
            for v in payloads:
                fields = " ".join(f"{self.c_type(f.type)} {f.name};" for f in v.fields)
                lines.append(f"        struct {{ {fields} }} {v.name};")
        else:
            lines.append("        char _dummy;")
        lines.extend(["    } u;", f"}} {cname};"])
        self.typedefs.append("\n".join(lines))

    def _ensure_generic(self, t: CoreType) -> None:
        if t.kind not in ("result", "option"):
            return
        type_str = t.ir_string()
        cname = self.name(type_str)
        if cname in self._emitted:
            return
        self._emitted.add(cname)
        if t.kind == "result":
            ok_t = self.c_type(t.args[0].ir_string())
            err_t = self.c_type(t.args[1].ir_string())
            self.typedefs.append(
                f"typedef struct {cname} {{\n    int32_t tag;\n    union {{\n        {ok_t} ok;\n        {err_t} err;\n    }} u;\n}} {cname};"
            )
        else:
            some_t = self.c_type(t.args[0].ir_string())
            self.typedefs.append(
                f"typedef struct {cname} {{\n    int32_t tag;\n    union {{\n        {some_t} some;\n    }} u;\n}} {cname};"
            )

    def variants(self, type_str: str) -> list[dict]:
        t = parse_ir_type(type_str)
        out: list[dict] = []
        if t.kind == "enum" and t.name in self.module.enums:
            for v in self.module.enums[t.name].variants:
                field_names = [f.name for f in v.fields]
                field_types = [f.type for f in v.fields]
                out.append(
                    {
                        "name": v.name,
                        "fields": field_types,
                        "access": [
                            f".u.{v.name}.{field_names[i]}" for i in range(len(field_names))
                        ],
                    }
                )
            return out
        if t.kind == "result":
            out.append({"name": "Ok", "fields": [t.args[0].ir_string()], "access": [".u.ok"]})
            out.append({"name": "Err", "fields": [t.args[1].ir_string()], "access": [".u.err"]})
            return out
        if t.kind == "option":
            out.append({"name": "Some", "fields": [t.args[0].ir_string()], "access": [".u.some"]})
            out.append({"name": "Nothing", "fields": [], "access": []})
            return out
        raise ValueError(f"not a variant type: {type_str}")

    def variant_info(self, type_str: str, variant: str) -> tuple[int, dict]:
        for idx, info in enumerate(self.variants(type_str)):
            if info["name"] == variant:
                return idx, info
        raise ValueError(f"unknown variant {variant} for {type_str}")

    def access(self, type_str: str, variant: str, field_idx: int) -> str:
        _idx, info = self.variant_info(type_str, variant)
        return info["access"][field_idx]


def _function_signature(fn: CoreFunction, tenv: "_TypeEnv") -> str:
    if fn.params:
        params = ", ".join(f"{tenv.c_type(fn.reg_types[p])} r{p}" for p in fn.params)
    else:
        params = "void"
    return f"static {tenv.c_type(fn.ret_type)} core_fn_{fn.name}({params})"


def _gen_function(fn: CoreFunction, counter: list[int], safety: dict[int, set[str]], tenv: "_TypeEnv") -> str:
    lines: list[str] = []
    lines.append(_function_signature(fn, tenv) + " {")
    param_regs = set(fn.params)
    for idx, t in enumerate(fn.reg_types):
        if idx in param_regs:
            continue
        lines.append(f"    {tenv.c_type(t)} r{idx} = {tenv.init(t)};")
    lines.append(f"    goto {fn.entry};")
    for block in fn.blocks:
        lines.append(f"{block.id}: ;")
        for inst in block.insts:
            lines.extend("    " + x for x in _gen_inst(inst, fn, counter, safety, tenv))
        lines.extend("    " + x for x in _gen_term(block, fn))
    lines.append("}")
    return "\n".join(lines)


def _gen_inst(inst: Inst, fn: CoreFunction, counter: list[int], safety: dict[int, set[str]], tenv: "_TypeEnv") -> list[str]:
    op = inst.op
    rt = fn.reg_types
    flags = safety.get(id(inst), set())
    if op == "const":
        t = inst.type or rt[inst.dst]
        if t == "int":
            lit = _int_literal(int(inst.value))
        elif t == "float":
            lit = _float_literal(float(inst.value))
        elif t == "bool":
            lit = "1" if bool(inst.value) else "0"
        else:
            raise ValueError(f"bad const type {t}")
        return [f"r{inst.dst} = {lit};"]
    if op == "copy":
        return [f"r{inst.dst} = r{inst.args[0]};"]
    if op == "binop":
        a, b = inst.args
        at, bt = rt[a], rt[b]
        opname = inst.value
        dst = inst.dst
        if inst.type == "int":
            if opname in ("floordiv", "mod"):
                if "int_direct" in flags:
                    sym = "/" if opname == "floordiv" else "%"
                    return [f"r{dst} = r{a} {sym} r{b};"]
                helper = "core_floordiv_i" if opname == "floordiv" else "core_mod_i"
            else:
                if "no_overflow" in flags:
                    sym = {"add": "+", "sub": "-", "mul": "*"}[opname]
                    return [f"r{dst} = r{a} {sym} r{b};"]
                helper = {
                    "add": "core_add_i",
                    "sub": "core_sub_i",
                    "mul": "core_mul_i",
                }[opname]
            return [f"r{dst} = {helper}(r{a}, r{b});"]
        if opname == "div" and at == "int" and bt == "int":
            return [f"r{dst} = core_div_ii_to_f(r{a}, r{b});"]
        if opname == "div":
            return [f"r{dst} = core_div_f(r{a}, r{b});"]
        if opname == "floordiv":
            return [f"r{dst} = core_floordiv_f(r{a}, r{b});"]
        if opname == "mod":
            return [f"r{dst} = core_mod_f(r{a}, r{b});"]
        sym = {"add": "+", "sub": "-", "mul": "*"}[opname]
        return [f"r{dst} = r{a} {sym} r{b};"]
    if op == "unop":
        a = inst.args[0]
        dst = inst.dst
        if inst.value == "not":
            return [f"r{dst} = (uint8_t)(!(r{a} != 0));"]
        if inst.value == "neg":
            if inst.type == "int":
                if "no_overflow" in flags:
                    return [f"r{dst} = -r{a};"]
                return [f"r{dst} = core_neg_i(r{a});"]
            return [f"r{dst} = -r{a};"]
        if inst.value == "pos":
            if inst.type == "int":
                return [f"r{dst} = r{a};"]
            return [f"r{dst} = +r{a};"]
        raise ValueError(f"unknown unop {inst.value}")
    if op == "cmp":
        a, b = inst.args
        return [f"r{inst.dst} = (uint8_t)(r{a} {_CMP_OP[inst.value]} r{b});"]
    if op == "cast":
        a = inst.args[0]
        src = rt[a]
        dst = inst.dst
        target = inst.type
        if src == target:
            return [f"r{dst} = r{a};"]
        if target == "float":
            return [f"r{dst} = (double)r{a};"]
        if target == "int":
            if src == "bool":
                return [f"r{dst} = (int64_t)(r{a} ? 1 : 0);"]
            if src == "float":
                return [f"r{dst} = core_f_to_i(r{a});"]
        if target == "bool":
            if src == "float":
                return [f"r{dst} = (uint8_t)(r{a} != 0.0);"]
            if src == "int":
                return [f"r{dst} = (uint8_t)(r{a} != 0);"]
        raise ValueError(f"unsupported cast {src} -> {target}")
    if op == "abs":
        a = inst.args[0]
        dst = inst.dst
        if inst.type == "int":
            if "no_overflow" in flags:
                return [f"r{dst} = (r{a} < 0 ? -r{a} : r{a});"]
            return [f"r{dst} = core_abs_i(r{a});"]
        return [f"r{dst} = fabs(r{a});"]
    if op == "len":
        return [f"r{inst.dst} = r{inst.args[0]}.len;"]
    if op == "index":
        base_t = rt[inst.args[0]]
        if "safe_index" in flags:
            return [f"r{inst.dst} = r{inst.args[0]}.data[r{inst.args[1]}];"]
        suffix = _list_suffix(base_t)
        return [f"r{inst.dst} = core_index_{suffix}(r{inst.args[0]}, r{inst.args[1]});"]
    if op == "setindex":
        base_t = rt[inst.args[0]]
        if "safe_index" in flags:
            return [f"r{inst.args[0]}.data[r{inst.args[1]}] = r{inst.args[2]};"]
        suffix = _list_suffix(base_t)
        return [f"core_setindex_{suffix}(r{inst.args[0]}, r{inst.args[1]}, r{inst.args[2]});"]
    if op == "list":
        dst = inst.dst
        ltype = inst.type or rt[dst]
        elem = _list_elem(ltype)
        suffix = _list_suffix(ltype)
        n = len(inst.args)
        if n == 0:
            return [f"r{dst} = core_new_list_{suffix}(0, NULL);"]
        counter[0] += 1
        tmp = f"_items{counter[0]}"
        ct = tenv.c_type(elem)
        vals = ", ".join(f"r{a}" for a in inst.args)
        return [
            "{",
            f"    {ct} {tmp}[] = {{ {vals} }};",
            f"    r{dst} = core_new_list_{suffix}({n}, {tmp});",
            "}",
        ]
    if op == "range_check":
        return [
            f"if (__builtin_expect(r{inst.args[0]} == 0, 0)) core_fail(\"core.runtime.range_step_zero\", \"range 步长不能为 0\");"
        ]
    if op == "print":
        a = inst.args[0]
        t = rt[a]
        if t == "int":
            return [f"core_print_i(r{a});"]
        if t == "float":
            return [f"core_print_f(r{a});"]
        if t == "bool":
            return [f"core_print_b(r{a});"]
        raise ValueError(f"unsupported print type {t}")
    if op == "record_new":
        rname = str(inst.value)
        decl = tenv.module.records[rname]
        rtype = inst.type or rt[inst.dst]
        inits = ", ".join(f".{field.name} = r{arg}" for field, arg in zip(decl.fields, inst.args))
        return [f"r{inst.dst} = ({tenv.c_type(rtype)}){{ {inits} }};"]
    if op == "field_get":
        return [f"r{inst.dst} = r{inst.args[0]}.{inst.value};"]
    if op == "field_set":
        return [f"r{inst.args[0]}.{inst.value} = r{inst.args[1]};"]
    if op == "variant_new":
        vname = str(inst.value)
        vtype = inst.type or rt[inst.dst]
        tag, info = tenv.variant_info(vtype, vname)
        fields = info["fields"]
        if fields:
            t = parse_ir_type(vtype)
            if t.kind in ("result", "option"):
                member = info["access"][0].split(".")[2]
                piece = f".u.{member} = r{inst.args[0]}"
            else:
                vdecl = next(v for v in tenv.module.enums[t.name].variants if v.name == vname)
                parts = ", ".join(f".{f.name} = r{a}" for f, a in zip(vdecl.fields, inst.args))
                piece = f".u.{vname} = {{ {parts} }}"
            return [f"r{inst.dst} = ({tenv.c_type(vtype)}){{ .tag = {tag}, {piece} }};"]
        return [f"r{inst.dst} = ({tenv.c_type(vtype)}){{ .tag = {tag} }};"]
    if op == "variant_tag":
        return [f"r{inst.dst} = (int64_t)r{inst.args[0]}.tag;"]
    if op == "variant_get":
        vname, idx_s = str(inst.value).split(":", 1)
        idx = int(idx_s)
        vtype = rt[inst.args[0]]
        suffix = tenv.access(vtype, vname, idx)
        return [f"r{inst.dst} = r{inst.args[0]}{suffix};"]
    if op == "extern":
        name = str(inst.value)
        if name == "print_int":
            return [f"core_print_i(r{inst.args[0]});"]
        if name == "print_float":
            return [f"core_print_f(r{inst.args[0]});"]
        if name == "print_bool":
            return [f"core_print_b(r{inst.args[0]});"]
        if name == "input_int":
            return [f"r{inst.dst} = core_input_i();"]
        if name == "input_float":
            return [f"r{inst.dst} = core_input_f();"]
        if name == "input_int_array":
            return [f"r{inst.dst} = core_input_int_array(r{inst.args[0]});"]
        if name == "input_float_array":
            return [f"r{inst.dst} = core_input_float_array(r{inst.args[0]});"]
        if name == "print_int_array":
            return [f"core_print_int_array(r{inst.args[0]});"]
        if name == "print_float_array":
            return [f"core_print_float_array(r{inst.args[0]});"]
        raise ValueError(f"unsupported extern {name}")
    if op == "call":
        fn_name = inst.value
        args = ", ".join(f"r{a}" for a in inst.args)
        return [f"r{inst.dst} = core_fn_{fn_name}({args});"]
    raise ValueError(f"unsupported IR instruction {op}")


def _gen_term(block: BasicBlock, fn: CoreFunction) -> list[str]:
    term: Optional[Term] = block.term
    if term is None:
        raise ValueError(f"block {block.id} missing terminator")
    if term.op == "jump":
        return [f"goto {term.target};"]
    if term.op == "branch":
        return [f"if (r{term.args[0]}) goto {term.targets[0]}; else goto {term.targets[1]};"]
    if term.op == "return":
        return [f"return r{term.args[0]};"]
    if term.op == "fail":
        code = term.target or "core.runtime.invalid_tag"
        return [f'core_fail("{code}", "Core-1 运行时错误");']
    raise ValueError(f"unsupported terminator {term.op}")


def _lowered_parts(module: CoreModule, tenv: "_TypeEnv", *, include_records: bool = True) -> list[str]:
    parts: list[str] = []
    typedefs = tenv.typedefs
    if not include_records and tenv.record_typedefs:
        record_set = set(tenv.record_typedefs)
        typedefs = [item for item in typedefs if item not in record_set]
    if typedefs:
        parts.append("/* Core-1 fixed-layout data types */")
        parts.extend(typedefs)
    parts.append("/* Core-1 lowered functions */")
    for fn in module.functions.values():
        parts.append(_function_signature(fn, tenv) + ";")
    counter = [0]
    safety = analyze_safety(module)
    for fn in module.functions.values():
        parts.append(_gen_function(fn, counter, safety, tenv))
    return parts


def generate_c(module: CoreModule) -> str:
    """Generate a self-contained C11 program for a Core-1 module."""

    if module.entry not in module.functions:
        raise ValueError(f"Core-1 entry function missing: {module.entry!r}")
    tenv = _TypeEnv(module)
    parts: list[str] = [_RUNTIME_PRELUDE]
    parts.extend(_lowered_parts(module, tenv))
    main_fn = module.functions[module.entry]
    ret_c = tenv.c_type(main_fn.ret_type)
    if main_fn.ret_type == "int":
        writer = "core_write_result_int"
    elif main_fn.ret_type == "float":
        writer = "core_write_result_float"
    elif main_fn.ret_type == "bool":
        writer = "core_write_result_bool"
    else:
        raise ValueError(f"main must return scalar, got {main_fn.ret_type}")
    parts.append(
        f"""
int main(void) {{
    core_last_err_code = NULL;
    core_last_err_msg = "";
    core_ctx_active = 1;
    core_ctx.err_code = NULL;
    core_ctx.err_msg = "";
    core_ctx.allocs = NULL;
    if (setjmp(core_ctx.jmp) != 0) {{
        fprintf(stderr, "%s: %s\\n", core_ctx.err_code ? core_ctx.err_code : "core.runtime.unknown", core_ctx.err_msg ? core_ctx.err_msg : "");
        core_cleanup();
        core_ctx_active = 0;
        return 1;
    }}
    {ret_c} core_result = core_fn_{module.entry}();
    {writer}(core_result);
    core_cleanup();
    core_ctx_active = 0;
    return 0;
}}
"""
    )
    return "\n".join(parts)


_ABI_VERSION = 1
_ABI_SCALAR_C = {"int": "int64_t", "float": "double", "bool": "uint8_t"}
_ABI_ARRAY_C = {"list[int]": "int64_t", "list[float]": "double", "list[bool]": "uint8_t"}
_ABI_LIST_SUFFIX = {"int": "i", "float": "f", "bool": "b"}


@dataclass
class LibraryCode:
    c_source: str
    header_source: str
    exports: list[dict]
    records: list[dict]


def _record_c_type(name: str) -> str:
    return f"CoreT_r_{name}"


def _record_abi_supported(module: CoreModule, name: str, visiting: Optional[set[str]] = None) -> bool:
    if name not in module.records:
        return False
    seen = set() if visiting is None else visiting
    if name in seen:
        return False
    seen.add(name)
    for field in module.records[name].fields:
        if field.type in _ABI_SCALAR_C:
            continue
        if field.type.startswith("record:"):
            if not _record_abi_supported(module, field.type[len("record:") :], seen):
                return False
            continue
        return False
    seen.remove(name)
    return True


def _abi_type_info(type_str: str, module: Optional[CoreModule] = None) -> Optional[dict]:
    if type_str in _ABI_SCALAR_C:
        return {"type": type_str, "shape": "scalar"}
    if type_str in _ABI_ARRAY_C:
        return {"type": type_str, "shape": "array", "element": type_str[5:-1]}
    if type_str.startswith("record:"):
        name = type_str[len("record:") :]
        if module is not None and _record_abi_supported(module, name):
            return {"type": type_str, "shape": "record", "name": name}
    return None


def _abi_exports(module: CoreModule) -> list[dict]:
    """Select pure, top-level Core-1 functions with ABI-v1-compatible types."""

    impure: set[str] = set()
    for name, fn in module.functions.items():
        if name == module.entry:
            impure.add(name)
        for block in fn.blocks:
            for inst in block.insts:
                if inst.op in ("print", "extern"):
                    impure.add(name)
    changed = True
    while changed:
        changed = False
        for name, fn in module.functions.items():
            if name in impure:
                continue
            for block in fn.blocks:
                for inst in block.insts:
                    if inst.op == "call" and inst.value in impure:
                        impure.add(name)
                        changed = True
                        break
                if name in impure:
                    break
    exports: list[dict] = []
    for name in sorted(module.functions):
        if name in impure:
            continue
        fn = module.functions[name]
        params = []
        supported = True
        for idx, preg in enumerate(fn.params):
            info = _abi_type_info(fn.reg_types[preg], module)
            if info is None:
                supported = False
                break
            params.append({"name": f"arg{idx}", **info})
        ret_info = _abi_type_info(fn.ret_type, module)
        if not supported or ret_info is None:
            continue
        exports.append(
            {
                "name": name,
                "symbol": f"keel_core1_fn_{name}",
                "params": params,
                "return": ret_info,
            }
        )
    return exports


def _abi_param_decls(info: dict) -> list[str]:
    args: list[str] = []
    for idx, param in enumerate(info["params"]):
        if param["shape"] == "scalar":
            args.append(f"{_ABI_SCALAR_C[param['type']]} arg{idx}")
        elif param["shape"] == "record":
            args.append(f"{_record_c_type(param['name'])} arg{idx}")
        else:
            elem = _ABI_ARRAY_C[param["type"]]
            args.extend([f"const {elem} *arg{idx}", f"int64_t arg{idx}_len"])
    ret = info["return"]
    if ret["shape"] == "scalar":
        args.append(f"{_ABI_SCALAR_C[ret['type']]} *out")
    elif ret["shape"] == "record":
        args.append(f"{_record_c_type(ret['name'])} *out")
    else:
        elem = _ABI_ARRAY_C[ret["type"]]
        args.extend([f"{elem} *out", "int64_t out_cap", "int64_t *out_len"])
    return args


def _abi_proto(info: dict) -> str:
    return f"int32_t {info['symbol']}({', '.join(_abi_param_decls(info))})"


def _generate_header(exports: list[dict], record_typedefs: list[str] | tuple[str, ...] = ()) -> str:
    lines = [
        "/* Generated by Keel Core-1 ABI v1. Do not edit by hand. */",
        "#ifndef KEEL_CORE1_H",
        "#define KEEL_CORE1_H",
        "#include <stddef.h>",
        "#include <stdint.h>",
        f"#define KEEL_CORE1_ABI_VERSION {_ABI_VERSION}",
        "#define KEEL_CORE1_OK 0",
        "#define KEEL_CORE1_ERR_RUNTIME 1",
        "#define KEEL_CORE1_ERR_INVALID_ARGUMENT 2",
        "#define KEEL_CORE1_ERR_BUFFER_TOO_SMALL 3",
        "#ifdef __cplusplus",
        'extern "C" {',
        "#endif",
        "int32_t keel_core1_abi_version(void);",
        "const char *keel_core1_last_error_code(void);",
        "const char *keel_core1_last_error_message(void);",
    ]
    if record_typedefs:
        lines.append("/* Fixed-layout Core-1 records (by-value ABI) */")
        lines.extend(record_typedefs)
    for info in exports:
        lines.append(_abi_proto(info) + ";")
    lines.extend(["#ifdef __cplusplus", "}", "#endif", "#endif /* KEEL_CORE1_H */", ""])
    return "\n".join(lines)


def _gen_abi_wrapper(info: dict) -> str:
    name = info["name"]
    params = info["params"]
    ret = info["return"]
    lines = [f"KEEL_CORE1_EXPORT {_abi_proto(info)} {{"]
    lines.append("    core_last_err_code = NULL;")
    lines.append('    core_last_err_msg = "";')
    if ret["shape"] in ("scalar", "record"):
        lines.append(
            '    if (out == NULL) { core_set_last_error("core.abi.null_argument", "输出指针不能为空"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }'
        )
    else:
        lines.append(
            '    if (out_len == NULL) { core_set_last_error("core.abi.null_argument", "输出长度指针不能为空"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }'
        )
        lines.append(
            '    if (out_cap < 0) { core_set_last_error("core.abi.invalid_argument", "输出容量不能为负"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }'
        )
        lines.append(
            '    if (out_cap > 0 && out == NULL) { core_set_last_error("core.abi.null_argument", "输出缓冲区指针不能为空"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }'
        )
    for idx, param in enumerate(params):
        if param["shape"] != "array":
            continue
        elem = _ABI_ARRAY_C[param["type"]]
        lines.append(
            f'    if (arg{idx}_len < 0) {{ core_set_last_error("core.abi.invalid_argument", "数组长度不能为负"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }}'
        )
        lines.append(
            f'    if (arg{idx}_len > 0 && arg{idx} == NULL) {{ core_set_last_error("core.abi.null_argument", "输入数组指针不能为空"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }}'
        )
        lines.append(
            f'    if (arg{idx}_len > (INT64_MAX / (int64_t)sizeof({elem}))) {{ core_set_last_error("core.abi.invalid_argument", "数组长度过大"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }}'
        )
    lines.append(
        '    if (core_ctx_active) { core_set_last_error("core.abi.reentrant", "同一线程不允许重入 Core-1 导出函数"); return KEEL_CORE1_ERR_INVALID_ARGUMENT; }'
    )
    lines.extend(
        [
            "    core_ctx_active = 1;",
            "    core_ctx.err_code = NULL;",
            '    core_ctx.err_msg = "";',
            "    core_ctx.allocs = NULL;",
            "    volatile int32_t status = KEEL_CORE1_ERR_RUNTIME;",
            "    if (setjmp(core_ctx.jmp) != 0) {",
            '        core_set_last_error(core_ctx.err_code ? core_ctx.err_code : "core.runtime.unknown", core_ctx.err_msg ? core_ctx.err_msg : "");',
            "        status = KEEL_CORE1_ERR_RUNTIME;",
            "    } else {",
        ]
    )
    call_args: list[str] = []
    for idx, param in enumerate(params):
        if param["shape"] in ("scalar", "record"):
            call_args.append(f"arg{idx}")
        else:
            suffix = _ABI_LIST_SUFFIX[param["element"]]
            # Core-1 param arrays are readonly; borrow the Host buffer directly
            # instead of copying it into the per-call arena.
            call_args.append(f"core_borrow_list_{suffix}(arg{idx}, arg{idx}_len)")
    joined = ", ".join(call_args)
    if ret["shape"] in ("scalar", "record"):
        lines.append(f"        *out = core_fn_{name}({joined});")
        lines.append("        status = KEEL_CORE1_OK;")
    else:
        list_c = _C_TYPE[ret["type"]]
        elem = _ABI_ARRAY_C[ret["type"]]
        lines.append(f"        {list_c} res = core_fn_{name}({joined});")
        lines.append("        *out_len = res.len;")
        lines.append("        if (res.len > 0 && (out == NULL || out_cap < res.len)) {")
        lines.append('            core_set_last_error("core.abi.buffer_too_small", "输出缓冲区容量不足");')
        lines.append("            status = KEEL_CORE1_ERR_BUFFER_TOO_SMALL;")
        lines.append("        } else {")
        lines.append(f"            if (res.len > 0) memcpy(out, res.data, (size_t)res.len * sizeof({elem}));")
        lines.append("            status = KEEL_CORE1_OK;")
        lines.append("        }")
    lines.extend(
        [
            "    }",
            "    core_cleanup();",
            "    core_ctx_active = 0;",
            "    return (int32_t)status;",
            "}",
        ]
    )
    return "\n".join(lines)


def generate_c_library(module: CoreModule) -> LibraryCode:
    """Generate a C11 shared library implementation + stable C header.

    Only pure, non-main Core-1 functions with Phase-1-compatible types are
    exported.  The executable code path in ``generate_c`` is unchanged in
    semantics and output protocol.
    """

    exports = _abi_exports(module)
    if not exports:
        raise ValueError("Core-1 模块没有可导出的纯函数（需非 main 且参数/返回为 int/float/bool、一维数值数组或固定字段 record）")
    tenv = _TypeEnv(module)
    records = [
        {
            "name": name,
            "fields": [{"name": field.name, "type": field.type} for field in module.records[name].fields],
        }
        for name in sorted(module.records)
        if _record_abi_supported(module, name)
    ]
    header = _generate_header(exports, tenv.record_typedefs)
    parts: list[str] = [
        _RUNTIME_PRELUDE,
        "",
        '#include "core1.h"',
        "",
        "/* Core-1 C ABI v1 exports (visibility-controlled) */",
        "#if defined(__GNUC__) || defined(__clang__)",
        '#define KEEL_CORE1_EXPORT __attribute__((visibility("default")))',
        "#else",
        "#define KEEL_CORE1_EXPORT",
        "#endif",
        f"#define KEEL_CORE1_ABI_VERSION {_ABI_VERSION}",
        "",
    ]
    parts.extend(_lowered_parts(module, tenv, include_records=False))
    parts.append(
        "\nKEEL_CORE1_EXPORT int32_t keel_core1_abi_version(void) { return KEEL_CORE1_ABI_VERSION; }\n"
        "KEEL_CORE1_EXPORT const char *keel_core1_last_error_code(void) { return core_last_err_code; }\n"
        'KEEL_CORE1_EXPORT const char *keel_core1_last_error_message(void) { return core_last_err_msg ? core_last_err_msg : ""; }'
    )
    for info in exports:
        parts.append(_gen_abi_wrapper(info))
    return LibraryCode(c_source="\n".join(parts), header_source=header, exports=exports, records=records)
