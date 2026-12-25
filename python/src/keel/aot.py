"""M7-S7: AOT precompiled kernel cache (`keel.m7.aot.v1`).

`keel build <script> --aot DIR` exports already-verified cached kernels plus a
self-contained manifest (no absolute cache paths).  `keel run --aot DIR` or
`KEEL_AOT_DIR=DIR` validates the manifest (code hash, hardware, platform,
kernel SHA-256) and feeds the verified plans into the existing warm runtime,
so no C compiler is invoked on the hot path.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Mapping

from .record import utc_now_iso

SCHEMA = "keel.m7.aot.v1"
MANIFEST_NAME = "manifest.json"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)[:48] or "fn"


def export_aot(
    workspace: str | Path,
    out_dir: str | Path,
    record: Mapping[str, Any],
) -> dict[str, Any]:
    """Export verified cached plans for `record` into `out_dir`."""
    from . import cache, optflow

    workspace = Path(workspace).resolve()
    aot_dir = Path(out_dir).resolve()
    aot_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = optflow.cache_dir_for(workspace)
    hardware, platform_info = optflow.environment()
    code_hash = str(record.get("code_hash") or "")
    plans = cache.load_plans(
        cache_dir,
        code_hash=code_hash,
        hardware=hardware,
        platform=platform_info,
    )
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for plan in plans:
        backend = str(plan.get("backend") or "")
        function = str(plan.get("function") or "")
        line = int(plan.get("line") or 0)
        if not function or backend not in (cache.BACKEND, cache.BYTECODE_BACKEND):
            continue
        marker = (function, line, backend)
        if marker in seen:
            continue
        seen.add(marker)
        entry_dir = Path(str(plan.get("cache_dir") or ""))
        meta_path = entry_dir / "meta.json"
        kernel_path = Path(str(plan.get("kernel_path") or ""))
        if not meta_path.is_file() or not kernel_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("status") != "verified":
            continue
        ext = kernel_path.suffix or ".bin"
        key = str(plan.get("key") or meta.get("key") or "nokey")
        filename = f"kernel-{_safe_name(function)}-{key[:16]}{ext}"
        target = aot_dir / filename
        shutil.copy2(kernel_path, target)
        sanitized = {k: v for k, v in plan.items() if k not in ("kernel_path", "cache_dir")}
        sanitized["kernel_path"] = filename  # relative, resolved after validation
        entries.append(
            {
                "function": function,
                "line": line,
                "backend": backend,
                "plan_kind": plan.get("plan_kind"),
                "kernel_file": filename,
                "kernel_sha256": _sha256(target),
                "kernel_size": target.stat().st_size,
                "plan": sanitized,
            }
        )
    manifest = {
        "schema": SCHEMA,
        "created_at": utc_now_iso(),
        "script": record.get("entry"),
        "code_hash": code_hash,
        "hardware": hardware,
        "platform": platform_info,
        "entries": entries,
    }
    manifest_path = aot_dir / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    info = {
        "dir": str(aot_dir),
        "manifest": str(manifest_path),
        "entries": len(entries),
        "functions": [entry["function"] for entry in entries],
        "schema": SCHEMA,
    }
    record_info = record.get("aot_export")
    if isinstance(record_info, dict):
        record_info.update(info)
    return info


def _fail(aot_dir: Path, reason: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return [], {
        "dir": str(aot_dir),
        "hit": False,
        "entries": 0,
        "reason": reason,
        "rejected": [reason],
    }


def load_plans(
    aot_dir: str | Path,
    *,
    code_hash: str,
    hardware: str,
    platform_info: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate the AOT manifest and return (plans, info); never executes code."""
    from . import cache

    root = Path(aot_dir).expanduser().resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        return _fail(root, f"AOT manifest missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _fail(root, f"AOT manifest unreadable: {type(exc).__name__}: {exc}")
    if not isinstance(manifest, dict):
        return _fail(root, "AOT manifest must be a JSON object")
    if manifest.get("schema") != SCHEMA:
        return _fail(
            root,
            f"AOT manifest schema mismatch: got {manifest.get('schema')!r}, expected {SCHEMA!r}",
        )
    if manifest.get("hardware") != hardware:
        return _fail(
            root,
            f"AOT hardware mismatch: manifest {manifest.get('hardware')!r} != current {hardware!r}",
        )
    if manifest.get("platform") != dict(platform_info):
        return _fail(
            root,
            f"AOT platform mismatch: manifest {manifest.get('platform')!r} != current {dict(platform_info)!r}",
        )
    if manifest.get("code_hash") != code_hash:
        return _fail(
            root,
            f"AOT code hash mismatch: manifest {manifest.get('code_hash')!r} != current {code_hash!r}",
        )
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        return _fail(root, "AOT manifest has no entries")

    plans: list[dict[str, Any]] = []
    for index, entry in enumerate(raw_entries):
        if not isinstance(entry, dict):
            return _fail(root, f"AOT entry #{index} must be an object")
        filename = entry.get("kernel_file")
        if (
            not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
            or "/" in filename
            or "\\" in filename
        ):
            return _fail(root, f"AOT entry #{index} has invalid kernel file name: {filename!r}")
        kernel_path = root / filename
        if not kernel_path.is_file():
            return _fail(root, f"AOT kernel missing: {filename}")
        expected_sha = entry.get("kernel_sha256")
        if not isinstance(expected_sha, str) or not expected_sha:
            return _fail(root, f"AOT entry #{index} is missing kernel_sha256")
        actual_sha = _sha256(kernel_path)
        if actual_sha != expected_sha:
            return _fail(
                root,
                f"AOT kernel sha256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}",
            )
        raw_plan = entry.get("plan")
        if not isinstance(raw_plan, dict):
            return _fail(root, f"AOT entry #{index} is missing plan")
        plan = dict(raw_plan)
        backend = plan.get("backend")
        if backend not in (cache.BACKEND, cache.BYTECODE_BACKEND):
            return _fail(root, f"AOT entry #{index} has unsupported backend: {backend!r}")
        if plan.get("code_hash") != code_hash:
            return _fail(root, f"AOT entry #{index} code hash mismatch")
        if plan.get("hardware") != hardware or plan.get("platform") != dict(platform_info):
            return _fail(root, f"AOT entry #{index} hardware/platform mismatch")
        if backend == cache.BYTECODE_BACKEND:
            if not isinstance(plan.get("function"), str) or not plan["function"]:
                return _fail(root, f"AOT entry #{index} has invalid function")
            if not isinstance(plan.get("line"), int) or isinstance(plan.get("line"), bool):
                return _fail(root, f"AOT entry #{index} has invalid line")
            if not cache._valid_arg_spec(plan.get("arg_spec")):
                return _fail(root, f"AOT entry #{index} has invalid arg_spec")
            if not isinstance(plan.get("trace_signature"), str) or not plan["trace_signature"]:
                return _fail(root, f"AOT entry #{index} has invalid trace_signature")
            plan["nargs"] = len(plan["arg_spec"])
        else:
            if not cache._valid_shapes(plan.get("shapes")):
                return _fail(root, f"AOT entry #{index} has invalid shapes")
            plan["nargs"] = len(plan["shapes"])
        plan["kernel_path"] = str(kernel_path)
        plan["cache_dir"] = str(root)
        plan["aot"] = True
        plans.append(plan)
    return plans, {
        "dir": str(root),
        "hit": True,
        "entries": len(plans),
        "reason": None,
        "rejected": [],
    }
