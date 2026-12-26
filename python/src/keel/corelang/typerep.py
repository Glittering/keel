"""Core-1 type representation shared by checker, IR builder and backends."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class CoreType:
    kind: str  # int | float | bool | list | record | enum | result | option | void | error
    elem: Optional[str] = None
    name: Optional[str] = None
    args: tuple["CoreType", ...] = ()

    def display(self) -> str:
        if self.kind == "list":
            return f"list[{self.elem}]"
        if self.kind == "record":
            return self.name or "record"
        if self.kind == "enum":
            return self.name or "enum"
        if self.kind == "result":
            if len(self.args) == 2:
                return f"Result[{self.args[0].display()}, {self.args[1].display()}]"
            return "Result"
        if self.kind == "option":
            if len(self.args) == 1:
                return f"Option[{self.args[0].display()}]"
            return "Option"
        return self.kind

    def ir_string(self) -> str:
        if self.kind == "list":
            return f"list[{self.elem}]"
        if self.kind == "record":
            return f"record:{self.name}"
        if self.kind == "enum":
            return f"enum:{self.name}"
        if self.kind == "result":
            return f"Result[{self.args[0].ir_string()}, {self.args[1].ir_string()}]"
        if self.kind == "option":
            return f"Option[{self.args[0].ir_string()}]"
        return self.kind

    def is_scalar(self) -> bool:
        return self.kind in ("int", "float", "bool")

    def is_value(self) -> bool:
        """Whether this type can be stored in record/enum payload fields."""
        return self.kind in ("int", "float", "bool", "record")


INT = CoreType("int")
FLOAT = CoreType("float")
BOOL = CoreType("bool")
VOID = CoreType("void")
ERROR = CoreType("error")
LIST_ANY = CoreType("list_any")


def LIST(elem: str) -> CoreType:
    return CoreType("list", elem)


def RECORD(name: str) -> CoreType:
    return CoreType("record", name=name)


def ENUM(name: str) -> CoreType:
    return CoreType("enum", name=name)


def RESULT(ok: CoreType, err: CoreType) -> CoreType:
    return CoreType("result", args=(ok, err))


def OPTION(elem: CoreType) -> CoreType:
    return CoreType("option", args=(elem,))


def split_generic(type_str: str) -> tuple[str, list[str]]:
    """Split ``Name[A, B]`` into (Name, [A, B]) respecting nesting."""
    s = type_str.strip()
    if "[" not in s:
        return s, []
    idx = s.index("[")
    if not s.endswith("]"):
        raise ValueError(f"malformed Core-1 type: {type_str!r}")
    head = s[:idx].strip()
    inner = s[idx + 1 : -1]
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(inner):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
    parts.append(inner[start:].strip())
    return head, parts


def parse_ir_type(type_str: str) -> CoreType:
    s = type_str.strip()
    if s in ("int", "float", "bool", "void", "error", "list_any"):
        return CoreType(s)
    if s.startswith("list[") and s.endswith("]"):
        return LIST(s[5:-1].strip())
    if s.startswith("record:"):
        return RECORD(s[len("record:") :])
    if s.startswith("enum:"):
        return ENUM(s[len("enum:") :])
    head, parts = split_generic(s)
    if head == "Result" and len(parts) == 2:
        return RESULT(parse_ir_type(parts[0]), parse_ir_type(parts[1]))
    if head == "Option" and len(parts) == 1:
        return OPTION(parse_ir_type(parts[0]))
    raise ValueError(f"unknown Core-1 IR type: {type_str!r}")