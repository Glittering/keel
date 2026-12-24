"""Run record helpers: hashing, IDs, default output location, JSONL append."""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import secrets
import sys
from pathlib import Path
from typing import Any, Mapping


def sha256_bytes(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def new_run_id(now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return f"r_{now.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def backend_info() -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "executable": sys.executable,
        "os": sys.platform,
        "arch": platform.machine(),
    }


def default_out_dir(env: Mapping[str, str] | None = None) -> Path:
    """Default record directory: $KEEL_HOME if set, otherwise ~/.keel."""
    source = os.environ if env is None else env
    base = source.get("KEEL_HOME") or "~/.keel"
    return Path(base).expanduser()


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
