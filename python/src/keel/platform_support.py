"""Platform-specific compiler command construction for Keel native kernels.

Kept in one place so macOS (`-dynamiclib` + `.dylib`) and Linux (`-shared` +
`.so`) selection can be unit-tested on either host without invoking a compiler.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Iterable


def _platform(platform: str | None) -> str:
    return platform if platform is not None else sys.platform


def library_suffix(platform: str | None = None) -> str:
    return ".dylib" if _platform(platform) == "darwin" else ".so"


def library_path(out_dir: str | Path, stem: str, platform: str | None = None) -> Path:
    return Path(out_dir) / f"{stem}{library_suffix(platform)}"


def kernel_compile_command(
    compiler: str,
    source_path: str | Path,
    library_file: str | Path,
    *,
    platform: str | None = None,
) -> list[str]:
    plat = _platform(platform)
    flags = ["-O2", "-ffp-contract=off", "-fPIC", "-fwrapv"]
    flags.extend(["-dynamiclib"] if plat == "darwin" else ["-shared"])
    return [str(compiler), *flags, "-o", str(library_file), str(source_path)]


def bytecode_compile_command(
    compiler: str,
    source_path: str | Path,
    library_file: str | Path,
    *,
    include: str,
    platform: str | None = None,
    openmp: bool = False,
) -> list[str]:
    plat = _platform(platform)
    flags = [
        "-O3",
        "-fPIC",
        "-fno-strict-aliasing",
        "-ffp-contract=off",
        "-pthread",
        f"-I{include}",
    ]
    if openmp:
        flags.append("-fopenmp")
    if plat.startswith("linux"):
        # Kernels are JIT-compiled for this exact host; let GCC/clang use the
        # host ISA (AVX2/AVX-512) so Linux is not stuck at baseline SSE2 while
        # the C reference can use the same machine's wider vectors.
        flags.append("-march=native")
    if plat == "darwin":
        flags.extend(["-dynamiclib", "-undefined", "dynamic_lookup"])
    else:
        flags.append("-shared")
    link = ["-lm"] + (["-ldl"] if plat.startswith("linux") else [])
    return [str(compiler), *flags, "-o", str(library_file), str(source_path), *link]


def sanitize_flags(flags: Iterable[str]) -> list[str]:
    return [str(flag) for flag in flags]