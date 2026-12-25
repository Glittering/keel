"""C source generation and clang/LLVM AOT compilation for numeric kernels.

Two ABIs are supported:

- legacy (M2, single float sum over zip/iter):
      double keel_kernel(const double* a0, ..., int64_t n)
  This exact shape is kept unchanged so already-cached kernels and tests keep
  working and the generated C for `hello_hotloop.py` stays identical.

- v2 (M5-P1: index loops, several outputs, min/max, abs/max/ifexp, int64):
      const char* keel_abi(void);   // "v2|in=f|out=f,i|n=-1"
      void keel_kernel(const double* a0, ..., double* out0, int64_t* out1,
                       int64_t* status, int64_t n)
  `status` is 0 on success; non-zero means the kernel aborted (int64 overflow)
  and the runtime must fall back to Python. The loader reads `keel_abi`, so a
  kernel library is self-describing.

Compilation uses the system C compiler (clang on macOS, cc elsewhere).
ctypes is imported lazily only when a library is actually loaded.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

_HEADER = "#include <stdint.h>\n\n"
_FLOAT_REPR_ERROR = "unsupported non-finite numeric constant in kernel expression"
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


class CompileError(RuntimeError):
    """Native kernel compilation failed or no C compiler is available."""


class KernelAborted(RuntimeError):
    """A v2 kernel asked the runtime to fall back (e.g. int64 overflow)."""


def find_compiler() -> str | None:
    env_cc = os.environ.get("KEEL_CC")
    if env_cc:
        return env_cc
    return shutil.which("cc") or shutil.which("clang")


def _c_constant(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CompileError("kernel expression contains a non-numeric constant")
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CompileError(_FLOAT_REPR_ERROR)
        return repr(value)
    return str(value)


def _int64_constant(value: int) -> str:
    if value < _INT64_MIN or value > _INT64_MAX:
        raise CompileError("integer constant does not fit in int64")
    if value < 0:
        return f"(-INT64_C({-value}))"
    return f"INT64_C({value})"


def _expr_to_c(node: ast.expr, loop_vars: dict[str, str]) -> str:
    """Legacy expression translation (float only, zip/iter loop variables)."""
    if isinstance(node, ast.Name):
        if node.id not in loop_vars:
            raise CompileError(f"expression name `{node.id}` is not a loop variable")
        return loop_vars[node.id]
    if isinstance(node, ast.Constant):
        return _c_constant(node.value)
    if isinstance(node, ast.BinOp):
        left = _expr_to_c(node.left, loop_vars)
        right = _expr_to_c(node.right, loop_vars)
        if isinstance(node.op, ast.Add):
            op = "+"
        elif isinstance(node.op, ast.Sub):
            op = "-"
        elif isinstance(node.op, ast.Mult):
            op = "*"
        else:
            raise CompileError("unsupported binary operator in kernel expression")
        return f"({left} {op} {right})"
    if isinstance(node, ast.UnaryOp):
        operand = _expr_to_c(node.operand, loop_vars)
        if isinstance(node.op, ast.USub):
            return f"(-({operand}))"
        if isinstance(node.op, ast.UAdd):
            return f"(+({operand}))"
        raise CompileError("unsupported unary operator in kernel expression")
    raise CompileError(f"unsupported expression node `{type(node).__name__}`")


_CMP_OP = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}


def _expr_to_c_v2(
    node: ast.expr,
    loop_vars: dict[str, str],
    *,
    index_var: str | None,
    index_var_c: str,
    arg_indices: dict[str, int],
    int_mode: bool,
    uses_math: list[bool],
) -> str:
    if isinstance(node, ast.Name):
        if node.id not in loop_vars:
            raise CompileError(f"expression name `{node.id}` is not a loop variable")
        return loop_vars[node.id]
    if isinstance(node, ast.Constant):
        if int_mode:
            if isinstance(node.value, bool) or not isinstance(node.value, int):
                raise CompileError("integer kernel expression contains a non-integer constant")
            return _int64_constant(node.value)
        return _c_constant(node.value)
    if isinstance(node, ast.BinOp):
        left = _expr_to_c_v2(node.left, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        right = _expr_to_c_v2(node.right, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        if isinstance(node.op, ast.Add):
            op = "+"
        elif isinstance(node.op, ast.Sub):
            op = "-"
        elif isinstance(node.op, ast.Mult):
            op = "*"
        else:
            raise CompileError("unsupported binary operator in kernel expression")
        if int_mode:
            # Keep the result in int64: C would otherwise narrow small int
            # literals to `int`. Operands are int64_t already, so promotion is
            # automatic; wrapping is defined via -fwrapv.
            return f"((int64_t)({left} {op} {right}))"
        return f"({left} {op} {right})"
    if isinstance(node, ast.UnaryOp):
        operand = _expr_to_c_v2(node.operand, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        if isinstance(node.op, ast.USub):
            return f"(-({operand}))"
        if isinstance(node.op, ast.UAdd):
            return f"(+({operand}))"
        raise CompileError("unsupported unary operator in kernel expression")
    if isinstance(node, ast.Subscript):
        if (
            index_var is not None
            and isinstance(node.value, ast.Name)
            and node.value.id in arg_indices
            and isinstance(node.slice, ast.Name)
            and node.slice.id == index_var
        ):
            return f"a{arg_indices[node.value.id]}[{index_var_c}]"
        raise CompileError("unsupported subscript in kernel expression")
    if isinstance(node, ast.Call):
        if int_mode or not isinstance(node.func, ast.Name) or node.func.id not in ("abs", "max", "min"):
            raise CompileError("unsupported call in kernel expression")
        name = node.func.id
        if node.keywords:
            raise CompileError("unsupported keyword argument in kernel expression")
        args = [
            _expr_to_c_v2(arg, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
            for arg in node.args
        ]
        if name == "abs" and len(args) == 1:
            uses_math[0] = True
            return f"fabs({args[0]})"
        if name == "max" and len(args) == 2:
            # Python max(a, b): b if b > a else a (NaN safe: comparison is false)
            return f"((({args[1]}) > ({args[0]})) ? ({args[1]}) : ({args[0]}))"
        if name == "min" and len(args) == 2:
            return f"((({args[1]}) < ({args[0]})) ? ({args[1]}) : ({args[0]}))"
        raise CompileError("unsupported call arity in kernel expression")
    if isinstance(node, ast.IfExp):
        if int_mode:
            raise CompileError("integer kernels do not support conditional expressions")
        test = node.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and len(test.comparators) == 1
            and type(test.ops[0]) in _CMP_OP
        ):
            raise CompileError("unsupported conditional test in kernel expression")
        left = _expr_to_c_v2(test.left, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        right = _expr_to_c_v2(test.comparators[0], loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        body = _expr_to_c_v2(node.body, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        orelse = _expr_to_c_v2(node.orelse, loop_vars, index_var=index_var, index_var_c=index_var_c, arg_indices=arg_indices, int_mode=int_mode, uses_math=uses_math)
        return f"((({left}) {_CMP_OP[type(test.ops[0])]} ({right})) ? ({body}) : ({orelse}))"
    raise CompileError(f"unsupported expression node `{type(node).__name__}`")


def _legacy_expr_ok(node: ast.expr) -> bool:
    if isinstance(node, (ast.Name, ast.Constant)):
        return True
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)) and _legacy_expr_ok(node.left) and _legacy_expr_ok(node.right)
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, (ast.UAdd, ast.USub)) and _legacy_expr_ok(node.operand)
    return False


def _is_simple_legacy(pattern: dict) -> bool:
    if "accumulators" not in pattern:
        return True
    accs = pattern.get("accumulators")
    if not isinstance(accs, list) or len(accs) != 1:
        return False
    acc = accs[0]
    if not (
        isinstance(acc, dict)
        and acc.get("kind") == "float"
        and acc.get("op") == "sum"
        and pattern.get("loop_kind") in ("zip", "iter")
    ):
        return False
    expr = acc.get("expression")
    if not isinstance(expr, str) or not expr:
        return False
    try:
        node = ast.parse(expr, mode="eval").body
    except SyntaxError:
        return False
    return _legacy_expr_ok(node)


def _validate_legacy_shape(pattern: dict):
    args = list(pattern["args"])
    nargs = len(args)
    if not 1 <= nargs <= 2:
        raise CompileError("only 1 or 2 positional kernel arguments are supported")
    loop_kind = pattern.get("loop_kind")
    loop_vars = list(pattern["loop_vars"])
    iter_args = list(pattern["iter_args"])
    if loop_kind == "iter":
        if len(loop_vars) != 1 or len(iter_args) != 1:
            raise CompileError("single-iterable kernel needs one loop variable")
    elif loop_kind == "zip":
        if len(loop_vars) != len(iter_args):
            raise CompileError("zip kernel needs one loop variable per iterable")
    else:
        raise CompileError(f"unsupported loop kind `{loop_kind}`")
    if any(name not in args for name in iter_args):
        raise CompileError("iterable name is not a kernel argument")
    if len(set(iter_args)) != len(iter_args) or set(iter_args) != set(args):
        raise CompileError("kernel must iterate over every argument exactly once")
    return args, loop_vars, iter_args


def _generate_legacy(pattern: dict) -> str:
    args, loop_vars, iter_args = _validate_legacy_shape(pattern)
    mapped: dict[str, str] = {}
    loads: list[str] = []
    for var, arg_name in zip(loop_vars, iter_args):
        ptr_index = args.index(arg_name)
        mapped[var] = var
        loads.append(f"        double {var} = a{ptr_index}[i];")
    expr_text = pattern.get("expression")
    if not isinstance(expr_text, str) or not expr_text:
        raise CompileError("kernel pattern is missing its expression")
    try:
        expr_node = ast.parse(expr_text, mode="eval").body
    except SyntaxError as exc:
        raise CompileError(f"invalid kernel expression: {exc}") from exc
    expr_c = _expr_to_c(expr_node, mapped)
    params = ", ".join([f"const double* a{index}" for index in range(len(args))] + ["int64_t n"])
    init_value = pattern.get("init_value")
    if not isinstance(init_value, float):
        raise CompileError("accumulator initial value must be a float literal")
    accumulator = pattern.get("accumulator")
    if not isinstance(accumulator, str) or not accumulator.isidentifier():
        raise CompileError("invalid accumulator name")
    if accumulator in mapped:
        raise CompileError("accumulator name collides with a loop variable")
    lines = [
        _HEADER.rstrip("\n"),
        "",
        f"double keel_kernel({params}) {{",
        f"    double {accumulator} = {_c_constant(init_value)};",
        "    for (int64_t i = 0; i < n; i++) {",
        *loads,
        f"        {accumulator} += {expr_c};",
        "    }",
        f"    return {accumulator};",
        "}",
        "",
    ]
    return "\n".join(lines)


def _generate_v2(pattern: dict) -> str:
    args = list(pattern["args"])
    nargs = len(args)
    if not 1 <= nargs <= 2:
        raise CompileError("only 1 or 2 positional kernel arguments are supported")
    accs = pattern.get("accumulators")
    if not isinstance(accs, list) or not accs:
        raise CompileError("kernel pattern is missing accumulators")
    for acc in accs:
        if not isinstance(acc, dict):
            raise CompileError("invalid accumulator spec")
    loop_kind = pattern.get("loop_kind")
    loop_vars = list(pattern.get("loop_vars") or [])
    iter_args = list(pattern.get("iter_args") or [])
    index_var = pattern.get("index_var")
    int_mode = any(acc.get("kind") == "int" for acc in accs)
    if int_mode and any(acc.get("kind") != "int" for acc in accs):
        raise CompileError("cannot mix integer and float outputs in one kernel")
    if int_mode and any(acc.get("op") != "sum" for acc in accs):
        raise CompileError("integer kernels only support sum accumulators")

    arg_indices = {name: index for index, name in enumerate(args)}
    mapped: dict[str, str] = {}
    loads: list[str] = []
    if loop_kind in ("iter", "zip"):
        args_checked, loop_vars_checked, iter_args_checked = _validate_legacy_shape(pattern)
        for var, arg_name in zip(loop_vars_checked, iter_args_checked):
            ptr_index = args.index(arg_name)
            mapped[var] = var
            loads.append(f"        {'int64_t' if int_mode else 'double'} {var} = a{ptr_index}[i];")
        n_from = -1
    elif loop_kind == "index":
        if not isinstance(index_var, str) or not index_var:
            raise CompileError("index kernel is missing its index variable")
        if len(iter_args) != 1 or iter_args[0] not in arg_indices:
            raise CompileError("index kernel loop length must come from one argument")
        n_from = arg_indices[iter_args[0]]
        mapped = {}
    else:
        raise CompileError(f"unsupported loop kind `{loop_kind}`")

    if nargs > len(args):
        raise CompileError("argument mismatch")

    in_type = "int64_t" if int_mode else "double"
    uses_math = [False]
    init_lines: list[str] = []
    loop_decls: list[str] = []
    loop_updates: list[str] = []
    out_specs: list[tuple[str, str]] = []
    for position, acc in enumerate(accs):
        name = acc.get("name")
        kind = acc.get("kind")
        op = acc.get("op")
        init = acc.get("init")
        expr_text = acc.get("expression")
        if not isinstance(name, str) or not name.isidentifier():
            raise CompileError("invalid accumulator name")
        if name in mapped or name in args:
            raise CompileError("accumulator name collides with a loop variable")
        if not isinstance(expr_text, str) or not expr_text:
            raise CompileError("kernel pattern is missing its expression")
        try:
            expr_node = ast.parse(expr_text, mode="eval").body
        except SyntaxError as exc:
            raise CompileError(f"invalid kernel expression: {exc}") from exc
        expr_c = _expr_to_c_v2(
            expr_node,
            mapped,
            index_var=index_var if loop_kind == "index" else None,
            index_var_c="i",
            arg_indices=arg_indices,
            int_mode=int_mode,
            uses_math=uses_math,
        )
        if kind == "float":
            if not isinstance(init, float):
                raise CompileError("float accumulator initial value must be a float literal")
            init_lines.append(f"    double {name} = {_c_constant(init)};")
            if op == "sum":
                loop_updates.append(f"        {name} += {expr_c};")
            elif op == "max":
                loop_updates.append(f"        if (({expr_c}) > {name}) {name} = ({expr_c});")
            elif op == "min":
                loop_updates.append(f"        if (({expr_c}) < {name}) {name} = ({expr_c});")
            else:
                raise CompileError(f"unsupported accumulator op `{op}`")
            out_specs.append((name, "f"))
        elif kind == "int":
            if not isinstance(init, int) or isinstance(init, bool):
                raise CompileError("int accumulator initial value must be an int literal")
            if op != "sum":
                raise CompileError("integer kernels only support sum accumulators")
            init_lines.append(f"    int64_t {name} = {_int64_constant(init)};")
            loop_decls.append(f"    int64_t term_{position} = 0;")
            loop_decls.append(f"    int64_t next_{position} = 0;")
            loop_updates.append(f"        term_{position} = {expr_c};")
            loop_updates.append(
                f"        if (__builtin_add_overflow({name}, term_{position}, &next_{position})) "
                "{ *status = 1; return; }"
            )
            loop_updates.append(f"        {name} = next_{position};")
            out_specs.append((name, "i"))
        else:
            raise CompileError(f"unsupported accumulator kind `{kind}`")

    out_params: list[str] = []
    out_writes: list[str] = []
    for name, kind_char in out_specs:
        out_type = "int64_t*" if kind_char == "i" else "double*"
        out_position = len(out_params)
        out_params.append(f"{out_type} out{out_position}")
        out_writes.append(f"    *out{out_position} = {name};")

    params = [f"const {in_type}* a{index}" for index in range(nargs)] + out_params + ["int64_t* status", "int64_t n"]
    abi = f"v2|in={'i' if int_mode else 'f'}|out={','.join(k for _n, k in out_specs)}|n={n_from}"
    lines: list[str] = [_HEADER.rstrip("\n")]
    if uses_math[0]:
        lines.append("#include <math.h>")
    lines.extend(
        [
            "",
            f'const char* keel_abi(void) {{ return "{abi}"; }}',
            "",
            f"void keel_kernel({', '.join(params)}) {{",
            *init_lines,
            *loop_decls,
            "    for (int64_t i = 0; i < n; i++) {",
            *loads,
            *loop_updates,
            "    }",
            *out_writes,
            "}",
            "",
        ]
    )
    return "\n".join(lines)


def generate_c(pattern: dict) -> str:
    """Generate the C source for a validated reduction pattern."""
    if _is_simple_legacy(pattern):
        return _generate_legacy(pattern)
    return _generate_v2(pattern)


def compile_kernel(
    pattern: dict,
    out_dir: str | Path,
    *,
    cc: str | None = None,
) -> Path:
    """Compile a C kernel into out_dir and return the shared-library path."""
    compiler = cc if cc is not None else find_compiler()
    if not compiler:
        raise CompileError(
            "no C compiler found (looked for cc/clang; set KEEL_CC to override)"
        )
    if cc is not None:
        # Explicit path or command name: fail clearly when it cannot be run.
        resolved = compiler if os.path.sep not in compiler else compiler
        if os.path.sep in resolved and not os.path.isfile(resolved):
            raise CompileError(f"C compiler not found: {compiler}")
    else:
        resolved = compiler

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    source_path = out / "kernel.c"
    source_path.write_text(generate_c(pattern), encoding="utf-8")
    ext = "dylib" if sys.platform == "darwin" else "so"
    library_path = out / f"kernel.{ext}"
    if library_path.exists():
        library_path.unlink()

    flags = ["-O2", "-ffp-contract=off", "-fPIC", "-fwrapv"]
    if sys.platform == "darwin":
        flags.extend(["-dynamiclib"])
    else:
        flags.extend(["-shared"])
    cmd = [resolved, *flags, "-o", str(library_path), str(source_path)]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(out),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CompileError(f"C compiler failed to run ({compiler}): {exc}") from exc
    if completed.returncode != 0 or not library_path.is_file():
        detail = (completed.stderr or completed.stdout or "").strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        raise CompileError(
            f"C compiler failed (exit {completed.returncode}): {detail or 'no output'}"
        )
    return library_path


def _query_abi(lib) -> str | None:
    try:
        fn = getattr(lib, "keel_abi")
    except AttributeError:
        return None
    import ctypes

    fn.argtypes = []
    fn.restype = ctypes.c_char_p
    raw = fn()
    if not raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _parse_abi(abi: str) -> dict | None:
    parts = abi.split("|")
    if not parts or parts[0] != "v2":
        return None
    spec: dict[str, str] = {}
    for part in parts[1:]:
        if "=" not in part:
            return None
        key, value = part.split("=", 1)
        spec[key] = value
    try:
        in_kind = spec["in"]
        out_kinds = spec["out"].split(",") if spec["out"] else []
        n_from = int(spec.get("n", "-1"))
    except (KeyError, ValueError):
        return None
    if in_kind not in ("f", "i"):
        return None
    if any(kind not in ("f", "i") for kind in out_kinds):
        return None
    return {"in": in_kind, "out": out_kinds, "n_from": n_from}


class _LoadedKernel:
    def __init__(self, path: Path, nargs: int):
        import ctypes

        self._ctypes = ctypes
        self._nargs = nargs
        self._lib = ctypes.CDLL(str(path))
        abi_raw = _query_abi(self._lib)
        spec = _parse_abi(abi_raw) if abi_raw else None
        self._spec = spec
        if spec is None:
            self._init_legacy()
        else:
            self._init_v2(spec)

    def _init_legacy(self) -> None:
        ctypes = self._ctypes
        try:
            fn = getattr(self._lib, "keel_kernel")
        except AttributeError as exc:
            raise CompileError("kernel library does not export keel_kernel") from exc
        double_ptr = ctypes.POINTER(ctypes.c_double)
        fn.argtypes = [double_ptr] * self._nargs + [ctypes.c_int64]
        fn.restype = ctypes.c_double
        self._fn = fn

    def _init_v2(self, spec: dict) -> None:
        ctypes = self._ctypes
        try:
            fn = getattr(self._lib, "keel_kernel")
        except AttributeError as exc:
            raise CompileError("kernel library does not export keel_kernel") from exc
        in_c = ctypes.c_int64 if spec["in"] == "i" else ctypes.c_double
        self._in_c = in_c
        self._out_kinds = list(spec["out"])
        self._n_from = int(spec["n_from"])
        self._out_c = [ctypes.c_int64 if kind == "i" else ctypes.c_double for kind in self._out_kinds]
        argtypes = [ctypes.POINTER(in_c)] * self._nargs
        argtypes.extend(ctypes.POINTER(out_c) for out_c in self._out_c)
        argtypes.extend([ctypes.POINTER(ctypes.c_int64), ctypes.c_int64])
        fn.argtypes = argtypes
        fn.restype = None
        self._fn = fn

    def __call__(self, arrays: list):
        ctypes = self._ctypes
        if self._spec is None:
            if len(arrays) != self._nargs:
                raise TypeError(
                    f"kernel expected {self._nargs} arrays, got {len(arrays)}"
                )
            double_ptr = ctypes.POINTER(ctypes.c_double)
            pointers = [arr.ctypes.data_as(double_ptr) for arr in arrays]
            n = int(arrays[0].shape[0]) if arrays else 0
            return float(self._fn(*pointers, ctypes.c_int64(n)))

        if len(arrays) != self._nargs:
            raise TypeError(f"kernel expected {self._nargs} arrays, got {len(arrays)}")
        in_ptr = ctypes.POINTER(self._in_c)
        pointers = [arr.ctypes.data_as(in_ptr) for arr in arrays]
        buffers = [out_c() for out_c in self._out_c]
        out_pointers = [ctypes.pointer(buffer) for buffer in buffers]
        status = ctypes.c_int64(0)
        if self._n_from >= 0:
            n = int(arrays[self._n_from].shape[0])
        else:
            n = min(int(arr.shape[0]) for arr in arrays) if arrays else 0
        self._fn(*pointers, *out_pointers, ctypes.byref(status), ctypes.c_int64(n))
        if status.value != 0:
            raise KernelAborted("native kernel aborted (int64 overflow); Python fallback")
        values = [buffer.value for buffer in buffers]
        if len(values) == 1:
            return values[0]
        return tuple(values)


def load_kernel(path: str | Path, nargs: int) -> _LoadedKernel:
    """Load a compiled kernel library. ctypes is imported only here."""
    return _LoadedKernel(Path(path), nargs)