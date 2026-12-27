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

from . import platform_support

ABI = "keel-bc-v1"
ABI_V2 = "keel-bc-v2"
ABI_V3 = "keel-bc-v3"
MAX_ARGS = 4
MAX_OUT = 4


class BCCompileError(RuntimeError):
    """Raised when IR cannot be lowered/compiled into a native kernel."""


_PRELUDE = r"""#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <unistd.h>
#ifdef __APPLE__
#include <pthread/qos.h>
#endif
#ifdef _OPENMP
#include <omp.h>
#endif
#include <Python.h>
#ifndef _WIN32
#include <dlfcn.h>
#endif

#define KEEL_SHADOW_MAX_COLS 8
#define KEEL_SHADOW_MAX_COUNT 8
#define KEEL_POOL_MAX 8
#define KEEL_PARALLEL_MIN_N INT64_C(32768)

static void* keel_aligned_alloc(size_t bytes) {
    if (bytes == 0) bytes = 1;
    size_t extra = 64 + sizeof(void*);
    if (bytes > SIZE_MAX - extra) return NULL;
    void* raw = malloc(bytes + extra);
    if (!raw) return NULL;
    uintptr_t start = (uintptr_t)raw + sizeof(void*);
    uintptr_t aligned = (start + 63u) & ~(uintptr_t)63u;
    ((void**)aligned)[-1] = raw;
    memset((void*)aligned, 0, bytes);
    return (void*)aligned;
}

static void keel_aligned_free(void* ptr) {
    if (!ptr) return;
    free(((void**)ptr)[-1]);
}

/* View the contiguous PyObject* item array of an exact list or tuple.
   Returns NULL for non-sequences (out_is_tuple is set only on success). */
static const PyObject* const* keel_seq_items_view(PyObject* seq, Py_ssize_t* out_n,
                                                  int* out_is_tuple) {
    if (PyList_CheckExact(seq)) {
        *out_n = PyList_GET_SIZE(seq);
        *out_is_tuple = 0;
        return (const PyObject* const*)((PyListObject*)seq)->ob_item;
    }
    if (PyTuple_CheckExact(seq)) {
        *out_n = PyTuple_GET_SIZE(seq);
        *out_is_tuple = 1;
        return (const PyObject* const*)((PyTupleObject*)seq)->ob_item;
    }
    return NULL;
}

typedef struct {
    PyObject* seq;                 /* owned strong reference */
    int64_t len;
    int is_dict;
    int ncols;
    int watched;                   /* 1 when all row dicts are watched */
    uint64_t watch_epoch;          /* dict watcher epoch at build time */
    int64_t tags[KEEL_SHADOW_MAX_COLS];
    double* fcols[KEEL_SHADOW_MAX_COLS];
    int64_t* icols[KEEL_SHADOW_MAX_COLS];
    PyObject** rows;               /* owned row references, len entries */
    PyObject** vptrs[KEEL_SHADOW_MAX_COLS]; /* owned field refs (dict rows) */
    PyObject* keys[KEEL_SHADOW_MAX_COLS];   /* owned interned field keys */
    int nproj;                              /* materialized float*float columns */
    int64_t proj_a[KEEL_SHADOW_MAX_COLS];
    int64_t proj_b[KEEL_SHADOW_MAX_COLS];
    double* proj_vals[KEEL_SHADOW_MAX_COLS]; /* owned, 64-byte aligned */
} KeelShadow;

/* ---- M11-S4c generic object helpers (owned refs, GIL held) ---- */
static int keel_obj_unbox_f(PyObject* o, double* out) {
    if (o == NULL) return 0;
    if (PyFloat_CheckExact(o)) { *out = PyFloat_AS_DOUBLE(o); return 1; }
    if (PyLong_CheckExact(o)) {
        double d = PyLong_AsDouble(o);
        if (d == -1.0 && PyErr_Occurred()) { PyErr_Clear(); return 0; }
        *out = d; return 1;
    }
    PyErr_Clear();
    return 0;
}
static int keel_obj_truthy(PyObject* o, int64_t* out) {
    if (o == NULL) return 0;
    int r = PyObject_IsTrue(o);
    if (r < 0) { PyErr_Clear(); return 0; }
    *out = r ? 1 : 0;
    return 1;
}
static int keel_obj_or_default(PyObject* v, PyObject* dflt, PyObject** out) {
    if (v == NULL) return 0;
    int r = PyObject_IsTrue(v);
    if (r < 0) { PyErr_Clear(); return 0; }
    PyObject* chosen = r ? v : dflt;
    Py_INCREF(chosen);
    *out = chosen;
    return 1;
}
static int keel_obj_pack_tuple(int64_t n, PyObject** items, PyObject** out) {
    PyObject* t = PyTuple_New((Py_ssize_t)n);
    if (!t) {
        for (int64_t i = 0; i < n; i++) Py_XDECREF(items[i]);
        PyErr_Clear();
        return 0;
    }
    for (int64_t i = 0; i < n; i++) PyTuple_SET_ITEM(t, (Py_ssize_t)i, items[i]);
    *out = t;
    return 1;
}
static int keel_obj_get_item(PyObject* c, PyObject* key, PyObject** out) {
    if (c == NULL || key == NULL) return 0;
    PyObject* r = PyObject_GetItem(c, key);
    if (!r) { PyErr_Clear(); return 0; }
    *out = r;
    return 1;
}
static int keel_obj_get_item_i(PyObject* c, int64_t idx, PyObject** out) {
    if (c == NULL) return 0;
    Py_ssize_t i = (Py_ssize_t)idx;
    if (PyTuple_CheckExact(c)) {
        Py_ssize_t n = PyTuple_GET_SIZE(c);
        if (i < 0) i += n;
        if (i < 0 || i >= n) return 0;
        PyObject* item = PyTuple_GET_ITEM(c, i);
        Py_INCREF(item);
        *out = item;
        return 1;
    }
    if (PyList_CheckExact(c)) {
        Py_ssize_t n = PyList_GET_SIZE(c);
        if (i < 0) i += n;
        if (i < 0 || i >= n) return 0;
        PyObject* item = PyList_GET_ITEM(c, i);
        Py_INCREF(item);
        *out = item;
        return 1;
    }
    if (PyUnicode_CheckExact(c)) {
        Py_ssize_t n = PyUnicode_GET_LENGTH(c);
        if (i < 0) i += n;
        if (i < 0 || i >= n) return 0;
        PyObject* ch = PyUnicode_Substring(c, i, i + 1);
        if (!ch) { PyErr_Clear(); return 0; }
        *out = ch;
        return 1;
    }
    PyObject* k = PyLong_FromLongLong((long long)idx);
    if (!k) { PyErr_Clear(); return 0; }
    PyObject* r = PyObject_GetItem(c, k);
    Py_DECREF(k);
    if (!r) { PyErr_Clear(); return 0; }
    *out = r;
    return 1;
}
static int keel_obj_set_item(PyObject* c, PyObject* key, PyObject* val) {
    if (c == NULL || key == NULL || val == NULL) return 0;
    if (PyObject_SetItem(c, key, val) < 0) { PyErr_Clear(); return 0; }
    return 1;
}
static int keel_obj_pair_gt(PyObject* a, PyObject* b, int* out) {
    if (!PyTuple_CheckExact(a) || !PyTuple_CheckExact(b)) return 0;
    if (PyTuple_GET_SIZE(a) != 2 || PyTuple_GET_SIZE(b) != 2) return 0;
    PyObject* a0 = PyTuple_GET_ITEM(a, 0);
    PyObject* b0 = PyTuple_GET_ITEM(b, 0);
    if (PyFloat_CheckExact(a0) && PyFloat_CheckExact(b0)) {
        double x = PyFloat_AS_DOUBLE(a0);
        double y = PyFloat_AS_DOUBLE(b0);
        if (x != y) { *out = x > y; return 1; }
        PyObject* a1 = PyTuple_GET_ITEM(a, 1);
        PyObject* b1 = PyTuple_GET_ITEM(b, 1);
        if (PyLong_CheckExact(a1) && PyLong_CheckExact(b1)) {
            int overflow = 0;
            long long x1 = PyLong_AsLongLongAndOverflow(a1, &overflow);
            if (overflow) { PyErr_Clear(); return 0; }
            long long y1 = PyLong_AsLongLongAndOverflow(b1, &overflow);
            if (overflow) { PyErr_Clear(); return 0; }
            *out = x1 > y1;
            return 1;
        }
        int r = PyObject_RichCompareBool(a1, b1, Py_GT);
        if (r < 0) { PyErr_Clear(); return 0; }
        *out = r;
        return 1;
    }
    return 0;
}
static int keel_obj_max_update(PyObject** acc, PyObject* val);
static int keel_obj_max_update_pair_fi(PyObject** acc, double a, int64_t b) {
    if (acc == NULL) return 0;
    if (*acc == NULL || *acc == Py_None) {
        PyObject* t = PyTuple_New(2);
        if (!t) { PyErr_Clear(); return 0; }
        PyObject* o0 = PyFloat_FromDouble(a);
        PyObject* o1 = PyLong_FromLongLong((long long)b);
        if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
        PyTuple_SET_ITEM(t, 0, o0);
        PyTuple_SET_ITEM(t, 1, o1);
        Py_XDECREF(*acc);
        *acc = t;
        return 1;
    }
    if (PyTuple_CheckExact(*acc) && PyTuple_GET_SIZE(*acc) == 2) {
        PyObject* a0 = PyTuple_GET_ITEM(*acc, 0);
        PyObject* a1 = PyTuple_GET_ITEM(*acc, 1);
        if (PyFloat_CheckExact(a0) && PyLong_CheckExact(a1)) {
            double x = PyFloat_AS_DOUBLE(a0);
            int overflow = 0;
            long long y = PyLong_AsLongLongAndOverflow(a1, &overflow);
            if (!overflow) {
                if (a > x || (a == x && b > y)) {
                    PyObject* t = PyTuple_New(2);
                    if (!t) { PyErr_Clear(); return 0; }
                    PyObject* o0 = PyFloat_FromDouble(a);
                    PyObject* o1 = PyLong_FromLongLong((long long)b);
                    if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
                    PyTuple_SET_ITEM(t, 0, o0);
                    PyTuple_SET_ITEM(t, 1, o1);
                    Py_XDECREF(*acc);
                    *acc = t;
                }
                return 1;
            }
            PyErr_Clear();
        }
    }
    PyObject* t = PyTuple_New(2);
    if (!t) { PyErr_Clear(); return 0; }
    PyObject* o0 = PyFloat_FromDouble(a);
    PyObject* o1 = PyLong_FromLongLong((long long)b);
    if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
    PyTuple_SET_ITEM(t, 0, o0);
    PyTuple_SET_ITEM(t, 1, o1);
    int ok = keel_obj_max_update(acc, t);
    Py_DECREF(t);
    return ok;
}
static int keel_obj_max_update_pair_ii(PyObject** acc, int64_t a, int64_t b) {
    if (acc == NULL) return 0;
    if (*acc == NULL || *acc == Py_None) {
        PyObject* t = PyTuple_New(2);
        if (!t) { PyErr_Clear(); return 0; }
        PyObject* o0 = PyLong_FromLongLong((long long)a);
        PyObject* o1 = PyLong_FromLongLong((long long)b);
        if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
        PyTuple_SET_ITEM(t, 0, o0);
        PyTuple_SET_ITEM(t, 1, o1);
        Py_XDECREF(*acc);
        *acc = t;
        return 1;
    }
    if (PyTuple_CheckExact(*acc) && PyTuple_GET_SIZE(*acc) == 2) {
        PyObject* a0 = PyTuple_GET_ITEM(*acc, 0);
        PyObject* a1 = PyTuple_GET_ITEM(*acc, 1);
        if (PyLong_CheckExact(a0) && PyLong_CheckExact(a1)) {
            int ov1 = 0, ov2 = 0;
            long long x = PyLong_AsLongLongAndOverflow(a0, &ov1);
            long long y = PyLong_AsLongLongAndOverflow(a1, &ov2);
            if (!ov1 && !ov2) {
                if (a > x || (a == x && b > y)) {
                    PyObject* t = PyTuple_New(2);
                    if (!t) { PyErr_Clear(); return 0; }
                    PyObject* o0 = PyLong_FromLongLong((long long)a);
                    PyObject* o1 = PyLong_FromLongLong((long long)b);
                    if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
                    PyTuple_SET_ITEM(t, 0, o0);
                    PyTuple_SET_ITEM(t, 1, o1);
                    Py_XDECREF(*acc);
                    *acc = t;
                }
                return 1;
            }
            PyErr_Clear();
        }
    }
    PyObject* t = PyTuple_New(2);
    if (!t) { PyErr_Clear(); return 0; }
    PyObject* o0 = PyLong_FromLongLong((long long)a);
    PyObject* o1 = PyLong_FromLongLong((long long)b);
    if (!o0 || !o1) { Py_XDECREF(o0); Py_XDECREF(o1); Py_DECREF(t); PyErr_Clear(); return 0; }
    PyTuple_SET_ITEM(t, 0, o0);
    PyTuple_SET_ITEM(t, 1, o1);
    int ok = keel_obj_max_update(acc, t);
    Py_DECREF(t);
    return ok;
}
static int keel_obj_max_update(PyObject** acc, PyObject* val) {
    if (acc == NULL || val == NULL) return 0;
    if (*acc == NULL || *acc == Py_None) {
        Py_INCREF(val);
        Py_XDECREF(*acc);
        *acc = val;
        return 1;
    }
    int fast = 0;
    if (keel_obj_pair_gt(val, *acc, &fast)) {
        if (fast) {
            Py_INCREF(val);
            Py_XDECREF(*acc);
            *acc = val;
        }
        return 1;
    }
    int gt = PyObject_RichCompareBool(val, *acc, Py_GT);
    if (gt < 0) { PyErr_Clear(); return 0; }
    if (gt) {
        Py_INCREF(val);
        Py_XDECREF(*acc);
        *acc = val;
    }
    return 1;
}
static int keel_obj_dict_get(PyObject* obj, PyObject* key, PyObject* dflt, PyObject** out) {
    if (obj == NULL || !PyDict_CheckExact(obj) || key == NULL) return 0;
    PyObject* v = PyDict_GetItemWithError(obj, key);
    if (v == NULL) {
        if (PyErr_Occurred()) { PyErr_Clear(); return 0; }
        if (dflt == NULL) {
            Py_INCREF(Py_None);
            *out = Py_None;
        } else {
            Py_INCREF(dflt);
            *out = dflt;
        }
        return 1;
    }
    Py_INCREF(v);
    *out = v;
    return 1;
}
static int keel_obj_list_append(PyObject* obj, PyObject* val) {
    if (obj == NULL || !PyList_CheckExact(obj) || val == NULL) return 0;
    if (PyList_Append(obj, val) < 0) { PyErr_Clear(); return 0; }
    return 1;
}
static int keel_obj_unbox_i(PyObject* o, int64_t* out) {
    if (o == NULL || !PyLong_CheckExact(o)) return 0;
    int overflow = 0;
    long long v = PyLong_AsLongLongAndOverflow(o, &overflow);
    if (overflow || (v == -1 && PyErr_Occurred())) { PyErr_Clear(); return 0; }
    *out = (int64_t)v;
    return 1;
}
typedef struct {
    const KeelShadow* shadow;
    int64_t row;
} KeelRecord;

typedef struct {
    int64_t start;
    int64_t count;
    const PyObject* base;
    int64_t stride;
} KeelNumRun;

typedef struct {
    PyObject* seq;       /* owned strong reference */
    int64_t len;
    int is_tuple;
    int items_owned;     /* 1 for list rows (prevents address-reuse aliasing) */
    PyObject** items;    /* copy of the live PyObject* item view (owned) */
    double* fvals;       /* 64-byte aligned contiguous values */
    KeelNumRun* runs;    /* optional exact affine runs over `items` */
    int64_t nruns;
    uint64_t* posmask;   /* bit i = (fvals[i] > 0.0), exact */
    uint64_t* negmask;   /* bit i = (fvals[i] < 0.0), exact */
    int64_t nmask;
} KeelNumCache;

typedef struct {
    KeelShadow* shadows[KEEL_SHADOW_MAX_COUNT];
    KeelNumCache* nums[KEEL_SHADOW_MAX_COUNT];
    int count;
    int nnums;
    int num_evict;      /* rotating victim slot when nums[] is full */
} KeelCtx;

static KeelCtx _keel_global_ctx;

#if PY_VERSION_HEX >= 0x030C0000
static int _keel_watch_id = -2;    /* -2 uninitialized, -1 unavailable */
static uint64_t _keel_watch_epoch = 0;
/* Process-wide watch hub: kernel libraries are loaded RTLD_GLOBAL and export
   keel_hub_*_global. Every library resolves the same (first loaded) hub via
   the default global symbol table, so one PyDict watcher id covers all kernels; CPython
   only allows a handful of watcher ids per interpreter. NULL => standalone
   per-library watcher fallback. */
typedef struct KeelHubNode {
    uint64_t* epoch;
    struct KeelHubNode* next;
} KeelHubNode;
static KeelHubNode* _keel_hub_head = NULL;
static int _keel_hub_wid = -2;
static uint64_t* (*_keel_hub_register)(uint64_t*) = NULL;
static int (*_keel_hub_watch)(PyObject*) = NULL;
static int _keel_hub_registered = 0;
static int _keel_hub_resolved = 0;

static int keel_hub_cb(PyDict_WatchEvent event, PyObject* dict,
                       PyObject* key, PyObject* new_value) {
    (void)event; (void)dict; (void)key; (void)new_value;
    for (KeelHubNode* n = _keel_hub_head; n; n = n->next) {
        if (n->epoch) (*n->epoch)++;
    }
    return 0;
}

void* keel_hub_register_global(void* epoch) {
    KeelHubNode* node = (KeelHubNode*)malloc(sizeof(KeelHubNode));
    if (!node) return NULL;
    node->epoch = (uint64_t*)epoch;
    node->next = _keel_hub_head;
    _keel_hub_head = node;
    return epoch;
}

int keel_hub_watch_global(PyObject* dict) {
    if (_keel_hub_wid == -2) {
        _keel_hub_wid = PyDict_AddWatcher(keel_hub_cb);
        if (_keel_hub_wid < 0) { PyErr_Clear(); _keel_hub_wid = -1; }
    }
    if (_keel_hub_wid < 0) return -1;
    if (PyDict_Watch(_keel_hub_wid, dict) != 0) {
        PyErr_Clear();
        return -1;
    }
    return 0;
}

static void keel_hub_resolve(void) {
    if (_keel_hub_resolved) return;
    _keel_hub_resolved = 1;
#ifndef _WIN32
    void* reg = dlsym(RTLD_DEFAULT, "keel_hub_register_global");
    void* watch = dlsym(RTLD_DEFAULT, "keel_hub_watch_global");
    if (reg && watch) {
        _keel_hub_register = (uint64_t* (*)(uint64_t*))reg;
        _keel_hub_watch = (int (*)(PyObject*))watch;
    }
#endif
}

static int keel_dict_watch_cb(PyDict_WatchEvent event, PyObject* dict,
                              PyObject* key, PyObject* new_value) {
    (void)event; (void)dict; (void)key; (void)new_value;
    _keel_watch_epoch++;
    return 0;
}
#else
static uint64_t* (*_keel_hub_register)(uint64_t*) = NULL;
static int (*_keel_hub_watch)(PyObject*) = NULL;
static int _keel_hub_registered = 0;
static void keel_hub_resolve(void) {}
#endif

typedef struct {
    PyObject* seq;
    Py_ssize_t len;
    Py_ssize_t idx;
    int is_tuple;
    int is_str;
    int str_ascii;
    int str_kind;
    const void* str_data;
    const KeelShadow* shadow;
} KeelIter;

typedef struct {
    int64_t cur;
    int64_t stop;
    int64_t step;
} KeelRange;

typedef struct {
    int64_t* data;
    int64_t len;
    int64_t cap;
} KeelIntVec;

static void keel_num_free(KeelNumCache* c);

static void keel_shadow_free(KeelShadow* s) {
    if (!s) return;
    /* Row dicts stay watched for the lifetime of this kernel library: the
       watcher is a one-bit mutation signal, not a per-shadow subscription,
       and CPython clears it automatically when a dict is deallocated. */
    for (int j = 0; j < KEEL_SHADOW_MAX_COLS; j++) {
        if (s->fcols[j]) keel_aligned_free(s->fcols[j]);
        if (s->icols[j]) keel_aligned_free(s->icols[j]);
        if (s->vptrs[j]) {
            for (int64_t i = 0; i < s->len; i++) Py_XDECREF(s->vptrs[j][i]);
            free(s->vptrs[j]);
        }
        Py_XDECREF(s->keys[j]);
        if (s->proj_vals[j]) keel_aligned_free(s->proj_vals[j]);
    }
    if (s->rows) {
        for (int64_t i = 0; i < s->len; i++) Py_XDECREF(s->rows[i]);
        free(s->rows);
    }
    Py_XDECREF(s->seq);
    free(s);
}

static void keel_ctx_free(KeelCtx* ctx) {
    if (!ctx) return;
    for (int i = 0; i < ctx->count; i++) {
        keel_shadow_free(ctx->shadows[i]);
        ctx->shadows[i] = NULL;
    }
    for (int i = 0; i < ctx->nnums; i++) {
        keel_num_free(ctx->nums[i]);
        ctx->nums[i] = NULL;
    }
    ctx->count = 0;
    ctx->nnums = 0;
    ctx->num_evict = 0;
}

static KeelShadow* keel_shadow_alloc(int64_t len, int is_dict, int ncols, const int64_t* tags) {
    if (ncols < 1 || ncols > KEEL_SHADOW_MAX_COLS || len < 0) return NULL;
    if ((uint64_t)len > (uint64_t)(SIZE_MAX / sizeof(int64_t))) return NULL;
    KeelShadow* s = (KeelShadow*)calloc(1, sizeof(KeelShadow));
    if (!s) return NULL;
    s->len = len;
    s->is_dict = is_dict;
    s->ncols = ncols;
    size_t n = (size_t)(len > 0 ? len : 1);
    if (len > 0) {
        s->rows = (PyObject**)calloc((size_t)len, sizeof(PyObject*));
        if (!s->rows) { keel_shadow_free(s); return NULL; }
    }
    for (int j = 0; j < ncols; j++) {
        s->tags[j] = tags[j];
        if (tags[j] == 0) {
            s->fcols[j] = (double*)keel_aligned_alloc(n * sizeof(double));
            if (!s->fcols[j]) { keel_shadow_free(s); return NULL; }
        } else if (tags[j] == 1 || tags[j] == 2) {
            s->icols[j] = (int64_t*)keel_aligned_alloc(n * sizeof(int64_t));
            if (!s->icols[j]) { keel_shadow_free(s); return NULL; }
        } else {
            keel_shadow_free(s); return NULL;
        }
        if (is_dict && len > 0) {
            s->vptrs[j] = (PyObject**)calloc((size_t)len, sizeof(PyObject*));
            if (!s->vptrs[j]) { keel_shadow_free(s); return NULL; }
        }
    }
    return s;
}

static int keel_shadow_put(KeelShadow* s, int64_t row, int col, PyObject* v) {
    if (s->tags[col] == 0) {
        if (!PyFloat_CheckExact(v)) return 0;
        s->fcols[col][row] = PyFloat_AS_DOUBLE(v);
        return 1;
    }
    if (s->tags[col] == 1) {
        if (!PyLong_CheckExact(v)) return 0;
        int overflow = 0;
        long long value = PyLong_AsLongLongAndOverflow(v, &overflow);
        if (overflow || (value == -1 && PyErr_Occurred())) {
            PyErr_Clear();
            return 0;
        }
        s->icols[col][row] = (int64_t)value;
        return 1;
    }
    if (s->tags[col] == 2) {
        if (!PyBool_Check(v)) return 0;
        s->icols[col][row] = (v == Py_True) ? 1 : 0;
        return 1;
    }
    return 0;
}

static int keel_shadow_build_dict(KeelShadow** out, PyObject* seq,
                                  const char* const* names, const int64_t* tags, int ncols) {
    Py_ssize_t n;
    int is_tuple;
    if (PyList_CheckExact(seq)) { n = PyList_GET_SIZE(seq); is_tuple = 0; }
    else if (PyTuple_CheckExact(seq)) { n = PyTuple_GET_SIZE(seq); is_tuple = 1; }
    else return 0;
    KeelShadow* s = keel_shadow_alloc((int64_t)n, 1, ncols, tags);
    if (!s) return 0;
    int ok = 1;
    for (int j = 0; j < ncols; j++) {
        s->keys[j] = PyUnicode_InternFromString(names[j]);
        if (!s->keys[j]) { ok = 0; break; }
    }
    const unsigned full_mask = (ncols >= 31) ? 0xffffffffu : ((1u << ncols) - 1u);
    for (Py_ssize_t row = 0; row < n && ok; row++) {
        PyObject* item = is_tuple ? PyTuple_GET_ITEM(seq, row) : PyList_GET_ITEM(seq, row);
        if (!PyDict_CheckExact(item)) { ok = 0; break; }
        s->rows[row] = item;
        Py_INCREF(item);
        unsigned seen = 0;
        Py_ssize_t pos = 0;
        PyObject* key;
        PyObject* v;
        while (PyDict_Next(item, &pos, &key, &v)) {
            int col = -1;
            /* Dict literal keys are interned: pointer equality is the fast path. */
            for (int j = 0; j < ncols; j++) {
                if (key == s->keys[j]) { col = j; break; }
            }
            if (col < 0 && PyUnicode_Check(key)) {
                for (int j = 0; j < ncols; j++) {
                    if (!(seen & (1u << j))) {
                        int eq = PyObject_RichCompareBool(key, s->keys[j], Py_EQ);
                        if (eq < 0) { PyErr_Clear(); ok = 0; break; }
                        if (eq) { col = j; break; }
                    }
                }
            }
            if (!ok) break;
            if (col >= 0) {
                if (s->tags[col] == 0 && PyFloat_CheckExact(v)) {
                    s->fcols[col][row] = PyFloat_AS_DOUBLE(v);
                } else if (!keel_shadow_put(s, (int64_t)row, col, v)) {
                    ok = 0;
                    break;
                }
                s->vptrs[col][row] = v;
                Py_INCREF(v);
                seen |= (1u << col);
            }
        }
        if (!ok || seen != full_mask) { ok = 0; break; }
    }
    if (!ok) { keel_shadow_free(s); return 0; }
    s->seq = seq;
    Py_INCREF(seq);
#if PY_VERSION_HEX >= 0x030C0000
    const char* _no_watch = getenv("KEEL_NO_DICT_WATCH");
    keel_hub_resolve();
    if (!(_no_watch && _no_watch[0] == '1')) {
        int _wid = -1;
        if (_keel_hub_watch) {
            if (!_keel_hub_registered && _keel_hub_register &&
                _keel_hub_register(&_keel_watch_epoch)) {
                _keel_hub_registered = 1;
            }
            _wid = _keel_hub_registered ? 0 : -1;
        } else {
            if (_keel_watch_id == -2) {
                _keel_watch_id = PyDict_AddWatcher(keel_dict_watch_cb);
                if (_keel_watch_id < 0) { PyErr_Clear(); _keel_watch_id = -1; }
            }
            _wid = _keel_watch_id;
        }
        if (_wid >= 0) {
            Py_ssize_t watched = 0;
            int all = 1;
            for (Py_ssize_t row = 0; row < n; row++) {
                int rc = _keel_hub_watch
                    ? _keel_hub_watch(s->rows[row])
                    : PyDict_Watch(_wid, s->rows[row]);
                if (rc != 0) {
                    PyErr_Clear();
                    all = 0;
                    break;
                }
                watched++;
            }
            (void)watched;
            if (all) {
                s->watched = 1;
                s->watch_epoch = _keel_watch_epoch;
            }
        }
    }
#endif
    *out = s;
    return 1;
}

static int keel_shadow_build_tuple(KeelShadow** out, PyObject* seq,
                                   const int64_t* tags, int ncols) {
    Py_ssize_t n;
    int is_tuple;
    if (PyList_CheckExact(seq)) { n = PyList_GET_SIZE(seq); is_tuple = 0; }
    else if (PyTuple_CheckExact(seq)) { n = PyTuple_GET_SIZE(seq); is_tuple = 1; }
    else return 0;
    KeelShadow* s = keel_shadow_alloc((int64_t)n, 0, ncols, tags);
    if (!s) return 0;
    int ok = 1;
    for (Py_ssize_t row = 0; row < n && ok; row++) {
        PyObject* item = is_tuple ? PyTuple_GET_ITEM(seq, row) : PyList_GET_ITEM(seq, row);
        if (!PyTuple_CheckExact(item) || PyTuple_GET_SIZE(item) != ncols) {
            ok = 0;
            break;
        }
        s->rows[row] = item;
        Py_INCREF(item);
        for (int j = 0; j < ncols; j++) {
            PyObject* v = PyTuple_GET_ITEM(item, j);
            if (!keel_shadow_put(s, (int64_t)row, j, v)) { ok = 0; break; }
        }
    }
    if (!ok) { keel_shadow_free(s); return 0; }
    s->seq = seq;
    Py_INCREF(seq);
    *out = s;
    return 1;
}

/* True only when the live container still matches the cached shadow exactly.
   Row and value objects are held alive by the shadow, so pointer equality is
   sufficient for immutable scalar values; any replacement or list mutation
   invalidates the cache and forces a rebuild. */
static int keel_shadow_validate(KeelShadow* s) {
    PyObject* seq = s->seq;
    if (!seq) return 0;
    Py_ssize_t n;
    int outer_tuple;
    if (PyList_CheckExact(seq)) { n = PyList_GET_SIZE(seq); outer_tuple = 0; }
    else if (PyTuple_CheckExact(seq)) { n = PyTuple_GET_SIZE(seq); outer_tuple = 1; }
    else return 0;
    if ((int64_t)n != s->len) return 0;
    const unsigned full_mask = (s->ncols >= 31)
        ? 0xffffffffu
        : ((1u << s->ncols) - 1u);
    for (Py_ssize_t row = 0; row < n; row++) {
        PyObject* item = outer_tuple ? PyTuple_GET_ITEM(seq, row) : PyList_GET_ITEM(seq, row);
        if (item != s->rows[row]) return 0;
        if (!s->is_dict) continue;
        unsigned seen = 0;
        Py_ssize_t pos = 0;
        PyObject* key;
        PyObject* v;
        while (PyDict_Next(item, &pos, &key, &v)) {
            int col = -1;
            for (int j = 0; j < s->ncols; j++) {
                if (key == s->keys[j]) { col = j; break; }
            }
            if (col < 0 && PyUnicode_Check(key)) {
                for (int j = 0; j < s->ncols; j++) {
                    if (!(seen & (1u << j))) {
                        int eq = PyObject_RichCompareBool(key, s->keys[j], Py_EQ);
                        if (eq < 0) { PyErr_Clear(); return 0; }
                        if (eq) { col = j; break; }
                    }
                }
            }
            if (col >= 0) {
                if (v != s->vptrs[col][row]) return 0;
                seen |= (1u << col);
            }
        }
        if (seen != full_mask) return 0;
    }
    return 1;
}

static int keel_shadow_same_rows(KeelShadow* s) {
    PyObject* seq = s->seq;
    if (!seq) return 0;
    Py_ssize_t n = 0;
    int is_tuple = 0;
    const PyObject* const* items = keel_seq_items_view(seq, &n, &is_tuple);
    if (!items && n != 0) return 0;
    if (!PyList_CheckExact(seq) && !PyTuple_CheckExact(seq)) return 0;
    if ((int64_t)n != s->len) return 0;
    if (n > 0 && s->rows &&
        memcmp(items, s->rows, (size_t)n * sizeof(PyObject*)) != 0)
        return 0;
    return 1;
}

static int keel_shadow_fast_valid(KeelShadow* s) {
    if (!keel_shadow_same_rows(s)) return 0;
    if (!s->is_dict) return 1; /* exact tuple rows are immutable */
#if PY_VERSION_HEX >= 0x030C0000
    if (s->watched && s->watch_epoch == _keel_watch_epoch) return 1;
#endif
    if (keel_shadow_validate(s)) {
#if PY_VERSION_HEX >= 0x030C0000
        if (s->watched) s->watch_epoch = _keel_watch_epoch;
#endif
        return 1;
    }
    return 0;
}

static KeelShadow* keel_shadow_get(KeelCtx* ctx, PyObject* seq, int is_dict,
                                   const char* const* names, const int64_t* tags, int ncols) {
    if (!ctx || ncols < 1 || ncols > KEEL_SHADOW_MAX_COLS) return NULL;
    for (int i = 0; i < ctx->count; i++) {
        KeelShadow* s = ctx->shadows[i];
        if (!s || s->seq != seq || s->is_dict != is_dict || s->ncols != ncols) continue;
        int same = 1;
        for (int j = 0; j < ncols; j++) {
            if (s->tags[j] != tags[j]) { same = 0; break; }
        }
        if (!same) continue;
        if (keel_shadow_fast_valid(s)) return s;
        KeelShadow* fresh = NULL;
        int ok = is_dict
            ? keel_shadow_build_dict(&fresh, seq, names, tags, ncols)
            : keel_shadow_build_tuple(&fresh, seq, tags, ncols);
        if (!ok || !fresh) return NULL;
        keel_shadow_free(s);
        ctx->shadows[i] = fresh;
        return fresh;
    }
    if (ctx->count >= KEEL_SHADOW_MAX_COUNT) return NULL;
    KeelShadow* s = NULL;
    int ok = is_dict
        ? keel_shadow_build_dict(&s, seq, names, tags, ncols)
        : keel_shadow_build_tuple(&s, seq, tags, ncols);
    if (!ok || !s) return NULL;
    ctx->shadows[ctx->count++] = s;
    return s;
}

/* Materialized float*float projection for record sum fast loops.
   `row["a"] * row["b"]` in IEEE double is a deterministic rounded product;
   caching it turns two 320 KB column streams into one while returning the
   exact same per-row double (and the shadow is rebuilt whenever live rows
   change). Returns a 64-byte aligned array of length s->len. */
static double* keel_shadow_proj_get(KeelShadow* s, int64_t a, int64_t b) {
    if (!s || a < 0 || b < 0 || a >= s->ncols || b >= s->ncols) return NULL;
    if (s->tags[a] != 0 || s->tags[b] != 0) return NULL;
    if (!s->fcols[a] || !s->fcols[b]) return NULL;
    for (int j = 0; j < s->nproj; j++) {
        if (s->proj_a[j] == a && s->proj_b[j] == b) return s->proj_vals[j];
    }
    if (s->nproj >= KEEL_SHADOW_MAX_COLS) return NULL;
    int64_t len = s->len;
    double* vals = (double*)keel_aligned_alloc((size_t)(len > 0 ? len : 1) * sizeof(double));
    if (!vals) return NULL;
    const double* ca = s->fcols[a];
    const double* cb = s->fcols[b];
    for (int64_t i = 0; i < len; i++) vals[i] = ca[i] * cb[i];
    int slot = s->nproj++;
    s->proj_a[slot] = a;
    s->proj_b[slot] = b;
    s->proj_vals[slot] = vals;
    return vals;
}

/* ------------------------------------------------------------------ */
/* M6-S8: contiguous numeric cache for vectorized float reductions     */
/* ------------------------------------------------------------------ */

static void keel_num_free(KeelNumCache* c) {
    if (!c) return;
    if (c->items_owned && c->items) {
        for (int64_t i = 0; i < c->len; i++) Py_XDECREF(c->items[i]);
    }
    free(c->items);
    free(c->runs);
    free(c->posmask);
    free(c->negmask);
    keel_aligned_free(c->fvals);
    Py_XDECREF(c->seq);
    free(c);
}

/* CPython allocates a list of floats from pymalloc pools, so consecutive
   PyFloat objects usually sit at a constant address stride (32 bytes) with a
   jump every pool boundary. Compressing the cached pointer sequence into
   affine runs lets validation read the live list pointer array once (instead
   of comparing it against a second 1.6 MB pointer array). The fallback is
   the exact item-array memcmp; both are lossless. */
static int keel_num_build_runs(KeelNumCache* c, const PyObject* const* raw) {
    if (c->len < 2 || c->is_tuple) return 0;
    int64_t max_runs = c->len / 8;
    if (max_runs < 1) return 0;
    KeelNumRun* runs = (KeelNumRun*)malloc((size_t)(max_runs + 1) * sizeof(KeelNumRun));
    if (!runs) return 0;
    int64_t nr = 0;
    int64_t start = 0;
    const PyObject* base = raw[0];
    int64_t count = 1;
    int64_t stride = 0;
    int have_stride = 0;
    for (int64_t i = 1; i < c->len; i++) {
        const PyObject* p = raw[i];
        if (!have_stride) {
            stride = (int64_t)((intptr_t)p - (intptr_t)base);
            have_stride = 1;
            count++;
            continue;
        }
        const PyObject* expect = (const PyObject*)((uintptr_t)base +
            (uint64_t)stride * (uint64_t)count);
        if (p == expect) {
            count++;
            continue;
        }
        if (nr >= max_runs) { free(runs); return 0; }
        runs[nr].start = start;
        runs[nr].count = count;
        runs[nr].base = base;
        runs[nr].stride = stride;
        nr++;
        start = i;
        base = p;
        count = 1;
        stride = 0;
        have_stride = 0;
    }
    if (nr >= max_runs) { free(runs); return 0; }
    runs[nr].start = start;
    runs[nr].count = count;
    runs[nr].base = base;
    runs[nr].stride = stride;
    nr++;
    c->runs = runs;
    c->nruns = nr;
    return 1;
}

/* Exact validation of live pointers raw[start..end) against cached runs. */
static int keel_num_runs_match(const KeelNumRun* runs, int64_t nruns,
                               const PyObject* const* raw,
                               int64_t start, int64_t end) {
    if (start >= end) return 1;
    if (!runs || nruns <= 0) return 0;
    int64_t lo = 0, hi = nruns;
    while (lo < hi) {
        int64_t mid = lo + (hi - lo) / 2;
        if (runs[mid].start + runs[mid].count <= start) lo = mid + 1;
        else hi = mid;
    }
    int64_t i = start;
    for (int64_t r = lo; r < nruns && i < end; r++) {
        const KeelNumRun* run = &runs[r];
        int64_t rstart = run->start;
        int64_t rend = rstart + run->count;
        if (rend <= i) continue;
        int64_t a = i > rstart ? i : rstart;
        int64_t b = end < rend ? end : rend;
        int64_t n = b - a;
        uintptr_t step = (uintptr_t)run->stride;
        uintptr_t e0 = (uintptr_t)run->base + step * (uint64_t)(a - rstart);
        int64_t j = 0;
        int bad = 0;
        #if defined(__clang__)
        #pragma clang loop vectorize(enable) interleave(enable)
        #endif
        for (j = 0; j < n; j++) {
            bad |= ((uintptr_t)raw[a + j] != e0);
            e0 += step;
        }
        if (bad) return 0;
        i = b;
    }
    return i >= end;
}

static inline int64_t keel_mask_popcount(const uint64_t* mask,
                                           int64_t nmask,
                                           int64_t start, int64_t end) {
    if (!mask || start >= end || end > nmask * 64) return 0;
    int64_t w0 = start >> 6, w1 = (end - 1) >> 6;
    uint64_t first = ~UINT64_C(0) << (start & 63);
    uint64_t last = ~UINT64_C(0) >> (63 - ((end - 1) & 63));
    if (w0 == w1) {
        return (int64_t)__builtin_popcountll(mask[w0] & first & last);
    }
    int64_t c = (int64_t)__builtin_popcountll(mask[w0] & first);
    int64_t w = w0 + 1;
    uint64_t s0 = 0, s1 = 0, s2 = 0, s3 = 0;
    for (; w + 3 < w1; w += 4) {
        s0 += (uint64_t)__builtin_popcountll(mask[w]);
        s1 += (uint64_t)__builtin_popcountll(mask[w + 1]);
        s2 += (uint64_t)__builtin_popcountll(mask[w + 2]);
        s3 += (uint64_t)__builtin_popcountll(mask[w + 3]);
    }
    c += (int64_t)(s0 + s1 + s2 + s3);
    for (; w < w1; w++) c += (int64_t)__builtin_popcountll(mask[w]);
    c += (int64_t)__builtin_popcountll(mask[w1] & last);
    return c;
}

static KeelNumCache* keel_num_build(PyObject* seq) {
    Py_ssize_t n = 0;
    int is_tuple = 0;
    const PyObject* const* raw = keel_seq_items_view(seq, &n, &is_tuple);
    if (!PyList_CheckExact(seq) && !PyTuple_CheckExact(seq)) return NULL;
    if (!raw && n != 0) return NULL;
    if (n < 0 || (uint64_t)n > (uint64_t)(SIZE_MAX / sizeof(PyObject*))) return NULL;
    for (Py_ssize_t i = 0; i < n; i++) {
        if (!PyFloat_CheckExact(raw[i])) return NULL;
    }
    KeelNumCache* c = (KeelNumCache*)calloc(1, sizeof(KeelNumCache));
    if (!c) return NULL;
    c->seq = seq;
    Py_INCREF(seq);
    c->len = (int64_t)n;
    c->is_tuple = is_tuple;
    c->fvals = (double*)keel_aligned_alloc((size_t)(n > 0 ? n : 1) * sizeof(double));
    if (!c->fvals) { keel_num_free(c); return NULL; }
    if (n > 0) {
        c->items = (PyObject**)malloc((size_t)n * sizeof(PyObject*));
        if (!c->items) { keel_num_free(c); return NULL; }
        memcpy(c->items, raw, (size_t)n * sizeof(PyObject*));
        if (!is_tuple) {
            c->items_owned = 1;
            for (Py_ssize_t i = 0; i < n; i++) Py_INCREF(c->items[i]);
        }
        for (Py_ssize_t i = 0; i < n; i++) {
            c->fvals[i] = PyFloat_AS_DOUBLE(raw[i]);
        }
        c->nmask = (n + 63) / 64;
        c->posmask = (uint64_t*)calloc((size_t)c->nmask, sizeof(uint64_t));
        c->negmask = (uint64_t*)calloc((size_t)c->nmask, sizeof(uint64_t));
        if (!c->posmask || !c->negmask) { keel_num_free(c); return NULL; }
        for (Py_ssize_t i = 0; i < n; i++) {
            double v = c->fvals[i];
            if (v > 0.0) c->posmask[i >> 6] |= UINT64_C(1) << (i & 63);
            if (v < 0.0) c->negmask[i >> 6] |= UINT64_C(1) << (i & 63);
        }
        if (!is_tuple) {
            (void)keel_num_build_runs(c, raw);
        }
    }
    return c;
}

/* validate=1: check list item pointers (memcmp) and rebuild on any change.
   validate=0: only check the sequence identity/length; callers must validate
   list item slices themselves (parallel shards do this with memcmp). */
static KeelNumCache* keel_num_get(KeelCtx* ctx, PyObject* seq, int validate) {
    if (!ctx || !seq) return NULL;
    if (!PyList_CheckExact(seq) && !PyTuple_CheckExact(seq)) return NULL;
    for (int i = 0; i < ctx->nnums; i++) {
        KeelNumCache* c = ctx->nums[i];
        if (!c || c->seq != seq) continue;
        Py_ssize_t n = 0;
        int is_tuple = 0;
        const PyObject* const* raw = keel_seq_items_view(seq, &n, &is_tuple);
        int same = ((int64_t)n == c->len);
        if (same && validate && !(c->is_tuple) && n > 0) {
            if (c->runs && c->nruns > 0) {
                same = keel_num_runs_match(c->runs, c->nruns, raw, 0, (int64_t)n);
            } else {
                const void* cached = c->items;
                if (!cached || memcmp(raw, cached, (size_t)n * sizeof(PyObject*)) != 0) {
                    same = 0;
                }
            }
        }
        if (same) return c;
        KeelNumCache* fresh = keel_num_build(seq);
        if (!fresh) return NULL;
        keel_num_free(c);
        ctx->nums[i] = fresh;
        return fresh;
    }
    KeelNumCache* fresh = keel_num_build(seq);
    if (!fresh) return NULL;
    int slot;
    if (ctx->nnums < KEEL_SHADOW_MAX_COUNT) {
        slot = ctx->nnums++;
    } else {
        /* Rotate the victim so two distinct sequences fetched in one kernel
           call (nested loops fetch outer + inner columns) never evict the
           slot just returned earlier in the same call. */
        slot = ctx->num_evict;
        ctx->num_evict = (slot + 1) % KEEL_SHADOW_MAX_COUNT;
        keel_num_free(ctx->nums[slot]);
    }
    ctx->nums[slot] = fresh;
    return fresh;
}

/* ------------------------------------------------------------------ */
/* M6-S8: persistent pthread worker pool for reduction shards          */
/* ------------------------------------------------------------------ */

typedef void (*KeelShardFn)(void* arg, int tid);

#if defined(__aarch64__) || defined(__arm__)
#define KEEL_CPU_RELAX() __asm__ __volatile__("yield" ::: "memory")
#elif defined(__x86_64__) || defined(__i386__)
#define KEEL_CPU_RELAX() __builtin_ia32_pause()
#else
#define KEEL_CPU_RELAX() ((void)0)
#endif

#ifndef KEEL_POOL_SPIN
#define KEEL_POOL_SPIN 2000000
#endif

typedef struct {
    pthread_mutex_t mu;
    pthread_cond_t cv;
    pthread_t threads[KEEL_POOL_MAX];
    int nworkers;
    int init_state;            /* 0 uninitialized, 1 ready, -1 disabled */
    uint64_t gen;
    KeelShardFn fn;
    void* arg;
    int active;                /* workers still running the current gen */
    int sleepers;              /* workers parked on cv */
} KeelPool;

static KeelPool _keel_pool = {
    .mu = PTHREAD_MUTEX_INITIALIZER,
    .cv = PTHREAD_COND_INITIALIZER,
};

static int keel_parallel_disabled(void) {
    const char* fail = getenv("KEEL_PARALLEL_FAIL");
    if (fail && fail[0] == '1') return 1;
    const char* flag = getenv("KEEL_PARALLEL");
    if (flag && (flag[0] == '0' || strcmp(flag, "false") == 0)) return 1;
    const char* shards = getenv("KEEL_PARALLEL_SHARDS");
    if (shards && atoi(shards) <= 1) return 1;
    return 0;
}

/* Workers spin briefly between dispatches (keeps wake-up latency at a few
   hundred nanoseconds for back-to-back kernel calls) and park on the condvar
   after KEEL_POOL_SPIN relax iterations so idle processes do not burn CPU. */
static void* keel_pool_worker(void* argp) {
    int idx = (int)(intptr_t)argp;
    KeelPool* pool = &_keel_pool;
    uint64_t seen = 0;
#ifdef __APPLE__
    /* Ask macOS to keep pool workers on performance cores; without this they
       inherit the default QoS and are frequently parked on E-cores or
       deprioritized mid-shard, producing millisecond-scale stragglers. */
    (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
#endif
    for (;;) {
        uint64_t g = __atomic_load_n(&pool->gen, __ATOMIC_ACQUIRE);
        if (g == seen) {
            int spins = 0;
            while ((g = __atomic_load_n(&pool->gen, __ATOMIC_ACQUIRE)) == seen
                   && spins < KEEL_POOL_SPIN) {
                KEEL_CPU_RELAX();
                spins++;
            }
            if (g == seen) {
                pthread_mutex_lock(&pool->mu);
                __atomic_fetch_add(&pool->sleepers, 1, __ATOMIC_SEQ_CST);
                while ((g = __atomic_load_n(&pool->gen, __ATOMIC_SEQ_CST)) == seen) {
                    pthread_cond_wait(&pool->cv, &pool->mu);
                }
                __atomic_fetch_sub(&pool->sleepers, 1, __ATOMIC_SEQ_CST);
                pthread_mutex_unlock(&pool->mu);
            }
        }
        seen = g;
        KeelShardFn fn = pool->fn;
        void* arg = pool->arg;
        fn(arg, idx + 1);
        __atomic_fetch_sub(&pool->active, 1, __ATOMIC_RELEASE);
    }
    return NULL;
}

static void keel_pool_init(void) {
    KeelPool* pool = &_keel_pool;
    if (pool->init_state != 0) return;
    pool->init_state = -1;
#ifdef __APPLE__
    /* Caller thread: ask for the same performance-core placement as the
       workers, otherwise default-QoS execution drifts between P and E cores
       and back-to-back kernel latency varies by >2x. */
    (void)pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
#endif
    if (keel_parallel_disabled()) return;
    int nshards = 0;
    const char* env_shards = getenv("KEEL_PARALLEL_SHARDS");
    if (env_shards && env_shards[0]) {
        nshards = atoi(env_shards);
    } else {
        long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
        /* Keep the default shard set small enough that every worker stays
           resident on a performance core; more shards are available through
           KEEL_PARALLEL_SHARDS for workloads that want them. */
        nshards = ncpu > 1 ? (int)ncpu : 2;
        if (nshards > 4) nshards = 4;
    }
    if (nshards < 2) return;
    if (nshards > KEEL_POOL_MAX) nshards = KEEL_POOL_MAX;
    int want = nshards - 1;
    pthread_attr_t attr;
    int have_attr = pthread_attr_init(&attr) == 0;
    if (have_attr) {
        (void)pthread_attr_setstacksize(&attr, 256 * 1024);
    }
    int created = 0;
    for (int i = 0; i < want; i++) {
        if (pthread_create(&pool->threads[i], have_attr ? &attr : NULL,
                           keel_pool_worker, (void*)(intptr_t)i) != 0) {
            break;
        }
        created++;
    }
    if (have_attr) pthread_attr_destroy(&attr);
    if (created <= 0) return;
    pool->nworkers = created;
    pool->init_state = 1;
}

static int keel_pool_shards(void) {
    KeelPool* pool = &_keel_pool;
    if (pool->init_state == 0) keel_pool_init();
    if (pool->init_state != 1) return 0;
    return pool->nworkers + 1;
}

static int keel_pool_dispatch(KeelShardFn fn, void* arg) {
    KeelPool* pool = &_keel_pool;
    if (pool->init_state == 0) keel_pool_init();
    if (pool->init_state != 1 || pool->nworkers <= 0) return 0;
    pool->fn = fn;
    pool->arg = arg;
    __atomic_store_n(&pool->active, pool->nworkers, __ATOMIC_RELAXED);
    uint64_t g = __atomic_load_n(&pool->gen, __ATOMIC_RELAXED) + 1;
    __atomic_store_n(&pool->gen, g, __ATOMIC_SEQ_CST);
    if (__atomic_load_n(&pool->sleepers, __ATOMIC_SEQ_CST) > 0) {
        pthread_mutex_lock(&pool->mu);
        pthread_cond_broadcast(&pool->cv);
        pthread_mutex_unlock(&pool->mu);
    }
    fn(arg, 0);
    while (__atomic_load_n(&pool->active, __ATOMIC_ACQUIRE) != 0) {
        KEEL_CPU_RELAX();
    }
    return 1;
}

#ifdef _OPENMP
static int keel_omp_threads(void) {
    if (keel_parallel_disabled()) return 0;
    int nt = 0;
    const char* env_shards = getenv("KEEL_PARALLEL_SHARDS");
    if (env_shards && env_shards[0]) nt = atoi(env_shards);
    if (nt <= 0) nt = omp_get_max_threads();
    if (nt < 2) return 0;
    if (nt > KEEL_POOL_MAX) nt = KEEL_POOL_MAX;
    return nt;
}
#endif

#define KEEL_RET(v) do { return (v); } while (0)

static void keel_iter_init(KeelIter* it, PyObject* seq, int is_tuple) {
    it->seq = seq;
    it->is_tuple = is_tuple;
    it->idx = 0;
    it->len = is_tuple ? PyTuple_GET_SIZE(seq) : PyList_GET_SIZE(seq);
    it->is_str = 0;
    it->shadow = NULL;
}

static void keel_iter_init_record(KeelIter* it, const KeelShadow* sh) {
    it->seq = NULL;
    it->is_tuple = 0;
    it->idx = 0;
    it->len = (Py_ssize_t)sh->len;
    it->is_str = 0;
    it->shadow = sh;
}

static int keel_iter_next_record(KeelIter* it, KeelRecord* out) {
    if (!it->shadow || it->idx >= it->len) return 0;
    out->shadow = it->shadow;
    out->row = (int64_t)it->idx;
    it->idx++;
    return 1;
}

static int keel_record_get_f(const KeelRecord* r, int64_t slot, double* out) {
    if (!r || !r->shadow || r->row < 0 || r->row >= r->shadow->len ||
        slot < 0 || slot >= r->shadow->ncols || r->shadow->tags[slot] != 0) return 0;
    *out = r->shadow->fcols[slot][r->row];
    return 1;
}

static int keel_record_get_i(const KeelRecord* r, int64_t slot, int64_t* out) {
    if (!r || !r->shadow || r->row < 0 || r->row >= r->shadow->len ||
        slot < 0 || slot >= r->shadow->ncols || r->shadow->tags[slot] != 1) return 0;
    *out = r->shadow->icols[slot][r->row];
    return 1;
}

static int keel_record_get_b(const KeelRecord* r, int64_t slot, int64_t* out) {
    if (!r || !r->shadow || r->row < 0 || r->row >= r->shadow->len ||
        slot < 0 || slot >= r->shadow->ncols || r->shadow->tags[slot] != 2) return 0;
    *out = r->shadow->icols[slot][r->row];
    return 1;
}

static void keel_str_iter_init(KeelIter* it, PyObject* seq) {
    it->seq = seq;
    it->is_tuple = 0;
    it->is_str = 1;
    it->idx = 0;
    if (PyUnicode_CheckExact(seq)) {
        it->len = PyUnicode_GET_LENGTH(seq);
        it->str_ascii = PyUnicode_IS_ASCII(seq) ? 1 : 0;
        it->str_kind = PyUnicode_KIND(seq);
        it->str_data = PyUnicode_DATA(seq);
    } else {
        it->len = 0;
        it->str_ascii = 0;
        it->str_kind = 0;
        it->str_data = NULL;
    }
    it->shadow = NULL;
}

static inline int keel_str_iter_next(KeelIter* it, int32_t* out) {
    Py_ssize_t i = it->idx;
    if (i >= it->len) return 0;
    it->idx = i + 1;
    if (it->str_ascii) {
        *out = (int32_t)((const uint8_t*)it->str_data)[i];
    } else {
        *out = (int32_t)PyUnicode_READ(it->str_kind, it->str_data, i);
    }
    return 1;
}

static int keel_str_len(PyObject* seq, int64_t* out) {
    if (!PyUnicode_CheckExact(seq)) return 0;
    *out = (int64_t)PyUnicode_GET_LENGTH(seq);
    return 1;
}

static int keel_str_char(PyObject* seq, int64_t idx, int32_t* out) {
    if (!PyUnicode_CheckExact(seq)) return 0;
    Py_ssize_t len = PyUnicode_GET_LENGTH(seq);
    if (idx < 0) idx += len;
    if (idx < 0 || idx >= len) return 0;
    if (PyUnicode_IS_ASCII(seq)) {
        *out = (int32_t)PyUnicode_1BYTE_DATA(seq)[idx];
    } else {
        *out = (int32_t)PyUnicode_READ(PyUnicode_KIND(seq), PyUnicode_DATA(seq), idx);
    }
    return 1;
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

typedef struct { KeelIter a; KeelIter b; } KeelZip;

static void keel_zip_init(KeelZip* z, PyObject* a, PyObject* b) {
    keel_iter_init(&z->a, a, PyTuple_CheckExact(a) ? 1 : 0);
    keel_iter_init(&z->b, b, PyTuple_CheckExact(b) ? 1 : 0);
}

static int keel_zip_peek(KeelZip* z, PyObject** a, PyObject** b) {
    if (z->a.idx >= z->a.len || z->b.idx >= z->b.len) return 0;
    *a = z->a.is_tuple
        ? PyTuple_GET_ITEM(z->a.seq, z->a.idx)
        : PyList_GET_ITEM(z->a.seq, z->a.idx);
    *b = z->b.is_tuple
        ? PyTuple_GET_ITEM(z->b.seq, z->b.idx)
        : PyList_GET_ITEM(z->b.seq, z->b.idx);
    return 1;
}

static int keel_obj_to_f(PyObject* item, double* out) {
    if (!PyFloat_CheckExact(item)) return 0;
    *out = PyFloat_AS_DOUBLE(item);
    return 1;
}

static int keel_obj_to_i(PyObject* item, int64_t* out) {
    if (!PyLong_CheckExact(item)) return 0;
    int overflow = 0;
    long long value = PyLong_AsLongLongAndOverflow(item, &overflow);
    if (overflow || (value == -1 && PyErr_Occurred())) {
        PyErr_Clear();
        return 0;
    }
    *out = (int64_t)value;
    return 1;
}

static int keel_obj_to_b(PyObject* item, int64_t* out) {
    if (!PyBool_Check(item)) return 0;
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


static void keel_intvec_clear(KeelIntVec* v) {
    free(v->data);
    v->data = NULL;
    v->len = 0;
    v->cap = 0;
}
static int keel_intvec_reserve(KeelIntVec* v, int64_t need) {
    if (need < 0) return 0;
    if (need <= v->cap) return 1;
    int64_t cap = v->cap > 0 ? v->cap : 4;
    while (cap < need) {
        if (cap > INT64_MAX / 2) return 0;
        cap *= 2;
    }
    if (cap > (int64_t)(SIZE_MAX / sizeof(int64_t))) return 0;
    int64_t* data = (int64_t*)realloc(v->data, (size_t)cap * sizeof(int64_t));
    if (!data) return 0;
    v->data = data;
    v->cap = cap;
    return 1;
}
static int keel_intvec_assign(KeelIntVec* dst, const KeelIntVec* src) {
    if (dst == src) return 1;
    if (!keel_intvec_reserve(dst, src->len)) return 0;
    if (src->len > 0) memcpy(dst->data, src->data, (size_t)src->len * sizeof(int64_t));
    dst->len = src->len;
    return 1;
}
static int keel_intvec_from_items(KeelIntVec* dst, int64_t n, const int64_t* items) {
    if (n < 0) return 0;
    if (!keel_intvec_reserve(dst, n)) return 0;
    if (n > 0) memcpy(dst->data, items, (size_t)n * sizeof(int64_t));
    dst->len = n;
    return 1;
}
static int keel_intvec_from_range(KeelIntVec* dst, const KeelRange* r) {
    int64_t n = r->stop > r->cur ? r->stop - r->cur : 0;
    if (!keel_intvec_reserve(dst, n)) return 0;
    for (int64_t i = 0; i < n; i++) dst->data[i] = r->cur + i;
    dst->len = n;
    return 1;
}
static int keel_intvec_repeat(KeelIntVec* dst, const KeelIntVec* src, int64_t times) {
    if (times <= 0 || src->len == 0) { dst->len = 0; return 1; }
    if (src->len > INT64_MAX / times) return 0;
    int64_t total = src->len * times;
    if (!keel_intvec_reserve(dst, total)) return 0;
    for (int64_t k = 0; k < times; k++) {
        memcpy(dst->data + k * src->len, src->data, (size_t)src->len * sizeof(int64_t));
    }
    dst->len = total;
    return 1;
}
static int keel_intvec_concat(KeelIntVec* dst, const KeelIntVec* a, const KeelIntVec* b) {
    if (a->len > INT64_MAX - b->len) return 0;
    int64_t total = a->len + b->len;
    if (!keel_intvec_reserve(dst, total)) return 0;
    if (a->len > 0) memcpy(dst->data, a->data, (size_t)a->len * sizeof(int64_t));
    if (b->len > 0) memcpy(dst->data + a->len, b->data, (size_t)b->len * sizeof(int64_t));
    dst->len = total;
    return 1;
}
static int keel_intvec_get(const KeelIntVec* v, int64_t idx, int64_t* out) {
    if (idx < 0) idx += v->len;
    if (idx < 0 || idx >= v->len) return 0;
    *out = v->data[idx];
    return 1;
}
static int keel_intvec_set(KeelIntVec* v, int64_t idx, int64_t value) {
    if (idx < 0) idx += v->len;
    if (idx < 0 || idx >= v->len) return 0;
    v->data[idx] = value;
    return 1;
}
static int keel_intvec_append(KeelIntVec* v, int64_t value) {
    if (v->len == INT64_MAX) return 0;
    if (!keel_intvec_reserve(v, v->len + 1)) return 0;
    v->data[v->len++] = value;
    return 1;
}
static int keel_float_to_int(double x, int64_t* out) {
    if (!isfinite(x)) return 0;
    if (x < -9223372036854775808.0 || x >= 9223372036854775808.0) return 0;
    *out = (int64_t)x;
    return 1;
}
static void keel_range_init_from(KeelRange* r, int64_t start, int64_t stop) {
    r->cur = start;
    r->stop = stop;
    r->step = 1;
}

static void keel_range_init_step(KeelRange* r, int64_t start, int64_t stop, int64_t step) {
    r->cur = start;
    r->stop = stop;
    r->step = step;
}
static void keel_range_init(KeelRange* r, int64_t stop) {
    r->cur = 0;
    r->stop = stop;
    r->step = 1;
}
static int keel_range_next(KeelRange* r, int64_t* out) {
    if (r->step > 0 ? (r->cur >= r->stop) : (r->cur <= r->stop)) return 0;
    *out = r->cur;
    r->cur += r->step;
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

/* ---- M11-S4b: Python object container IR helpers ---- */
static int keel_pyobj_truthy(PyObject* obj, int64_t* out) {
    if (obj == NULL) { *out = 0; return 1; }
    int r = PyObject_IsTrue(obj);
    if (r < 0) { PyErr_Clear(); return 0; }
    *out = r ? 1 : 0;
    return 1;
}
static int keel_char_to_pystr(int64_t cp, PyObject** out) {
    PyObject* s = PyUnicode_FromOrdinal((int)cp);
    if (!s) { PyErr_Clear(); return 0; }
    *out = s;
    return 1;
}
static int keel_str_slice_py(PyObject* s, int64_t start, int64_t stop, PyObject** out) {
    if (!PyUnicode_CheckExact(s)) return 0;
    Py_ssize_t n = PyUnicode_GET_LENGTH(s);
    if (start < 0) start += (int64_t)n;
    if (stop < 0) stop += (int64_t)n;
    if (start < 0) start = 0;
    if (start > (int64_t)n) start = (int64_t)n;
    if (stop < 0) stop = 0;
    if (stop > (int64_t)n) stop = (int64_t)n;
    if (stop < start) stop = start;
    PyObject* r = PyUnicode_Substring(s, (Py_ssize_t)start, (Py_ssize_t)stop);
    if (!r) { PyErr_Clear(); return 0; }
    *out = r;
    return 1;
}
static PyObject* keel_getattr_name(PyObject* self, const char* attr) {
    if (self == NULL) return NULL;
    PyObject* name = PyUnicode_FromString(attr);
    if (!name) { PyErr_Clear(); return NULL; }
    PyObject* value = NULL;
    PyTypeObject* tp = Py_TYPE(self);
    if (tp->tp_getattro) {
        value = tp->tp_getattro(self, name);
    } else {
        value = PyObject_GenericGetAttr(self, name);
    }
    Py_DECREF(name);
    if (!value) { PyErr_Clear(); return NULL; }
    return value;
}
static int keel_self_dict_get_new(PyObject* self, const char* attr, PyObject** out) {
    PyObject* d = keel_getattr_name(self, attr);
    if (!d) return 0;
    if (!PyDict_CheckExact(d)) { Py_DECREF(d); return 0; }
    *out = d;
    return 1;
}
static int keel_dict_contains_obj(PyObject* dict, PyObject* key, int invert, int64_t* out) {
    if (!PyDict_CheckExact(dict)) return 0;
    int r = PyDict_Contains(dict, key);
    if (r < 0) { PyErr_Clear(); return 0; }
    *out = invert ? (r ? 0 : 1) : (r ? 1 : 0);
    return 1;
}
static int keel_dict_contains_self(PyObject* self, const char* attr, PyObject* key, int invert, int64_t* out) {
    PyObject* d = NULL;
    if (!keel_self_dict_get_new(self, attr, &d)) return 0;
    int ok = keel_dict_contains_obj(d, key, invert, out);
    Py_DECREF(d);
    return ok;
}
static int keel_dict_get_obj(PyObject* dict, PyObject* key, PyObject** out) {
    if (!PyDict_CheckExact(dict)) return 0;
    PyObject* v = PyDict_GetItemWithError(dict, key);
    if (!v) { PyErr_Clear(); return 0; }
    *out = v;
    return 1;
}
static int keel_dict_get_self(PyObject* self, const char* attr, PyObject* key, PyObject** out) {
    PyObject* d = NULL;
    if (!keel_self_dict_get_new(self, attr, &d)) return 0;
    int ok = keel_dict_get_obj(d, key, out);
    Py_DECREF(d);
    return ok;
}
static int keel_dict_set_intvec(PyObject* dict, PyObject* key, const KeelIntVec* v) {
    if (!PyDict_CheckExact(dict)) return 0;
    Py_ssize_t n = (Py_ssize_t)v->len;
    PyObject* list = PyList_New(n);
    if (!list) { PyErr_Clear(); return 0; }
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject* num = PyLong_FromLongLong((long long)v->data[i]);
        if (!num) { Py_DECREF(list); PyErr_Clear(); return 0; }
        PyList_SET_ITEM(list, i, num);
    }
    int r = PyDict_SetItem(dict, key, list);
    Py_DECREF(list);
    if (r < 0) { PyErr_Clear(); return 0; }
    return 1;
}
static int keel_dict_set_obj(PyObject* dict, PyObject* key, PyObject* value) {
    if (!PyDict_CheckExact(dict)) return 0;
    if (PyDict_SetItem(dict, key, value) < 0) { PyErr_Clear(); return 0; }
    return 1;
}
static int keel_self_call_void(PyObject* self, const char* attr) {
    PyObject* m = keel_getattr_name(self, attr);
    if (!m) return 0;
    PyObject* r = PyObject_Vectorcall(m, NULL, 0, NULL);
    Py_DECREF(m);
    if (!r) { PyErr_Clear(); return 0; }
    Py_DECREF(r);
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


def _type_of_py_const(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    raise BCCompileError(f"unsupported constant {value!r}")


def _const_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if value is None:
        return "none"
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
    if type_name == "char":
        return "int32_t"
    if type_name in ("list", "tuple", "str"):
        return "PyObject*"
    if type_name == "intvec":
        return "KeelIntVec"
    if type_name == "str_iter":
        return "KeelIter"
    if type_name.startswith("record<"):
        return "KeelRecord"
    if type_name.startswith("iter<") or type_name.startswith("enum<"):
        return "KeelIter"
    if type_name.startswith("zip<"):
        return "KeelZip"
    if type_name in ("pobj", "obj_iter"):
        return "PyObject*"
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


def _c_string_bytes(value: str) -> tuple[str, int]:
    raw = value.encode("utf-8")
    body = "".join("\\x%02x" % b for b in raw)
    return '"' + body + '"', len(raw)


def _box_lines(operand: Any, otype: str | None, var: str, vars_table: Mapping[str, str]) -> list[str]:
    """Emit C lines assigning an owned PyObject* named `var`."""
    if isinstance(operand, Mapping) and "const" in operand:
        val = operand["const"]
        if val is None:
            return [f"    PyObject* {var} = Py_None; Py_INCREF({var});"]
        if isinstance(val, bool):
            return [f"    PyObject* {var} = PyLong_FromLong({1 if val else 0}); if (!{var}) KEEL_RET(1);"]
        if isinstance(val, int):
            return [f"    PyObject* {var} = PyLong_FromLongLong((long long)INT64_C({val})); if (!{var}) KEEL_RET(1);"]
        if isinstance(val, float):
            return [f"    PyObject* {var} = PyFloat_FromDouble({_literal(val)}); if (!{var}) KEEL_RET(1);"]
        if isinstance(val, str):
            lit, n = _c_string_bytes(val)
            return [f"    PyObject* {var} = PyUnicode_FromStringAndSize({lit}, {n}); if (!{var}) KEEL_RET(1);"]
        raise BCCompileError(f"unsupported object constant {val!r}")
    expr = _cname(operand) if isinstance(operand, str) else None
    if expr is None:
        raise BCCompileError(f"invalid object operand {operand!r}")
    if otype in ("pobj", "pyobj", "ostr", "str", "dict", "self_dict", "self", "list", "tuple"):
        return [f"    PyObject* {var} = (PyObject*)({expr}); Py_XINCREF({var});"]
    if otype in ("int", "bool"):
        return [f"    PyObject* {var} = PyLong_FromLongLong((long long)({expr})); if (!{var}) KEEL_RET(1);"]
    if otype == "float":
        return [f"    PyObject* {var} = PyFloat_FromDouble((double)({expr})); if (!{var}) KEEL_RET(1);"]
    if otype == "char":
        return [f"    PyObject* {var} = PyUnicode_FromOrdinal((int)({expr})); if (!{var}) KEEL_RET(1);"]
    raise BCCompileError(f"cannot box operand type {otype!r}")


def _assign(dst: str, src: str, dst_type: str, src_type: str) -> str:
    if dst_type == "float" and src_type != "float":
        src = f"(double)({src})"
    elif dst_type in ("int", "bool") and src_type == "float":
        src = f"(int64_t)({src})"
    return f"    {_cname(dst)} = {src};"


def _gen_guard(index: int, arg_obj: str, name: str, type_name: str) -> list[str]:
    var = _cname(name)
    if type_name == "self":
        # Library-method self is validated by the Python runtime guard; object
        # kernels also keep the borrowed PyObject* for container ops.
        return [f"    {var} = {arg_obj}; (void){arg_obj};"]
    if type_name in ("list", "tuple"):
        # `for x in xs` is container-agnostic: accept exact list or exact tuple.
        return [
            f"    if (!PyList_CheckExact({arg_obj}) && !PyTuple_CheckExact({arg_obj})) KEEL_RET(1);",
            f"    {var} = {arg_obj};",
        ]
    if type_name == "float":
        return [
            f"    if (!PyFloat_CheckExact({arg_obj})) KEEL_RET(1);",
            f"    {var} = PyFloat_AS_DOUBLE({arg_obj});",
        ]
    if type_name == "int":
        return [
            f"    if (!PyLong_CheckExact({arg_obj})) KEEL_RET(1);",
            "    { int _ov = 0; long long _tmp = PyLong_AsLongLongAndOverflow("
            f"{arg_obj}, &_ov);",
            "      if (_ov || (_tmp == -1 && PyErr_Occurred())) { PyErr_Clear(); KEEL_RET(1); }",
            f"      {var} = (int64_t)_tmp; }}",
        ]
    if type_name == "bool":
        return [
            f"    if (!PyBool_Check({arg_obj})) KEEL_RET(1);",
            f"    {var} = ({arg_obj} == Py_True) ? 1 : 0;",
        ]
    if type_name in ("str", "ostr"):
        return [
            f"    if (!PyUnicode_CheckExact({arg_obj})) KEEL_RET(1);",
            f"    {var} = {arg_obj};" + (" Py_INCREF(" + var + ");" if type_name == "ostr" else ""),
        ]
    if type_name == "dict":
        return [
            f"    if (!PyDict_CheckExact({arg_obj})) KEEL_RET(1);",
            f"    {var} = {arg_obj}; Py_INCREF({var});",
        ]
    if type_name == "pobj":
        return [
            f"    {var} = {arg_obj}; Py_INCREF({var});",
        ]
    if type_name == "obj_iter":
        return [
            f"    {var} = PyObject_GetIter({arg_obj}); if (!{var}) {{ PyErr_Clear(); KEEL_RET(1); }}",
        ]
    raise BCCompileError(f"unsupported argument type {type_name!r} for {name}")


# ---------------------------------------------------------------------------
# M6-S8: vectorized / parallel fast-loop C emission
# ---------------------------------------------------------------------------


def _fast_float_literal(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"((double)INT64_C({value}))"
    return _literal(value)


def _fast_atom_key(node: Mapping[str, Any]) -> tuple[str, Any] | None:
    op = node.get("op")
    if op == "elem":
        return ("elem", None)
    if op == "field":
        return ("field", node.get("slot"))
    if op == "subscr":
        return ("subscr", node.get("container"))
    if op == "proj":
        return ("proj", tuple(node.get("slots") or ()))
    return None


def _fast_expr_atoms(node: Any, out: list[tuple[str, Any]]) -> None:
    if not isinstance(node, Mapping):
        return
    key = _fast_atom_key(node)
    if key is not None and key not in out:
        out.append(key)
    for name in ("left", "right", "src"):
        child = node.get(name)
        if isinstance(child, Mapping):
            _fast_expr_atoms(child, out)


def _fast_expr_vars(node: Any, out: set[str]) -> None:
    if not isinstance(node, Mapping):
        return
    if node.get("op") == "var" and isinstance(node.get("name"), str):
        out.add(node["name"])
    for name in ("left", "right", "src"):
        child = node.get(name)
        if isinstance(child, Mapping):
            _fast_expr_vars(child, out)


def _fast_atom(ctx: Mapping[str, Any], key: tuple[str, Any], idx_expr: Any) -> str:
    if ctx.get("array"):
        return f"{ctx['cols'][key]}[{idx_expr}]"
    return ctx["scalars"][key]


def _fast_expr(
    node: Mapping[str, Any],
    ctx: Mapping[str, Any],
    idx_expr: Any,
    acc_expr: str | None,
    vars_table: Mapping[str, str],
) -> str:
    op = node.get("op")
    if op == "const":
        return _fast_float_literal(node["value"])
    if op == "var":
        name = node["name"]
        override = (ctx.get("var_names") or {}).get(name)
        if override is not None:
            return override
        if ctx.get("vars") == "args":
            return f"a->iv_{_cname(name)}"
        if vars_table.get(name) == "float":
            return _cname(name)
        return f"((double)({_cname(name)}))"
    if op == "acc":
        return acc_expr if acc_expr is not None else "0.0"
    if op in ("elem", "field", "subscr", "proj"):
        key = _fast_atom_key(node)
        if key is None:
            raise BCCompileError(f"invalid fast-loop atom {node!r}")
        return _fast_atom(ctx, key, idx_expr)
    if op == "binop":
        left = _fast_expr(node["left"], ctx, idx_expr, acc_expr, vars_table)
        right = _fast_expr(node["right"], ctx, idx_expr, acc_expr, vars_table)
        symbol = {"add": "+", "sub": "-", "mul": "*"}[node["kind"]]
        return f"(({left}) {symbol} ({right}))"
    if op == "unary":
        src = _fast_expr(node["src"], ctx, idx_expr, acc_expr, vars_table)
        return f"(-({src}))"
    raise BCCompileError(f"unsupported fast-loop expression {op!r}")


def _fast_cond(
    cond: Mapping[str, Any],
    ctx: Mapping[str, Any],
    idx_expr: Any,
    acc_expr: str | None,
    vars_table: Mapping[str, str],
    *,
    elem_override: str | None = None,
) -> str:
    if elem_override is not None and cond.get("left", {}).get("op") != "acc":
        left = elem_override
    else:
        left = _fast_expr(cond["left"], ctx, idx_expr, acc_expr, vars_table)
    right = _fast_expr(cond["right"], ctx, idx_expr, acc_expr, vars_table)
    return f"(({left}) {cond['cmp']} ({right}))"


def _record_proj_expr(node: Any) -> Any:
    """Rewrite `float_field * float_field` to a materialized projection atom."""
    if not isinstance(node, Mapping):
        return node
    if (
        node.get("op") == "binop"
        and node.get("kind") == "mul"
        and node.get("type") == "float"
    ):
        left = node.get("left")
        right = node.get("right")
        if (
            isinstance(left, Mapping)
            and isinstance(right, Mapping)
            and left.get("op") == "field"
            and right.get("op") == "field"
            and left.get("type") == "float"
            and right.get("type") == "float"
        ):
            return {
                "op": "proj",
                "slots": (left.get("slot"), right.get("slot")),
                "type": "float",
            }
    return node


def _fast_spec(desc: Mapping[str, Any], vars_table: Mapping[str, str]) -> dict[str, Any]:
    mode = desc["mode"]
    kind = desc["kind"]
    exprs: list[Mapping[str, Any]] = []
    acc_exprs: list[Mapping[str, Any]] = []
    if mode == "sum":
        exprs = [acc["expr"] for acc in desc["accs"]]
        if kind == "record":
            acc_exprs = [_record_proj_expr(expr) for expr in exprs]
            exprs = acc_exprs
    elif mode == "count":
        exprs = [desc["cond"]["left"], desc["cond"]["right"]]
    else:
        exprs = [desc["cond"]["left"]]
    atoms: list[tuple[str, Any]] = []
    for expr in exprs:
        _fast_expr_atoms(expr, atoms)
    if kind == "foreach":
        col_keys = [("elem", None)]
    elif kind == "record":
        col_keys = sorted(
            [key for key in atoms if key[0] in ("field", "proj")],
            key=lambda key: (key[0], key[1]),
        )
    else:
        col_keys = [("subscr", name) for name in desc["indexed"]]
    if not col_keys:
        raise BCCompileError(f"fast loop {desc['header']} has no data columns")
    col_map = {key: index for index, key in enumerate(col_keys)}
    for key in atoms:
        if key not in col_map:
            raise BCCompileError(f"fast loop {desc['header']} atom {key!r} has no column")
    ivars_set: set[str] = set()
    for expr in exprs:
        _fast_expr_vars(expr, ivars_set)
    # The accumulator variable in max/min is rendered via `acc`, not a var.
    excluded = {desc["count_var"]} if mode == "count" else set()
    if mode == "max" or mode == "min":
        excluded.add(desc["acc_var"])
    for acc in desc.get("accs") or []:
        excluded.add(acc["var"])
    ivars = sorted(ivars_set - excluded)
    nval = 0
    if kind == "foreach":
        nval = 1
    elif kind == "range":
        nval = len(desc["indexed"])
    spec = {
        "col_keys": col_keys,
        "col_map": col_map,
        "ivars": ivars,
        "nval": nval,
    }
    if acc_exprs:
        spec["acc_exprs"] = acc_exprs
    return spec


def _fast_pragmas() -> list[str]:
    # OpenMP `simd` requires a canonical loop: the induction variable alone on
    # one side of the predicate.  4-lane loops therefore use `_i < end - 3`
    # (rather than `_i + 3 < end`) so GCC accepts the pragma.
    return [
        "        #if defined(__clang__)",
        "        #pragma clang loop vectorize(enable)",
        "        #endif",
        "        #if defined(_OPENMP)",
        "        #pragma omp simd",
        "        #endif",
    ]


def _emit_fused_shard_lines(
    desc: Mapping[str, Any],
    spec: Mapping[str, Any],
    ctx: Mapping[str, Any],
    vars_table: Mapping[str, str],
    indent: str,
) -> list[str]:
    """Fused pointer-validation + reduction over cached affine runs.

    Mutable lists must prove the live item array still matches the cached
    float snapshot on every call. Validating first and computing second
    streams two arrays sequentially; this path walks the pointer runs and the
    value cache together in one pass so both memory streams overlap. Only
    sum (4-lane policy, same combine as the non-fused path) and integer count
    use it; any mismatch aborts the shard exactly like split validation so the
    caller rebuilds + replays. Locals are named per input (not arrays) so the
    compiler keeps every pointer/cursor in registers across the inner loop.
    """
    mode = desc["mode"]
    nval = int(spec["nval"])
    K = len(desc.get("accs") or [])
    cond = desc.get("cond") if mode == "count" else None
    lines: list[str] = []
    run_cond = " && ".join(
        f"a->val{k} && a->runs{k} && a->nruns{k} > 0" for k in range(nval)
    )
    lines.append(f"{indent}if (cnt > 0 && {run_cond}) {{")
    p = indent + "    "
    for k in range(nval):
        lines.append(
            f"{p}const KeelNumRun* _runs{k} = a->runs{k}; "
            f"int64_t _nr{k} = a->nruns{k}; "
            f"const PyObject* const* _lv{k} = a->lv{k};"
        )
        lines.append(f"{p}int64_t _ri{k};")
        lines.append(
            f"{p}{{ int64_t _lo = 0, _hi = _nr{k}; "
            f"while (_lo < _hi) {{ int64_t _mid = _lo + (_hi - _lo) / 2; "
            f"if (_runs{k}[_mid].start + _runs{k}[_mid].count <= start) "
            f"_lo = _mid + 1; else _hi = _mid; }} _ri{k} = _lo; }}"
        )
        lines.append(
            f"{p}if (_ri{k} >= _nr{k}) {{ a->err[tid] = 1; return; }}"
        )

    def chunk_loop(init: list[str], inner: list[str], finish: list[str]) -> None:
        lines.append(f"{p}{{")
        q = p + "    "
        lines.append(f"{q}int64_t _i = start;")
        lines.extend(f"{q}{ln}" for ln in init)
        lines.append(f"{q}while (_i < end) {{")
        r = q + "    "
        lines.append(f"{r}int64_t _b = end;")
        for k in range(nval):
            lines.append(
                f"{r}while (_ri{k} < _nr{k} && "
                f"_runs{k}[_ri{k}].start + _runs{k}[_ri{k}].count <= _i) _ri{k}++;"
            )
            lines.append(f"{r}if (_ri{k} >= _nr{k}) {{ a->err[tid] = 1; return; }}")
            lines.append(f"{r}const KeelNumRun* _run{k} = &_runs{k}[_ri{k}];")
            lines.append(f"{r}int64_t _rend{k} = _run{k}->start + _run{k}->count;")
            lines.append(f"{r}if (_rend{k} < _b) _b = _rend{k};")
            lines.append(f"{r}uintptr_t _st{k} = (uintptr_t)_run{k}->stride;")
            lines.append(
                f"{r}uintptr_t _e{k} = (uintptr_t)_run{k}->base + "
                f"_st{k} * (uint64_t)(_i - _run{k}->start);"
            )
            lines.append(f"{r}(void)_st{k}; (void)_e{k};")
        lines.append(f"{r}int64_t _len = _b - _i;")
        lines.append(f"{r}int _bad = 0;")
        lines.append(f"{r}(void)_len; (void)_bad;")
        lines.extend(f"{r}{ln}" if ln else "" for ln in inner)
        lines.append(f"{r}if (_bad) {{ a->err[tid] = 1; return; }}")
        lines.append(f"{r}_i = _b;")
        for k in range(nval):
            lines.append(f"{r}if (_i >= _rend{k}) _ri{k}++;")
        lines.append(f"{q}}}")
        lines.extend(f"{q}{ln}" for ln in finish)
        lines.append(f"{p}}}")

    def emit_check4(body: list[str], idx_base: str, indent_str: str) -> None:
        parts = []
        for kk in range(nval):
            for lane in range(4):
                off = "" if lane == 0 else f" + {lane}"
                step = "" if lane == 0 else f" + _st{kk} * {lane}u"
                parts.append(
                    f"((uintptr_t)_lv{kk}[{idx_base}{off}] != "
                    f"(_e{kk}{step}))"
                )
        body.append(f"{indent_str}_bad |= " + " | ".join(parts) + ";")
        for kk in range(nval):
            body.append(f"{indent_str}_e{kk} += _st{kk} * 4u;")

    def emit_check1(body: list[str], idx_base: str, indent_str: str) -> None:
        parts = [
            f"((uintptr_t)_lv{kk}[{idx_base}] != _e{kk})"
            for kk in range(nval)
        ]
        body.append(f"{indent_str}_bad |= " + " | ".join(parts) + ";")
        for kk in range(nval):
            body.append(f"{indent_str}_e{kk} += _st{kk};")

    if mode == "count":
        lines.append(f"{p}if (a->sequential) {{")
        seq_body: list[str] = []
        seq_body.append("int64_t _j;")
        seq_body.append("for (_j = 0; _j < _len; _j++) {")
        idx = "(_i + _j)"
        emit_check1(seq_body, idx, "    ")
        compare = _fast_cond(cond, ctx, idx, None, vars_table)
        seq_body.append(f"    if ({compare}) {{")
        seq_body.append("        if (_c == INT64_MAX) { a->err[tid] = 1; return; }")
        seq_body.append("        _c++;")
        seq_body.append("    }")
        seq_body.append("}")
        chunk_loop(
            ["int64_t _c = a->init_i;"],
            seq_body,
            ["a->out_i[tid] = _c;", "return;"],
        )
        lines.append(f"{p}}} else {{")
        vec_body: list[str] = []
        vec_body.append("int64_t _j;")
        vec_body.append("#if defined(__clang__)")
        vec_body.append("#pragma clang loop vectorize(enable)")
        vec_body.append("#endif")
        vec_body.append("#if defined(_OPENMP)")
        vec_body.append("#pragma omp simd")
        vec_body.append("#endif")
        vec_body.append("for (_j = 0; _j < _len; _j++) {")
        idx = "(_i + _j)"
        emit_check1(vec_body, idx, "    ")
        compare = _fast_cond(cond, ctx, idx, None, vars_table)
        vec_body.append(f"    if ({compare}) _c++;")
        vec_body.append("}")
        chunk_loop(
            ["int64_t _c = 0;"],
            vec_body,
            ["a->out_i[tid] = _c;", "return;"],
        )
        lines.append(f"{p}}}")
    else:  # sum
        lines.append(f"{p}if (a->sequential) {{")
        seq_body = []
        seq_body.append("int64_t _j;")
        seq_body.append("for (_j = 0; _j < _len; _j++) {")
        idx = "(_i + _j)"
        emit_check1(seq_body, idx, "    ")
        for a_idx, acc in enumerate(desc["accs"]):
            expr = _fast_expr(acc["expr"], ctx, idx, None, vars_table)
            seq_body.append(f"    _fs{a_idx} += {expr};")
        seq_body.append("}")
        chunk_loop(
            [f"double _fs{a_idx} = a->init_d[{a_idx}];" for a_idx in range(K)],
            seq_body,
            [f"a->out_d[{a_idx}][tid] = _fs{a_idx};" for a_idx in range(K)]
            + ["return;"],
        )
        lines.append(f"{p}}} else {{")
        vec_body = []
        vec_body.append("int64_t _j = 0;")
        vec_body.append("#if defined(__clang__)")
        vec_body.append("#pragma clang loop vectorize(enable)")
        vec_body.append("#endif")
        vec_body.append("#if defined(_OPENMP)")
        vec_body.append("#pragma omp simd")
        vec_body.append("#endif")
        vec_body.append("for (_j = 0; _j < _len - 3; _j += 4) {")
        emit_check4(vec_body, "(_i + _j)", "    ")
        for lane in range(4):
            idx = f"(_i + _j + {lane})" if lane else "(_i + _j)"
            for a_idx, acc in enumerate(desc["accs"]):
                expr = _fast_expr(acc["expr"], ctx, idx, None, vars_table)
                vec_body.append(f"    _l{a_idx}_{lane} += {expr};")
        vec_body.append("}")
        vec_body.append("for (; _j < _len; _j++) {")
        idx = "(_i + _j)"
        emit_check1(vec_body, idx, "    ")
        for a_idx, acc in enumerate(desc["accs"]):
            expr = _fast_expr(acc["expr"], ctx, idx, None, vars_table)
            vec_body.append(f"    _l{a_idx}_0 += {expr};")
        vec_body.append("}")
        init = [
            f"double _l{a_idx}_0 = 0.0, _l{a_idx}_1 = 0.0, "
            f"_l{a_idx}_2 = 0.0, _l{a_idx}_3 = 0.0;"
            for a_idx in range(K)
        ]
        finish = []
        for a_idx in range(K):
            finish.append(
                f"double _sum{a_idx} = (_l{a_idx}_0 + _l{a_idx}_1) + "
                f"(_l{a_idx}_2 + _l{a_idx}_3);"
            )
            finish.append(f"a->out_d[{a_idx}][tid] = _sum{a_idx};")
        finish.append("return;")
        chunk_loop(init, vec_body, finish)
        lines.append(f"{p}}}")
    lines.append(f"{indent}}}")
    return lines


def _count_zero_mask(
    desc: Mapping[str, Any], spec: Mapping[str, Any]
) -> tuple[str, int] | None:
    """Return (mask_kind, col_index) when the count test is `x > 0.0` or
    `x < 0.0` (or the reversed form). The numeric cache keeps exact 1-bit
    predicate masks, so these counts only stream the live pointer array for
    validation and popcount a 1/64-size bitmap instead of touching fvals."""
    if desc.get("mode") != "count":
        return None
    cond = desc.get("cond") or {}
    cmp = cond.get("cmp")
    left = cond.get("left")
    right = cond.get("right")

    def _is_zero(node: Any) -> bool:
        return (
            isinstance(node, Mapping)
            and node.get("op") == "const"
            and node.get("type") == "float"
            and node.get("value") == 0.0
        )

    def _col(node: Any) -> int | None:
        if not isinstance(node, Mapping):
            return None
        if node.get("op") not in ("elem", "field", "subscr"):
            return None
        return spec["col_map"].get(_fast_atom_key(node))

    if cmp not in (">", "<"):
        return None
    col = _col(left)
    if col is not None and _is_zero(right):
        return ("pos" if cmp == ">" else "neg", col)
    col = _col(right)
    if col is not None and _is_zero(left):
        return ("pos" if cmp == "<" else "neg", col)
    return None


def _fused_shard_eligible(desc: Mapping[str, Any], spec: Mapping[str, Any]) -> bool:
    if desc.get("mode") not in ("sum", "count"):
        return False
    if desc.get("kind") not in ("foreach", "range"):
        return False
    if desc.get("mode") == "count" and _count_zero_mask(desc, spec) is not None:
        return False
    nval = int(spec.get("nval") or 0)
    if nval < 1 or nval > 8 or nval != len(spec.get("col_keys") or []):
        return False
    return True


def _emit_fast_shard_def(
    desc: Mapping[str, Any],
    fid: int,
    spec: Mapping[str, Any],
    vars_table: Mapping[str, str],
) -> list[str]:
    mode = desc["mode"]
    kind = desc["kind"]
    args_t = f"KeelFastArgs_{fid}"
    K = len(desc.get("accs") or [])
    lines = [
        "typedef struct {",
        "    int64_t n;",
        "    int nshards;",
        "    int sequential;",
        "    int err[KEEL_POOL_MAX];",
    ]
    if mode == "sum":
        lines.append(f"    double init_d[{K}];")
        lines.append(f"    double out_d[{K}][KEEL_POOL_MAX];")
    elif mode == "count":
        lines.append("    int64_t init_i;")
        lines.append("    int64_t out_i[KEEL_POOL_MAX];")
    else:
        lines.append("    double init_d;")
        lines.append("    double out_d[KEEL_POOL_MAX];")
    for k in range(len(spec["col_keys"])):
        lines.append(f"    const double* c{k};")
    for k in range(spec["nval"]):
        lines.append(f"    const PyObject* const* lv{k};")
        lines.append(f"    const PyObject* const* cv{k};")
        lines.append(f"    int val{k};")
        lines.append(f"    const KeelNumRun* runs{k};")
        lines.append(f"    int64_t nruns{k};")
        lines.append(f"    const uint64_t* pos{k};")
        lines.append(f"    const uint64_t* neg{k};")
        lines.append(f"    int64_t nwords{k};")
    for var in spec["ivars"]:
        lines.append(f"    double iv_{_cname(var)};")
    lines.extend([f"}} {args_t};", ""])

    lines.append(f"static void keel_fast_{fid}_shard(void* vp, int tid) {{")
    lines.append(f"    {args_t}* a = ({args_t}*)vp;")
    lines.append("    int nt = a->nshards;")
    lines.append("    int64_t base = a->n / nt, rem = a->n % nt;")
    lines.append("    int64_t start = tid * base + (tid < rem ? tid : rem);")
    lines.append("    int64_t cnt = base + (tid < rem ? 1 : 0);")
    lines.append("    int64_t end = start + cnt;")
    lines.append("    a->err[tid] = 0;")
    for k in range(len(spec["col_keys"])):
        lines.append(
            f"    const double* restrict _v{k} = "
            f"(const double*)__builtin_assume_aligned(a->c{k}, 64);"
        )
    ctx = {
        "array": True,
        "cols": {key: f"_v{i}" for key, i in spec["col_map"].items()},
        "vars": "args",
    }
    if _fused_shard_eligible(desc, spec):
        lines.extend(_emit_fused_shard_lines(desc, spec, ctx, vars_table, "    "))
    for k in range(spec["nval"]):
        lines.append(f"    if (a->val{k}) {{")
        lines.append(f"        if (a->runs{k}) {{")
        lines.append(
            f"            if (!a->lv{k} || !keel_num_runs_match(a->runs{k}, "
            f"a->nruns{k}, a->lv{k}, start, end)) "
            "{ a->err[tid] = 1; return; }"
        )
        lines.append(f"        }} else if (cnt > 0) {{")
        lines.append(
            f"            if (!a->lv{k} || !a->cv{k} || "
            f"memcmp(a->lv{k} + start, a->cv{k} + start, "
            f"(size_t)cnt * sizeof(PyObject*)) != 0) "
            "{ a->err[tid] = 1; return; }"
        )
        lines.append("        }")
        lines.append("    }")
    lines.append("    int64_t _i;")
    if mode == "sum":
        lines.append("    if (a->sequential) {")
        for k in range(K):
            lines.append(f"        double _sum{k} = a->init_d[{k}];")
        sum_exprs = spec.get("acc_exprs")
        lines.append("        for (_i = start; _i < end; _i++) {")
        for k, acc in enumerate(desc["accs"]):
            expr = _fast_expr(
                sum_exprs[k] if sum_exprs else acc["expr"], ctx, "_i", None, vars_table
            )
            lines.append(f"            _sum{k} += {expr};")
        lines.append("        }")
        for k in range(K):
            lines.append(f"        a->out_d[{k}][tid] = _sum{k};")
        lines.append("    } else {")
        for k in range(K):
            lines.append(
                f"        double _l{k}_0 = 0.0, _l{k}_1 = 0.0, "
                f"_l{k}_2 = 0.0, _l{k}_3 = 0.0;"
            )
        lines.append("        _i = start;")
        lines.extend(_fast_pragmas())
        sum_exprs = spec.get("acc_exprs")
        lines.append("        for (_i = start; _i < end - 3; _i += 4) {")
        for k, acc in enumerate(desc["accs"]):
            for lane in range(4):
                idx_expr = "_i" if lane == 0 else f"(_i + {lane})"
                expr = _fast_expr(
                    sum_exprs[k] if sum_exprs else acc["expr"],
                    ctx,
                    idx_expr,
                    None,
                    vars_table,
                )
                lines.append(f"            _l{k}_{lane} += {expr};")
        lines.append("        }")
        for k in range(K):
            lines.append(
                f"        double _sum{k} = "
                f"(_l{k}_0 + _l{k}_1) + (_l{k}_2 + _l{k}_3);"
            )
        lines.append("        for (; _i < end; _i++) {")
        for k, acc in enumerate(desc["accs"]):
            expr = _fast_expr(
                sum_exprs[k] if sum_exprs else acc["expr"], ctx, "_i", None, vars_table
            )
            lines.append(f"            _sum{k} += {expr};")
        lines.append("        }")
        for k in range(K):
            lines.append(f"        a->out_d[{k}][tid] = _sum{k};")
        lines.append("    }")
    elif mode == "count":
        cond = desc["cond"]
        mask = _count_zero_mask(desc, spec)
        if mask is not None:
            kind_name, col = mask
            lines.append(
                f"    const uint64_t* _mask = a->{kind_name}{col};"
            )
            lines.append(f"    int64_t _nw = a->nwords{col};")
            lines.append("    if (a->sequential) {")
            lines.append("        int64_t _c = a->init_i;")
            lines.append(
                "        int64_t _add = keel_mask_popcount(_mask, _nw, start, end);"
            )
            lines.append(
                "        if (_add < 0 || _c > INT64_MAX - _add) "
                "{ a->err[tid] = 1; return; }"
            )
            lines.append("        _c += _add;")
            lines.append("        a->out_i[tid] = _c;")
            lines.append("    } else {")
            lines.append(
                "        a->out_i[tid] = keel_mask_popcount(_mask, _nw, start, end);"
            )
            lines.append("    }")
        else:
            lines.append("    if (a->sequential) {")
            lines.append("        int64_t _c = a->init_i;")
            lines.append("        for (_i = start; _i < end; _i++) {")
            lines.append(f"            if ({_fast_cond(cond, ctx, '_i', None, vars_table)}) {{")
            lines.append("                if (_c == INT64_MAX) { a->err[tid] = 1; return; }")
            lines.append("                _c++;")
            lines.append("            }")
            lines.append("        }")
            lines.append("        a->out_i[tid] = _c;")
            lines.append("    } else {")
            lines.append("        int64_t _c = 0;")
            lines.extend(_fast_pragmas())
            lines.append("        for (_i = start; _i < end; _i++) {")
            lines.append(
                f"            if ({_fast_cond(cond, ctx, '_i', None, vars_table)}) _c++;"
            )
            lines.append("        }")
            lines.append("        a->out_i[tid] = _c;")
            lines.append("    }")
    else:
        cond = desc["cond"]
        elem_ast = cond["left"]
        op = ">" if mode == "max" else "<"
        lane_init = "-INFINITY" if mode == "max" else "INFINITY"
        lines.append("    if (a->sequential) {")
        lines.append("        double _m = a->init_d;")
        lines.append("        for (_i = start; _i < end; _i++) {")
        expr = _fast_expr(elem_ast, ctx, "_i", None, vars_table)
        lines.append(f"            double _x = {expr};")
        compare = _fast_cond(
            cond, ctx, "_i", "_m", vars_table, elem_override="_x"
        )
        lines.append(f"            if ({compare}) _m = _x;")
        lines.append("        }")
        lines.append("        a->out_d[tid] = _m;")
        lines.append("        return;")
        lines.append("    }")
        # Vectorized max/min. Semantics of `if x > m: m = x` are preserved:
        # NaN elements never update, a NaN initial accumulator sticks, and
        # signed-zero ties keep the first zero in scan order (rare scalar
        # replay below when the result is zero and the init value is not).
        lines.append("    double _m = a->init_d;")
        lines.append("    if (isnan(_m)) { a->out_d[tid] = _m; return; }")
        lines.append(
            f"    double _l0 = {lane_init}, _l1 = {lane_init}, "
            f"_l2 = {lane_init}, _l3 = {lane_init};"
        )
        lines.append("    _i = start;")
        lines.extend(_fast_pragmas())
        lines.append("    for (_i = start; _i < end - 3; _i += 4) {")
        for lane in range(4):
            idx_expr = "_i" if lane == 0 else f"(_i + {lane})"
            expr = _fast_expr(elem_ast, ctx, idx_expr, None, vars_table)
            lines.append(f"        double _x{lane} = {expr};")
            lines.append(f"        if (_x{lane} {op} _l{lane}) _l{lane} = _x{lane};")
        lines.append("    }")
        lines.append("    double _r = _m;")
        for lane in range(4):
            lines.append(f"    if (_l{lane} {op} _r) _r = _l{lane};")
        lines.append("    for (; _i < end; _i++) {")
        expr = _fast_expr(elem_ast, ctx, "_i", None, vars_table)
        lines.append(f"        double _xt = {expr};")
        lines.append(f"        if (_xt {op} _r) _r = _xt;")
        lines.append("    }")
        lines.append("    if (_r == 0.0 && _m != 0.0) {")
        lines.append("        _r = _m;")
        lines.append("        for (_i = start; _i < end; _i++) {")
        expr = _fast_expr(elem_ast, ctx, "_i", None, vars_table)
        lines.append(f"            double _xz = {expr};")
        lines.append(f"            if (_xz {op} _r) _r = _xz;")
        lines.append("        }")
        lines.append("    }")
        lines.append("    a->out_d[tid] = _r;")
    lines.append("}")
    return lines


def _fast_fill_ivars(
    spec: Mapping[str, Any], vars_table: Mapping[str, str], indent: str
) -> list[str]:
    lines: list[str] = []
    for var in spec["ivars"]:
        if vars_table.get(var) == "float":
            src = _cname(var)
        else:
            src = f"((double)({_cname(var)}))"
        lines.append(f"{indent}_args.iv_{_cname(var)} = {src};")
    return lines


def _fast_fill_init(
    desc: Mapping[str, Any], indent: str
) -> list[str]:
    mode = desc["mode"]
    lines: list[str] = []
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            lines.append(f"{indent}_args.init_d[{k}] = {_cname(acc['var'])};")
    elif mode == "count":
        lines.append(f"{indent}_args.init_i = {_cname(desc['count_var'])};")
    else:
        lines.append(f"{indent}_args.init_d = {_cname(desc['acc_var'])};")
    return lines


def _fast_merge_lines(
    desc: Mapping[str, Any],
    spec: Mapping[str, Any],
    indent: str,
    vars_table: Mapping[str, str],
) -> list[str]:
    mode = desc["mode"]
    lines: list[str] = []
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            var = _cname(acc["var"])
            lines.append(f"{indent}double _r{k} = {var};")
            lines.append(
                f"{indent}for (int _t = 0; _t < _args.nshards; _t++) "
                f"_r{k} += _args.out_d[{k}][_t];"
            )
            lines.append(f"{indent}{var} = _r{k};")
    elif mode == "count":
        var = _cname(desc["count_var"])
        lines.append(f"{indent}int64_t _tot = 0;")
        lines.append(
            f"{indent}for (int _t = 0; _t < _args.nshards; _t++) "
            "_tot += _args.out_i[_t];"
        )
        lines.append(f"{indent}if ({var} > INT64_MAX - _tot) KEEL_RET(1);")
        lines.append(f"{indent}{var} += _tot;")
    else:
        var = _cname(desc["acc_var"])
        cond = desc["cond"]
        lines.append(f"{indent}double _rm = {var};")
        lines.append(
            f"{indent}for (int _t = 0; _t < _args.nshards; _t++) {{"
        )
        lines.append(f"{indent}    double _sv = _args.out_d[_t];")
        compare = _fast_cond(
            cond,
            {"vars": "args", "array": False, "cols": {}, "scalars": {}},
            "0",
            "_rm",
            vars_table,
            elem_override="_sv",
        )
        lines.append(f"{indent}    if ({compare}) _rm = _sv;")
        lines.append(f"{indent}}}")
        lines.append(f"{indent}{var} = _rm;")
    return lines


def _fast_single_assign(
    desc: Mapping[str, Any],
    spec: Mapping[str, Any],
    indent: str,
    vars_table: Mapping[str, str],
) -> list[str]:
    mode = desc["mode"]
    lines: list[str] = [f"{indent}if (_args.sequential) {{"]
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            lines.append(f"{indent}    {_cname(acc['var'])} = _args.out_d[{k}][0];")
    elif mode == "count":
        lines.append(
            f"{indent}    {_cname(desc['count_var'])} = _args.out_i[0];"
        )
    else:
        lines.append(
            f"{indent}    {_cname(desc['acc_var'])} = _args.out_d[0];"
        )
    lines.append(f"{indent}}} else {{")
    # For a single vectorized shard, the shard partials exclude the initial
    # accumulator value (sum/count) or include it (max/min merge is idempotent).
    lines.extend(
        _fast_merge_lines(desc, spec, indent + "    ", vars_table)
    )
    lines.append(f"{indent}}}")
    return lines


def _emit_nested_main(
    desc: Mapping[str, Any], vars_table: Mapping[str, str]
) -> list[str]:
    """Emit bit-exact nested sum-product loops with hoisted inner bounds.

    Both source lists are converted/validated once into contiguous double
    columns; the inner length and 64-byte-aligned column pointers live outside
    the outer loop. The inner loop keeps CPython's exact sequential float
    association order (single accumulator, no multi-lane reassociation, no
    manual unrolling: clang schedules the plain sequential loop better on
    Apple M4 and manual 2x/4x/8x unrolling was measured slower with the same
    pragma/ffp-contract=off); the outer element is used through a local `_x`
    instead of storing it back into the IR variable every outer iteration.
    """
    lines: list[str] = []
    lines.append("    /* keel nested loop: sum */")
    lines.append(
        "    /* keel nested hoist: inner length and float columns outside outer loop */"
    )
    lines.append("    {")
    outer_src = _cname(desc["outer_source"])
    inner_src = _cname(desc["inner_source"])
    lines.append(
        f"        KeelNumCache* _nc0 = keel_num_get(_ctx, {outer_src}, 1);"
    )
    lines.append("        if (!_nc0) KEEL_RET(1);")
    lines.append(
        f"        KeelNumCache* _nc1 = keel_num_get(_ctx, {inner_src}, 1);"
    )
    lines.append("        if (!_nc1) KEEL_RET(1);")
    lines.append("        const int64_t _nx = _nc0->len;")
    lines.append("        const int64_t _ny = _nc1->len;")
    lines.append(
        "        const double* restrict _xb = (const double*)__builtin_assume_aligned(_nc0->fvals, 64);"
    )
    lines.append(
        "        const double* restrict _yb = (const double*)__builtin_assume_aligned(_nc1->fvals, 64);"
    )
    lines.append("        int64_t _i, _j;")
    accs = list(desc.get("accs") or [])
    for a_idx, acc in enumerate(accs):
        lines.append(f"        double _acc{a_idx} = {_cname(acc['var'])};")
    outer_var = _cname(desc["outer_elem_var"])
    inner_var = _cname(desc["inner_elem_var"])
    ctx = {
        "array": True,
        "cols": {("elem", None): "_yb"},
        "vars": "local",
        "var_names": {desc["outer_elem_var"]: "_x"},
    }
    exprs = [
        _fast_expr(acc["expr"], ctx, "_j", None, vars_table) for acc in accs
    ]
    lines.append("        for (_i = 0; _i < _nx; _i++) {")
    lines.append("            const double _x = _xb[_i];")
    lines.append("            for (_j = 0; _j < _ny; _j++) {")
    for a_idx in range(len(accs)):
        lines.append(f"                _acc{a_idx} += {exprs[a_idx]};")
    lines.append("            }")
    lines.append("        }")
    lines.append(f"        if (_nx > 0) {outer_var} = _xb[_nx - 1];")
    lines.append(f"        if (_nx > 0 && _ny > 0) {inner_var} = _yb[_ny - 1];")
    for a_idx, acc in enumerate(accs):
        lines.append(f"        {_cname(acc['var'])} = _acc{a_idx};")
    lines.append("    }")
    return lines


def _emit_fast_main(
    desc: Mapping[str, Any],
    fid: int,
    spec: Mapping[str, Any],
    vars_table: Mapping[str, str],
    parallel: bool,
) -> list[str]:
    mode = desc["mode"]
    kind = desc["kind"]
    args_t = f"KeelFastArgs_{fid}"
    shard = f"keel_fast_{fid}_shard"
    lines: list[str] = []
    suffix = ""
    if desc.get("fused_headers"):
        suffix = " (fused)"
    lines.append(f"    /* keel fast loop: {mode}{suffix} */")
    lines.append("    {")
    lines.append("        KeelFastArgs_" + str(fid) + " _args;")
    lines.append("        (void)_args;")
    # ------------------------------------------------------------------
    # Record loops always read contiguous shadow columns.
    # ------------------------------------------------------------------
    if kind == "record":
        iter_var = _cname(desc["iter_var"])
        lines.append(f"        KeelShadow* _sh = {iter_var}.shadow;")
        lines.append("        if (!_sh) KEEL_RET(1);")
        for k, (atom_kind, atom_val) in enumerate(spec["col_keys"]):
            if atom_kind == "proj":
                pa, pb = atom_val
                lines.append(
                    f"        if (_sh->ncols <= {pa} || _sh->tags[{pa}] != 0 || "
                    f"_sh->ncols <= {pb} || _sh->tags[{pb}] != 0) KEEL_RET(1);"
                )
                lines.append(
                    f"        const double* _c{k} = keel_shadow_proj_get(_sh, "
                    f"(int64_t){pa}, (int64_t){pb});"
                )
                lines.append(f"        if (!_c{k}) KEEL_RET(1);")
            else:
                slot = atom_val
                lines.append(
                    f"        if (_sh->ncols <= {slot} || _sh->tags[{slot}] != 0) KEEL_RET(1);"
                )
                lines.append(f"        const double* _c{k} = _sh->fcols[{slot}];")
        lines.append("        int64_t _n = _sh->len;")
        if not parallel:
            lines.append("        _args.n = _n;")
            lines.append("        _args.nshards = 1;")
            lines.append("        _args.sequential = 1;")
            for k in range(len(spec["col_keys"])):
                lines.append(f"        _args.c{k} = _c{k};")
            lines.extend(_fast_fill_init(desc, "        "))
            lines.extend(_fast_fill_ivars(spec, vars_table, "        "))
            lines.append(f"        {shard}(&_args, 0);")
            lines.append("        if (_args.err[0]) KEEL_RET(1);")
            lines.extend(_fast_single_assign(desc, spec, "        ", vars_table))
        else:
            lines.append("        _args.n = _n;")
            for k in range(len(spec["col_keys"])):
                lines.append(f"        _args.c{k} = _c{k};")
            lines.extend(_fast_fill_init(desc, "        "))
            lines.extend(_fast_fill_ivars(spec, vars_table, "        "))
            lines.append("        int _done = 0;")
            lines.append("        if (_n >= KEEL_PARALLEL_MIN_N) {")
            lines.append("            int _nt = 0;")
            lines.append("            #ifdef _OPENMP")
            lines.append("            _nt = keel_omp_threads();")
            lines.append("            #else")
            lines.append("            _nt = keel_pool_shards();")
            lines.append("            #endif")
            lines.append("            if (_nt > 1) {")
            lines.append("                _args.nshards = _nt;")
            lines.append("                _args.sequential = 0;")
            lines.append("                #ifdef _OPENMP")
            lines.append(
                "                #pragma omp parallel for schedule(static, 1) num_threads(_nt)"
            )
            lines.append(
                f"                for (int _tid = 0; _tid < _nt; _tid++) {shard}(&_args, _tid);"
            )
            lines.append("                int _err = 0;")
            lines.append(
                "                for (int _t = 0; _t < _nt; _t++) _err |= _args.err[_t];"
            )
            lines.append("                if (!_err) {")
            lines.extend(
                _fast_merge_lines(desc, spec, "                    ", vars_table)
            )
            lines.append("                    _done = 1;")
            lines.append("                }")
            lines.append("                #else")
            lines.append(
                f"                if (keel_pool_dispatch({shard}, &_args)) {{"
            )
            lines.append("                    int _err = 0;")
            lines.append(
                "                    for (int _t = 0; _t < _nt; _t++) _err |= _args.err[_t];"
            )
            lines.append("                    if (!_err) {")
            lines.extend(
                _fast_merge_lines(desc, spec, "                        ", vars_table)
            )
            lines.append("                        _done = 1;")
            lines.append("                    }")
            lines.append("                }")
            lines.append("                #endif")
            lines.append("            }")
            lines.append("        }")
            lines.append("        if (!_done) {")
            lines.append("            _args.nshards = 1;")
            lines.append(
                "            _args.sequential = (_n < KEEL_PARALLEL_MIN_N) ? 1 : 0;"
            )
            lines.append(f"            {shard}(&_args, 0);")
            lines.append("            if (_args.err[0]) KEEL_RET(1);")
            lines.extend(
                _fast_single_assign(desc, spec, "            ", vars_table)
            )
            lines.append("        }")
        lines.append("    }")
        return lines

    # ------------------------------------------------------------------
    # Numeric foreach / range loops: small n stays zero-copy direct and
    # bit-exact; large n uses the contiguous aligned value cache.
    # ------------------------------------------------------------------
    if kind == "foreach":
        seqs = [desc["source"]]
        indexed = [desc["source"]]
        raw_index_for_col = [0]
    else:
        seqs = list(desc["containers"])
        indexed = list(desc["indexed"])
        raw_index_for_col = [seqs.index(c) for c in indexed]
    lines.append(f"        (void)_args;")
    for i, container in enumerate(seqs):
        lines.append(f"        PyObject* _seq{i} = {_cname(container)};")
        lines.append(
            f"        if (!PyList_CheckExact(_seq{i}) && !PyTuple_CheckExact(_seq{i})) KEEL_RET(1);"
        )
        lines.append(f"        Py_ssize_t _sn{i} = 0; int _st{i} = 0;")
        lines.append(
            f"        const PyObject* const* _raw{i} = keel_seq_items_view(_seq{i}, &_sn{i}, &_st{i});"
        )
    lines.append("        int64_t _n = (int64_t)_sn0;")
    for i in range(1, len(seqs)):
        lines.append(f"        if (_sn{i} < _n) KEEL_RET(1);")
    # Scalar atom mapping for the direct zero-copy path.
    scalars: dict[tuple[str, Any], str] = {}
    if kind == "foreach":
        scalars[("elem", None)] = "_x0"
    else:
        for k, name in enumerate(indexed):
            scalars[("subscr", name)] = f"_x{k}"
    ctx_local = {"array": False, "scalars": scalars, "vars": "local"}

    lines.append("        if (_n < KEEL_PARALLEL_MIN_N) {")
    lines.append("            int64_t _i;")
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            lines.append(f"            double _s{k} = {_cname(acc['var'])};")
    elif mode == "count":
        lines.append(f"            int64_t _c = {_cname(desc['count_var'])};")
    else:
        lines.append(f"            double _m = {_cname(desc['acc_var'])};")
    lines.append("            for (_i = 0; _i < _n; _i++) {")
    for k in range(len(indexed)):
        raw_idx = raw_index_for_col[k]
        lines.append(
            f"                PyObject* _o{k} = (PyObject*)_raw{raw_idx}[_i];"
        )
        lines.append(f"                if (!PyFloat_CheckExact(_o{k})) KEEL_RET(1);")
        lines.append(
            f"                double _x{k} = PyFloat_AS_DOUBLE(_o{k});"
        )
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            expr = _fast_expr(acc["expr"], ctx_local, "_i", None, vars_table)
            lines.append(f"                _s{k} += {expr};")
    elif mode == "count":
        compare = _fast_cond(desc["cond"], ctx_local, "_i", None, vars_table)
        lines.append(f"                if ({compare}) {{")
        lines.append(
            "                    if (_c == INT64_MAX) KEEL_RET(1);"
        )
        lines.append("                    _c++;")
        lines.append("                }")
    else:
        cond = desc["cond"]
        elem_expr = _fast_expr(cond["left"], ctx_local, None, None, vars_table)
        lines.append(f"                double _ev = {elem_expr};")
        compare = _fast_cond(
            cond, ctx_local, None, "_m", vars_table, elem_override="_ev"
        )
        lines.append(f"                if ({compare}) _m = _ev;")
    lines.append("            }")
    if mode == "sum":
        for k, acc in enumerate(desc["accs"]):
            lines.append(f"            {_cname(acc['var'])} = _s{k};")
    elif mode == "count":
        lines.append(f"            {_cname(desc['count_var'])} = _c;")
    else:
        lines.append(f"            {_cname(desc['acc_var'])} = _m;")
    lines.append("        } else {")
    # Cache lookup without validation: parallel shards validate their slices.
    for k in range(len(indexed)):
        raw_idx = raw_index_for_col[k]
        lines.append(
            f"            KeelNumCache* _cache{k} = keel_num_get(_ctx, _seq{raw_idx}, 0);"
        )
        lines.append(f"            if (!_cache{k}) KEEL_RET(1);")
        lines.append(f"            _args.c{k} = _cache{k}->fvals;")
        lines.append(f"            _args.lv{k} = _raw{raw_idx};")
        lines.append(
            f"            _args.cv{k} = (const PyObject* const*)_cache{k}->items;"
        )
        lines.append(
            f"            _args.val{k} = (_cache{k}->is_tuple) ? 0 : 1;"
        )
        lines.append(f"            _args.runs{k} = _cache{k}->runs;")
        lines.append(f"            _args.nruns{k} = _cache{k}->nruns;")
        lines.append(f"            _args.pos{k} = _cache{k}->posmask;")
        lines.append(f"            _args.neg{k} = _cache{k}->negmask;")
        lines.append(f"            _args.nwords{k} = _cache{k}->nmask;")
    lines.append("            _args.n = _n;")
    lines.append("            _args.nshards = 1;")
    lines.append("            _args.sequential = 0;")
    lines.extend(_fast_fill_init(desc, "            "))
    lines.extend(_fast_fill_ivars(spec, vars_table, "            "))
    lines.append("            int _done = 0;")
    if parallel:
        lines.append("            int _nt = 0;")
        lines.append("            #ifdef _OPENMP")
        lines.append("            _nt = keel_omp_threads();")
        lines.append("            #else")
        lines.append("            _nt = keel_pool_shards();")
        lines.append("            #endif")
        lines.append("            if (_nt > 1) {")
        lines.append("                _args.nshards = _nt;")
        lines.append("                #ifdef _OPENMP")
        lines.append(
            "                #pragma omp parallel for schedule(static, 1) num_threads(_nt)"
        )
        lines.append(
            f"                for (int _tid = 0; _tid < _nt; _tid++) {shard}(&_args, _tid);"
        )
        lines.append("                int _err = 0;")
        lines.append(
            "                for (int _t = 0; _t < _nt; _t++) _err |= _args.err[_t];"
        )
        lines.append("                if (!_err) {")
        lines.extend(
            _fast_merge_lines(desc, spec, "                    ", vars_table)
        )
        lines.append("                    _done = 1;")
        lines.append("                }")
        lines.append("                #else")
        lines.append(
            f"                if (keel_pool_dispatch({shard}, &_args)) {{"
        )
        lines.append("                    int _err = 0;")
        lines.append(
            "                    for (int _t = 0; _t < _nt; _t++) _err |= _args.err[_t];"
        )
        lines.append("                    if (!_err) {")
        lines.extend(
            _fast_merge_lines(desc, spec, "                        ", vars_table)
        )
        lines.append("                        _done = 1;")
        lines.append("                    }")
        lines.append("                }")
        lines.append("                #endif")
        lines.append("            }")
    lines.append("            if (!_done) {")
    # Single-threaded path (or fallback after a stale parallel validation):
    # the shard validates the live list slice itself, so the happy path pays
    # for exactly one validation pass. Only a detected mutation triggers a
    # rebuild, after which validation is skipped (val=0) for the replay.
    lines.append("                _args.nshards = 1;")
    lines.append("                _args.sequential = 0;")
    lines.append(f"                {shard}(&_args, 0);")
    lines.append("                if (_args.err[0]) {")
    for k in range(len(indexed)):
        raw_idx = raw_index_for_col[k]
        lines.append(
            f"                    _cache{k} = keel_num_get(_ctx, _seq{raw_idx}, 1);"
        )
        lines.append(f"                    if (!_cache{k}) KEEL_RET(1);")
        lines.append(f"                    _args.c{k} = _cache{k}->fvals;")
        lines.append(
            f"                    _args.cv{k} = (const PyObject* const*)_cache{k}->items;"
        )
        lines.append(f"                    _args.runs{k} = _cache{k}->runs;")
        lines.append(f"                    _args.nruns{k} = _cache{k}->nruns;")
        lines.append(f"                    _args.pos{k} = _cache{k}->posmask;")
        lines.append(f"                    _args.neg{k} = _cache{k}->negmask;")
        lines.append(f"                    _args.nwords{k} = _cache{k}->nmask;")
        lines.append(f"                    _args.val{k} = 0;")
    lines.append(f"                    {shard}(&_args, 0);")
    lines.append("                    if (_args.err[0]) KEEL_RET(1);")
    lines.append("                }")
    lines.extend(
        _fast_single_assign(desc, spec, "                ", vars_table)
    )
    lines.append("            }")
    lines.append("        }")
    lines.append("    }")
    return lines


def _emit_fast_loop_defs(
    desc: Mapping[str, Any],
    fid: int,
    vars_table: Mapping[str, str],
) -> list[str]:
    spec = _fast_spec(desc, vars_table)
    return _emit_fast_shard_def(desc, fid, spec, vars_table)


_STR_COUNT_INVERT = {
    "==": "!=",
    "!=": "==",
    "<": ">=",
    "<=": ">",
    ">": "<=",
    ">=": "<",
}


def _detect_str_ascii_count(
    ir: Mapping[str, Any], vars_table: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Recognize `acc = 0.0; for ch in text: if ch <op> C: acc += 1.0; return acc`.

    Only this exact shape (one string loop, one char/constant predicate, one
    float accumulator initialized to 0.0 and incremented by 1.0) is eligible.
    The fast path counts matching ASCII bytes as an integer and converts once:
    repeated `0.0 + 1.0` is bit-exact equal to float(count) while count <= 2**53
    (a string that large cannot exist in memory), and non-ASCII strings fall
    through to the generic code-point loop.
    """
    blocks = list(ir.get("blocks") or [])
    if len(blocks) != 6:
        return None
    by_label = {block.get("label"): block for block in blocks}
    entry = by_label.get(ir.get("entry"))
    if not isinstance(entry, dict):
        return None
    init_it = None
    acc = None
    for instr in entry.get("instrs") or []:
        op = instr.get("op")
        if op == "str_iter_init":
            init_it = instr
        elif op == "move" and isinstance(instr.get("src"), Mapping):
            src = instr["src"]
            if (
                instr.get("type") == "float"
                and src.get("const") == 0.0
                and not isinstance(src.get("const"), bool)
                and isinstance(instr.get("dst"), str)
            ):
                acc = instr["dst"]
            else:
                return None
        else:
            return None
    if init_it is None or acc is None or len(entry.get("instrs") or []) != 2:
        return None
    src = init_it.get("src")
    it = init_it.get("dst")
    if not isinstance(src, str) or not isinstance(it, str) or vars_table.get(src) != "str":
        return None
    entry_term = entry.get("term") or {}
    if entry_term.get("op") != "jump":
        return None
    header_label = entry_term.get("target")
    header = by_label.get(header_label)
    if not isinstance(header, dict) or header.get("instrs"):
        return None
    header_term = header.get("term") or {}
    if header_term.get("op") != "str_iter_next" or header_term.get("iter") != it:
        return None
    step_var = header_term.get("dst")
    cmp_label = header_term.get("continue")
    done_label = header_term.get("if_done")
    cmp_block = by_label.get(cmp_label)
    done_block = by_label.get(done_label)
    if not isinstance(step_var, str) or not isinstance(cmp_block, dict) or not isinstance(done_block, dict):
        return None
    # Predicate block: optional `ch = t` move + char/const cmp.
    char_var = step_var
    cmp_instr = None
    for instr in cmp_block.get("instrs") or []:
        op = instr.get("op")
        if op == "move" and instr.get("src") == step_var and instr.get("type") == "char":
            char_var = instr.get("dst")
        elif op == "cmp" and cmp_instr is None:
            cmp_instr = instr
        else:
            return None
    if cmp_instr is None or len(cmp_block.get("instrs") or []) > 2:
        return None
    kind = cmp_instr.get("kind")
    if kind not in _STR_COUNT_INVERT:
        return None
    left = cmp_instr.get("left")
    right = cmp_instr.get("right")
    if left == char_var and isinstance(right, Mapping) and "const" in right:
        code = right["const"]
    elif right == char_var and isinstance(left, Mapping) and "const" in left:
        code = left["const"]
    else:
        return None
    if isinstance(code, bool) or not isinstance(code, int) or not (0 <= code <= 127):
        return None
    cmp_term = cmp_block.get("term") or {}
    if cmp_term.get("op") != "branch" or cmp_term.get("cond") != cmp_instr.get("dst"):
        return None
    true_label = cmp_term.get("if_true")
    false_label = cmp_term.get("if_false")
    if true_label not in by_label or false_label not in by_label:
        return None
    # One side skips straight back to the header, the other increments acc by 1.
    def is_skip(label: str) -> bool:
        block = by_label[label]
        term = block.get("term") or {}
        return (
            not (block.get("instrs") or [])
            and term.get("op") == "jump"
            and term.get("target") == header_label
        )

    def is_inc(label: str) -> bool:
        block = by_label[label]
        instrs = block.get("instrs") or []
        term = block.get("term") or {}
        if term.get("op") != "jump" or term.get("target") != header_label or len(instrs) != 2:
            return False
        binop, move = instrs
        if binop.get("op") != "binop" or binop.get("kind") != "add" or binop.get("type") != "float":
            return False
        left_op, right_op = binop.get("left"), binop.get("right")
        one = lambda x: isinstance(x, Mapping) and "const" in x and x["const"] == 1.0 and not isinstance(x["const"], bool)
        if not ((left_op == acc and one(right_op)) or (right_op == acc and one(left_op))):
            return False
        return (
            move.get("op") == "move"
            and move.get("dst") == acc
            and move.get("src") == binop.get("dst")
            and move.get("type") == "float"
        )

    if is_skip(true_label) and is_inc(false_label):
        eff_kind = _STR_COUNT_INVERT[kind]
    elif is_inc(true_label) and is_skip(false_label):
        eff_kind = kind
    else:
        return None
    if extra := set(by_label) - {ir.get("entry"), header_label, cmp_label, true_label, false_label, done_label}:
        return None
    done_term = done_block.get("term") or {}
    if done_block.get("instrs") or done_term.get("op") != "return":
        return None
    if done_term.get("value") != acc or done_term.get("type") != "float":
        return None
    return {"src": src, "acc": acc, "op": eff_kind, "const": code}


def _emit_str_ascii_count_fast(desc: Mapping[str, Any]) -> list[str]:
    src = _cname(desc["src"])
    acc = _cname(desc["acc"])
    return [
        "    /* keel fast path: ASCII string count (bit-exact float count) */",
        f"    if (PyUnicode_CheckExact({src}) && PyUnicode_IS_ASCII({src})) {{",
        f"        const uint8_t* _sd = (const uint8_t*)PyUnicode_1BYTE_DATA({src});",
        f"        Py_ssize_t _sn = PyUnicode_GET_LENGTH({src});",
        f"        Py_ssize_t _sc = 0;",
        f"        for (Py_ssize_t _si = 0; _si < _sn; _si++) {{",
        f"            _sc += (_sd[_si] {desc['op']} {int(desc['const'])}) ? 1 : 0;",
        "        }",
        f"        {acc} = (double)_sc;",
        f"        *out_tag = 0; *out_f = {acc}; KEEL_RET(0);",
        "    }",
    ]


def _generate_line_parse_sum_c() -> str:
    """Emit the guarded native kernel for `special="line_parse_sum"`."""
    lines: list[str] = [_PRELUDE]
    lines.append('#include <errno.h>')
    lines.append(f'const char* keel_bc_abi(void) {{ return "{ABI}"; }}')
    lines.append("")
    lines.append(r"""
static inline int keel_lps_is_space(unsigned char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f'
        || (c >= 0x1c && c <= 0x1f);
}

static int keel_lps_fallback_parse(const uint8_t* p, Py_ssize_t n, double* out) {
    char stackbuf[64];
    char* buf = stackbuf;
    int heap = 0;
    if (n + 1 > (Py_ssize_t)sizeof(stackbuf)) {
        buf = (char*)malloc((size_t)n + 1);
        if (!buf) return 0;
        heap = 1;
    }
    memcpy(buf, p, (size_t)n);
    buf[n] = '\0';
    errno = 0;
    char* end = NULL;
    double v = PyOS_string_to_double(buf, &end, NULL);
    int ok = (!PyErr_Occurred() && end == buf + n && end != buf && errno != ERANGE);
    if (heap) free(buf);
    if (!ok) { if (PyErr_Occurred()) PyErr_Clear(); return 0; }
    *out = v;
    return 1;
}

static inline int keel_lps_parse_double(const uint8_t* p, Py_ssize_t n, double* out) {
    static const double pow10[23] = {
        1.0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11,
        1e12, 1e13, 1e14, 1e15, 1e16, 1e17, 1e18, 1e19, 1e20, 1e21, 1e22
    };
    Py_ssize_t i = 0;
    int neg = 0;
    if (i < n && (p[i] == '+' || p[i] == '-')) {
        neg = (p[i] == '-');
        i++;
    }
    uint64_t mant = 0;
    int digits = 0;
    int frac = 0;
    int saw = 0;
    while (i < n && p[i] >= '0' && p[i] <= '9') {
        saw = 1;
        if (digits < 19) mant = mant * 10 + (uint64_t)(p[i] - '0');
        digits++;
        i++;
    }
    if (i < n && p[i] == '.') {
        i++;
        while (i < n && p[i] >= '0' && p[i] <= '9') {
            saw = 1;
            if (digits < 19) mant = mant * 10 + (uint64_t)(p[i] - '0');
            digits++;
            frac++;
            i++;
        }
    }
    if (!saw) return keel_lps_fallback_parse(p, n, out);
    int exp = 0;
    if (i < n && (p[i] == 'e' || p[i] == 'E')) {
        i++;
        int eneg = 0;
        if (i < n && (p[i] == '+' || p[i] == '-')) { eneg = (p[i] == '-'); i++; }
        int edig = 0;
        while (i < n && p[i] >= '0' && p[i] <= '9') {
            if (exp < 100000) exp = exp * 10 + (p[i] - '0');
            edig++;
            i++;
        }
        if (edig == 0) return keel_lps_fallback_parse(p, n, out);
        if (eneg) exp = -exp;
    }
    if (i != n) return keel_lps_fallback_parse(p, n, out);
    if (digits > 15) return keel_lps_fallback_parse(p, n, out);
    if (mant == 0) {
        *out = neg ? -0.0 : 0.0;
        return 1;
    }
    int e10 = exp - frac;
    while (mant % 10 == 0) { mant /= 10; e10 += 1; }
    if (mant > (UINT64_C(9007199254740992)) || e10 < -22 || e10 > 22) {
        return keel_lps_fallback_parse(p, n, out);
    }
    double v = (double)mant;
    if (e10 >= 0) v = v * pow10[e10];
    else v = v / pow10[-e10];
    *out = neg ? -v : v;
    return 1;
}

int keel_bc_call(int64_t nargs, PyObject* a0, PyObject* a1,
                 PyObject* a2, PyObject* a3,
                 int64_t* out_tag, double* out_f, int64_t* out_i) {
    (void)a1; (void)a2; (void)a3; (void)out_i;
    if (nargs != 1) KEEL_RET(1);
    const PyObject* const* items = NULL;
    Py_ssize_t n = 0;
    if (PyList_CheckExact(a0)) {
        n = PyList_GET_SIZE(a0);
        items = (const PyObject* const*)((PyListObject*)a0)->ob_item;
    } else if (PyTuple_CheckExact(a0)) {
        n = PyTuple_GET_SIZE(a0);
        items = (const PyObject* const*)((PyTupleObject*)a0)->ob_item;
    } else {
        KEEL_RET(1);
    }
    double total = 0.0;
    for (Py_ssize_t i = 0; i < n; i++) {
        PyObject* line = (PyObject*)items[i];
        if (!PyUnicode_CheckExact(line) || !PyUnicode_IS_ASCII(line)) KEEL_RET(1);
        const uint8_t* s = (const uint8_t*)PyUnicode_1BYTE_DATA(line);
        Py_ssize_t len = PyUnicode_GET_LENGTH(line);
        Py_ssize_t lo = 0, hi = len;
        while (lo < hi && keel_lps_is_space(s[lo])) lo++;
        while (hi > lo && keel_lps_is_space(s[hi - 1])) hi--;
        if (lo == hi) continue;
        double value = 0.0;
        if (!keel_lps_parse_double(s + lo, hi - lo, &value)) KEEL_RET(1);
        total += value;
    }
    *out_tag = 0;
    *out_f = total;
    KEEL_RET(0);
}
""")
    return "\n".join(lines)


def generate_c(
    ir: Mapping[str, Any],
    *,
    optimize: bool = True,
    vectorize: bool = False,
    parallel: bool = True,
) -> str:
    """Lower `keel.m6.ir.v1` into C source text.

    By default the S6 IR optimization passes (`bytecode_passes.optimize_ir`)
    run first; pass `optimize=False` only for pass/benchmark comparisons.
    `vectorize=True` emits S8 SIMD/parallel fast paths for canonical reduction
    loops; `parallel=False` keeps those fast paths single-threaded.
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
    special = ir.get("special")
    if special:
        pipeline = ir.get("pipeline")
        if special == "line_parse_sum" and isinstance(pipeline, Mapping) and pipeline.get("kind") == "line_parse_sum":
            if len(arg_names) != 1 or arg_types != ["list"]:
                raise BCCompileError("line_parse_sum special IR expects one list argument")
            return _generate_line_parse_sum_c()
        raise BCCompileError(f"unsupported special IR {special!r}")

    return_types = {
        (block.get("term") or {}).get("type")
        for block in blocks
        if (block.get("term") or {}).get("op") == "return"
    }
    object_return = any(t in ("dict", "ostr", "pyobj", "pobj", "none", "obj_iter") for t in return_types)
    abi = (
        ABI_V3
        if object_return
        else (ABI_V2 if "tuple" in return_types else ABI)
    )

    lines: list[str] = [_PRELUDE]
    lines.append(f'const char* keel_bc_abi(void) {{ return "{abi}"; }}')
    lines.append("")

    fast_by_header: dict[str, dict[str, Any]] = {}
    fast_specs: dict[str, dict[str, Any]] = {}
    if vectorize:
        from . import bytecode_passes

        fast_descs = bytecode_passes.analyze_vector_loops(ir)
        for fid, desc in enumerate(fast_descs, 1):
            desc["_fid"] = fid
            fast_by_header[desc["header"]] = desc
            if desc.get("kind") == "nested":
                continue
            fast_specs[desc["header"]] = _fast_spec(desc, vars_table)
            if desc.get("fused_headers"):
                lines.append(
                    "/* keel fused loops: "
                    + " + ".join(desc["fused_headers"])
                    + " */"
                )
            lines.extend(
                _emit_fast_shard_def(
                    desc, fid, fast_specs[desc["header"]], vars_table
                )
            )
            lines.append("")
    owned_vars = [
        n for n, t in vars_table.items()
        if t in ("dict", "ostr", "self_dict_cache", "pobj", "obj_iter")
    ]
    intvec_vars = [n for n, t in vars_table.items() if t == "intvec"]
    if abi == ABI_V3:
        cleanup_parts = [
            f"Py_XDECREF({_cname(n)});" for n in owned_vars
        ] + [f"keel_intvec_clear(&{_cname(n)});" for n in intvec_vars]
        cleanup_body = " ".join(cleanup_parts)
        lines.append("#undef KEEL_RET")
        lines.append(
            "#define KEEL_RET(v) do { "
            + cleanup_body
            + " PyErr_Clear(); return NULL; } while (0)"
        )
        lines.append(
            "PyObject* keel_bc_call_obj(int64_t nargs, PyObject* a0, PyObject* a1, "
            "PyObject* a2, PyObject* a3) {"
        )
        lines.append("    KeelCtx* _ctx = &_keel_global_ctx;")
        lines.append("    (void)a0; (void)a1; (void)a2; (void)a3;")
    elif abi == ABI_V2:
        lines.append(
            "int keel_bc_call(int64_t nargs, PyObject* a0, PyObject* a1, "
            "PyObject* a2, PyObject* a3, int64_t* out_n, int64_t* out_tags, "
            "double* out_fs, int64_t* out_is) {"
        )
        lines.append("    KeelCtx* _ctx = &_keel_global_ctx;")
        lines.append("    (void)a0; (void)a1; (void)a2; (void)a3;")
        lines.append("    (void)out_n; (void)out_tags; (void)out_fs; (void)out_is;")
    else:
        lines.append(
            "int keel_bc_call(int64_t nargs, PyObject* a0, PyObject* a1, "
            "PyObject* a2, PyObject* a3, int64_t* out_tag, double* out_f, int64_t* out_i) {"
        )
        lines.append("    KeelCtx* _ctx = &_keel_global_ctx;")
        lines.append("    (void)a0; (void)a1; (void)a2; (void)a3;")
        lines.append("    (void)out_tag; (void)out_f; (void)out_i;")

    # Declare all IR variables as unboxed locals.
    for name, tname in vars_table.items():
        if tname == "float":
            lines.append(f"    double {_cname(name)} = 0.0;")
        elif tname in ("int", "bool"):
            lines.append(f"    int64_t {_cname(name)} = 0;")
        elif tname == "char":
            lines.append(f"    int32_t {_cname(name)} = 0;")
        elif tname in ("list", "tuple", "str", "ostr", "dict", "self_dict_cache", "pyobj", "self", "pobj", "obj_iter"):
            lines.append(f"    PyObject* {_cname(name)} = NULL;")
        elif tname == "intvec":
            lines.append(
                f"    KeelIntVec {_cname(name)}; memset(&{_cname(name)}, 0, "
                f"sizeof({_cname(name)}));"
            )
        elif tname.startswith("record<"):
            lines.append(
                f"    KeelRecord {_cname(name)}; memset(&{_cname(name)}, 0, "
                f"sizeof({_cname(name)})); {_cname(name)}.row = -1;"
            )
        elif tname == "str_iter" or tname.startswith("iter<") or tname.startswith("enum<"):
            lines.append(
                f"    KeelIter {_cname(name)}; {_cname(name)}.seq = NULL; "
                f"{_cname(name)}.len = 0; {_cname(name)}.idx = 0; "
                f"{_cname(name)}.is_tuple = 0; {_cname(name)}.is_str = 0; "
                f"{_cname(name)}.str_ascii = 0; {_cname(name)}.str_kind = 0; "
                f"{_cname(name)}.str_data = NULL;"
            )
        elif tname.startswith("zip<"):
            lines.append(
                f"    KeelZip {_cname(name)}; memset(&{_cname(name)}, 0, "
                f"sizeof({_cname(name)}));"
            )
        elif tname == "range":
            lines.append(
                f"    KeelRange {_cname(name)}; {_cname(name)}.cur = 0; "
                f"{_cname(name)}.stop = 0; {_cname(name)}.step = 1;"
            )
        else:
            raise BCCompileError(f"unsupported variable type {tname!r} for {name!r}")

    lines.append(f"    if (nargs != {len(arg_names)}) KEEL_RET(1);")
    for index, (name, tname) in enumerate(zip(arg_names, arg_types)):
        lines.extend(_gen_guard(index, f"a{index}", name, tname))
    if abi == ABI:
        str_count = _detect_str_ascii_count(ir, vars_table)
        if str_count is not None:
            lines.extend(_emit_str_ascii_count_fast(str_count))
    lines.append(f"    goto {ir.get('entry', 'b0')};")

    block_list = blocks
    for index, block in enumerate(block_list):
        lines.append(f"{block['label']}: ;")
        fast_desc = fast_by_header.get(block["label"])
        if fast_desc is not None:
            fid = fast_desc["_fid"]
            if fast_desc.get("fused_headers"):
                lines.append(
                    "    /* keel fused loops: "
                    + " + ".join(fast_desc["fused_headers"])
                    + " */"
                )
            if fast_desc.get("kind") == "nested":
                lines.extend(_emit_nested_main(fast_desc, vars_table))
            else:
                lines.extend(
                    _emit_fast_main(
                        fast_desc,
                        fid,
                        fast_specs[block["label"]],
                        vars_table,
                        parallel,
                    )
                )
            target = fast_desc.get("fused_done") or fast_desc["done"]
            lines.append(f"    goto {target};")
            continue
        for instr in block.get("instrs") or []:
            lines.extend(_gen_instr(instr, vars_table))
        term_lines = _gen_term(block, vars_table, index, block_list, abi)
        if abi != ABI_V3 and intvec_vars:
            cleanup = " ".join(f"keel_intvec_clear(&{_cname(n)});" for n in intvec_vars)
            adjusted: list[str] = []
            for line in term_lines:
                stripped = line.lstrip()
                if "KEEL_RET(0)" in line and not stripped.startswith("if"):
                    adjusted.append(f"    {cleanup} {stripped}")
                else:
                    adjusted.append(line)
            term_lines = adjusted
        lines.extend(term_lines)

    lines.append("    KEEL_RET(1);")
    lines.append("}")
    if abi == ABI_V3:
        lines.append("#undef KEEL_RET")
        lines.append("#define KEEL_RET(v) do { return (v); } while (0)")
    lines.append("")
    return "\n".join(lines)


def _gen_instr(instr: Mapping[str, Any], vars_table: Mapping[str, str]) -> list[str]:
    op = instr.get("op")
    if op == "move":
        dst = instr["dst"]
        dst_type = instr.get("type") or vars_table.get(dst)
        src = instr["src"]
        src_type = _operand_type(src, vars_table)
        if dst_type == "intvec":
            if src_type == "none":
                return [f"    keel_intvec_clear(&{_cname(dst)});"]
            src_expr = _expr(src)
            if src_type == "range":
                return [
                    f"    if (!keel_intvec_from_range(&{_cname(dst)}, &{src_expr})) KEEL_RET(1);"
                ]
            if src_type == "intvec":
                return [
                    f"    if (!keel_intvec_assign(&{_cname(dst)}, &{src_expr})) KEEL_RET(1);"
                ]
            raise BCCompileError(
                f"cannot move {src_type!r} into intvec local {dst!r}"
            )
        src_expr = _expr(src)
        if dst_type in ("ostr", "dict", "self_dict_cache", "pobj", "obj_iter"):
            return [
                f"    if ({src_expr} != {_cname(dst)}) {{",
                f"        PyObject* _tmp_{dst} = {src_expr}; Py_XINCREF(_tmp_{dst});",
                f"        Py_XDECREF({_cname(dst)}); {_cname(dst)} = _tmp_{dst};",
                "    }",
            ]
        if dst_type in ("pyobj", "self"):
            return [f"    {_cname(dst)} = {src_expr};"]
        return [_assign(dst, src_expr, dst_type, src_type)]
    if op == "vec_lit":
        dst = _cname(instr["dst"])
        items = instr.get("items") or []
        if not items:
            return [f"    {dst}.len = 0;"]
        vals = ", ".join(f"(int64_t)({_expr(item)})" for item in items)
        return [
            f"    {{ const int64_t _items[{len(items)}] = {{{vals}}};",
            f"      if (!keel_intvec_from_items(&{dst}, {len(items)}, _items)) KEEL_RET(1); }}",
        ]
    if op == "vec_repeat":
        dst = _cname(instr["dst"])
        src = _cname(instr["src"])
        times = _expr(instr["times"])
        return [
            f"    if (!keel_intvec_repeat(&{dst}, &{src}, (int64_t)({times}))) KEEL_RET(1);"
        ]
    if op == "vec_concat":
        dst = _cname(instr["dst"])
        left = _cname(instr["left"])
        right = _cname(instr["right"])
        return [
            f"    if (!keel_intvec_concat(&{dst}, &{left}, &{right})) KEEL_RET(1);"
        ]
    if op == "vec_get":
        dst = _cname(instr["dst"])
        container = _cname(instr["container"])
        index = _expr(instr["index"])
        return [
            f"    if (!keel_intvec_get(&{container}, (int64_t)({index}), &{dst})) KEEL_RET(1);"
        ]
    if op == "vec_set":
        container = _cname(instr["container"])
        index = _expr(instr["index"])
        value = _expr(instr["value"])
        return [
            f"    if (!keel_intvec_set(&{container}, (int64_t)({index}), (int64_t)({value}))) KEEL_RET(1);"
        ]
    if op == "vec_append":
        container = _cname(instr["container"])
        value = _expr(instr["value"])
        return [
            f"    if (!keel_intvec_append(&{container}, (int64_t)({value}))) KEEL_RET(1);"
        ]
    if op == "vec_len":
        dst = _cname(instr["dst"])
        src = _cname(instr["src"])
        return [f"    {dst} = {src}.len;"]
    if op == "min":
        dst = _cname(instr["dst"])
        args = instr.get("args") or []
        rtype = instr.get("type")
        if not args:
            raise BCCompileError("min instruction needs arguments")
        if rtype == "float":
            cmpop = "double"
            exprs = [_as_double(a, vars_table) for a in args]
        else:
            cmpop = "int64_t"
            exprs = [f"(int64_t)({_expr(a)})" for a in args]
        out = [f"    {dst} = ({cmpop})({exprs[0]});"]
        for expr in exprs[1:]:
            out.append(f"    {{ {cmpop} _m = ({cmpop})({expr}); if (_m < {dst}) {dst} = _m; }}")
        return out
    if op == "int_cast":
        dst = _cname(instr["dst"])
        src_type = instr.get("src_type")
        src = _expr(instr["src"])
        if src_type == "float":
            return [f"    if (!keel_float_to_int({src}, &{dst})) KEEL_RET(1);"]
        return [f"    {dst} = (int64_t)({src});"]
    if op == "str_iter_init":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    if (!PyUnicode_CheckExact({src})) KEEL_RET(1);",
            f"    keel_str_iter_init(&{dst}, {src});",
        ]
    if op == "str_len":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    if (!keel_str_len({src}, &{dst})) KEEL_RET(1);",
        ]
    if op == "str_char":
        dst = _cname(instr["dst"])
        src = _expr(instr["container"])
        index = _expr(instr["index"])
        return [
            f"    if (!keel_str_char({src}, (int64_t)({index}), &{dst})) KEEL_RET(1);",
        ]
    if op == "iter_init":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        layout = instr.get("layout")
        elem = instr.get("elem")
        if isinstance(layout, Mapping) and isinstance(elem, str) and elem.startswith("record<"):
            fields = layout.get("fields") or []
            if not (1 <= len(fields) <= 8):
                raise BCCompileError("record iterator layout needs 1..8 fields")
            kind = layout.get("kind")
            if kind not in ("dict", "tuple"):
                raise BCCompileError(f"unsupported record layout kind {kind!r}")
            tag_map = {"float": 0, "int": 1, "bool": 2}
            names_lit = ", ".join(
                '"' + str(f.get("name", "")).replace("\\", "\\\\").replace('"', '\\"') + '"'
                for f in fields
            )
            tags_lit = ", ".join(str(tag_map.get(f.get("type"), -1)) for f in fields)
            is_dict = 1 if kind == "dict" else 0
            return [
                "    {",
                f"      const char* _names[] = {{{names_lit}}};",
                f"      const int64_t _tags[] = {{{tags_lit}}};",
                f"      KeelShadow* _sh = keel_shadow_get(_ctx, {src}, {is_dict}, "
                f"_names, _tags, {len(fields)});",
                "      if (!_sh) KEEL_RET(1);",
                f"      keel_iter_init_record(&{dst}, _sh);",
                "    }",
            ]
        return [
            f"    keel_iter_init(&{dst}, {src}, PyTuple_CheckExact({src}) ? 1 : 0);"
        ]
    if op == "enum_init":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    keel_iter_init(&{dst}, {src}, PyTuple_CheckExact({src}) ? 1 : 0);"
        ]
    if op == "zip_init":
        dst = _cname(instr["dst"])
        src_a = _expr(instr["src_a"])
        src_b = _expr(instr["src_b"])
        return [
            f"    if (!PyList_CheckExact({src_a}) && !PyTuple_CheckExact({src_a})) KEEL_RET(1);",
            f"    if (!PyList_CheckExact({src_b}) && !PyTuple_CheckExact({src_b})) KEEL_RET(1);",
            f"    keel_zip_init(&{dst}, {src_a}, {src_b});",
        ]
    if op == "len":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    if (!PyList_CheckExact({src}) && !PyTuple_CheckExact({src})) KEEL_RET(1);",
            f"    {dst} = keel_len({src});",
        ]
    if op == "field_get":
        dst = _cname(instr["dst"])
        src = _cname(instr["src"])
        slot = instr.get("slot")
        ftype = instr.get("type")
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            raise BCCompileError(f"invalid field_get slot {slot!r}")
        helper = {
            "float": "keel_record_get_f",
            "int": "keel_record_get_i",
            "bool": "keel_record_get_b",
        }.get(ftype)
        if helper is None:
            raise BCCompileError(f"unsupported field_get type {ftype!r}")
        return [
            f"    if (!{helper}(&{src}, (int64_t){slot}, &{dst})) KEEL_RET(1);"
        ]
    if op == "range_init":
        dst = _cname(instr["dst"])
        stop = _expr(instr["stop"])
        if "step" in instr:
            start = _expr(instr["start"])
            step = _expr(instr["step"])
            return [f"    keel_range_init_step(&{dst}, {start}, {stop}, {step});"]
        if "start" in instr:
            start = _expr(instr["start"])
            return [f"    keel_range_init_from(&{dst}, {start}, {stop});"]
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
            f"    if (!{helper}({container}, (int64_t)({index}), &{dst})) KEEL_RET(1);"
        ]
    if op == "binop":
        return _gen_binop(instr, vars_table)
    if op == "cmp":
        return _gen_cmp(instr, vars_table)
    if op == "dict_new":
        dst = _cname(instr["dst"])
        return [
            f"    Py_XDECREF({dst});",
            f"    {dst} = PyDict_New();",
            f"    if (!{dst}) KEEL_RET(1);",
        ]
    if op == "char_to_str":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            "    { PyObject* _s = NULL;",
            f"      if (!keel_char_to_pystr((int64_t)({src}), &_s)) KEEL_RET(1);",
            f"      Py_XDECREF({dst}); {dst} = _s; }}",
        ]
    if op == "str_slice":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        start = _expr(instr["start"])
        stop = _expr(instr["stop"])
        return [
            "    { PyObject* _s = NULL;",
            f"      if (!keel_str_slice_py((PyObject*)({src}), (int64_t)({start}), (int64_t)({stop}), &_s)) KEEL_RET(1);",
            f"      Py_XDECREF({dst}); {dst} = _s; }}",
        ]
    if op == "dict_contains":
        dst = _cname(instr["dst"])
        key = instr["key"]
        key_type = instr.get("key_type")
        invert = 1 if instr.get("invert") else 0
        lines = ["    {"]
        if key_type in ("int", "bool"):
            lines.append("      PyObject* _dkey = NULL; int _dkey_own = 1;")
            lines.append(
                f"      _dkey = PyLong_FromLongLong((long long)({_expr(key)}));"
            )
            lines.append(
                "      if (!_dkey) { PyErr_Clear(); KEEL_RET(1); }"
            )
            key_expr = "_dkey"
        else:
            lines.append("      PyObject* _dkey = (PyObject*)(" + _expr(key) + "); int _dkey_own = 0;")
            key_expr = "_dkey"
        lines.append("      int64_t _db = 0; int _dok = 0;")
        lines.append(
            f"      _dok = keel_dict_contains_obj({_cname(instr['container'])}, "
            f"{key_expr}, {invert}, &_db);"
        )
        lines.append(
            "      if (_dkey_own) Py_XDECREF(_dkey);"
        )
        lines.append(f"      if (!_dok) KEEL_RET(1); {dst} = _db; }}")
        return lines
    if op == "dict_get":
        dst = _cname(instr["dst"])
        key = instr["key"]
        key_type = instr.get("key_type")
        lines = ["    {"]
        if key_type in ("int", "bool"):
            lines.append("      PyObject* _dkey = PyLong_FromLongLong((long long)(" + _expr(key) + ")); int _dkey_own = 1;")
            lines.append("      if (!_dkey) { PyErr_Clear(); KEEL_RET(1); }")
        else:
            lines.append("      PyObject* _dkey = (PyObject*)(" + _expr(key) + "); int _dkey_own = 0;")
        lines.append("      PyObject* _dv = NULL; int _dok = 0;")
        lines.append(
            f"      _dok = keel_dict_get_obj({_cname(instr['container'])}, _dkey, &_dv);"
        )
        lines.append("      if (_dkey_own) Py_XDECREF(_dkey);")
        lines.append(f"      if (!_dok) KEEL_RET(1); {dst} = _dv; }}")
        return lines
    if op == "dict_set":
        container = _cname(instr["container"])
        key = instr["key"]
        key_type = instr.get("key_type")
        value = instr["value"]
        value_type = instr.get("value_type")
        lines = ["    { PyObject* _dk = NULL; PyObject* _dvv = NULL; int _dk_own = 0; int _dv_own = 0;"]
        if key_type in ("int", "bool"):
            lines.append(f"      _dk = PyLong_FromLongLong((long long)({_expr(key)})); _dk_own = 1;")
        else:
            lines.append(f"      _dk = (PyObject*)({_expr(key)});")
        lines.append("      if (!_dk) { PyErr_Clear(); KEEL_RET(1); }")
        if value_type == "intvec":
            lines.append(
                f"      if (!keel_dict_set_intvec({container}, _dk, &{_cname(value)})) "
                "{ if (_dk_own) Py_XDECREF(_dk); KEEL_RET(1); }"
            )
            lines.append("    }")
            return lines
        if value_type in ("int", "bool"):
            lines.append(f"      _dvv = PyLong_FromLongLong((long long)({_expr(value)})); _dv_own = 1;")
            lines.append("      if (!_dvv) { if (_dk_own) Py_XDECREF(_dk); PyErr_Clear(); KEEL_RET(1); }")
        else:
            lines.append(f"      _dvv = (PyObject*)({_expr(value)});")
        lines.append(
            f"      if (!keel_dict_set_obj({container}, _dk, _dvv)) "
            "{ if (_dk_own) Py_XDECREF(_dk); if (_dv_own) Py_XDECREF(_dvv); KEEL_RET(1); }"
        )
        lines.append("      if (_dk_own) Py_XDECREF(_dk); if (_dv_own) Py_XDECREF(_dvv);")
        lines.append("    }")
        return lines
    if op == "self_dict_bind":
        dst = _cname(instr["dst"])
        receiver = _cname(instr["receiver"])
        attr = instr["attr"]
        return [
            f"    if (!{dst}) {{ if (!keel_self_dict_get_new({receiver}, \"{attr}\", &{dst})) KEEL_RET(1); }}",
        ]
    if op == "call_self_method":
        receiver = _cname(instr["receiver"])
        attr = instr["attr"]
        invalidation = " ".join(
            f"Py_CLEAR({_cname(n)});"
            for n, t in vars_table.items()
            if t == "self_dict_cache"
        )
        return [
            f"    if (!keel_self_call_void({receiver}, \"{attr}\")) KEEL_RET(1);",
        ] + ([f"    {invalidation}"] if invalidation else [])
    if op == "self_attr_get":
        dst = _cname(instr["dst"])
        recv = _cname(instr["receiver"])
        attr = instr["attr"]
        if instr.get("type") == "float":
            return [
                f"    {{ PyObject* _sa = keel_getattr_name((PyObject*)({recv}), \"{attr}\");",
                "      if (!_sa) KEEL_RET(1);",
                "      double _sd = 0.0;",
                "      int _ok = keel_obj_unbox_f(_sa, &_sd);",
                "      Py_DECREF(_sa);",
                f"      if (!_ok) KEEL_RET(1); {dst} = _sd; }}",
            ]
        return [
            f"    {{ PyObject* _sa = keel_getattr_name((PyObject*)({recv}), \"{attr}\");",
            "      if (!_sa) KEEL_RET(1);",
            "      int _ok = keel_obj_unbox_i(_sa, &" + dst + ");",
            "      Py_DECREF(_sa);",
            "      if (!_ok) KEEL_RET(1); }",
        ]
    if op == "unary":
        return _gen_unary(instr, vars_table)
    if op == "obj_null_set":
        dst = _cname(instr["dst"])
        return [f"    Py_XDECREF({dst}); {dst} = NULL;"]
    if op == "obj_or_default":
        dst = _cname(instr["dst"])
        dflt = instr.get("default")
        dtype = _type_of_py_const(dflt)
        lines = ["    {"]
        lines += _box_lines(instr["src"], instr.get("src_type"), "_v", vars_table)
        lines += _box_lines({"const": dflt}, dtype, "_d", vars_table)
        lines += [
            "      PyObject* _r = NULL;",
            "      if (!keel_obj_or_default(_v, _d, &_r)) { Py_XDECREF(_v); Py_XDECREF(_d); KEEL_RET(1); }",
            "      Py_XDECREF(_v); Py_XDECREF(_d);",
            f"      Py_XDECREF({dst}); {dst} = _r;",
            "    }",
        ]
        return lines
    if op == "obj_max_update":
        acc = _cname(instr["acc"])
        lines = ["    {"]
        lines += _box_lines(instr["val"], instr.get("val_type"), "_v", vars_table)
        lines += [
            f"      int _ok = keel_obj_max_update(&{acc}, _v);",
            "      Py_XDECREF(_v);",
            "      if (!_ok) KEEL_RET(1);",
            "    }",
        ]
        return lines
    if op == "obj_max_update_pair":
        acc = _cname(instr["acc"])
        at, bt = instr.get("a_type"), instr.get("b_type")
        aconst = isinstance(instr.get("a"), dict) and "const" in instr["a"]
        bconst = isinstance(instr.get("b"), dict) and "const" in instr["b"]
        if at in ("int", "bool") and bt in ("int", "bool"):
            av = str(int(instr["a"]["const"])) if aconst else f"(int64_t)({_expr(instr['a'])})"
            bv = str(int(instr["b"]["const"])) if bconst else f"(int64_t)({_expr(instr['b'])})"
            return [
                "    {",
                f"      if (!keel_obj_max_update_pair_ii(&{acc}, {av}, {bv})) KEEL_RET(1);",
                "    }",
            ]
        if at in ("int", "bool") and bt == "float":
            av = str(int(instr["a"]["const"])) if aconst else f"(int64_t)({_expr(instr['a'])})"
            bv = repr(float(instr["b"]["const"])) if bconst else f"(double)({_expr(instr['b'])})"
            return [
                "    {",
                "      PyObject* _o0 = PyLong_FromLongLong((long long)(" + av + "));",
                "      PyObject* _o1 = PyFloat_FromDouble((double)(" + bv + "));",
                "      if (!_o0 || !_o1) { Py_XDECREF(_o0); Py_XDECREF(_o1); PyErr_Clear(); KEEL_RET(1); }",
                "      PyObject* _t = PyTuple_New(2);",
                "      if (!_t) { Py_XDECREF(_o0); Py_XDECREF(_o1); PyErr_Clear(); KEEL_RET(1); }",
                "      PyTuple_SET_ITEM(_t, 0, _o0); PyTuple_SET_ITEM(_t, 1, _o1);",
                f"      int _ok = keel_obj_max_update(&{acc}, _t);",
                "      Py_DECREF(_t);",
                "      if (!_ok) KEEL_RET(1);",
                "    }",
            ]
        if at == "float" and bt in ("int", "bool"):
            av = repr(float(instr["a"]["const"])) if aconst else f"(double)({_expr(instr['a'])})"
            bv = str(int(instr["b"]["const"])) if bconst else f"(int64_t)({_expr(instr['b'])})"
            return [
                "    {",
                f"      if (!keel_obj_max_update_pair_fi(&{acc}, (double)({av}), (int64_t)({bv}))) KEEL_RET(1);",
                "    }",
            ]
        return [
            "    {",
            "      PyObject* _o0 = NULL; PyObject* _o1 = NULL;",
        ] + _box_lines(instr["a"], at, "_o0", vars_table) + _box_lines(instr["b"], bt, "_o1", vars_table) + [
            "      PyObject* _t = PyTuple_New(2);",
            "      if (!_t) { Py_XDECREF(_o0); Py_XDECREF(_o1); PyErr_Clear(); KEEL_RET(1); }",
            "      PyObject* _m0 = _o0; PyObject* _m1 = _o1; _o0 = NULL; _o1 = NULL;",
            "      PyTuple_SET_ITEM(_t, 0, _m0); PyTuple_SET_ITEM(_t, 1, _m1);",
            f"      int _ok = keel_obj_max_update(&{acc}, _t);",
            "      Py_DECREF(_t);",
            "      if (!_ok) KEEL_RET(1);",
            "    }",
        ]
    if op == "obj_tuple_new":
        dst = _cname(instr["dst"])
        args = list(instr.get("args") or [])
        types = list(instr.get("arg_types") or [])
        lines = ["    {"]
        names = []
        for i, (a, t) in enumerate(zip(args, types)):
            v = f"_o{i}"
            names.append(v)
            lines += _box_lines(a, t, v, vars_table)
        lines.append(f"      PyObject* _items[{len(names)}] = {{{', '.join(names)}}};")
        lines.append("      PyObject* _t = NULL;")
        lines.append(
            f"      if (!keel_obj_pack_tuple({len(names)}, _items, &_t)) KEEL_RET(1);"
        )
        lines.append(f"      Py_XDECREF({dst}); {dst} = _t;")
        lines.append("    }")
        return lines
    if op == "obj_get_item":
        dst = _cname(instr["dst"])
        container = _cname(instr["container"])
        key = instr.get("key")
        if (
            isinstance(key, dict)
            and "const" in key
            and isinstance(key.get("const"), int)
            and not isinstance(key.get("const"), bool)
            and instr.get("key_type") in ("int", None)
        ):
            kconst = int(key["const"])
            return [
                "    { PyObject* _r = NULL;",
                f"      if (!keel_obj_get_item_i((PyObject*)({container}), {kconst}, &_r)) KEEL_RET(1);",
                f"      Py_XDECREF({dst}); {dst} = _r; }}",
            ]
        lines = ["    {"]
        lines += _box_lines(instr["key"], instr.get("key_type"), "_k", vars_table)
        lines += [
            "      PyObject* _r = NULL;",
            "      int _ok = keel_obj_get_item((PyObject*)(" + container + "), _k, &_r);",
            "      Py_XDECREF(_k);",
            f"      if (!_ok) KEEL_RET(1);",
            f"      Py_XDECREF({dst}); {dst} = _r;",
            "    }",
        ]
        return lines
    if op == "obj_method_call":
        dst = _cname(instr["dst"])
        recv = _cname(instr["receiver"])
        method = instr["method"]
        args = list(instr.get("args") or [])
        types = list(instr.get("arg_types") or [])
        lines = ["    {"]
        names = []
        for i, (a, t) in enumerate(zip(args, types)):
            v = f"_a{i}"
            names.append(v)
            lines += _box_lines(a, t, v, vars_table)
        dec = " ".join(f"Py_XDECREF({n});" for n in names)
        if method == "get":
            key = names[0] if names else "NULL"
            dflt = names[1] if len(names) > 1 else "NULL"
            lines += [
                "      PyObject* _r = NULL;",
                f"      int _ok = keel_obj_dict_get((PyObject*)({recv}), (PyObject*)({key}), (PyObject*)({dflt}), &_r);",
                f"      {dec}",
                "      if (!_ok) KEEL_RET(1);",
                f"      Py_XDECREF({dst}); {dst} = _r;",
            ]
        elif method == "append":
            if len(names) != 1:
                raise BCCompileError("list.append expects 1 argument")
            lines += [
                f"      int _ok = keel_obj_list_append((PyObject*)({recv}), (PyObject*)({names[0]}));",
                f"      {dec}",
                "      if (!_ok) KEEL_RET(1);",
                f"      Py_XDECREF({dst}); {dst} = Py_None; Py_INCREF({dst});",
            ]
        else:
            raise BCCompileError(f"unsupported object method {method!r}")
        lines.append("    }")
        return lines
    if op == "obj_iter_init":
        dst = _cname(instr["dst"])
        src = _expr(instr["src"])
        return [
            f"    {{ PyObject* _it = PyObject_GetIter((PyObject*)({src}));",
            f"      if (!_it) {{ PyErr_Clear(); KEEL_RET(1); }}",
            f"      Py_XDECREF({dst}); {dst} = _it; }}",
        ]
    if op == "obj_to_int":
        dst = _cname(instr["dst"])
        src = _cname(instr["src"]) if isinstance(instr["src"], str) else _expr(instr["src"])
        return [
            "    { int64_t _i = 0;",
            f"      if (!keel_obj_unbox_i((PyObject*)({src}), &_i)) KEEL_RET(1);",
            f"      {dst} = _i; }}",
        ]
    if op == "obj_to_float":
        dst = _cname(instr["dst"])
        src = _cname(instr["src"]) if isinstance(instr["src"], str) else _expr(instr["src"])
        return [
            "    { double _d = 0.0;",
            f"      if (!keel_obj_unbox_f((PyObject*)({src}), &_d)) KEEL_RET(1);",
            f"      {dst} = _d; }}",
        ]
    if op == "math_log":
        dst = _cname(instr["dst"])
        st = instr.get("src_type")
        src = instr["src"]
        if st == "float":
            getv = [f"      double _x = (double)({_expr(src)});"]
        elif st in ("int", "bool"):
            getv = [f"      double _x = (double)({_expr(src)});"]
        else:
            snexpr = _cname(src) if isinstance(src, str) else None
            getv = [
                "      double _x = 0.0;",
                f"      if (!keel_obj_unbox_f((PyObject*)({snexpr}), &_x)) KEEL_RET(1);",
            ]
        return ["    {"] + getv + [
            "      if (!(_x > 0.0)) KEEL_RET(1);",
            f"      {dst} = log(_x);",
            "    }",
        ]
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
                f"    if ({re_} == 0.0) KEEL_RET(1);",
                f"    {dst} = {le} / {re_};",
            ]
        if kind == "floordiv":
            return [f"    if (!keel_ffloordiv({le}, {re_}, &{dst})) KEEL_RET(1);"]
        if kind == "mod":
            return [f"    if (!keel_fmod_py_op({le}, {re_}, &{dst})) KEEL_RET(1);"]
        if kind == "pow":
            return [f"    if (!keel_fpow({le}, {re_}, &{dst})) KEEL_RET(1);"]
        raise BCCompileError(f"unsupported float binop {kind!r}")
    # int result: both operands are int64_t (bool variables are stored as 0/1)
    le = _expr(left)
    re_ = _expr(right)
    if kind == "add":
        return [f"    if (!keel_iadd({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "sub":
        return [f"    if (!keel_isub({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "mul":
        return [f"    if (!keel_imul({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "floordiv":
        return [f"    if (!keel_ifloordiv({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "mod":
        return [f"    if (!keel_imod({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "truediv":
        return [f"    if (!keel_itruediv({le}, {re_}, &{dst})) KEEL_RET(1);"]
    if kind == "pow":
        return [f"    if (!keel_ipow({le}, {re_}, &{dst})) KEEL_RET(1);"]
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
    stype = _operand_type(src, vars_table)
    if kind in ("bool", "not") and stype in ("intvec", "pyobj", "pobj", "ostr", "dict"):
        if kind == "not":
            if stype == "intvec":
                return [f"    {dst} = !({_cname(src)}.len != 0);"]
            return [
                "    { int64_t _t = 0;",
                f"      if (!keel_pyobj_truthy((PyObject*)({_expr(src)}), &_t)) KEEL_RET(1);",
                f"      {dst} = !_t; }}",
            ]
        if stype == "intvec":
            return [f"    {dst} = ({_cname(src)}.len != 0);"]
        return [
            "    { int64_t _t = 0;",
            f"      if (!keel_pyobj_truthy((PyObject*)({_expr(src)}), &_t)) KEEL_RET(1);",
            f"      {dst} = _t; }}",
        ]
    if kind == "neg":
        if _is_double(src, vars_table):
            return [f"    {dst} = -({_expr(src)});"]
        inner = _expr(src)
        return [
            f"    if ({inner} == INT64_MIN) KEEL_RET(1);",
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
    if op == "str_iter_next":
        it = _cname(term["iter"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("str_iter_next has no continue target")
        return [
            "    { int _r = " + f"keel_str_iter_next(&{it}, &{dst}); " + "if (_r < 0) KEEL_RET(1); "
            f"if (_r == 0) goto {term['if_done']}; }}",
            f"    goto {cont};",
        ]
    if op == "iter_next":
        elem = term.get("elem")
        is_record = isinstance(elem, str) and elem.startswith("record<")
        helper = {
            "float": ("keel_iter_next_f", "double"),
            "int": ("keel_iter_next_i", "int64_t"),
            "bool": ("keel_iter_next_b", "int64_t"),
        }.get(elem)
        if not is_record and helper is None:
            raise BCCompileError(f"unsupported iterator element type {elem!r}")
        it = _cname(term["iter"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("iter_next has no continue target")
        if is_record:
            fn_name = "keel_iter_next_record"
            return [
                "    { int _r = " + f"{fn_name}(&{it}, &{dst}); " + "if (_r < 0) KEEL_RET(1); "
                f"if (_r == 0) goto {term['if_done']}; }}",
                f"    goto {cont};",
            ]
        fn_name, _ctype_name = helper
        return [
            "    { int _r = " + f"{fn_name}(&{it}, &{dst}); " + "if (_r < 0) KEEL_RET(1); "
            f"if (_r == 0) goto {term['if_done']}; }}",
            f"    goto {cont};",
        ]
    if op == "obj_iter_next":
        it = _cname(term["iter"])
        dst = _cname(term["dst"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("obj_iter_next has no continue target")
        return [
            f"    {{ PyObject* _nx = PyIter_Next((PyObject*)({it}));",
            f"      if (!_nx) {{ if (PyErr_Occurred()) {{ PyErr_Clear(); KEEL_RET(1); }} goto {term['if_done']}; }}",
            f"      Py_XDECREF({dst}); {dst} = _nx; }}",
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
            f"if (_r < 0) KEEL_RET(1); if (_r == 0) goto {term['if_done']}; }}",
            f"    goto {cont};",
        ]
    if op == "zip_next":
        helpers = {
            "float": "keel_obj_to_f",
            "int": "keel_obj_to_i",
            "bool": "keel_obj_to_b",
        }
        ea = term.get("elem_a")
        eb = term.get("elem_b")
        fa = helpers.get(ea)
        fb = helpers.get(eb)
        if fa is None or fb is None:
            raise BCCompileError(
                f"unsupported zip element types {ea!r}, {eb!r}"
            )
        it = _cname(term["iter"])
        dst_a = _cname(term["dst_a"])
        dst_b = _cname(term["dst_b"])
        cont = term.get("continue")
        if cont is None:
            cont = blocks[index + 1]["label"] if index + 1 < len(blocks) else None
        if cont is None:
            raise BCCompileError("zip_next has no continue target")
        return [
            "    { PyObject* _za = NULL; PyObject* _zb = NULL;",
            f"      if (!keel_zip_peek(&{it}, &_za, &_zb)) goto {term['if_done']};",
            f"      if (!{fa}(_za, &{dst_a}) || !{fb}(_zb, &{dst_b})) KEEL_RET(1);",
            f"      {it}.a.idx++; {it}.b.idx++; }}",
            f"    goto {cont};",
        ]
    if op == "return":
        rtype = term.get("type")
        if abi == ABI_V3:
            if rtype not in ("dict", "ostr", "pyobj", "pobj", "none", "obj_iter"):
                raise BCCompileError(f"keel-bc-v3 cannot return type {rtype!r}")
            if rtype == "none":
                lines = ["    PyObject* _keel_ret = Py_None; Py_INCREF(_keel_ret);"]
                for name, tname in vars_table.items():
                    if tname in ("dict", "ostr", "self_dict_cache", "pobj", "obj_iter"):
                        lines.append(f"    Py_XDECREF({_cname(name)});")
                    elif tname == "intvec":
                        lines.append(f"    keel_intvec_clear(&{_cname(name)});")
                lines.append("    return _keel_ret;")
                return lines
            value = term.get("value")
            if not isinstance(value, str):
                raise BCCompileError("keel-bc-v3 return requires a local PyObject*")
            var = _cname(value)
            lines = [
                f"    PyObject* _keel_ret = {var};",
                f"    {var} = NULL;",
            ]
            for name, tname in vars_table.items():
                if name == value:
                    continue
                if tname in ("dict", "ostr", "self_dict_cache", "pobj", "obj_iter"):
                    lines.append(f"    Py_XDECREF({_cname(name)});")
                elif tname == "intvec":
                    lines.append(f"    keel_intvec_clear(&{_cname(name)});")
            lines.append("    return _keel_ret;")
            return lines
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
            out_lines.append("    KEEL_RET(0);")
            return out_lines
        value = term["value"]
        expr = _expr(value)
        if rtype == "float":
            if abi == ABI_V2:
                return [
                    "    *out_n = 1; out_tags[0] = 0; out_fs[0] = "
                    f"{_as_double(value, vars_table)}; KEEL_RET(0);"
                ]
            return [
                f"    *out_tag = 0; *out_f = {_as_double(value, vars_table)}; KEEL_RET(0);"
            ]
        if rtype == "int":
            if abi == ABI_V2:
                return [
                    f"    *out_n = 1; out_tags[0] = 1; out_is[0] = (int64_t)({expr}); KEEL_RET(0);"
                ]
            return [f"    *out_tag = 1; *out_i = (int64_t)({expr}); KEEL_RET(0);"]
        if rtype == "bool":
            truth = _truth(value, vars_table)
            if abi == ABI_V2:
                return [
                    f"    *out_n = 1; out_tags[0] = 2; out_is[0] = ({truth}) ? 1 : 0; KEEL_RET(0);"
                ]
            return [
                "    *out_tag = 2; *out_i = (" + truth + ") ? 1 : 0; KEEL_RET(0);"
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


_OPENMP_PROBE: dict[str, bool] = {}


def _openmp_available(compiler: str, out: Path) -> bool:
    if compiler in _OPENMP_PROBE:
        return _OPENMP_PROBE[compiler]
    probe = out / "_keel_openmp_probe.c"
    probe_o = out / "_keel_openmp_probe.o"
    probe.write_text("#include <omp.h>\nint main(void){return 0;}\n", encoding="utf-8")
    try:
        completed = subprocess.run(
            [compiler, "-fopenmp", "-c", str(probe), "-o", str(probe_o)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(out),
        )
        ok = completed.returncode == 0 and probe_o.is_file()
    except (OSError, subprocess.SubprocessError):
        ok = False
    finally:
        for path in (probe, probe_o):
            try:
                path.unlink()
            except OSError:
                pass
    _OPENMP_PROBE[compiler] = ok
    return ok


def compile_ir(
    ir: Mapping[str, Any],
    out_dir: str | Path,
    *,
    cc: str | None = None,
    optimize: bool = True,
    vectorize: bool = False,
    parallel: bool = True,
) -> Path:
    """Generate C from IR, compile it to a shared library, return its path."""
    source_text = generate_c(
        ir, optimize=optimize, vectorize=vectorize, parallel=parallel
    )
    return compile_c_source(source_text, out_dir, cc=cc)


def compile_c_source(
    source_text: str,
    out_dir: str | Path,
    *,
    cc: str | None = None,
) -> Path:
    """Compile an existing `keel-bc-*` ABI C kernel source and return its path.

    Used by the M6-S9 AI candidate loop for `c-kernel` candidates. The caller
    is responsible for running the static safety whitelist before this step.
    """
    compiler = cc if cc is not None else _compiler()
    if os.path.sep in compiler and not os.path.isfile(compiler):
        raise BCCompileError(f"C compiler not found: {compiler}")
    include = _python_include()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    source_path = out / "bytecode_kernel.c"
    source_path.write_text(source_text, encoding="utf-8")
    library_path = platform_support.library_path(out, "bytecode_kernel")
    if library_path.exists():
        library_path.unlink()

    cmd = platform_support.bytecode_compile_command(
        compiler,
        source_path,
        library_path,
        include=include,
        openmp=_openmp_available(compiler, out),
    )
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
        # RTLD_GLOBAL exposes the shared dict-watch hub symbols so multiple
        # loaded kernel libraries use a single PyDict watcher id.
        mode = getattr(ctypes, "RTLD_GLOBAL", 0)
        try:
            self.lib = ctypes.PyDLL(self.path, mode=mode)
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
        if self.abi not in (ABI, ABI_V2, ABI_V3):
            raise BCCompileError(
                f"unsupported bytecode kernel ABI {self.abi!r} "
                f"(expected {ABI!r}, {ABI_V2!r} or {ABI_V3!r})"
            )
        self._call_obj = None
        if self.abi == ABI_V3:
            try:
                call_obj = self.lib.keel_bc_call_obj
            except AttributeError as exc:
                raise BCCompileError(
                    "bytecode kernel has no keel_bc_call_obj"
                ) from exc
            call_obj.argtypes = [
                ctypes.c_int64,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
                ctypes.py_object,
            ]
            call_obj.restype = ctypes.py_object
            self._call_obj = call_obj
            self._call = None
            self._ctypes = ctypes
            import threading

            self._tls = threading.local()
            self.call = self._call_v3_fast
            return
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
        # Per-thread scratch buffers for the call ABI; reused across calls to
        # avoid allocating four ctypes objects on every kernel invocation.
        import threading

        self._tls = threading.local()
        if self.abi == ABI_V2:
            # Bind a lean per-instance entry point for the common v2 ABI:
            # avoids repeated attribute dispatch and ctypes.byref allocation
            # on every kernel invocation (measured ~0.3-0.5us/call on M4).
            self.call = self._call_v2_fast

    def _call_v3_fast(self, *args: Any) -> tuple[bool, Any]:
        nargs = len(args)
        if nargs > MAX_ARGS:
            return False, None
        if nargs == 2:
            a0, a1 = args
            a2 = a3 = None
        elif nargs == 1:
            a0 = args[0]
            a1 = a2 = a3 = None
        elif nargs == 3:
            a0, a1, a2 = args
            a3 = None
        elif nargs == 4:
            a0, a1, a2, a3 = args
        elif nargs == 0:
            a0 = a1 = a2 = a3 = None
        else:  # pragma: no cover
            padded = list(args) + [None] * (MAX_ARGS - nargs)
            a0, a1, a2, a3 = padded[0], padded[1], padded[2], padded[3]
        try:
            value = self._call_obj(nargs, a0, a1, a2, a3)
        except (ValueError, OSError):
            return False, None
        return True, value

    def _call_v2_fast(self, *args: Any) -> tuple[bool, Any]:
        nargs = len(args)
        if nargs == 2:
            a0, a1 = args
            a2 = a3 = None
        elif nargs == 1:
            a0 = args[0]
            a1 = a2 = a3 = None
        elif nargs == 3:
            a0, a1, a2 = args
            a3 = None
        elif nargs == 4:
            a0, a1, a2, a3 = args
        elif nargs == 0:
            a0 = a1 = a2 = a3 = None
        elif nargs > MAX_ARGS:
            return False, None
        else:  # pragma: no cover
            padded = list(args) + [None] * (MAX_ARGS - nargs)
            a0, a1, a2, a3 = padded[0], padded[1], padded[2], padded[3]
        try:
            out_n, out_tags, out_fs, out_is, out_n_ref = self._tls.scratch
        except AttributeError:
            scratch = self._scratch()
            self._tls.scratch = scratch
            out_n, out_tags, out_fs, out_is, out_n_ref = scratch
        status = self._call(
            nargs, a0, a1, a2, a3, out_n_ref, out_tags, out_fs, out_is
        )
        if status != 0:
            return False, None
        count = out_n.value
        if count == 1:
            tag = out_tags[0]
            if tag == 0:
                return True, out_fs[0]
            if tag == 1:
                return True, out_is[0]
            if tag == 2:
                return True, bool(out_is[0])
            return False, None
        if count == 0:
            return True, None
        if count < 0 or count > MAX_OUT:
            return False, None
        values = []
        for slot in range(count):
            tag = out_tags[slot]
            if tag == 0:
                values.append(out_fs[slot])
            elif tag == 1:
                values.append(out_is[slot])
            elif tag == 2:
                values.append(bool(out_is[slot]))
            else:
                return False, None
        return True, tuple(values)

    def _scratch(self):
        ctypes = self._ctypes
        if self.abi == ABI_V2:
            out_n = ctypes.c_int64(0)
            return (
                out_n,
                (ctypes.c_int64 * MAX_OUT)(),
                (ctypes.c_double * MAX_OUT)(),
                (ctypes.c_int64 * MAX_OUT)(),
                ctypes.byref(out_n),
            )
        return (
            ctypes.c_int64(0),
            ctypes.c_double(0.0),
            ctypes.c_int64(0),
            None,
            None,
        )

    def call(self, *args: Any) -> tuple[bool, Any]:
        """Call the kernel. Returns (ok, value); ok=False means "fall back"."""
        nargs = len(args)
        if nargs > MAX_ARGS:
            return False, None
        ctypes = self._ctypes
        if nargs == 1:
            a0 = args[0]; a1 = a2 = a3 = None
        elif nargs == 2:
            a0, a1 = args; a2 = a3 = None
        elif nargs == 3:
            a0, a1, a2 = args; a3 = None
        elif nargs == 4:
            a0, a1, a2, a3 = args
        elif nargs == 0:
            a0 = a1 = a2 = a3 = None
        else:  # pragma: no cover - MAX_ARGS is small; keep generic fallback
            padded = list(args) + [None] * (MAX_ARGS - nargs)
            a0, a1, a2, a3 = padded[0], padded[1], padded[2], padded[3]
        scratch = self._tls.__dict__.get("scratch")
        if scratch is None:
            scratch = self._scratch()
            self._tls.scratch = scratch
        if self.abi == ABI_V2:
            out_n, out_tags, out_fs, out_is, out_n_ref = scratch
            status = self._call(
                nargs,
                a0,
                a1,
                a2,
                a3,
                out_n_ref,
                out_tags,
                out_fs,
                out_is,
            )
            if status != 0:
                return False, None
            count = out_n.value
            if count < 0 or count > MAX_OUT:
                return False, None
            if count == 1:
                tag = out_tags[0]
                if tag == 0:
                    return True, float(out_fs[0])
                if tag == 1:
                    return True, int(out_is[0])
                if tag == 2:
                    return True, bool(out_is[0])
                return False, None
            if count == 0:
                return True, None
            values = []
            for slot in range(count):
                tag = out_tags[slot]
                if tag == 0:
                    values.append(float(out_fs[slot]))
                elif tag == 1:
                    values.append(int(out_is[slot]))
                elif tag == 2:
                    values.append(bool(out_is[slot]))
                else:
                    return False, None
            return True, tuple(values)
        tag, f_out, i_out, _, _ = scratch
        status = self._call(
            nargs,
            a0,
            a1,
            a2,
            a3,
            ctypes.byref(tag),
            ctypes.byref(f_out),
            ctypes.byref(i_out),
        )
        if status != 0:
            return False, None
        tag_value = tag.value
        if tag_value == 0:
            return True, float(f_out.value)
        if tag_value == 1:
            return True, int(i_out.value)
        if tag_value == 2:
            return True, bool(i_out.value)
        return False, None


def load_kernel(path: str | Path) -> BytecodeKernel:
    return BytecodeKernel(path)