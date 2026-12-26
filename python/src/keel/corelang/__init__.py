"""Core-1 finite core language: syntax gate, semantic check, IR, reference interpreter."""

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
from .ir import IR_SCHEMA, CORE_IR_VERSION, BasicBlock, CoreFunction, CoreModule, Inst, Term
from .ir_build import CoreCompileError, build_ir
from .interp import (
    RUNTIME_ERROR_CODES,
    CoreRuntimeError,
    InterpResult,
    interpret,
)
from .ir_opt import optimize_ir

__all__ = [
    "CORE_VERSION",
    "SYNTAX_RULE_CODES",
    "SEMANTIC_RULE_CODES",
    "RUNTIME_ERROR_CODES",
    "Diagnostic",
    "render_result",
    "validate_source",
    "validate_file",
    "check_types",
    "check_source",
    "check_file",
    "IR_SCHEMA",
    "CORE_IR_VERSION",
    "BasicBlock",
    "CoreFunction",
    "CoreModule",
    "Inst",
    "Term",
    "CoreCompileError",
    "build_ir",
    "CoreRuntimeError",
    "InterpResult",
    "interpret",
    "optimize_ir",
]
