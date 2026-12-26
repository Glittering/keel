"""Automatic Core-1 eligibility check used by `keel build/run`."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .validate import check_source

DETECT_SCHEMA = "keel.m9.corecheck.v1"


@dataclass
class CoreCheck:
    ok: bool
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    source: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "schema": DETECT_SCHEMA,
            "ok": self.ok,
            "diagnostics": self.diagnostics,
        }
        if self.reason is not None:
            result["reason"] = self.reason
        return result


def detect_source(source: str, *, filename: str = "<string>") -> CoreCheck:
    diagnostics = [d.to_dict() for d in check_source(source, filename=filename)]
    if diagnostics:
        first = diagnostics[0]
        return CoreCheck(
            ok=False,
            diagnostics=diagnostics,
            reason=f"{first.get('code')}: {first.get('reason')}",
        )
    return CoreCheck(ok=True, diagnostics=[], source=source)


def detect_file(path: str | Path) -> CoreCheck:
    p = Path(path)
    try:
        source = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        diag = {
            "code": "core.check.read_error",
            "line": 0,
            "col": 0,
            "reason": f"无法按 UTF-8 读取脚本：{exc}",
            "hint": "确认脚本是 UTF-8 文本；否则按普通 Python 路径运行",
        }
        return CoreCheck(ok=False, diagnostics=[diag], reason=f"{diag['code']}: {diag['reason']}")
    return detect_source(source, filename=str(p))
