"""Combined Core-1 check: syntax gate first, then semantic checks."""

from __future__ import annotations

from pathlib import Path

from .syntax import Diagnostic, validate_source
from .typecheck import check_types


def check_source(source: str, filename: str = "<string>") -> list[Diagnostic]:
    syntax = validate_source(source, filename=filename)
    if syntax:
        return syntax
    return check_types(source, filename=filename)


def check_file(path: str | Path) -> list[Diagnostic]:
    p = Path(path)
    return check_source(p.read_text(encoding="utf-8"), filename=str(p))
