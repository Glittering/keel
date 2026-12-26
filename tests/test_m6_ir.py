"""M6-S2 tests: bytecode CFG -> typed IR (`keel.m6.ir.v1`)."""

from __future__ import annotations

import dis
import unittest

from keel.bytecode_ir import NotCompilable, build_ir
from keel.bytecode_trace import trace_function


def sum_sq(xs):
    total = 0.0
    for x in xs:
        total += x * x
    return total


def count_pos(xs):
    n = 0
    for x in xs:
        if x > 0:
            n += 1
    return n


def while_count(n):
    i = 0
    s = 0.0
    while i < n:
        s += 1.5
        i += 1
    return s


def with_len(xs):
    return len(xs)


def with_method(text):
    return text.upper()


def with_dict(xs):
    d = {}
    for x in xs:
        d[x] = x
        if x < 0:
            del d[x]
    return len(d)


def has_negative(xs):
    for x in xs:
        if x < 0:
            return True
    return False


def wobble(xs):
    s = 0
    for x in xs:
        s = s + x
    return s


def _ir(fn, *args, **kwargs):
    trace = trace_function(fn, args, kwargs or None)
    return build_ir(fn, trace=trace)


def _blocks_by_label(ir):
    return {block["label"]: block for block in ir["blocks"]}


def _all_instrs(ir):
    for block in ir["blocks"]:
        for instr in block["instrs"]:
            yield instr


class IRTests(unittest.TestCase):
    def test_sum_sq_ir(self):
        ir = _ir(sum_sq, [1.0, 2.0, 3.0])
        self.assertEqual(ir["schema"], "keel.m6.ir.v1")
        self.assertEqual(ir["function"], "sum_sq")
        self.assertEqual(ir["arg_names"], ["xs"])
        self.assertEqual(ir["vars"]["xs"], "list")
        self.assertEqual(ir["vars"]["total"], "float")
        self.assertEqual(ir["vars"]["x"], "float")

        blocks = _blocks_by_label(ir)
        self.assertIn(ir["entry"], blocks)
        self.assertEqual(ir["entry"], "b0")

        # entry block initializes total and builds the iterator
        entry_ops = [i["op"] for i in blocks["b0"]["instrs"]]
        self.assertIn("move", entry_ops)
        self.assertIn("iter_init", entry_ops)
        iter_init = [i for i in blocks["b0"]["instrs"] if i["op"] == "iter_init"][0]
        self.assertEqual(iter_init["src"], "xs")
        self.assertEqual(iter_init["elem"], "float")
        self.assertEqual(blocks["b0"]["term"]["op"], "jump")

        # loop header block: FOR_ITER -> iter_next terminator
        ins_by_op = {}
        for ins in dis.get_instructions(sum_sq):
            ins_by_op.setdefault(ins.opname, ins.offset)
        for_iter = ins_by_op["FOR_ITER"]
        store_x = None
        for ins in dis.get_instructions(sum_sq):
            if ins.opname == "STORE_FAST" and ins.argval == "x":
                store_x = ins.offset
                break
        self.assertIsNotNone(store_x)
        end_for = ins_by_op["END_FOR"]
        header = blocks[f"b{for_iter}"]
        self.assertEqual(header["term"]["op"], "iter_next")
        self.assertEqual(header["term"]["iter"], iter_init["dst"])
        self.assertEqual(header["term"]["if_done"], f"b{end_for}")
        self.assertEqual(header["term"]["continue"], f"b{store_x}")

        # loop body: float mul then float add, moves back into total
        body = blocks[f"b{store_x}"]
        binops = [i for i in body["instrs"] if i["op"] == "binop"]
        self.assertEqual([b["kind"] for b in binops], ["mul", "add"])
        self.assertTrue(all(b["type"] == "float" for b in binops))
        moves = [i for i in body["instrs"] if i["op"] == "move"]
        self.assertTrue(any(m["dst"] == "total" for m in moves))
        self.assertEqual(body["term"]["op"], "jump")
        self.assertEqual(body["term"]["target"], f"b{for_iter}")

        # return block returns total
        ret_blocks = [b for b in ir["blocks"] if b["term"]["op"] == "return"]
        self.assertEqual(len(ret_blocks), 1)
        self.assertEqual(ret_blocks[0]["term"]["value"], "total")
        self.assertEqual(ret_blocks[0]["label"], f"b{end_for}")
        self.assertEqual(ret_blocks[0]["term"]["type"], "float")

    def test_count_pos_branch_cfg(self):
        ir = _ir(count_pos, [1, -2, 3])
        blocks = _blocks_by_label(ir)
        branches = [
            (label, block["term"])
            for label, block in blocks.items()
            if block["term"]["op"] == "branch"
        ]
        self.assertEqual(len(branches), 1)
        label, term = branches[0]
        self.assertIn("cond", term)
        self.assertIn(term["if_true"], blocks)
        self.assertIn(term["if_false"], blocks)
        # both arms jump back to the loop header, and a numeric compare feeds the branch
        self.assertTrue(any(i["op"] == "cmp" for i in _all_instrs(ir)))
        jumps = [b for b in ir["blocks"] if b["term"]["op"] == "jump"]
        self.assertTrue(any(b["term"]["target"] == "b10" for b in jumps))
        self.assertEqual(len([b for b in ir["blocks"] if b["term"]["op"] == "return"]), 1)
        self.assertEqual(ir["vars"]["n"], "int")
        self.assertEqual(ir["vars"]["x"], "int")

    def test_while_loop_ir(self):
        ir = _ir(while_count, 4)
        blocks = _blocks_by_label(ir)
        branch_blocks = [b for b in blocks.values() if b["term"]["op"] == "branch"]
        self.assertGreaterEqual(len(branch_blocks), 1)
        back_edges = [
            b
            for b in blocks.values()
            if b["term"]["op"] == "jump"
            and b["term"]["target"] in blocks
            and int(b["term"]["target"][1:]) < b["offset"]
        ]
        self.assertGreaterEqual(len(back_edges), 1)
        header_targets = {b["term"]["target"] for b in back_edges}
        self.assertTrue(header_targets)
        self.assertTrue(all(target in blocks for target in header_targets))
        self.assertEqual(ir["vars"]["i"], "int")
        self.assertEqual(ir["vars"]["s"], "float")
        self.assertEqual(ir["vars"]["n"], "int")

    def test_len_call_is_supported_in_s5(self):
        trace = trace_function(with_len, ([1, 2],))
        ir = build_ir(with_len, trace=trace)
        ops = [ins["op"] for block in ir["blocks"] for ins in block["instrs"]]
        self.assertIn("len", ops)
        self.assertEqual(ir["blocks"][0]["term"]["type"], "int")

    def test_string_method_is_rejected(self):
        trace = trace_function(with_method, ("abc",))
        with self.assertRaises(NotCompilable) as ctx:
            build_ir(with_method, trace=trace)
        self.assertIn("LOAD_ATTR", str(ctx.exception))

    def test_dict_ops_are_rejected(self):
        # S4b supports BUILD_MAP/CONTAINS_OP/STORE_SUBSCR in the object IR;
        # DELETE_SUBSCR (and dict len) remain explicit non-compilable ops.
        trace = trace_function(with_dict, ([1, -2],))
        with self.assertRaises(NotCompilable) as ctx:
            build_ir(with_dict, trace=trace)
        text = str(ctx.exception)
        self.assertIn("DELETE_SUBSCR", text, text)

    def test_early_return_const_terminator(self):
        ir = _ir(has_negative, [1.0, -2.0])
        returns = [b["term"] for b in ir["blocks"] if b["term"]["op"] == "return"]
        self.assertEqual(len(returns), 2)
        by_type = {(r["type"], r["value"]["const"] if isinstance(r["value"], dict) else None) for r in returns}
        self.assertIn(("bool", True), by_type)
        self.assertIn(("bool", False), by_type)

    def test_unstable_local_type_is_rejected(self):
        trace = trace_function(wobble, ([1, 2.5],))
        self.assertEqual(sorted(trace["locals_types"]["s"]), ["float", "int"])
        with self.assertRaises(NotCompilable) as ctx:
            build_ir(wobble, trace=trace)
        self.assertIn("unstable", str(ctx.exception))

    def test_ir_is_deterministic(self):
        first = _ir(sum_sq, [1.0, 2.0])
        second = _ir(sum_sq, [3.0])
        self.assertEqual(first, second)

    def test_ir_block_terminators_are_valid(self):
        ir = _ir(sum_sq, [1.0, 2.0])
        labels = {b["label"] for b in ir["blocks"]}
        for block in ir["blocks"]:
            term = block["term"]
            self.assertIn(term["op"], ("jump", "branch", "iter_next", "return"))
            for key in ("target", "if_true", "if_false", "if_done"):
                if key in term:
                    self.assertIn(term[key], labels)


if __name__ == "__main__":
    unittest.main()