"""Content-addressed native executable cache for Core-1 (`keel build/run`)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .. import optflow
from .native import (
    ABI_SCHEMA,
    ABI_VERSION,
    NativeCompileError,
    _locate_compiler,
    compile_core,
    compile_core_library,
)

CACHE_SCHEMA = "keel.m9.core1cache.v1"
LIB_CACHE_SCHEMA = "keel.m13.coreabi.cache.v1"
CORE_VERSION = 1
DEFAULT_COMPILE_FLAGS = ("-std=c11", "-O3", "-ffp-contract=off")


class CacheValidationError(RuntimeError):
    pass


@dataclass
class CachedNative:
    exe_path: Path
    c_path: Path
    entry_dir: Path
    cache_dir: Path
    base_key: str
    key: str
    hit: bool
    status: str  # compiled | cache_hit | rebuilt
    reason: str | None
    compile_ms: float
    compiler: dict[str, str]
    ret_type: str
    compile_flags: tuple[str, ...]
    source_hash: str

    @property
    def cache_info(self) -> dict[str, Any]:
        return {
            "hit": self.hit,
            "key": self.key,
            "base_key": self.base_key,
            "path": str(self.entry_dir),
            "dir": str(self.cache_dir),
            "reason": self.reason,
        }

    @property
    def compile_info(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ms": round(self.compile_ms, 3),
            "reason": self.reason,
        }


def cache_dir_for(workspace: Path) -> Path:
    override = os.environ.get("KEEL_CACHE_DIR")
    if override:
        return Path(override).expanduser() / "core-cache"
    return workspace / ".keel" / "core-cache"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_text(raw)


def source_sha256(source: str) -> str:
    return f"sha256:{_sha256_text(source)}"


def compiler_info(cc: Optional[str] = None) -> dict[str, str] | None:
    path = _locate_compiler(cc)
    if path is None:
        return None
    version = ""
    try:
        proc = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=10
        )
        if proc.returncode == 0:
            lines = (proc.stdout or proc.stderr or "").strip().splitlines()
            if lines:
                version = lines[0].strip()
    except (OSError, subprocess.SubprocessError):
        version = ""
    return {"path": path, "version": version}


def _base_key(
    *,
    source_hash: str,
    compile_flags: tuple[str, ...],
    platform_info: dict[str, Any],
    hardware: str,
) -> str:
    return _sha256_json(
        {
            "schema": CACHE_SCHEMA,
            "core_version": CORE_VERSION,
            "source_hash": source_hash,
            "compile_flags": list(compile_flags),
            "platform": platform_info,
            "hardware": hardware,
        }
    )


def _compiler_key(compiler: dict[str, str]) -> str:
    return _sha256_json({"path": compiler["path"], "version": compiler["version"]})


def _entry_key(base_key: str, compiler: dict[str, str]) -> str:
    return _sha256_json({"base_key": base_key, "compiler": _compiler_key(compiler)})


def _validate_entry(
    entry_dir: Path,
    *,
    base_key: str,
    source_hash: str,
    compile_flags: tuple[str, ...],
    platform_info: dict[str, Any],
    hardware: str,
) -> dict[str, Any]:
    manifest_path = entry_dir / "manifest.json"
    if not manifest_path.is_file():
        raise CacheValidationError("缓存条目缺少 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CacheValidationError(f"缓存 manifest 损坏：{exc}") from exc
    if not isinstance(manifest, dict):
        raise CacheValidationError("缓存 manifest 不是 JSON 对象")
    if manifest.get("schema") != CACHE_SCHEMA:
        raise CacheValidationError("缓存 schema 不匹配")
    if manifest.get("core_version") != CORE_VERSION:
        raise CacheValidationError("缓存 core_version 不匹配")
    if manifest.get("base_key") != base_key or manifest.get("source_hash") != source_hash:
        raise CacheValidationError("缓存源码哈希不匹配")
    if list(manifest.get("compile_flags") or []) != list(compile_flags):
        raise CacheValidationError("缓存编译参数不匹配")
    if manifest.get("platform") != platform_info:
        raise CacheValidationError("缓存平台信息不匹配")
    if manifest.get("hardware") != hardware:
        raise CacheValidationError("缓存硬件指纹不匹配")
    exe_name = str(manifest.get("exe_name") or "")
    if not exe_name or Path(exe_name).name != exe_name:
        raise CacheValidationError("缓存可执行文件名非法")
    exe_path = entry_dir / exe_name
    if not exe_path.is_file():
        raise CacheValidationError("缓存可执行文件缺失")
    expected = str(manifest.get("exe_sha256") or "")
    actual = _sha256_file(exe_path)
    if not expected or actual != expected:
        raise CacheValidationError("缓存可执行文件校验失败（可能被篡改）")
    c_name = str(manifest.get("c_name") or "core1.c")
    if Path(c_name).name != c_name:
        raise CacheValidationError("缓存 C 源文件名非法")
    c_path = entry_dir / c_name
    if c_path.is_file() and manifest.get("c_sha256"):
        if _sha256_file(c_path) != manifest.get("c_sha256"):
            raise CacheValidationError("缓存 C 源码校验失败（可能被篡改）")
    ret_type = str(manifest.get("ret_type") or "")
    if ret_type not in ("int", "bool", "float"):
        raise CacheValidationError("缓存返回类型信息无效")
    manifest["exe_name"] = exe_name
    manifest["c_name"] = c_name
    return manifest


def _remove_entry(entry_dir: Path, cache_dir: Path) -> None:
    try:
        entry_dir.resolve().relative_to(cache_dir.resolve())
    except (OSError, ValueError):
        return
    shutil.rmtree(entry_dir, ignore_errors=True)


def _compile_into_cache(
    source: str,
    *,
    filename: str,
    base_key: str,
    source_hash: str,
    compile_flags: tuple[str, ...],
    platform_info: dict[str, Any],
    hardware: str,
    compiler: dict[str, str],
    entry_dir: Path,
    cache_dir: Path,
) -> dict[str, Any]:
    entry_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".tmp-", dir=str(entry_dir.parent)))
    try:
        artifact = compile_core(
            source,
            filename=filename,
            cc=compiler["path"],
            out_dir=str(stage_dir),
        )
        main_fn = artifact.module.functions[artifact.module.entry]
        ret_type = main_fn.ret_type
        c_path = Path(artifact.c_path)
        exe_path = Path(artifact.exe_path)
        manifest = {
            "schema": CACHE_SCHEMA,
            "core_version": CORE_VERSION,
            "source_hash": source_hash,
            "base_key": base_key,
            "entry_key": entry_dir.name,
            "compile_flags": list(compile_flags),
            "platform": platform_info,
            "hardware": hardware,
            "compiler": compiler,
            "ret_type": ret_type,
            "exe_name": "core1",
            "c_name": "core1.c",
            "exe_sha256": _sha256_file(exe_path),
            "c_sha256": _sha256_file(c_path),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        (stage_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if entry_dir.exists():
            shutil.rmtree(entry_dir, ignore_errors=True)
        os.replace(stage_dir, entry_dir)
        return manifest
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def compile_native_cached(
    source: str,
    *,
    filename: str = "<string>",
    workspace: Path,
    cc: Optional[str] = None,
) -> CachedNative:
    """Return a compiled Core-1 native executable, using the cache when valid."""

    cache_dir = cache_dir_for(workspace)
    hardware, platform_info = optflow.environment()
    compile_flags = DEFAULT_COMPILE_FLAGS
    source_hash = source_sha256(source)
    base_key = _base_key(
        source_hash=source_hash,
        compile_flags=compile_flags,
        platform_info=platform_info,
        hardware=hardware,
    )
    base_dir = cache_dir / base_key
    compiler = compiler_info(cc)
    tamper_reason: str | None = None

    if compiler is not None:
        key = _entry_key(base_key, compiler)
        entry_dir = base_dir / key
        if entry_dir.exists():
            try:
                manifest = _validate_entry(
                    entry_dir,
                    base_key=base_key,
                    source_hash=source_hash,
                    compile_flags=compile_flags,
                    platform_info=platform_info,
                    hardware=hardware,
                )
                return CachedNative(
                    exe_path=entry_dir / manifest["exe_name"],
                    c_path=entry_dir / manifest["c_name"],
                    entry_dir=entry_dir,
                    cache_dir=cache_dir,
                    base_key=base_key,
                    key=key,
                    hit=True,
                    status="cache_hit",
                    reason=None,
                    compile_ms=0.0,
                    compiler=compiler,
                    ret_type=str(manifest["ret_type"]),
                    compile_flags=compile_flags,
                    source_hash=source_hash,
                )
            except CacheValidationError as exc:
                tamper_reason = f"缓存校验失败，已拒绝并安全重建：{exc}"
                _remove_entry(entry_dir, cache_dir)

        t0 = time.perf_counter()
        _compile_into_cache(
            source,
            filename=filename,
            base_key=base_key,
            source_hash=source_hash,
            compile_flags=compile_flags,
            platform_info=platform_info,
            hardware=hardware,
            compiler=compiler,
            entry_dir=entry_dir,
            cache_dir=cache_dir,
        )
        compile_ms = (time.perf_counter() - t0) * 1000.0
        manifest = _validate_entry(
            entry_dir,
            base_key=base_key,
            source_hash=source_hash,
            compile_flags=compile_flags,
            platform_info=platform_info,
            hardware=hardware,
        )
        return CachedNative(
            exe_path=entry_dir / manifest["exe_name"],
            c_path=entry_dir / manifest["c_name"],
            entry_dir=entry_dir,
            cache_dir=cache_dir,
            base_key=base_key,
            key=key,
            hit=False,
            status="rebuilt" if tamper_reason else "compiled",
            reason=tamper_reason,
            compile_ms=compile_ms,
            compiler=compiler,
            ret_type=str(manifest["ret_type"]),
            compile_flags=compile_flags,
            source_hash=source_hash,
        )

    # No compiler available: only a previously compiled, intact cache may run.
    if base_dir.is_dir():
        invalid: list[str] = []
        candidates = sorted(
            (p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith(".tmp-")),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        for entry_dir in candidates:
            try:
                manifest = _validate_entry(
                    entry_dir,
                    base_key=base_key,
                    source_hash=source_hash,
                    compile_flags=compile_flags,
                    platform_info=platform_info,
                    hardware=hardware,
                )
            except CacheValidationError as exc:
                invalid.append(str(exc))
                continue
            key = str(manifest.get("entry_key") or entry_dir.name)
            return CachedNative(
                exe_path=entry_dir / manifest["exe_name"],
                c_path=entry_dir / manifest["c_name"],
                entry_dir=entry_dir,
                cache_dir=cache_dir,
                base_key=base_key,
                key=key,
                hit=True,
                status="cache_hit",
                reason=None,
                compile_ms=0.0,
                compiler=dict(manifest.get("compiler") or {}),
                ret_type=str(manifest["ret_type"]),
                compile_flags=compile_flags,
                source_hash=source_hash,
            )
        if invalid:
            raise NativeCompileError(
                "Core-1 缓存校验失败（"
                + invalid[0]
                + "），且找不到可用的 C 编译器，无法安全重建；请安装 clang/gcc 或清理缓存后重试"
            )

    raise NativeCompileError(
        "找不到可用的 C 编译器（需要 clang/cc/gcc；缓存中也无可用 Core-1 原生可执行文件；"
        "macOS 可安装 Xcode Command Line Tools，Linux 可安装 gcc 或 clang）"
    )


@dataclass
class CachedLibrary:
    library_path: Path
    header_path: Path
    manifest_path: Path
    entry_dir: Path
    cache_dir: Path
    base_key: str
    key: str
    hit: bool
    status: str  # compiled | cache_hit | rebuilt
    reason: str | None
    compile_ms: float
    compiler: dict[str, str]
    functions: list[dict[str, Any]]
    compile_flags: tuple[str, ...]
    source_hash: str

    @property
    def cache_info(self) -> dict[str, Any]:
        return {
            "hit": self.hit,
            "key": self.key,
            "base_key": self.base_key,
            "path": str(self.entry_dir),
            "dir": str(self.cache_dir),
            "reason": self.reason,
        }

    @property
    def compile_info(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ms": round(self.compile_ms, 3),
            "reason": self.reason,
        }


def library_cache_dir_for(workspace: Path) -> Path:
    return cache_dir_for(workspace) / "abi-v1"


def _library_base_key(
    *,
    source_hash: str,
    compile_flags: tuple[str, ...],
    platform_info: dict[str, Any],
    hardware: str,
) -> str:
    return _sha256_json(
        {
            "cache_schema": LIB_CACHE_SCHEMA,
            "abi_schema": ABI_SCHEMA,
            "abi_version": ABI_VERSION,
            "source_hash": source_hash,
            "compile_flags": list(compile_flags),
            "platform": platform_info,
            "hardware": hardware,
        }
    )


def _validate_library_entry(
    entry_dir: Path,
    *,
    base_key: str,
    source_hash: str,
    compile_flags: tuple[str, ...],
    platform_info: dict[str, Any],
    hardware: str,
) -> dict[str, Any]:
    manifest_path = entry_dir / "manifest.json"
    if not manifest_path.is_file():
        raise CacheValidationError("ABI 缓存条目缺少 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CacheValidationError(f"ABI 缓存 manifest 损坏：{exc}") from exc
    if not isinstance(manifest, dict):
        raise CacheValidationError("ABI 缓存 manifest 不是 JSON 对象")
    if manifest.get("schema") != ABI_SCHEMA or manifest.get("abi_version") != ABI_VERSION:
        raise CacheValidationError("ABI 缓存 schema/版本不匹配")
    if manifest.get("cache_schema") != LIB_CACHE_SCHEMA:
        raise CacheValidationError("ABI 缓存 cache_schema 不匹配")
    if manifest.get("base_key") != base_key or manifest.get("source_hash") != source_hash:
        raise CacheValidationError("ABI 缓存源码哈希不匹配")
    if list(manifest.get("compile_flags") or []) != list(compile_flags):
        raise CacheValidationError("ABI 缓存编译参数不匹配")
    if manifest.get("platform") != platform_info or manifest.get("hardware") != hardware:
        raise CacheValidationError("ABI 缓存平台/硬件信息不匹配")
    for name_key, hash_key, label in (
        ("library_name", "library_sha256", "共享库"),
        ("header_name", "header_sha256", "头文件"),
        ("c_name", "c_sha256", "C 源码"),
    ):
        name = str(manifest.get(name_key) or "")
        if not name or Path(name).name != name:
            raise CacheValidationError(f"ABI 缓存 {label} 文件名非法")
        path = entry_dir / name
        if not path.is_file():
            raise CacheValidationError(f"ABI 缓存 {label} 缺失")
        expected = str(manifest.get(hash_key) or "")
        if not expected or _sha256_file(path) != expected:
            raise CacheValidationError(f"ABI 缓存 {label} 校验失败（可能被篡改）")
    funcs = manifest.get("functions")
    if not isinstance(funcs, list) or not funcs:
        raise CacheValidationError("ABI 缓存缺少 functions 元数据")
    return manifest


def compile_library_cached(
    source: str,
    *,
    filename: str = "<string>",
    workspace: Path,
    cc: Optional[str] = None,
) -> CachedLibrary:
    """Compile a Core-1 ABI v1 shared library with a validated cache."""

    cache_dir = library_cache_dir_for(workspace)
    hardware, platform_info = optflow.environment()
    compile_flags = DEFAULT_COMPILE_FLAGS
    source_hash = source_sha256(source)
    base_key = _library_base_key(
        source_hash=source_hash,
        compile_flags=compile_flags,
        platform_info=platform_info,
        hardware=hardware,
    )
    base_dir = cache_dir / base_key
    compiler = compiler_info(cc)
    tamper_reason: str | None = None

    if compiler is not None:
        key = _entry_key(base_key, compiler)
        entry_dir = base_dir / key
        entry_parent = entry_dir.parent
        if entry_dir.exists():
            try:
                manifest = _validate_library_entry(
                    entry_dir,
                    base_key=base_key,
                    source_hash=source_hash,
                    compile_flags=compile_flags,
                    platform_info=platform_info,
                    hardware=hardware,
                )
                return CachedLibrary(
                    library_path=entry_dir / str(manifest["library_name"]),
                    header_path=entry_dir / str(manifest["header_name"]),
                    manifest_path=entry_dir / "manifest.json",
                    entry_dir=entry_dir,
                    cache_dir=cache_dir,
                    base_key=base_key,
                    key=key,
                    hit=True,
                    status="cache_hit",
                    reason=None,
                    compile_ms=0.0,
                    compiler=compiler,
                    functions=list(manifest["functions"]),
                    compile_flags=compile_flags,
                    source_hash=source_hash,
                )
            except CacheValidationError as exc:
                tamper_reason = f"缓存校验失败，已拒绝并安全重建：{exc}"
                _remove_entry(entry_dir, cache_dir)

        entry_parent.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(prefix=".tmp-", dir=str(entry_parent)))
        t0 = time.perf_counter()
        try:
            artifact = compile_core_library(
                source,
                filename=filename,
                cc=compiler["path"],
                out_dir=str(stage_dir),
            )
            manifest_path = Path(artifact.manifest_path)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest.update(
                {
                    "cache_schema": LIB_CACHE_SCHEMA,
                    "base_key": base_key,
                    "entry_key": key,
                    "compile_flags": list(compile_flags),
                }
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            _validate_library_entry(
                stage_dir,
                base_key=base_key,
                source_hash=source_hash,
                compile_flags=compile_flags,
                platform_info=platform_info,
                hardware=hardware,
            )
            if entry_dir.exists():
                shutil.rmtree(entry_dir, ignore_errors=True)
            os.replace(stage_dir, entry_dir)
            compile_ms = (time.perf_counter() - t0) * 1000.0
            return CachedLibrary(
                library_path=entry_dir / str(manifest["library_name"]),
                header_path=entry_dir / str(manifest["header_name"]),
                manifest_path=entry_dir / "manifest.json",
                entry_dir=entry_dir,
                cache_dir=cache_dir,
                base_key=base_key,
                key=key,
                hit=False,
                status="rebuilt" if tamper_reason else "compiled",
                reason=tamper_reason,
                compile_ms=compile_ms,
                compiler=compiler,
                functions=list(manifest["functions"]),
                compile_flags=compile_flags,
                source_hash=source_hash,
            )
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    # No compiler: only an intact cached ABI library may be reused.
    if base_dir.is_dir():
        candidates = sorted(
            (p for p in base_dir.iterdir() if p.is_dir() and not p.name.startswith(".tmp-")),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        invalid: list[str] = []
        for entry_dir in candidates:
            try:
                manifest = _validate_library_entry(
                    entry_dir,
                    base_key=base_key,
                    source_hash=source_hash,
                    compile_flags=compile_flags,
                    platform_info=platform_info,
                    hardware=hardware,
                )
            except CacheValidationError as exc:
                invalid.append(str(exc))
                continue
            key = str(manifest.get("entry_key") or entry_dir.name)
            return CachedLibrary(
                library_path=entry_dir / str(manifest["library_name"]),
                header_path=entry_dir / str(manifest["header_name"]),
                manifest_path=entry_dir / "manifest.json",
                entry_dir=entry_dir,
                cache_dir=cache_dir,
                base_key=base_key,
                key=key,
                hit=True,
                status="cache_hit",
                reason=None,
                compile_ms=0.0,
                compiler=dict(manifest.get("compiler") or {}),
                functions=list(manifest["functions"]),
                compile_flags=compile_flags,
                source_hash=source_hash,
            )
        if invalid:
            raise NativeCompileError(
                "Core-1 ABI 缓存校验失败（"
                + invalid[0]
                + "），且找不到可用的 C 编译器，无法安全重建；请安装 clang/gcc 或清理缓存后重试"
            )

    raise NativeCompileError(
        "找不到可用的 C 编译器（需要 clang/cc/gcc；缓存中也无可用 Core-1 ABI 共享库；"
        "macOS 可安装 Xcode Command Line Tools，Linux 可安装 gcc 或 clang）"
    )
