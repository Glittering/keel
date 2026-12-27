"""Project manifest parsing and discovery for Keel's Host + Core-1 layout."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import KernelDiscoveryError, ManifestError, ProjectNotFoundError

SCHEMA = "keel.project.v1"
MANIFEST_NAMES = ("keel.json", "keel.toml")
KERNEL_SUFFIXES = (".core", ".py")
_TOP_LEVEL_KEYS = {"schema", "name", "host", "kernels", "tests"}


@dataclass(frozen=True)
class KernelSpec:
    name: str
    source: Path


@dataclass(frozen=True)
class Project:
    root: Path
    manifest_path: Path
    manifest_format: str
    name: str
    host_entry: Path | None
    host_dependencies: Path | None
    kernels: list[KernelSpec]
    tests: list[Path]


def _parse_json(text: str, path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(
            "project.manifest.parse",
            f"无法解析项目清单 {path}：第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}",
            path=path,
            hint="检查 keel.json 是否为合法 JSON（逗号、引号、括号配对）",
        ) from exc
    if not isinstance(raw, dict):
        raise ManifestError(
            "project.manifest.parse",
            f"项目清单 {path} 顶层必须是 JSON 对象",
            path=path,
        )
    return raw


def _parse_toml(text: str, path: Path) -> dict[str, Any]:
    try:
        import tomllib  # type: ignore
    except ImportError:  # pragma: no cover - Python 3.10 path
        try:
            import tomli as tomllib  # type: ignore
        except ImportError as exc:
            raise ManifestError(
                "project.manifest.toml_unavailable",
                f"当前 Python 无标准库 tomllib（需要 Python 3.11+）且未安装 tomli，无法读取 {path}",
                path=path,
                hint="改用 keel.json（零依赖），或在 Python 3.10 安装 tomli 后重试",
            ) from exc
    try:
        raw = tomllib.loads(text)
    except Exception as exc:
        raise ManifestError(
            "project.manifest.parse",
            f"无法解析项目清单 {path}：{exc}",
            path=path,
            hint="检查 keel.toml 语法（表名、等号、引号）",
        ) from exc
    if not isinstance(raw, dict):
        raise ManifestError(
            "project.manifest.parse",
            f"项目清单 {path} 顶层必须是表对象",
            path=path,
        )
    return raw


def _resolve_relative(root: Path, raw: Any, *, label: str, manifest_path: Path) -> Path:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ManifestError(
            "project.manifest.path",
            f"项目清单 {manifest_path} 中 {label} 必须是非空相对路径字符串，得到 {raw!r}",
            path=manifest_path,
            hint="使用项目根内的相对路径，例如 host/main.py 或 kernels/add.core",
        )
    rel = Path(raw)
    if rel.is_absolute() or any(part == ".." for part in rel.parts):
        raise ManifestError(
            "project.manifest.path",
            f"项目清单 {manifest_path} 中 {label} 路径越界或为绝对路径：{raw!r}",
            path=manifest_path,
            hint="只允许项目根目录内的相对路径，不能包含 .. 或以 / 开头",
        )
    resolved = (root / rel).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ManifestError(
            "project.manifest.path",
            f"项目清单 {manifest_path} 中 {label} 路径逃逸项目根：{raw!r}",
            path=manifest_path,
        ) from exc
    return resolved


def _validate_host(root: Path, raw: Any, manifest_path: Path) -> tuple[Path, Path | None]:
    if not isinstance(raw, dict):
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 host 必须是对象",
            path=manifest_path,
        )
    extra = set(raw) - {"entry", "dependencies"}
    if extra:
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 host 含未知字段：{sorted(extra)}",
            path=manifest_path,
            hint="host 只支持 entry 与可选的 dependencies 字段",
        )
    if "entry" not in raw:
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 host 缺少 entry 字段",
            path=manifest_path,
            hint='写为 {"host": {"entry": "host/main.py"}}',
        )
    entry = _resolve_relative(root, raw["entry"], label="host.entry", manifest_path=manifest_path)
    if not entry.is_file():
        raise ManifestError(
            "project.manifest.path_missing",
            f"Host 入口文件不存在：{entry}",
            path=manifest_path,
            hint="确认 host.entry 指向存在的 .py 文件",
        )
    if entry.suffix != ".py":
        raise ManifestError(
            "project.manifest.field",
            f"Host 入口必须是 .py 文件：{entry}",
            path=manifest_path,
        )
    dependencies: Path | None = None
    if "dependencies" in raw:
        raw_deps = raw["dependencies"]
        if not isinstance(raw_deps, str) or not raw_deps:
            raise ManifestError(
                "project.manifest.field",
                f"项目清单 {manifest_path} 的 host.dependencies 必须是非空相对路径字符串，得到 {raw_deps!r}",
                path=manifest_path,
                hint='例如 "dependencies": "host/dependencies.txt"',
            )
        dependencies = _resolve_relative(
            root, raw_deps, label="host.dependencies", manifest_path=manifest_path
        )
        if not dependencies.is_file():
            raise ManifestError(
                "project.manifest.path_missing",
                f"Host 依赖声明文件不存在：{dependencies}",
                path=manifest_path,
                hint="创建 host/dependencies.txt（每行一个依赖，可为空/仅注释表示只用标准库）",
            )
    return entry, dependencies


def _validate_kernel_name(name: Any, manifest_path: Path, *, index: int) -> str:
    if not isinstance(name, str) or not name.isidentifier() or name.startswith("_"):
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的第 {index + 1} 个内核名称非法：{name!r}",
            path=manifest_path,
            hint="内核名须为合法标识符（字母/下划线开头，仅字母数字下划线），且不能以 _ 开头",
        )
    return name


def _validate_kernel_source(root: Path, raw_source: Any, *, index: int, manifest_path: Path) -> Path:
    source = _resolve_relative(root, raw_source, label=f"kernels[{index}].source", manifest_path=manifest_path)
    if source.suffix not in KERNEL_SUFFIXES:
        raise ManifestError(
            "project.manifest.kernel_extension",
            f"内核源码扩展名不受支持：{source}（只接受 .core 或 .py）",
            path=manifest_path,
            hint="把 Core-1 内核命名为 kernels/<name>.core 或 kernels/<name>.py",
        )
    if not source.is_file():
        raise ManifestError(
            "project.manifest.path_missing",
            f"内核源码文件不存在：{source}",
            path=manifest_path,
            hint="确认 kernels[].source 指向存在的 .core/.py 文件",
        )
    return source


def _discover_kernels(root: Path, manifest_path: Path) -> list[KernelSpec]:
    kernels_dir = root / "kernels"
    if not kernels_dir.is_dir():
        return []
    found: list[KernelSpec] = []
    seen: dict[str, Path] = {}
    for path in sorted(kernels_dir.iterdir(), key=lambda p: p.name):
        if not path.is_file() or path.name.startswith(("_", ".")):
            continue
        if path.suffix not in KERNEL_SUFFIXES:
            continue
        name = path.stem
        if not name.isidentifier() or name.startswith("_"):
            raise KernelDiscoveryError(
                "project.manifest.field",
                f"自动发现的内核文件名非法：{path.name}（stem 须为合法标识符）",
                path=manifest_path,
                hint="重命名内核文件，或改为在 manifest 中显式声明 kernels",
            )
        if name in seen:
            raise KernelDiscoveryError(
                "project.manifest.duplicate_kernel",
                f"自动发现的内核名冲突：{name} 同时来自 {seen[name].name} 与 {path.name}",
                path=manifest_path,
                hint="删除重复文件，或在 manifest 中显式声明唯一的 kernels 列表",
            )
        seen[name] = path
        found.append(KernelSpec(name=name, source=path.resolve()))
    return found


def _validate_kernels(root: Path, raw: Any, manifest_path: Path) -> list[KernelSpec]:
    if raw is None:
        return _discover_kernels(root, manifest_path)
    if not isinstance(raw, list):
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 kernels 必须是数组",
            path=manifest_path,
        )
    kernels: list[KernelSpec] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ManifestError(
                "project.manifest.field",
                f"项目清单 {manifest_path} 的 kernels[{idx}] 必须是对象",
                path=manifest_path,
            )
        extra = set(item) - {"name", "source"}
        if extra:
            raise ManifestError(
                "project.manifest.field",
                f"项目清单 {manifest_path} 的 kernels[{idx}] 含未知字段：{sorted(extra)}",
                path=manifest_path,
            )
        if "name" not in item or "source" not in item:
            raise ManifestError(
                "project.manifest.field",
                f"项目清单 {manifest_path} 的 kernels[{idx}] 必须同时包含 name 与 source",
                path=manifest_path,
            )
        name = _validate_kernel_name(item["name"], manifest_path, index=idx)
        if name in seen:
            raise KernelDiscoveryError(
                "project.manifest.duplicate_kernel",
                f"内核名重复：{name}",
                path=manifest_path,
                hint="每个内核必须使用唯一名称",
            )
        seen.add(name)
        source = _validate_kernel_source(root, item["source"], index=idx, manifest_path=manifest_path)
        kernels.append(KernelSpec(name=name, source=source))
    return kernels


def _validate_tests(root: Path, raw: Any, manifest_path: Path) -> list[Path]:
    if raw is None:
        default = root / "tests"
        if default.is_dir():
            return [default.resolve()]
        return []
    if not isinstance(raw, list):
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 tests 必须是路径数组",
            path=manifest_path,
        )
    tests: list[Path] = []
    for idx, item in enumerate(raw):
        path = _resolve_relative(root, item, label=f"tests[{idx}]", manifest_path=manifest_path)
        if not path.exists():
            raise ManifestError(
                "project.manifest.path_missing",
                f"测试路径不存在：{path}",
                path=manifest_path,
                hint="确认 tests 列表中的文件或目录存在",
            )
        tests.append(path)
    return tests


def _build_project_from_raw(root: Path, manifest_path: Path, raw: dict[str, Any], fmt: str) -> Project:
    extra = set(raw) - _TOP_LEVEL_KEYS
    if extra:
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 含未知字段：{sorted(extra)}",
            path=manifest_path,
            hint="只允许 schema/name/host/kernels/tests 字段",
        )
    if "schema" not in raw:
        raise ManifestError(
            "project.manifest.schema",
            f"项目清单 {manifest_path} 缺少 schema 字段",
            path=manifest_path,
            hint=f'添加 "schema": "{SCHEMA}"',
        )
    if raw.get("schema") != SCHEMA:
        raise ManifestError(
            "project.manifest.schema",
            f"项目清单 {manifest_path} 的 schema 不受支持：{raw.get('schema')!r}（期望 {SCHEMA}）",
            path=manifest_path,
        )
    name = raw.get("name", root.name)
    if not isinstance(name, str) or not name.strip():
        raise ManifestError(
            "project.manifest.field",
            f"项目清单 {manifest_path} 的 name 必须是非空字符串",
            path=manifest_path,
        )
    if "host" in raw:
        host_entry, host_dependencies = _validate_host(root, raw["host"], manifest_path)
    else:
        host_entry, host_dependencies = None, None
    kernels = _validate_kernels(root, raw.get("kernels"), manifest_path) if "kernels" in raw else _discover_kernels(root, manifest_path)
    if host_entry is None and not kernels:
        raise ManifestError(
            "project.manifest.empty",
            f"项目 {root} 既没有 host.entry 也没有 Core-1 内核",
            path=manifest_path,
            hint="至少提供一个 host.entry（纯 Host）或一个 kernels 声明/内核文件",
        )
    tests = _validate_tests(root, raw.get("tests"), manifest_path)
    return Project(
        root=root.resolve(),
        manifest_path=manifest_path.resolve(),
        manifest_format=fmt,
        name=name,
        host_entry=host_entry,
        host_dependencies=host_dependencies,
        kernels=kernels,
        tests=tests,
    )


def discover_project(path: str | Path = ".") -> Project:
    """Locate the nearest parent directory with keel.json/keel.toml and parse it."""

    given = Path(path).expanduser()
    if not given.exists():
        raise ProjectNotFoundError(
            "project.not_found",
            f"路径不存在：{given}",
            hint="传入包含 keel.json/keel.toml 的项目目录或子目录",
        )
    start = given.resolve()
    if start.is_file():
        start = start.parent
    cur = start
    while True:
        manifests = [cur / name for name in MANIFEST_NAMES if (cur / name).is_file()]
        if len(manifests) > 1:
            raise ManifestError(
                "project.manifest.multiple",
                f"目录 {cur} 同时存在 keel.json 与 keel.toml，无法确定清单",
                path=cur,
                hint="只保留一个清单文件（推荐 keel.json），删除另一个",
            )
        if manifests:
            manifest_path = manifests[0]
            try:
                text = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise ManifestError(
                    "project.manifest.parse",
                    f"无法读取项目清单 {manifest_path}：{exc}",
                    path=manifest_path,
                ) from exc
            if manifest_path.name == "keel.json":
                raw = _parse_json(text, manifest_path)
                fmt = "json"
            else:
                raw = _parse_toml(text, manifest_path)
                fmt = "toml"
            return _build_project_from_raw(cur, manifest_path, raw, fmt)
        if cur.parent == cur:
            break
        cur = cur.parent
    raise ProjectNotFoundError(
        "project.not_found",
        f"从 {start} 向上未找到 keel.json 或 keel.toml",
        hint="在项目根目录创建 keel.json（schema: keel.project.v1），或检查传入目录",
    )


__all__ = ["KernelSpec", "Project", "SCHEMA", "discover_project"]
