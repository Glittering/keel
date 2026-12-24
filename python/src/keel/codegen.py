"""C source generation and clang/LLVM AOT compilation for M2 numeric kernels.

The optimizer only handles the small numeric-reduction subset recognized by
`keel.optimizer`. It emits a plain C function with a C ABI:

    double keel_kernel(const double* a0, ..., int64_t n)

and compiles it with the system C compiler (clang on macOS, cc elsewhere).
At runtime `ctypes` loads the shared library directly; neither numba nor numpy
needs to be imported by this module.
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


class CompileError(RuntimeError):
    """Native kernel compilation failed or no C compiler is available."""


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


def _expr_to_c(node: ast.expr, loop_vars: dict[str, str]) -> str:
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


def generate_c(pattern: dict) -> str:
    """Generate the C source for a validated M2 reduction pattern."""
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

    # Loop variables read from the matching input pointer at index i.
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

    params = ", ".join([f"const double* a{index}" for index in range(nargs)] + ["int64_t n"])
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

    flags = ["-O2", "-ffp-contract=off", "-fPIC"]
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


class _LoadedKernel:
    def __init__(self, path: Path, nargs: int):
        import ctypes

        self._ctypes = ctypes
        self._nargs = nargs
        self._lib = ctypes.CDLL(str(path))
        try:
            fn = getattr(self._lib, "keel_kernel")
        except AttributeError as exc:
            raise CompileError("kernel library does not export keel_kernel") from exc
        double_ptr = ctypes.POINTER(ctypes.c_double)
        fn.argtypes = [double_ptr] * nargs + [ctypes.c_int64]
        fn.restype = ctypes.c_double
        self._fn = fn

    def __call__(self, arrays: list) -> float:
        if len(arrays) != self._nargs:
            raise TypeError(
                f"kernel expected {self._nargs} arrays, got {len(arrays)}"
            )
        ctypes = self._ctypes
        double_ptr = ctypes.POINTER(ctypes.c_double)
        pointers = [arr.ctypes.data_as(double_ptr) for arr in arrays]
        n = int(arrays[0].shape[0]) if arrays else 0
        return float(self._fn(*pointers, ctypes.c_int64(n)))


def load_kernel(path: str | Path, nargs: int) -> _LoadedKernel:
    """Load a compiled kernel library. ctypes is imported only here."""
    return _LoadedKernel(Path(path), nargs)
