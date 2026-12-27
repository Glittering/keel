"""Project-level build graph and artifact materialization for Keel M13 Phase 2."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..corelang import CoreCompileError, NativeCompileError, compile_core_library, compile_library_cached
from ..host.core_abi import CoreAbiError, CoreLibrary
from .dependencies import check_project_dependencies
from .errors import ProjectBuildError
from .manifest import Project, discover_project

BUILD_SCHEMA = "keel.m13.projectbuild.v1"
DEFAULT_BUILD_DIR = Path(".keel") / "project-build"


@dataclass
class KernelBuildResult:
    name: str
    source: Path
    source_hash: str
    manifest_path: Path
    library_path: Path
    header_path: Path
    c_path: Path
    library_sha256: str
    functions: list[dict[str, Any]]
    cache_status: str
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": str(self.source),
            "source_hash": self.source_hash,
            "manifest_path": str(self.manifest_path),
            "library_path": str(self.library_path),
            "header_path": str(self.header_path),
            "c_path": str(self.c_path),
            "library_sha256": self.library_sha256,
            "functions": self.functions,
            "cache_status": self.cache_status,
            "cache_hit": self.cache_hit,
        }


@dataclass
class ProjectBuildResult:
    project: Project
    build_dir: Path
    manifest_path: Path
    host_entry: Path | None
    kernels: list[KernelBuildResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": BUILD_SCHEMA,
            "project": self.project.name,
            "project_root": str(self.project.root),
            "build_dir": str(self.build_dir),
            "host_entry": str(self.host_entry) if self.host_entry is not None else None,
            "kernels": [k.to_dict() for k in self.kernels],
        }


def default_build_dir(project: Project) -> Path:
    return (project.root / DEFAULT_BUILD_DIR).resolve()


def _copy_artifacts(src_dir: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if item.is_file():
            shutil.copy2(item, dest_dir / item.name)


def _hint_for_build_error(exc: Exception) -> tuple[str, str]:
    message = str(exc)
    if "没有可导出的纯函数" in message or "可导出" in message:
        return (
            "project.build.abi_mismatch",
            "内核必须至少导出一个纯函数，签名仅使用 int/float/bool、一维数值数组或固定字段 record；"
            "不要只写 main，也不要使用 enum/Result/Option 作为跨层 ABI 类型",
        )
    if "找不到可用的 C 编译器" in message:
        return (
            "project.build.compile_failed",
            "安装 C 编译器（macOS: Xcode Command Line Tools；Linux: gcc/clang），或指定可用 cc 后重试",
        )
    return (
        "project.build.compile_failed",
        "先运行 `keel core check <内核文件>` 定位语法/类型错误，修复后重试 `keel project build`",
    )


def _compile_one(project: Project, kernel, dest_dir: Path, *, cc: str | None, clean: bool) -> KernelBuildResult:
    source_text = kernel.source.read_text(encoding="utf-8")
    if clean:
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        try:
            artifact = compile_core_library(
                source_text,
                filename=kernel.source.name,
                cc=cc,
                out_dir=str(dest_dir),
            )
        except (NativeCompileError, CoreCompileError) as exc:
            code, hint = _hint_for_build_error(exc)
            raise ProjectBuildError(
                code,
                f"内核 {kernel.name}（{kernel.source}）编译失败：{exc}",
                hint=hint,
                kernel=kernel.name,
                source=kernel.source,
                path=kernel.source,
            ) from exc
        manifest_path = Path(artifact.manifest_path)
        cache_status = "compiled"
        cache_hit = False
    else:
        try:
            cached = compile_library_cached(
                source_text,
                filename=kernel.source.name,
                workspace=project.root,
                cc=cc,
            )
        except (NativeCompileError, CoreCompileError) as exc:
            code, hint = _hint_for_build_error(exc)
            raise ProjectBuildError(
                code,
                f"内核 {kernel.name}（{kernel.source}）编译失败：{exc}",
                hint=hint,
                kernel=kernel.name,
                source=kernel.source,
                path=kernel.source,
            ) from exc
        # Stage copy first so a failed copy/validation never leaves a half-written kernel dir.
        staging = Path(tempfile.mkdtemp(prefix=f".tmp-{kernel.name}-", dir=str(dest_dir.parent)))
        try:
            _copy_artifacts(cached.entry_dir, staging)
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            staging.replace(dest_dir)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        manifest_path = dest_dir / "manifest.json"
        cache_status = "hit" if cached.status == "cache_hit" else cached.status
        cache_hit = bool(cached.hit)

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        # Give each source version a distinct library filename inside the
        # project build dir: dlopen caches loaded images by path, so overwriting
        # libkeelcore1.dylib in place would return stale code in a long-lived
        # process.  The content hash and the rest of the ABI manifest stay intact.
        old_lib_name = str(manifest.get("library_name") or "")
        lib_src = manifest_path.parent / old_lib_name
        if old_lib_name and lib_src.is_file():
            digest = re.sub(r"^sha256:", "", str(manifest.get("source_hash") or ""))
            tag = digest[:12] or "unknown"
            old_path = Path(old_lib_name)
            new_lib_name = f"{old_path.stem}_{tag}{old_path.suffix}"
            new_lib_path = manifest_path.parent / new_lib_name
            if new_lib_path != lib_src:
                if new_lib_path.exists():
                    new_lib_path.unlink()
                lib_src.replace(new_lib_path)
                manifest["library_name"] = new_lib_name
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
        lib = CoreLibrary.load(manifest_path)
    except (OSError, json.JSONDecodeError, CoreAbiError) as exc:
        raise ProjectBuildError(
            "project.build.invalid_artifact",
            f"内核 {kernel.name}（{kernel.source}）的产品产物校验失败：{exc}",
            hint="删除项目构建目录和 .keel/core-cache 后重试干净构建",
            kernel=kernel.name,
            source=kernel.source,
            path=kernel.source,
        ) from exc

    library_name = str(manifest.get("library_name") or "")
    header_name = str(manifest.get("header_name") or "")
    c_name = str(manifest.get("c_name") or "")
    library_path = manifest_path.parent / library_name
    header_path = manifest_path.parent / header_name
    c_path = manifest_path.parent / c_name
    return KernelBuildResult(
        name=kernel.name,
        source=kernel.source,
        source_hash=str(manifest.get("source_hash") or ""),
        manifest_path=manifest_path,
        library_path=library_path,
        header_path=header_path,
        c_path=c_path,
        library_sha256=str(manifest.get("library_sha256") or ""),
        functions=list(lib.manifest.get("functions", [])),
        cache_status=cache_status,
        cache_hit=cache_hit,
    )


def build_project(
    path_or_project: str | Path | Project,
    *,
    out_dir: str | Path | None = None,
    cc: str | None = None,
    clean: bool = False,
) -> ProjectBuildResult:
    """Build all declared Core-1 kernels and write a unified project build manifest."""

    project = path_or_project if isinstance(path_or_project, Project) else discover_project(path_or_project)
    check_project_dependencies(project)
    build_dir = Path(out_dir).expanduser().resolve() if out_dir is not None else default_build_dir(project)
    if clean and build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    results: list[KernelBuildResult] = []
    for kernel in project.kernels:
        results.append(_compile_one(project, kernel, build_dir / kernel.name, cc=cc, clean=clean))

    # Remove stale kernel dirs that are no longer declared/auto-discovered.
    keep = {k.name for k in project.kernels}
    for child in build_dir.iterdir():
        if child.is_dir() and not child.name.startswith(".") and child.name not in keep:
            shutil.rmtree(child, ignore_errors=True)

    manifest_path = build_dir / "project_build.json"
    result = ProjectBuildResult(
        project=project,
        build_dir=build_dir,
        manifest_path=manifest_path,
        host_entry=project.host_entry,
        kernels=results,
    )
    payload = result.to_dict()
    manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


__all__ = [
    "BUILD_SCHEMA",
    "DEFAULT_BUILD_DIR",
    "KernelBuildResult",
    "ProjectBuildResult",
    "build_project",
    "default_build_dir",
]
