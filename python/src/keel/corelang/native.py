"""Compile Core-1 IR to a real native executable and run it safely."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .codegen_c import generate_c
from .ir import CoreModule
from .ir_build import build_ir
from .ir_opt import optimize_ir


class NativeCompileError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        c_source: str = "",
        c_path: str = "",
        cc: str = "",
        stderr: str = "",
        returncode: Optional[int] = None,
    ):
        self.message = message
        self.c_source = c_source
        self.c_path = c_path
        self.cc = cc
        self.stderr = stderr
        self.returncode = returncode
        super().__init__(message)


@dataclass
class NativeArtifact:
    module: CoreModule
    c_source: str
    c_path: str
    exe_path: str
    cc: str
    build_dir: str

    def run(self, *, timeout: float = 10.0, env: Optional[dict[str, str]] = None) -> "NativeRunResult":
        return run_native(self, timeout=timeout, env=env)


@dataclass
class NativeRunResult:
    value: Any
    output: list[str]
    exit_code: int
    error_code: Optional[str]
    stderr: str


def _locate_compiler(cc: Optional[str]) -> Optional[str]:
    if cc is None:
        env_cc = os.environ.get("KEEL_CC") or os.environ.get("CC")
        candidates = [env_cc] if env_cc else ["clang", "cc", "gcc"]
        for cand in candidates:
            if not cand:
                continue
            found = shutil.which(cand)
            if found:
                return found
        return None
    found = shutil.which(cc)
    if found:
        return found
    if os.path.sep in cc and os.path.isfile(cc) and os.access(cc, os.X_OK):
        return cc
    return None


def find_c_compiler(cc: Optional[str] = None) -> str:
    """Return an available C compiler path or raise a clear Chinese error."""

    located = _locate_compiler(cc)
    if located is None:
        raise NativeCompileError(
            "找不到可用的 C 编译器（需要 clang/cc/gcc；macOS 可安装 Xcode Command Line Tools，Linux 可安装 gcc 或 clang）",
            cc=cc or "",
        )
    return located


def compile_core(
    source: Any,
    *,
    filename: str = "<string>",
    cc: Optional[str] = None,
    out_dir: Optional[str] = None,
    sanitize: bool = False,
    extra_flags: tuple[str, ...] = (),
) -> NativeArtifact:
    """Compile Core-1 source (or CoreModule) into a real native executable.

    - Core-1 validation happens via `build_ir` (which runs `check_source`).
    - C source is written to a persistent temp/build directory before compiler
      discovery, so compiler-unavailable and compile-failure diagnostics always
      include the C source path.
    """

    if isinstance(source, CoreModule):
        module = optimize_ir(source)
    else:
        module = optimize_ir(build_ir(str(source), filename=filename))
    c_source = generate_c(module)

    if out_dir is not None:
        build_dir = Path(out_dir)
        build_dir.mkdir(parents=True, exist_ok=True)
    else:
        build_dir = Path(tempfile.mkdtemp(prefix="keel-core1-"))
    c_path = build_dir / "core1.c"
    c_path.write_text(c_source, encoding="utf-8")

    compiler = _locate_compiler(cc)
    if compiler is None:
        raise NativeCompileError(
            "找不到可用的 C 编译器（需要 clang/cc/gcc；请安装 Xcode Command Line Tools 或 gcc/clang）",
            c_source=c_source,
            c_path=str(c_path),
            cc=cc or "",
        )

    exe_path = build_dir / "core1"
    if sanitize:
        flags = ["-std=c11", "-O1", "-g", "-fno-omit-frame-pointer", "-fsanitize=address,undefined"]
    else:
        flags = ["-std=c11", "-O3"]
    flags.extend(["-ffp-contract=off", *extra_flags])
    cmd = [compiler, *flags, str(c_path), "-o", str(exe_path), "-lm"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise NativeCompileError(
            f"C 编译器编译超时（{compiler}）；C 源码保留在 {c_path}",
            c_source=c_source,
            c_path=str(c_path),
            cc=compiler,
            stderr="compile timeout",
        ) from None
    except OSError as exc:
        raise NativeCompileError(
            f"C 编译器无法启动（{compiler}）：{exc}；C 源码保留在 {c_path}",
            c_source=c_source,
            c_path=str(c_path),
            cc=compiler,
            stderr=str(exc),
        ) from exc
    stderr = proc.stderr or ""
    if proc.returncode != 0 or not exe_path.is_file():
        detail = stderr.strip().splitlines()[-1] if stderr.strip() else f"退出码 {proc.returncode}"
        raise NativeCompileError(
            f"C 编译器编译失败（{compiler}）：{detail}；C 源码保留在 {c_path}",
            c_source=c_source,
            c_path=str(c_path),
            cc=compiler,
            stderr=stderr,
            returncode=proc.returncode,
        )
    return NativeArtifact(
        module=module,
        c_source=c_source,
        c_path=str(c_path),
        exe_path=str(exe_path),
        cc=compiler,
        build_dir=str(build_dir),
    )


def _parse_error_code(stderr: str) -> Optional[str]:
    for line in stderr.splitlines():
        line = line.strip()
        if line.startswith("core.runtime."):
            return line.split(":", 1)[0].strip()
    return None


def _decode_result(text: str, ret_type: str) -> Any:
    text = text.strip()
    if ret_type == "int":
        return int(text)
    if ret_type == "bool":
        return text == "1"
    if ret_type == "float":
        bits = int(text, 16) if text else 0
        return struct.unpack(">d", bits.to_bytes(8, "big"))[0]
    raise ValueError(f"unsupported main return type: {ret_type}")


def run_native(
    artifact: NativeArtifact,
    *,
    timeout: float = 10.0,
    env: Optional[dict[str, str]] = None,
    input_text: Optional[str] = None,
) -> NativeRunResult:
    """Run a compiled Core-1 executable and capture value/output/error code."""

    fd, result_path = tempfile.mkstemp(prefix="keel-core1-result-", suffix=".txt")
    os.close(fd)
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    full_env["KEEL_CORE1_RESULT_FILE"] = result_path
    try:
        try:
            proc = subprocess.run(
                [artifact.exe_path],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=full_env,
                input=input_text,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", "replace") if exc.stdout else "")
            return NativeRunResult(
                value=None,
                output=out.splitlines(),
                exit_code=-1,
                error_code="core.runtime.step_limit",
                stderr="Core-1 原生可执行运行超时",
            )
        stderr = proc.stderr or ""
        error_code = _parse_error_code(stderr)
        value: Any = None
        if proc.returncode == 0 and error_code is None:
            raw = Path(result_path).read_text(encoding="utf-8", errors="replace")
            if raw.strip() != "":
                main_fn = artifact.module.functions[artifact.module.entry]
                value = _decode_result(raw, main_fn.ret_type)
        return NativeRunResult(
            value=value,
            output=(proc.stdout or "").splitlines(),
            exit_code=proc.returncode,
            error_code=error_code,
            stderr=stderr,
        )
    finally:
        try:
            os.unlink(result_path)
        except OSError:
            pass
