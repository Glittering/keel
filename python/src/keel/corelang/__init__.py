"""Keel Core-1: limited, statically analyzable Python subset.

M9-S1 provides the syntax gate (`keel core check`). Later M9 steps add type /
shape / alias / effect checks, Core-1 IR, a reference interpreter, and a native
C backend.
"""

from .syntax import (
    CORE_VERSION,
    SYNTAX_RULE_CODES,
    Diagnostic,
    render_result,
    validate_file,
    validate_source,
)
from .typecheck import SEMANTIC_RULE_CODES, check_types
from .validate import check_file, check_source

__all__ = [
    "CORE_VERSION",
    "SYNTAX_RULE_CODES",
    "SEMANTIC_RULE_CODES",
    "Diagnostic",
    "render_result",
    "validate_file",
    "validate_source",
    "check_types",
    "check_file",
    "check_source",
]
