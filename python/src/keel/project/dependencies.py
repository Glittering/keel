"""Minimal, offline-by-default Host dependency declaration and checking."""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path
from typing import Any

from .errors import ProjectDependencyError
from .manifest import Project

_REQUIREMENT_RE = re.compile(
    r"^(?P<name>[A-Za-z][A-Za-z0-9._-]*)(?:\[[A-Za-z0-9_,.-]+\])?"
    r"(?P<specs>(?:\s*(?:==|!=|>=|<=|>|<)\s*[0-9A-Za-z.+!_-]+\s*,?)*)$"
)
_SPEC_RE = re.compile(r"(==|!=|>=|<=|>|<)\s*([0-9A-Za-z.+!_-]+)")


def _version_tokens(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", value))


def _compare_versions(left: str, right: str) -> int:
    a = list(_version_tokens(left))
    b = list(_version_tokens(right))
    if not a or not b:
        return (left > right) - (left < right)
    width = max(len(a), len(b))
    a.extend([0] * (width - len(a)))
    b.extend([0] * (width - len(b)))
    return (a > b) - (a < b)


def parse_requirements_file(path: Path) -> list[dict[str, Any]]:
    """Parse a restricted requirements file (name + optional version comparators).

    Rejects VCS/URL/path/editable/option forms; Keel never auto-installs or
    auto-downloads packages, and this checker only inspects the current Python
    environment.
    """

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProjectDependencyError(
            "project.deps.unsupported",
            f"无法读取依赖声明文件 {path}：{exc}",
            path=path,
            hint="将依赖声明为 UTF-8 文本文件，每行一个包名及可选版本约束",
        ) from exc
    declared: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        match = _REQUIREMENT_RE.match(line)
        if not match:
            raise ProjectDependencyError(
                "project.deps.unsupported",
                f"不支持的依赖声明（{path}:{lineno}）：{raw_line.strip()!r}",
                path=path,
                hint="只允许 `包名` 或 `包名>=1.0` 等简单版本约束；禁止 git+/URL/本地路径/-e 等安装形式，Keel 不会自动联网安装",
            )
        name = match.group("name")
        specs = [{"op": op, "version": ver} for op, ver in _SPEC_RE.findall(match.group("specs") or "")]
        declared.append(
            {
                "name": name,
                "specifier": match.group("specs").strip(),
                "raw": line,
                "specs": specs,
                "line": lineno,
            }
        )
    return declared


def inspect_project_dependencies(project: Project) -> dict[str, Any]:
    """Return declared/installed/missing/version_mismatches for the current env."""

    path = project.host_dependencies
    if path is None:
        return {
            "mode": "current-environment",
            "file": None,
            "declared": [],
            "missing": [],
            "version_mismatches": [],
        }
    items = parse_requirements_file(path)
    declared = []
    missing: list[str] = []
    mismatches: list[dict[str, str]] = []
    for item in items:
        name = item["name"]
        try:
            installed = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            installed = None
        status = "ok"
        if installed is None:
            status = "missing"
            if name not in missing:
                missing.append(name)
        else:
            for spec in item["specs"]:
                cmp = _compare_versions(installed, spec["version"])
                ok = {
                    "==": cmp == 0,
                    "!=": cmp != 0,
                    ">=": cmp >= 0,
                    "<=": cmp <= 0,
                    ">": cmp > 0,
                    "<": cmp < 0,
                }[spec["op"]]
                if not ok:
                    status = "version_mismatch"
                    mismatches.append(
                        {
                            "name": name,
                            "required": f"{spec['op']}{spec['version']}",
                            "installed": installed,
                        }
                    )
                    break
        declared.append(
            {
                "name": name,
                "specifier": item["specifier"],
                "raw": item["raw"],
                "line": item["line"],
                "installed": installed,
                "status": status,
            }
        )
    return {
        "mode": "current-environment",
        "file": str(path),
        "declared": declared,
        "missing": missing,
        "version_mismatches": mismatches,
    }


def check_project_dependencies(project: Project) -> dict[str, Any]:
    """Inspect dependencies and raise structured errors when unsatisfied."""

    report = inspect_project_dependencies(project)
    path = project.host_dependencies
    if report["missing"]:
        names = ", ".join(report["missing"])
        install_cmd = " ".join(
            item["raw"] for item in report["declared"] if item["name"] in report["missing"]
        )
        raise ProjectDependencyError(
            "project.deps.missing",
            f"项目依赖未安装：{names}（不会自动联网安装，使用当前 Python 环境）",
            path=path,
            hint=f"手动执行 `pip install {install_cmd}` 后重试，或改用标准库/移除该依赖声明",
        )
    if report["version_mismatches"]:
        detail = "；".join(
            f"{m['name']} 需要 {m['required']}，当前 {m['installed']}"
            for m in report["version_mismatches"]
        )
        raise ProjectDependencyError(
            "project.deps.version",
            f"项目依赖版本不满足：{detail}",
            path=path,
            hint="在当前 Python 环境安装满足版本约束的依赖，或调整 dependencies 声明；Keel 不会自动联网安装",
        )
    return report


__all__ = ["check_project_dependencies", "inspect_project_dependencies", "parse_requirements_file"]
