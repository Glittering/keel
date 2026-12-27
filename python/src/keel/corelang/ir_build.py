"""Lower validated Core-1 AST to typed Core-1 CFG IR."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Optional

from .ir import BasicBlock, CoreFunction, CoreModule, EnumDecl, FieldDecl, Inst, RecordDecl, Term, VariantDecl
from .syntax import Diagnostic
from .typecheck import INT64_MAX, INT64_MIN, _parse_annotation
from .validate import check_source
from .typerep import parse_ir_type, split_generic


class CoreCompileError(Exception):
    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = list(diagnostics)
        summary = "; ".join(f"{d.code}@{d.line}:{d.col} {d.reason}" for d in self.diagnostics)
        super().__init__(summary or "Core-1 compile error")


def _annotation_str(annotation: ast.AST, record_names: set[str], enum_names: set[str]) -> str:
    parsed = _parse_annotation(annotation, record_names, enum_names)
    if parsed is None:
        raise ValueError(f"invalid Core-1 annotation passed compile gate: {ast.dump(annotation)}")
    return parsed.ir_string()


_BINOP_NAMES = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.Div: "div",
    ast.FloorDiv: "floordiv",
    ast.Mod: "mod",
}
_CMP_NAMES = {
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.Lt: "lt",
    ast.LtE: "le",
    ast.Gt: "gt",
    ast.GtE: "ge",
}


class _FunctionBuilder:
    def __init__(self, module_builder: "_ModuleBuilder", node: ast.FunctionDef):
        self.mb = module_builder
        self.node = node
        self.name = node.name
        self.reg_types: list[str] = []
        self.blocks: dict[str, BasicBlock] = {}
        self.order: list[str] = []
        self.referenced: set[str] = set()
        self.next_block = 0
        self.cur: Optional[BasicBlock] = None
        self.var_regs: dict[str, tuple[int, str]] = {}
        self.loops: list[tuple[str, str]] = []

        self.param_names: list[str] = []
        self.params: list[int] = []
        for arg in node.args.args:
            ptype = self.mb.type_str(arg.annotation)
            reg = self._new_reg(ptype)
            self.param_names.append(arg.arg)
            self.params.append(reg)
            self.var_regs[arg.arg] = (reg, ptype)
        self.ret_type = self.mb.type_str(node.returns)

    # ---------------------------------------------------------------- regs/blocks
    def _new_reg(self, type_str: str) -> int:
        idx = len(self.reg_types)
        self.reg_types.append(type_str)
        return idx

    def _var_reg(self, name: str, type_str: str) -> int:
        existing = self.var_regs.get(name)
        if existing is not None:
            reg, etype = existing
            if etype != type_str:
                raise RuntimeError(f"IR builder variable type mismatch for {name}: {etype} vs {type_str}")
            return reg
        reg = self._new_reg(type_str)
        self.var_regs[name] = (reg, type_str)
        return reg

    def _alloc_block(self) -> str:
        bid = f"bb{self.next_block}"
        self.next_block += 1
        self.blocks[bid] = BasicBlock(bid, [], None)
        self.order.append(bid)
        return bid

    def _start(self, bid: str) -> None:
        self.cur = self.blocks[bid]
        self.cur.term = None

    def _emit(self, inst: Inst) -> None:
        if self.cur is None:
            raise RuntimeError(f"IR builder: emit {inst.op} with no active block in {self.name}")
        self.cur.insts.append(inst)

    def _term(self, term: Term) -> None:
        if self.cur is None:
            raise RuntimeError(f"IR builder: terminator {term.op} with no active block in {self.name}")
        if self.cur.term is not None:
            raise RuntimeError(f"IR builder: block {self.cur.id} already terminated in {self.name}")
        self.cur.term = term
        if term.op == "jump" and term.target is not None:
            self.referenced.add(term.target)
        elif term.op == "branch":
            self.referenced.update(term.targets)
        self.cur = None

    def _jump(self, target: str) -> None:
        self._term(Term("jump", target=target))

    def _branch(self, cond: int, true_target: str, false_target: str) -> None:
        self._term(Term("branch", args=(cond,), targets=(true_target, false_target)))

    # ------------------------------------------------------------------ lowering
    def build(self) -> CoreFunction:
        entry = self._alloc_block()
        self.referenced.add(entry)
        self._start(entry)
        env: dict[str, tuple[int, str]] = {
            name: (reg, self.reg_types[reg]) for name, reg in zip(self.param_names, self.params)
        }
        self._lower_block(self.node.body, env)
        if self.cur is not None:
            raise CoreCompileError(
                [
                    Diagnostic(
                        code="core.type.missing_return",
                        line=int(getattr(self.node, "lineno", 1)),
                        col=int(getattr(self.node, "col_offset", 0)) + 1,
                        reason=f"IR 构建时函数 {self.name!r} 存在未终止路径",
                        hint="保证每条可达路径以 return 结束",
                    )
                ]
            )
        entry_id = entry
        # Prune blocks never referenced by any terminator (except entry).
        kept: list[BasicBlock] = []
        for bid in self.order:
            block = self.blocks[bid]
            if bid != entry_id and bid not in self.referenced:
                continue
            if block.term is None:
                raise RuntimeError(f"IR builder: block {bid} missing terminator in {self.name}")
            kept.append(block)
        return CoreFunction(
            name=self.name,
            params=tuple(self.params),
            reg_types=list(self.reg_types),
            ret_type=self.ret_type,
            entry=entry_id,
            blocks=kept,
        )

    def _lower_block(self, stmts: list[ast.stmt], env: dict[str, tuple[int, str]]) -> None:
        for stmt in stmts:
            self._lower_stmt(stmt, env)

    def _lower_stmt(self, node: ast.stmt, env: dict[str, tuple[int, str]]) -> None:
        if isinstance(node, ast.Return):
            assert node.value is not None
            reg, typ = self._expr(node.value, env, expected=self.ret_type)
            self._term(Term("return", args=(reg,)))
            return
        if isinstance(node, ast.AnnAssign):
            assert isinstance(node.target, ast.Name) and node.value is not None
            declared = self.mb.type_str(node.annotation)
            reg, typ = self._expr(node.value, env, expected=declared)
            vreg = self._var_reg(node.target.id, declared)
            self._emit(Inst("copy", dst=vreg, args=(reg,)))
            env[node.target.id] = (vreg, declared)
            return
        if isinstance(node, ast.Assign):
            target = node.targets[0]
            if isinstance(target, ast.Name):
                existing = env.get(target.id)
                expected = existing[1] if existing else None
                reg, typ = self._expr(node.value, env, expected=expected)
                if existing is None:
                    vreg = self._var_reg(target.id, typ)
                    env[target.id] = (vreg, typ)
                else:
                    vreg, etype = existing
                    if typ != etype:
                        raise RuntimeError(f"IR builder: assignment type mismatch for {target.id}")
                self._emit(Inst("copy", dst=vreg, args=(reg,)))
                return
            if isinstance(target, ast.Subscript):
                base_reg, base_type = self._expr(target.value, env)
                idx_reg, _ = self._expr(target.slice, env, expected="int")
                elem_type = base_type[5:-1]
                val_reg, _ = self._expr(node.value, env, expected=elem_type)
                self._emit(Inst("setindex", args=(base_reg, idx_reg, val_reg), type=elem_type))
                return
            if isinstance(target, ast.Attribute):
                base, attrs, base_type = self._field_target_chain(target, env)
                field_type = self._field_chain_type(base_type, attrs)
                val_reg, _ = self._expr(node.value, env, expected=field_type)
                self._store_field(base, attrs, base_type, val_reg, env)
                return
            raise RuntimeError(f"IR builder: unsupported assign target {type(target).__name__}")
        if isinstance(node, ast.AugAssign):
            target = node.target
            if isinstance(target, ast.Attribute):
                base, attrs, base_type = self._field_target_chain(target, env)
                field_type = self._field_chain_type(base_type, attrs)
                old_reg = self._field_chain_load(base, attrs, base_type, env, field_type)
                rhs_reg, rhs_type = self._expr(node.value, env)
                res_reg, res_type = self._emit_binop(node.op, old_reg, field_type, rhs_reg, rhs_type)
                if res_type != field_type:
                    raise RuntimeError("IR builder: field augmented assign type changed")
                self._store_field(base, attrs, base_type, res_reg, env)
                return
            if isinstance(target, ast.Name):
                existing = env.get(target.id)
                if existing is None:
                    raise RuntimeError(f"IR builder: augmented assign to unbound {target.id}")
                vreg, vtype = existing
                rhs_reg, rhs_type = self._expr(node.value, env)
                res_reg, res_type = self._emit_binop(node.op, vreg, vtype, rhs_reg, rhs_type)
                if res_type != vtype:
                    raise RuntimeError(f"IR builder: augmented assign type changed for {target.id}")
                self._emit(Inst("copy", dst=vreg, args=(res_reg,)))
                return
            if isinstance(target, ast.Subscript):
                base_reg, base_type = self._expr(target.value, env)
                idx_reg, _ = self._expr(target.slice, env, expected="int")
                elem_type = base_type[5:-1]
                old_reg = self._new_reg(elem_type)
                self._emit(Inst("index", dst=old_reg, args=(base_reg, idx_reg), type=elem_type))
                rhs_reg, rhs_type = self._expr(node.value, env)
                res_reg, res_type = self._emit_binop(node.op, old_reg, elem_type, rhs_reg, rhs_type)
                if res_type != elem_type:
                    raise RuntimeError("IR builder: subscript augmented assign type changed")
                self._emit(Inst("setindex", args=(base_reg, idx_reg, res_reg), type=elem_type))
                return
            raise RuntimeError("IR builder: unsupported augassign target")
        if isinstance(node, ast.Expr):
            self._expr(node.value, env)
            return
        if isinstance(node, ast.Match):
            self._lower_match(node, env)
            return
        if isinstance(node, ast.If):
            self._lower_if(node, env)
            return
        if isinstance(node, ast.While):
            self._lower_while(node, env)
            return
        if isinstance(node, ast.For):
            self._lower_for(node, env)
            return
        if isinstance(node, ast.Break):
            if not self.loops:
                raise RuntimeError("IR builder: break outside loop")
            self._jump(self.loops[-1][0])
            return
        if isinstance(node, ast.Continue):
            if not self.loops:
                raise RuntimeError("IR builder: continue outside loop")
            self._jump(self.loops[-1][1])
            return
        raise RuntimeError(f"IR builder: unsupported statement {type(node).__name__}")

    # ------------------------------------------------------------- field helpers
    def _field_target_chain(
        self, target: ast.Attribute, env: dict[str, tuple[int, str]]
    ) -> tuple[int, list[str], str]:
        attrs: list[str] = []
        cur: ast.AST = target
        while isinstance(cur, ast.Attribute):
            attrs.append(cur.attr)
            cur = cur.value
        attrs.reverse()
        if not isinstance(cur, ast.Name) or cur.id not in env:
            raise RuntimeError("IR builder: field target root not bound")
        base_reg, base_type = env[cur.id]
        return base_reg, attrs, base_type

    def _record_fields(self, type_str: str) -> list[FieldDecl]:
        if not type_str.startswith("record:"):
            raise RuntimeError(f"IR builder: field access on non-record {type_str}")
        name = type_str[len("record:") :]
        return list(self.mb.records[name].fields)

    def _field_type(self, record_type: str, field: str) -> str:
        for decl in self._record_fields(record_type):
            if decl.name == field:
                return decl.type
        raise RuntimeError(f"IR builder: unknown field {field} on {record_type}")

    def _field_chain_type(self, base_type: str, attrs: list[str]) -> str:
        cur = base_type
        for attr in attrs:
            cur = self._field_type(cur, attr)
        return cur

    def _field_chain_load(
        self,
        base_reg: int,
        attrs: list[str],
        base_type: str,
        env: dict[str, tuple[int, str]],
        result_type: str,
    ) -> int:
        cur_reg = base_reg
        cur_type = base_type
        for attr in attrs:
            ftype = self._field_type(cur_type, attr)
            dst = self._new_reg(ftype)
            self._emit(Inst("field_get", dst=dst, args=(cur_reg,), type=ftype, value=attr))
            cur_reg = dst
            cur_type = ftype
        if cur_type != result_type:
            raise RuntimeError("IR builder: field chain load type mismatch")
        return cur_reg

    def _store_field(
        self,
        base_reg: int,
        attrs: list[str],
        base_type: str,
        value_reg: int,
        env: dict[str, tuple[int, str]],
    ) -> None:
        # Copy nested record values out, mutate the deepest copy, then write
        # the updated copies back up the chain (value semantics).
        regs = [base_reg]
        types = [base_type]
        cur_type = base_type
        for attr in attrs[:-1]:
            ftype = self._field_type(cur_type, attr)
            dst = self._new_reg(ftype)
            self._emit(Inst("field_get", dst=dst, args=(regs[-1],), type=ftype, value=attr))
            regs.append(dst)
            types.append(ftype)
            cur_type = ftype
        self._emit(Inst("field_set", args=(regs[-1], value_reg), type=types[-1], value=attrs[-1]))
        for idx in range(len(attrs) - 2, -1, -1):
            self._emit(Inst("field_set", args=(regs[idx], regs[idx + 1]), type=types[idx], value=attrs[idx]))

    # ------------------------------------------------------------- match lowering
    def _variants_for_type(self, type_str: str) -> list[tuple[str, list[str]]]:
        head, parts = split_generic(type_str)
        if type_str.startswith("enum:"):
            ename = type_str[len("enum:") :]
            return [(v.name, [f.type for f in v.fields]) for v in self.mb.enums[ename].variants]
        if head == "Result" and len(parts) == 2:
            return [("Ok", [parts[0]]), ("Err", [parts[1]])]
        if head == "Option" and len(parts) == 1:
            return [("Some", [parts[0]]), ("Nothing", [])]
        raise RuntimeError(f"IR builder: match on non-variant type {type_str}")

    def _lower_match(self, node: ast.Match, env: dict[str, tuple[int, str]]) -> None:
        assert isinstance(node.subject, ast.Name)
        subj_reg, subj_type = env[node.subject.id]
        variants = self._variants_for_type(subj_type)
        tag_by_name = {name: idx for idx, (name, _fields) in enumerate(variants)}
        fields_by_name = {name: fields for name, fields in variants}
        if not node.cases:
            raise CoreCompileError(
                [
                    Diagnostic(
                        code="core.type.match_exhaustive",
                        line=int(getattr(node, "lineno", 1)),
                        col=int(getattr(node, "col_offset", 0)) + 1,
                        reason="match 没有任何分支，无法覆盖全部变体。",
                        hint="为每个 enum/Result/Option 变体添加一个 case。",
                    )
                ]
            )

        tag_reg = self._new_reg("int")
        self._emit(Inst("variant_tag", dst=tag_reg, args=(subj_reg,), type="int"))
        fail_id = self._alloc_block()
        after_id = self._alloc_block()
        cmp_ids = [self._alloc_block() for _ in node.cases]
        case_ids = [self._alloc_block() for _ in node.cases]
        self._jump(cmp_ids[0])

        # Each case gets its own comparison block; the last misses to fail_id.
        case_names: list[str] = []
        for idx, case in enumerate(node.cases):
            pat = case.pattern
            assert isinstance(pat, ast.MatchClass)
            if isinstance(pat.cls, ast.Attribute):
                vname = pat.cls.attr
            else:
                assert isinstance(pat.cls, ast.Name)
                vname = pat.cls.id
            case_names.append(vname)
            tag_val = tag_by_name[vname]
            self._start(cmp_ids[idx])
            is_case = self._new_reg("bool")
            self._emit(
                Inst("cmp", dst=is_case, args=(tag_reg, self._const_int(tag_val)), type="bool", value="eq")
            )
            false_target = cmp_ids[idx + 1] if idx + 1 < len(node.cases) else fail_id
            self._branch(is_case, case_ids[idx], false_target)

        self._start(fail_id)
        self._term(Term("fail", target="core.runtime.invalid_tag"))

        falling: list[tuple[str, dict[str, tuple[int, str]]]] = []
        for idx, case in enumerate(node.cases):
            pat = case.pattern
            assert isinstance(pat, ast.MatchClass)
            vname = case_names[idx]
            case_env = dict(env)
            self._start(case_ids[idx])
            fields = fields_by_name[vname]
            for field_idx, (sub, ftype) in enumerate(zip(pat.patterns, fields)):
                assert isinstance(sub, ast.MatchAs)
                if sub.name is None:
                    continue
                dst = self._new_reg(ftype)
                self._emit(Inst("variant_get", dst=dst, args=(subj_reg,), type=ftype, value=f"{vname}:{field_idx}"))
                # Bind payload by value through a fresh variable register.
                vreg = self._var_reg(sub.name, ftype)
                self._emit(Inst("copy", dst=vreg, args=(dst,)))
                case_env[sub.name] = (vreg, ftype)
            self._lower_block(case.body, case_env)
            if self.cur is not None:
                case_tail = self.cur.id
                self._jump(after_id)
                falling.append((case_tail, case_env))

        if after_id not in self.referenced:
            return
        if not falling:
            # All cases terminated; after block unreachable (pruned).
            env.clear()
            return
        merged: dict[str, tuple[int, str]] = {}
        differing: list[str] = []
        for name in set.intersection(*(set(e) for _e in falling for e in [_e[1]])):
            first = falling[0][1][name]
            if all(env_i[name] == first for _tail, env_i in falling[1:]):
                merged[name] = first
            else:
                join_reg = self._new_reg(first[1])
                merged[name] = (join_reg, first[1])
                differing.append(name)
        if differing:
            # Route each falling case through an edge block that copies the
            # branch's differing variables into the shared join registers.
            for tail_id, case_env in falling:
                edge_id = self._alloc_block()
                self.blocks[tail_id].term = Term("jump", target=edge_id)
                self.referenced.add(edge_id)
                self._start(edge_id)
                for name in differing:
                    src_reg, _typ = case_env[name]
                    dst_reg, _typ2 = merged[name]
                    self._emit(Inst("copy", dst=dst_reg, args=(src_reg,), type=_typ2))
                self._jump(after_id)
        env.clear()
        env.update(merged)
        self._start(after_id)

    def _const_int(self, value: int) -> int:
        reg = self._new_reg("int")
        self._emit(Inst("const", dst=reg, type="int", value=value))
        return reg

    def _lower_if(self, node: ast.If, env: dict[str, tuple[int, str]]) -> None:
        cond_reg, _ = self._expr(node.test, env, expected="bool")
        then_id = self._alloc_block()
        else_id = self._alloc_block()
        after_id = self._alloc_block()
        self._branch(cond_reg, then_id, else_id)
        then_env = dict(env)
        self._start(then_id)
        self._lower_block(node.body, then_env)
        then_falls = self.cur is not None
        if then_falls:
            self._jump(after_id)
        else_env = dict(env)
        self._start(else_id)
        self._lower_block(node.orelse, else_env)
        else_falls = self.cur is not None
        if else_falls:
            self._jump(after_id)
        if after_id not in self.referenced:
            # Both branches terminated (return/break/continue); no reachable
            # continuation can exist in checked Core-1.
            return
        if then_falls and else_falls:
            merged = {k: then_env[k] for k in then_env.keys() & else_env.keys()}
        elif then_falls:
            merged = then_env
        else:
            merged = else_env
        env.clear()
        env.update(merged)
        self._start(after_id)

    def _lower_while(self, node: ast.While, env: dict[str, tuple[int, str]]) -> None:
        entry_env = dict(env)
        cond_id = self._alloc_block()
        body_id = self._alloc_block()
        exit_id = self._alloc_block()
        self._jump(cond_id)
        self._start(cond_id)
        cond_reg, _ = self._expr(node.test, env, expected="bool")
        self._branch(cond_reg, body_id, exit_id)
        body_env = dict(env)
        self._start(body_id)
        self.loops.append((exit_id, cond_id))
        self._lower_block(node.body, body_env)
        self.loops.pop()
        if self.cur is not None:
            self._jump(cond_id)
        env.clear()
        env.update(entry_env)
        self._start(exit_id)

    def _lower_for(self, node: ast.For, env: dict[str, tuple[int, str]]) -> None:
        assert isinstance(node.target, ast.Name)
        assert isinstance(node.iter, ast.Call)
        entry_env = dict(env)
        args = node.iter.args
        arg_regs: list[int] = []
        for arg in args:
            reg, _ = self._expr(arg, env, expected="int")
            arg_regs.append(reg)
        if len(arg_regs) == 1:
            start_reg = self._new_reg("int")
            self._emit(Inst("const", dst=start_reg, type="int", value=0))
            stop_reg = arg_regs[0]
            step_reg = self._new_reg("int")
            self._emit(Inst("const", dst=step_reg, type="int", value=1))
        elif len(arg_regs) == 2:
            start_reg, stop_reg = arg_regs
            step_reg = self._new_reg("int")
            self._emit(Inst("const", dst=step_reg, type="int", value=1))
        else:
            start_reg, stop_reg, step_reg = arg_regs

        self._emit(Inst("range_check", args=(step_reg,), type="void"))
        zero_reg = self._new_reg("int")
        self._emit(Inst("const", dst=zero_reg, type="int", value=0))
        step_pos = self._new_reg("bool")
        self._emit(Inst("cmp", dst=step_pos, args=(step_reg, zero_reg), type="bool", value="gt"))

        loop_reg = self._var_reg(node.target.id, "int")
        self._emit(Inst("copy", dst=loop_reg, args=(start_reg,)))

        cond_id = self._alloc_block()
        pos_id = self._alloc_block()
        neg_id = self._alloc_block()
        body_id = self._alloc_block()
        step_id = self._alloc_block()
        exit_id = self._alloc_block()
        self._jump(cond_id)

        self._start(cond_id)
        self._branch(step_pos, pos_id, neg_id)
        self._start(pos_id)
        cond_pos = self._new_reg("bool")
        self._emit(Inst("cmp", dst=cond_pos, args=(loop_reg, stop_reg), type="bool", value="lt"))
        self._branch(cond_pos, body_id, exit_id)
        self._start(neg_id)
        cond_neg = self._new_reg("bool")
        self._emit(Inst("cmp", dst=cond_neg, args=(loop_reg, stop_reg), type="bool", value="gt"))
        self._branch(cond_neg, body_id, exit_id)

        body_env = dict(env)
        body_env[node.target.id] = (loop_reg, "int")
        self._start(body_id)
        self.loops.append((exit_id, step_id))
        self._lower_block(node.body, body_env)
        self.loops.pop()
        if self.cur is not None:
            self._jump(step_id)

        self._start(step_id)
        next_reg = self._new_reg("int")
        self._emit(Inst("binop", dst=next_reg, args=(loop_reg, step_reg), type="int", value="add"))
        self._emit(Inst("copy", dst=loop_reg, args=(next_reg,)))
        self._jump(cond_id)

        env.clear()
        env.update(entry_env)
        self._start(exit_id)

    # -------------------------------------------------------------- expressions
    def _emit_binop(
        self,
        op_node: ast.operator,
        left_reg: int,
        left_type: str,
        right_reg: int,
        right_type: str,
    ) -> tuple[int, str]:
        op = _BINOP_NAMES[type(op_node)]
        if op == "div":
            result_type = "float"
            if left_type == "int" and right_type == "int":
                # Keep int operands so the interpreter can match Python's exact
                # int/int true-division rounding.
                pass
            elif left_type == "int" and right_type == "float":
                left_reg = self._cast(left_reg, "float")
            elif left_type == "float" and right_type == "int":
                right_reg = self._cast(right_reg, "float")
        else:
            if left_type == "int" and right_type == "int":
                result_type = "int"
            elif left_type in ("int", "float") and right_type in ("int", "float"):
                result_type = "float"
                if left_type == "int":
                    left_reg = self._cast(left_reg, "float")
                if right_type == "int":
                    right_reg = self._cast(right_reg, "float")
            else:
                raise RuntimeError(f"IR builder: non-numeric binop types {left_type}, {right_type}")
        dst = self._new_reg(result_type)
        self._emit(Inst("binop", dst=dst, args=(left_reg, right_reg), type=result_type, value=op))
        return dst, result_type

    def _cast(self, reg: int, target_type: str) -> int:
        dst = self._new_reg(target_type)
        self._emit(Inst("cast", dst=dst, args=(reg,), type=target_type))
        return dst

    def _expr(
        self,
        node: ast.AST,
        env: dict[str, tuple[int, str]],
        expected: Optional[str] = None,
    ) -> tuple[int, str]:
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, bool):
                typ, val = "bool", bool(v)
            elif isinstance(v, int):
                if v < INT64_MIN or v > INT64_MAX:
                    raise RuntimeError(f"IR builder: out-of-range int literal {v}")
                typ, val = "int", int(v)
            elif isinstance(v, float):
                typ, val = "float", float(v)
            else:
                raise RuntimeError(f"IR builder: unsupported const {type(v).__name__}")
            dst = self._new_reg(typ)
            self._emit(Inst("const", dst=dst, type=typ, value=val))
            return dst, typ
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise RuntimeError(f"IR builder: unbound name {node.id}")
            return env[node.id]
        if isinstance(node, ast.UnaryOp):
            if (
                isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) is int
                and node.operand.value == (1 << 63)
            ):
                dst = self._new_reg("int")
                self._emit(Inst("const", dst=dst, type="int", value=INT64_MIN))
                return dst, "int"
            operand, typ = self._expr(node.operand, env)
            if isinstance(node.op, ast.Not):
                dst = self._new_reg("bool")
                self._emit(Inst("unop", dst=dst, args=(operand,), type="bool", value="not"))
                return dst, "bool"
            name = "neg" if isinstance(node.op, ast.USub) else "pos"
            dst = self._new_reg(typ)
            self._emit(Inst("unop", dst=dst, args=(operand,), type=typ, value=name))
            return dst, typ
        if isinstance(node, ast.BinOp):
            lreg, ltype = self._expr(node.left, env)
            rreg, rtype = self._expr(node.right, env)
            return self._emit_binop(node.op, lreg, ltype, rreg, rtype)
        if isinstance(node, ast.BoolOp):
            result = self._new_reg("bool")
            first_reg, _ = self._expr(node.values[0], env, expected="bool")
            self._emit(Inst("copy", dst=result, args=(first_reg,)))
            end_id = self._alloc_block()
            is_and = isinstance(node.op, ast.And)
            for value in node.values[1:]:
                eval_id = self._alloc_block()
                if is_and:
                    self._branch(result, eval_id, end_id)
                else:
                    self._branch(result, end_id, eval_id)
                self._start(eval_id)
                vreg, _ = self._expr(value, env, expected="bool")
                self._emit(Inst("copy", dst=result, args=(vreg,)))
            self._jump(end_id)
            self._start(end_id)
            return result, "bool"
        if isinstance(node, ast.Compare):
            result = self._new_reg("bool")
            left_reg, _ = self._expr(node.left, env)
            end_id = self._alloc_block() if len(node.ops) > 1 else None
            for idx, (op, comp) in enumerate(zip(node.ops, node.comparators)):
                right_reg, _ = self._expr(comp, env)
                cmp_reg = self._new_reg("bool")
                self._emit(
                    Inst(
                        "cmp",
                        dst=cmp_reg,
                        args=(left_reg, right_reg),
                        type="bool",
                        value=_CMP_NAMES[type(op)],
                    )
                )
                self._emit(Inst("copy", dst=result, args=(cmp_reg,)))
                left_reg = right_reg
                if idx < len(node.ops) - 1:
                    assert end_id is not None
                    next_id = self._alloc_block()
                    self._branch(result, next_id, end_id)
                    self._start(next_id)
            if end_id is not None:
                self._jump(end_id)
                self._start(end_id)
            return result, "bool"
        if isinstance(node, ast.IfExp):
            test_reg, _ = self._expr(node.test, env, expected="bool")
            body_id = self._alloc_block()
            else_id = self._alloc_block()
            end_id = self._alloc_block()
            self._branch(test_reg, body_id, else_id)
            self._start(body_id)
            body_reg, body_type = self._expr(node.body, env, expected=expected)
            result = self._new_reg(body_type)
            self._emit(Inst("copy", dst=result, args=(body_reg,)))
            self._jump(end_id)
            self._start(else_id)
            else_reg, _ = self._expr(node.orelse, env, expected=expected)
            self._emit(Inst("copy", dst=result, args=(else_reg,)))
            self._jump(end_id)
            self._start(end_id)
            return result, body_type
        if isinstance(node, ast.Call):
            return self._lower_call(node, env, expected=expected)
        if isinstance(node, ast.Attribute):
            base_reg, base_type = self._expr(node.value, env)
            if not base_type.startswith("record:"):
                raise RuntimeError(f"IR builder: attribute access on non-record {base_type}")
            ftype = self._field_type(base_type, node.attr)
            dst = self._new_reg(ftype)
            self._emit(Inst("field_get", dst=dst, args=(base_reg,), type=ftype, value=node.attr))
            return dst, ftype
        if isinstance(node, ast.Subscript):
            base_reg, base_type = self._expr(node.value, env)
            idx_reg, _ = self._expr(node.slice, env, expected="int")
            if not base_type.startswith("list["):
                raise RuntimeError(f"IR builder: subscript on non-list {base_type}")
            elem_type = base_type[5:-1]
            dst = self._new_reg(elem_type)
            self._emit(Inst("index", dst=dst, args=(base_reg, idx_reg), type=elem_type))
            return dst, elem_type
        if isinstance(node, ast.List):
            if not node.elts:
                if expected is None or not expected.startswith("list["):
                    raise RuntimeError("IR builder: empty list literal without expected list type")
                dst = self._new_reg(expected)
                self._emit(Inst("list", dst=dst, args=(), type=expected))
                return dst, expected
            elem_regs: list[int] = []
            elem_type: Optional[str] = None
            for elt in node.elts:
                er, et = self._expr(elt, env, expected=elem_type)
                if elem_type is None:
                    elem_type = et
                elem_regs.append(er)
            assert elem_type is not None
            ltype = f"list[{elem_type}]"
            dst = self._new_reg(ltype)
            self._emit(Inst("list", dst=dst, args=tuple(elem_regs), type=ltype))
            return dst, ltype
        raise RuntimeError(f"IR builder: unsupported expression {type(node).__name__}")

    def _lower_call(
        self,
        node: ast.Call,
        env: dict[str, tuple[int, str]],
        expected: Optional[str] = None,
    ) -> tuple[int, str]:
        func = node.func
        # Enum variant constructor: Shape.Circle(...)
        if isinstance(func, ast.Attribute):
            if not isinstance(func.value, ast.Name) or func.value.id not in self.mb.enums:
                raise RuntimeError("IR builder: unsupported attribute call")
            ename = func.value.id
            enum_decl = self.mb.enums[ename]
            variant = None
            for v in enum_decl.variants:
                if v.name == func.attr:
                    variant = v
                    break
            if variant is None:
                raise RuntimeError(f"IR builder: unknown enum variant {ename}.{func.attr}")
            arg_regs: list[int] = []
            for arg, field in zip(node.args, variant.fields):
                reg, _ = self._expr(arg, env, expected=field.type)
                arg_regs.append(reg)
            etype = f"enum:{ename}"
            dst = self._new_reg(etype)
            self._emit(Inst("variant_new", dst=dst, args=tuple(arg_regs), type=etype, value=variant.name))
            return dst, etype
        if not isinstance(func, ast.Name):
            raise RuntimeError("IR builder: unsupported call target")
        name = func.id
        if name in self.mb.records:
            decl = self.mb.records[name]
            arg_regs = []
            for arg, field in zip(node.args, decl.fields):
                reg, _ = self._expr(arg, env, expected=field.type)
                arg_regs.append(reg)
            rtype = f"record:{name}"
            dst = self._new_reg(rtype)
            self._emit(Inst("record_new", dst=dst, args=tuple(arg_regs), type=rtype, value=name))
            return dst, rtype
        if name in ("Ok", "Err", "Some", "Nothing"):
            if expected is None:
                raise RuntimeError(f"IR builder: {name} without expected type")
            vtype = parse_ir_type(expected)
            if name in ("Ok", "Err"):
                if vtype.kind != "result":
                    raise RuntimeError(f"IR builder: {name} expected Result type, got {expected}")
                payload_type = vtype.args[0] if name == "Ok" else vtype.args[1]
            else:
                if vtype.kind != "option":
                    raise RuntimeError(f"IR builder: {name} expected Option type, got {expected}")
                payload_type = vtype.args[0] if name == "Some" else None
            arg_regs = []
            if payload_type is not None:
                reg, _ = self._expr(node.args[0], env, expected=payload_type.ir_string())
                arg_regs.append(reg)
            dst = self._new_reg(expected)
            self._emit(Inst("variant_new", dst=dst, args=tuple(arg_regs), type=expected, value=name))
            return dst, expected
        if name == "len":
            arg_reg, _ = self._expr(node.args[0], env)
            dst = self._new_reg("int")
            self._emit(Inst("len", dst=dst, args=(arg_reg,), type="int"))
            return dst, "int"
        if name in ("int", "float", "bool"):
            arg_reg, _ = self._expr(node.args[0], env)
            dst = self._new_reg(name)
            self._emit(Inst("cast", dst=dst, args=(arg_reg,), type=name))
            return dst, name
        if name == "abs":
            arg_reg, arg_type = self._expr(node.args[0], env)
            dst = self._new_reg(arg_type)
            self._emit(Inst("abs", dst=dst, args=(arg_reg,), type=arg_type))
            return dst, arg_type
        if name == "print":
            arg_reg, _ = self._expr(node.args[0], env)
            self._emit(Inst("print", args=(arg_reg,), type="void"))
            return -1, "void"
        if name in ("print_int", "print_float", "print_bool"):
            arg_reg, _ = self._expr(node.args[0], env)
            self._emit(Inst("extern", args=(arg_reg,), type="void", value=name))
            return -1, "void"
        if name in ("input_int", "input_float"):
            typ = "int" if name == "input_int" else "float"
            dst = self._new_reg(typ)
            self._emit(Inst("extern", dst=dst, args=(), type=typ, value=name))
            return dst, typ
        if name in ("input_int_array", "input_float_array"):
            arg_reg, _ = self._expr(node.args[0], env)
            typ = "list[int]" if name == "input_int_array" else "list[float]"
            dst = self._new_reg(typ)
            self._emit(Inst("extern", dst=dst, args=(arg_reg,), type=typ, value=name))
            return dst, typ
        if name in ("print_int_array", "print_float_array"):
            arg_reg, _ = self._expr(node.args[0], env)
            self._emit(Inst("extern", args=(arg_reg,), type="void", value=name))
            return -1, "void"
        if name == "range":
            raise RuntimeError("IR builder: range used outside for-loop")
        sig = self.mb.signatures[name]
        param_types, ret_type = sig
        arg_regs: list[int] = []
        for arg, ptype in zip(node.args, param_types):
            reg, _ = self._expr(arg, env, expected=ptype)
            arg_regs.append(reg)
        dst = self._new_reg(ret_type)
        self._emit(Inst("call", dst=dst, args=tuple(arg_regs), type=ret_type, value=name))
        return dst, ret_type


class _ModuleBuilder:
    def __init__(self, module: ast.Module):
        self.module = module
        self.record_names: set[str] = set()
        self.enum_names: set[str] = set()
        class_nodes: dict[str, ast.ClassDef] = {}
        for stmt in module.body:
            if isinstance(stmt, ast.ClassDef):
                class_nodes[stmt.name] = stmt
                if any(isinstance(x, ast.ClassDef) for x in stmt.body):
                    self.enum_names.add(stmt.name)
                else:
                    self.record_names.add(stmt.name)
        self.records: dict[str, RecordDecl] = {}
        self.enums: dict[str, EnumDecl] = {}
        for name, node in class_nodes.items():
            if name in self.record_names:
                fields: list[FieldDecl] = []
                for body_stmt in node.body:
                    assert isinstance(body_stmt, ast.AnnAssign) and isinstance(body_stmt.target, ast.Name)
                    fields.append(
                        FieldDecl(
                            body_stmt.target.id,
                            _annotation_str(body_stmt.annotation, self.record_names, self.enum_names),
                        )
                    )
                self.records[name] = RecordDecl(name, tuple(fields))
        for name, node in class_nodes.items():
            if name in self.enum_names:
                variants: list[VariantDecl] = []
                for vnode in node.body:
                    assert isinstance(vnode, ast.ClassDef)
                    fields = []
                    for body_stmt in vnode.body:
                        if isinstance(body_stmt, ast.Pass):
                            continue
                        assert isinstance(body_stmt, ast.AnnAssign) and isinstance(body_stmt.target, ast.Name)
                        fields.append(
                            FieldDecl(
                                body_stmt.target.id,
                                _annotation_str(body_stmt.annotation, self.record_names, self.enum_names),
                            )
                        )
                    variants.append(VariantDecl(vnode.name, tuple(fields)))
                self.enums[name] = EnumDecl(name, tuple(variants))
        self.signatures: dict[str, tuple[tuple[str, ...], str]] = {}
        for stmt in module.body:
            if isinstance(stmt, ast.FunctionDef):
                params = tuple(self.type_str(a.annotation) for a in stmt.args.args)
                ret = self.type_str(stmt.returns)
                self.signatures[stmt.name] = (params, ret)

    def type_str(self, annotation: Optional[ast.AST]) -> str:
        if annotation is None:
            raise ValueError("missing Core-1 annotation passed compile gate")
        return _annotation_str(annotation, self.record_names, self.enum_names)

    def build(self) -> CoreModule:
        functions: dict[str, CoreFunction] = {}
        for stmt in self.module.body:
            if isinstance(stmt, ast.FunctionDef):
                functions[stmt.name] = _FunctionBuilder(self, stmt).build()
        return CoreModule(
            functions=functions,
            entry="main",
            records=dict(self.records),
            enums=dict(self.enums),
        )

def build_ir(source: str, filename: str = "<string>") -> CoreModule:
    """Validate Core-1 source and lower it to typed CFG IR."""

    diagnostics = check_source(source, filename)
    if diagnostics:
        raise CoreCompileError(diagnostics)
    module = ast.parse(source, filename=filename)
    return _ModuleBuilder(module).build()
