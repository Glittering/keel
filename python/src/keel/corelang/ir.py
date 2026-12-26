"""Core-1 typed CFG IR data structures and stable JSON serialization."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Optional

IR_SCHEMA = "keel.m9.coreir.v1"
CORE_IR_VERSION = 1


def encode_const(core_type: Optional[str], value: Any) -> Any:
    if core_type == "float" and isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
    return value


def decode_const(core_type: Optional[str], value: Any) -> Any:
    if core_type == "float" and isinstance(value, str):
        if value == "inf":
            return float("inf")
        if value == "-inf":
            return float("-inf")
        if value == "nan":
            return float("nan")
    return value


@dataclass(frozen=True)
class Inst:
    op: str
    dst: Optional[int] = None
    args: tuple[int, ...] = ()
    type: Optional[str] = None
    value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "dst": self.dst,
            "args": list(self.args),
            "type": self.type,
            "value": encode_const(self.type, self.value) if self.op == "const" else self.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Inst":
        return cls(
            op=str(data["op"]),
            dst=data.get("dst"),
            args=tuple(int(a) for a in data.get("args", [])),
            type=data.get("type"),
            value=decode_const(data.get("type"), data.get("value")),
        )


@dataclass(frozen=True)
class Term:
    op: str  # jump | branch | return | fail
    args: tuple[int, ...] = ()
    target: Optional[str] = None
    targets: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "args": list(self.args),
            "target": self.target,
            "targets": list(self.targets),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Term":
        return cls(
            op=str(data["op"]),
            args=tuple(int(a) for a in data.get("args", [])),
            target=data.get("target"),
            targets=tuple(str(t) for t in data.get("targets", [])),
        )


@dataclass
class BasicBlock:
    id: str
    insts: list[Inst] = field(default_factory=list)
    term: Optional[Term] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "insts": [i.to_dict() for i in self.insts],
            "term": self.term.to_dict() if self.term is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BasicBlock":
        term_data = data.get("term")
        return cls(
            id=str(data["id"]),
            insts=[Inst.from_dict(i) for i in data.get("insts", [])],
            term=Term.from_dict(term_data) if term_data is not None else None,
        )


@dataclass
class CoreFunction:
    name: str
    params: tuple[int, ...]
    reg_types: list[str]
    ret_type: str
    entry: str
    blocks: list[BasicBlock]

    def block_map(self) -> dict[str, BasicBlock]:
        return {b.id: b for b in self.blocks}

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "params": list(self.params),
            "reg_types": list(self.reg_types),
            "ret_type": self.ret_type,
            "entry": self.entry,
            "blocks": [b.to_dict() for b in self.blocks],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CoreFunction":
        return cls(
            name=str(data["name"]),
            params=tuple(int(p) for p in data.get("params", [])),
            reg_types=[str(t) for t in data.get("reg_types", [])],
            ret_type=str(data["ret_type"]),
            entry=str(data["entry"]),
            blocks=[BasicBlock.from_dict(b) for b in data.get("blocks", [])],
        )


@dataclass(frozen=True)
class FieldDecl:
    name: str
    type: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FieldDecl":
        return cls(name=str(data["name"]), type=str(data["type"]))


@dataclass(frozen=True)
class VariantDecl:
    name: str
    fields: tuple[FieldDecl, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "fields": [f.to_dict() for f in self.fields]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "VariantDecl":
        return cls(
            name=str(data["name"]),
            fields=tuple(FieldDecl.from_dict(f) for f in data.get("fields", [])),
        )


@dataclass(frozen=True)
class RecordDecl:
    name: str
    fields: tuple[FieldDecl, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "fields": [f.to_dict() for f in self.fields]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RecordDecl":
        return cls(
            name=str(data["name"]),
            fields=tuple(FieldDecl.from_dict(f) for f in data.get("fields", [])),
        )


@dataclass(frozen=True)
class EnumDecl:
    name: str
    variants: tuple[VariantDecl, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "variants": [v.to_dict() for v in self.variants]}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EnumDecl":
        return cls(
            name=str(data["name"]),
            variants=tuple(VariantDecl.from_dict(v) for v in data.get("variants", [])),
        )


@dataclass
class CoreModule:
    functions: dict[str, CoreFunction]
    entry: str = "main"
    records: dict[str, RecordDecl] = field(default_factory=dict)
    enums: dict[str, EnumDecl] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": IR_SCHEMA,
            "core_version": CORE_IR_VERSION,
            "entry": self.entry,
            "functions": [self.functions[name].to_dict() for name in sorted(self.functions)],
        }
        if self.records:
            out["records"] = [self.records[name].to_dict() for name in sorted(self.records)]
        if self.enums:
            out["enums"] = [self.enums[name].to_dict() for name in sorted(self.enums)]
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CoreModule":
        if data.get("schema") != IR_SCHEMA:
            raise ValueError(f"unsupported Core-1 IR schema: {data.get('schema')!r}")
        functions = {}
        for entry in data.get("functions", []):
            fn = CoreFunction.from_dict(entry)
            functions[fn.name] = fn
        records = {}
        for entry in data.get("records", []):
            rec = RecordDecl.from_dict(entry)
            records[rec.name] = rec
        enums = {}
        for entry in data.get("enums", []):
            en = EnumDecl.from_dict(entry)
            enums[en.name] = en
        return cls(functions=functions, entry=str(data.get("entry", "main")), records=records, enums=enums)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text: str) -> "CoreModule":
        return cls.from_dict(json.loads(text))
