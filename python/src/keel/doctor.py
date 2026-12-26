"""M7-S8: `keel doctor` platform self-diagnosis (`keel.m7.doctor.v1`).

Runs read-only checks (plus creating/touching the configured cache directory)
and prints one machine-readable JSON document.  Exit code 0 when every critical
check passes, 1 otherwise; non-critical degradations (sandbox none, missing or
invalid optional AOT directory) are recorded as `warn` without failing.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA = "keel.m7.doctor.v1"
MIN_PYTHON = (3, 10)


def _check(
    check_id: str,
    ok: bool,
    detail: str,
    *,
    status: str | None = None,
    hint: str | None = None,
    critical: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": check_id,
        "ok": bool(ok),
        "status": status or ("ok" if ok else ("fail" if critical else "warn")),
        "detail": detail,
        "hint": hint,
        "critical": bool(critical),
    }
    if extra:
        item.update(extra)
    return item


def _check_python() -> dict[str, Any]:
    version = platform.python_version()
    ok = sys.version_info[:2] >= MIN_PYTHON
    return _check(
        "python_version",
        ok,
        version,
        hint=None if ok else "需要 Python 3.10 或更高版本；请升级 Python 后重试。",
        critical=True,
        extra={"version": version, "executable": sys.executable},
    )


def _check_platform() -> dict[str, Any]:
    machine = platform.machine() or os.uname().machine
    return _check(
        "platform",
        True,
        f"{sys.platform} {machine}",
        extra={"system": sys.platform, "machine": machine},
    )


def _check_compiler() -> dict[str, Any]:
    from . import codegen

    found = codegen.find_compiler()
    if found:
        return _check(
            "compiler",
            True,
            found,
            critical=True,
            extra={"path": found, "keel_cc": os.environ.get("KEEL_CC") or None},
        )
    return _check(
        "compiler",
        False,
        "not found (looked for KEEL_CC, cc, clang)",
        hint=(
            "未找到 C 编译器：macOS 请运行 `xcode-select --install` 安装命令行工具；"
            "Linux 请安装 clang 或 gcc；也可以设置 KEEL_CC 指向编译器。"
        ),
        critical=True,
    )


def _check_core1_compiler() -> dict[str, Any]:
    from .corelang.native_cache import compiler_info

    info = compiler_info()
    if info:
        version = info.get("version") or "version unknown"
        return _check(
            "core1_compiler",
            True,
            f"{info['path']} ({version})",
            extra={"path": info["path"], "version": info.get("version") or ""},
        )
    return _check(
        "core1_compiler",
        False,
        "not found (Core-1 原生后端需要 clang/cc/gcc)",
        hint=(
            "Core-1 原生后端找不到 C 编译器：macOS 请运行 `xcode-select --install`；"
            "Linux 请安装 clang 或 gcc；也可以设置 KEEL_CC 或 CC 指向编译器。"
        ),
        critical=False,
    )


def _check_cache_dir(workspace: Path) -> dict[str, Any]:
    from . import optflow

    path = optflow.cache_dir_for(workspace)
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".keel-doctor-{os.getpid()}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except Exception as exc:
        return _check(
            "cache_dir",
            False,
            f"{path} ({type(exc).__name__}: {exc})",
            hint="缓存目录不可写：检查该路径权限，或用 KEEL_CACHE_DIR 指向一个可写目录。",
            critical=True,
        )
    return _check(
        "cache_dir", True, str(path), critical=True, extra={"path": str(path)}
    )


def _check_sandbox(workspace: Path) -> dict[str, Any]:
    from .sandbox import build_sandbox

    with tempfile.TemporaryDirectory(prefix="keel-doctor-") as tmp:
        plan = build_sandbox(
            [sys.executable, "-c", "pass"],
            workspace=workspace,
            writable_dir=Path(tmp),
        )
    if plan.strength == "none":
        return _check(
            "sandbox",
            False,
            f"none ({plan.kind})",
            status="warn",
            hint=(
                "未找到可用的沙箱后端（macOS 的 sandbox-exec / Linux 的 bwrap）："
                "将退化为仅观察模式；Linux 可安装 bubblewrap，macOS 系统自带 sandbox-exec。"
            ),
            extra={"strength": plan.strength, "kind": plan.kind},
        )
    return _check(
        "sandbox",
        True,
        f"{plan.strength} ({plan.kind})",
        extra={"strength": plan.strength, "kind": plan.kind},
    )


def _check_aot(aot_dir: str | None) -> dict[str, Any]:
    from . import aot

    configured = (aot_dir or os.environ.get("KEEL_AOT_DIR") or "").strip()
    if not configured:
        return _check(
            "aot_dir",
            True,
            "not configured (optional: --aot DIR or KEEL_AOT_DIR)",
            extra={"configured": False},
        )
    root = Path(configured).expanduser().resolve()
    if not root.is_dir():
        return _check(
            "aot_dir",
            False,
            f"directory missing: {root}",
            hint="AOT 目录不存在：先运行 `keel build <script> --aot DIR` 导出内核，或用 --aot/KEEL_AOT_DIR 指向已导出的目录。",
            extra={"configured": True, "dir": str(root)},
        )
    manifest_path = root / aot.MANIFEST_NAME
    if not manifest_path.is_file():
        return _check(
            "aot_dir",
            False,
            f"manifest missing: {manifest_path}",
            hint="AOT 目录缺少 manifest.json：请重新运行 `keel build <script> --aot DIR` 导出。",
            extra={"configured": True, "dir": str(root)},
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _check(
            "aot_dir",
            False,
            f"manifest unreadable: {type(exc).__name__}: {exc}",
            hint="AOT manifest.json 无法解析：请重新导出 AOT 目录。",
            extra={"configured": True, "dir": str(root)},
        )
    if not isinstance(manifest, dict) or manifest.get("schema") != aot.SCHEMA:
        return _check(
            "aot_dir",
            False,
            f"manifest schema mismatch: {manifest.get('schema') if isinstance(manifest, dict) else type(manifest).__name__}",
            hint=f"AOT 清单 schema 不是 {aot.SCHEMA}：请重新导出 AOT 目录。",
            extra={"configured": True, "dir": str(root)},
        )
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        return _check(
            "aot_dir",
            False,
            "manifest has no entries",
            hint="AOT 清单没有任何已编译内核：先用 `keel build <script> --aot DIR` 生成内核。",
            extra={"configured": True, "dir": str(root)},
        )
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            reason = f"entry #{index} is not an object"
        else:
            name = str(entry.get("kernel_file") or "")
            digest = str(entry.get("kernel_sha256") or "")
            if not name or "/" in name or "\\" in name or name in (".", ".."):
                reason = f"entry #{index} has an unsafe kernel_file {name!r}"
            else:
                kernel = (root / name).resolve()
                try:
                    kernel.relative_to(root)
                    inside = True
                except ValueError:
                    inside = False
                if not inside:
                    reason = f"entry #{index} kernel escapes AOT directory: {name}"
                elif not kernel.is_file():
                    reason = f"kernel missing: {name}"
                else:
                    actual = hashlib.sha256(kernel.read_bytes()).hexdigest()
                    if digest and actual != digest:
                        reason = f"kernel sha256 mismatch: {name}"
                    else:
                        reason = ""
        if reason:
            return _check(
                "aot_dir",
                False,
                f"invalid AOT manifest: {reason}",
                hint="AOT 清单或内核文件无效：请重新运行 `keel build <script> --aot DIR` 导出（脚本/硬件/平台变化后需重导出）。",
                extra={"configured": True, "dir": str(root)},
            )
    return _check(
        "aot_dir",
        True,
        f"{root} ({len(entries)} entries, schema={aot.SCHEMA})",
        extra={"configured": True, "dir": str(root), "entries": len(entries)},
    )


def _check_bytecode_schema() -> dict[str, Any]:
    from . import cache

    return _check("bytecode_schema", True, cache.BYTECODE_SCHEMA)


def run_doctor(
    *,
    workspace: str | Path | None = None,
    aot_dir: str | None = None,
) -> dict[str, Any]:
    ws = Path(workspace).expanduser().resolve() if workspace is not None else Path.cwd()
    checks = [
        _check_python(),
        _check_platform(),
        _check_compiler(),
        _check_core1_compiler(),
        _check_cache_dir(ws),
        _check_sandbox(ws),
        _check_aot(aot_dir),
        _check_bytecode_schema(),
    ]
    critical_failed = [c["id"] for c in checks if c.get("critical") and not c.get("ok")]
    return {
        "schema": SCHEMA,
        "ok": not critical_failed,
        "failed": critical_failed,
        "checks": checks,
    }


def render_doctor(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False) + "\n"