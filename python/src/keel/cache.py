"""On-disk cache for verified M2 native kernels.

Cache layout::

    <cache_dir>/<key>/
        meta.json
        kernel.c
        kernel.<dylib|so>

The key is derived from the entry script's code hash, the specialized
function/line/pattern, the verified argument shapes, the hardware fingerprint
and the platform. Entries are only reused when every field still matches and
the compiled kernel artifact is present.

Cache directory defaults to ``<workspace>/.keel/cache``; ``KEEL_CACHE_DIR``
overrides it (tests use an isolated directory).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

SCHEMA = "keel.m2.cache.v1"
BACKEND = "clang-llvm"
# M6: bytecode specialization kernels (Python list/tuple/scalar loops).
BYTECODE_SCHEMA = "keel.m6.cache.v2"
BYTECODE_BACKEND = "bytecode-c"


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def make_key(
    *,
    code_hash: str,
    function: str,
    line: int,
    pattern: dict[str, Any],
    shapes: list[list[int]],
    hardware: str,
    platform: dict[str, Any],
) -> str:
    """Return a deterministic 32-hex cache key for a verified specialization."""
    payload = {
        "schema": SCHEMA,
        "backend": BACKEND,
        "code_hash": code_hash,
        "function": function,
        "line": int(line),
        "pattern": pattern,
        "shapes": shapes,
        "hardware": hardware,
        "platform": platform,
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()[:32]


def store_entry(
    cache_dir: str | Path,
    *,
    key: str,
    kernel_path: str | Path,
    source_code: str,
    meta: dict[str, Any],
) -> Path:
    """Atomically store a verified kernel and return its cache directory."""
    root = Path(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    kernel = Path(kernel_path)
    if not kernel.is_file():
        raise FileNotFoundError(f"kernel artifact not found: {kernel}")

    entry = root / key
    tmp = Path(tempfile.mkdtemp(prefix=f".tmp-{key}-", dir=str(root)))
    try:
        target_kernel = tmp / kernel.name
        shutil.copy2(kernel, target_kernel)
        (tmp / "kernel.c").write_text(source_code, encoding="utf-8")
        stored_meta = dict(meta)
        stored_meta["kernel_file"] = kernel.name
        (tmp / "meta.json").write_text(
            json.dumps(stored_meta, ensure_ascii=False, indent=2, sort_keys=True)
            + "\n",
            encoding="utf-8",
        )
        if entry.exists():
            shutil.rmtree(entry)
        os.replace(tmp, entry)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return entry


def update_meta(entry: str | Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Atomically update an entry's meta.json (e.g. pending -> verified)."""
    directory = Path(entry)
    meta_path = directory / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError(f"invalid cache metadata: {meta_path}")
    meta.update(updates)
    tmp = directory / "meta.json.tmp"
    tmp.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, meta_path)
    return meta


def _valid_shapes(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    for shape in value:
        if not isinstance(shape, list):
            return False
        for dim in shape:
            if isinstance(dim, bool) or not isinstance(dim, int) or dim < 0:
                return False
    return True


def _valid_arg_spec(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    scalars = ("float", "int", "bool")
    for spec in value:
        if not isinstance(spec, dict):
            return False
        kind = spec.get("type")
        if kind == "self":
            if not isinstance(spec.get("class"), str) or not spec.get("class"):
                return False
            if not isinstance(spec.get("module"), str) or not spec.get("module"):
                return False
            attrs = spec.get("attrs")
            attr_types = spec.get("attr_types")
            if attrs is None:
                attrs = {}
            if attr_types is None:
                attr_types = {}
            if not isinstance(attrs, dict) or not isinstance(attr_types, dict):
                return False
            if not attrs and not attr_types:
                return False
            for attr_name, attr_spec in attrs.items():
                if (
                    not isinstance(attr_name, str)
                    or not isinstance(attr_spec, dict)
                    or not isinstance(attr_spec.get("code_sha"), str)
                ):
                    return False
            for attr_name, attr_type in attr_types.items():
                if not isinstance(attr_name, str) or attr_type not in ("dict", "int", "float"):
                    return False
            continue
        if kind == "str":
            length = spec.get("len")
            if isinstance(length, bool) or not isinstance(length, int) or length < 0:
                return False
            continue
        if kind in ("list", "tuple"):
            elem = spec.get("elem")
            length = spec.get("len")
            if isinstance(length, bool) or not isinstance(length, int) or length < 0:
                return False
            if elem in scalars or elem == "str":
                continue
            if elem == "dict":
                fields = spec.get("fields")
                if not isinstance(fields, dict) or not fields:
                    return False
                if any(
                    not isinstance(name, str) or ftype not in scalars
                    for name, ftype in fields.items()
                ):
                    return False
                continue
            if elem == "tuple":
                fields = spec.get("fields")
                if (
                    not isinstance(fields, list)
                    or not (1 <= len(fields) <= 4)
                    or any(ftype not in scalars for ftype in fields)
                ):
                    return False
                continue
            return False
        elif kind == "dict":
            if not isinstance(spec.get("items"), (list, dict)):
                return False
            continue
        elif kind not in scalars:
            return False
    return True


def _plan_from_entry(entry: Path) -> dict[str, Any] | None:
    meta_path = entry / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    schema = meta.get("schema")
    backend = meta.get("backend")
    is_numeric = schema == SCHEMA and backend == BACKEND
    is_bytecode = schema == BYTECODE_SCHEMA and backend == BYTECODE_BACKEND
    if not (is_numeric or is_bytecode):
        return None
    if meta.get("status") != "verified":
        return None
    if meta.get("key") != entry.name:
        return None
    key = meta.get("key")
    code_hash = meta.get("code_hash")
    function = meta.get("function")
    line = meta.get("line")
    hardware = meta.get("hardware")
    platform = meta.get("platform")
    kernel_file = meta.get("kernel_file")
    if not all(isinstance(item, str) and item for item in (key, code_hash, hardware, function)):
        return None
    if isinstance(line, bool) or not isinstance(line, int):
        return None
    if not isinstance(platform, dict):
        return None
    if not isinstance(kernel_file, str) or Path(kernel_file).name != kernel_file:
        return None
    kernel_path = entry / kernel_file
    if not kernel_path.is_file():
        return None
    if is_numeric:
        shapes = meta.get("shapes")
        if not _valid_shapes(shapes):
            return None
        return {
            "key": key,
            "code_hash": code_hash,
            "function": function,
            "line": line,
            "backend": BACKEND,
            "plan_kind": "numeric",
            "pattern": meta.get("pattern"),
            "shapes": shapes,
            "nargs": len(shapes),
            "hardware": hardware,
            "platform": platform,
            "kernel_path": str(kernel_path),
            "benchmark": meta.get("benchmark"),
            "verification": meta.get("verification"),
            "cache_dir": str(entry),
        }
    arg_spec = meta.get("arg_spec")
    if not _valid_arg_spec(arg_spec):
        return None
    trace_signature = meta.get("trace_signature")
    if not isinstance(trace_signature, str) or not trace_signature:
        return None
    raw_helpers = meta.get("inlined_helpers")
    inlined_helpers: list[dict[str, Any]] = []
    if raw_helpers is not None:
        if not isinstance(raw_helpers, list):
            return None
        for item in raw_helpers:
            if not isinstance(item, dict):
                return None
            name = item.get("name")
            code_sha = item.get("code_sha")
            if not isinstance(name, str) or not name:
                return None
            if not isinstance(code_sha, str) or not code_sha:
                return None
            params = item.get("params")
            if params is not None and (
                not isinstance(params, list)
                or not all(isinstance(p, str) for p in params)
            ):
                return None
            line_info: int | None = None
            raw_line = item.get("line")
            if isinstance(raw_line, int) and not isinstance(raw_line, bool):
                line_info = raw_line
            inlined_helpers.append(
                {
                    "name": name,
                    "code_sha": code_sha,
                    "params": list(params or []),
                    "line": line_info,
                }
            )
    return {
        "key": key,
        "code_hash": code_hash,
        "function": function,
        "line": line,
        "backend": BYTECODE_BACKEND,
        "plan_kind": "bytecode",
        "pattern": meta.get("pattern"),
        "shapes": None,
        "arg_spec": arg_spec,
        "trace_signature": trace_signature,
        "inlined_helpers": inlined_helpers,
        "nargs": len(arg_spec),
        "scope": meta.get("scope") if isinstance(meta.get("scope"), str) else "entry",
        "library_file": meta.get("library_file"),
        "library_module": meta.get("library_module"),
        "library_target": meta.get("library_target"),
        "method_code_sha": meta.get("method_code_sha"),
        "self_spec": meta.get("self_spec"),
        "global_guards": meta.get("global_guards") or [],
        "hardware": hardware,
        "platform": platform,
        "kernel_path": str(kernel_path),
        "benchmark": meta.get("benchmark"),
        "verification": meta.get("verification"),
        "cache_dir": str(entry),
    }


def load_plans(
    cache_dir: str | Path,
    *,
    code_hash: str,
    hardware: str,
    platform: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return verified cached plans matching code hash, hardware and platform.

    Shape matching happens later in the runtime guard; malformed or incomplete
    entries are ignored (and can be rebuilt by a later run).
    """
    root = Path(cache_dir)
    if not root.is_dir():
        return []
    plans: list[dict[str, Any]] = []
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        plan = _plan_from_entry(entry)
        if plan is None:
            continue
        if (
            plan["code_hash"] != code_hash
            or plan["hardware"] != hardware
            or plan["platform"] != platform
        ):
            continue
        plans.append(plan)
    return plans
