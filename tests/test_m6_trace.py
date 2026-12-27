"""M6-S1 tests: bytecode trace & type feedback (`keel.m6.trace.v1`)."""

from __future__ import annotations

import dis
import sys
import unittest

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


def with_lambda(x):
    f = lambda y: y + 1
    return f(x)


def helper(v):
    return v * 2


def outer(xs):
    s = 0.0
    for x in xs:
        s += helper(x)
    return s


def boom(xs):
    total = 0.0
    for x in xs:
        if x < 0:
            raise ValueError("neg")
        total += x
    return total


def variant_a(xs):
    total = 0.0
    for x in xs:
        total += x * 2
    return total


def variant_b(xs):
    total = 0.0
    for x in xs:
        total += x * 3
    return total


_LOAD_OPS = ("LOAD_FAST", "LOAD_FAST_CHECK", "LOAD_FAST_BORROW")
_PAIR_OPS = ("LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW")


def _offset_of(fn, opname, argval=None):
    for ins in dis.get_instructions(fn):
        if ins.opname == opname and (argval is None or ins.argval == argval):
            return ins.offset
    raise AssertionError(f"opcode {opname} ({argval!r}) not found in {fn.__name__}")


def _offset_of_load(fn, argval):
    for ins in dis.get_instructions(fn):
        if ins.opname in _LOAD_OPS and ins.argval == argval:
            return ins.offset, ins.opname
    raise AssertionError(f"load of {argval!r} not found in {fn.__name__}")


def _backedge_of(fn):
    offsets = {ins.offset for ins in dis.get_instructions(fn)}
    best = None
    for ins in dis.get_instructions(fn):
        if ins.opname in ("JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT") and isinstance(
            ins.argval, int
        ):
            if ins.argval < ins.offset and ins.argval in offsets:
                candidate = (ins.argval, ins.offset)
                if best is None or (candidate[1] - candidate[0]) < (best[1] - best[0]):
                    best = candidate
    if best is None:
        raise AssertionError(f"no backward jump in {fn.__name__}")
    return best


class TraceTests(unittest.TestCase):
    def test_for_loop_region_and_type_feedback(self):
        trace = trace_function(sum_sq, ([1.0, 2.0, 3.0],))
        self.assertEqual(trace["schema"], "keel.m6.trace.v1")
        self.assertEqual(trace["function"], "sum_sq")
        self.assertEqual(trace["arg_names"], ["xs"])
        self.assertEqual(trace["arg_types"], ["list"])
        self.assertFalse(trace["truncated"])
        self.assertEqual(trace["unsupported_ops"], [])

        header = _offset_of(sum_sq, "FOR_ITER")
        jump_target, backedge = _backedge_of(sum_sq)
        self.assertEqual(jump_target, header)
        loop = trace["loop"]
        self.assertIsNotNone(loop)
        self.assertEqual(loop["header"], header)
        self.assertEqual(loop["backedge"], backedge)
        self.assertEqual(loop["iterations"], 3)
        body = loop["body_offsets"]
        self.assertEqual(body, sorted(body))
        self.assertIn(header, body)
        self.assertIn(backedge, body)
        self.assertIn(_offset_of(sum_sq, "STORE_FAST", "x"), body)
        self.assertIn("FOR_ITER", loop["ops"])
        self.assertIn("JUMP_BACKWARD", loop["ops"])
        self.assertEqual(loop["body_offsets"], sorted(set(body)))

        x_load, x_op = _offset_of_load(sum_sq, "x")
        self.assertIn(str(x_load), trace["type_feedback"])
        self.assertEqual(trace["type_feedback"][str(x_load)]["op"], x_op)
        self.assertEqual(trace["type_feedback"][str(x_load)]["types"], ["float"])
        self.assertEqual(trace["locals_types"].get("x"), ["float"])
        # combined LOAD_FAST_LOAD_FAST site records both operand types
        pair = None
        for ins in dis.get_instructions(sum_sq):
            if ins.opname in _PAIR_OPS:
                pair = ins.offset
                break
        if pair is not None:
            self.assertEqual(
                trace["type_feedback"][str(pair)]["types"], ["float", "float"]
            )

        self.assertEqual(trace["event_count"], len(trace["events"]))
        self.assertTrue(all("offset" in e and "op" in e for e in trace["events"]))

    def test_if_branch_loop_region(self):
        trace = trace_function(count_pos, ([1, -2, 3],))
        header = _offset_of(count_pos, "FOR_ITER")
        jump_target, backedge = _backedge_of(count_pos)
        self.assertEqual(jump_target, header)
        self.assertEqual(trace["loop"]["header"], header)
        self.assertEqual(trace["loop"]["backedge"], backedge)
        self.assertEqual(trace["loop"]["iterations"], 3)
        x_load, _x_op = _offset_of_load(count_pos, "x")
        self.assertEqual(trace["type_feedback"][str(x_load)]["types"], ["int"])
        self.assertIn("COMPARE_OP", trace["loop"]["ops"])

    def test_while_loop_backedge(self):
        trace = trace_function(while_count, (4,))
        target, backedge = _backedge_of(while_count)
        self.assertEqual(trace["loop"]["header"], target)
        self.assertEqual(trace["loop"]["backedge"], backedge)
        self.assertEqual(trace["loop"]["iterations"], 4)
        i_load, _i_op = _offset_of_load(while_count, "i")
        self.assertEqual(trace["type_feedback"][str(i_load)]["types"], ["int"])

    def test_event_budget_truncates_but_result_is_unchanged(self):
        data = [float(i) for i in range(200)]
        trace = trace_function(sum_sq, (data,), max_events=25)
        self.assertTrue(trace["truncated"])
        self.assertLessEqual(trace["event_count"], 25)
        self.assertLessEqual(len(trace["events"]), 25)
        # the traced function still ran to completion with the right result
        self.assertAlmostEqual(sum(x * x for x in data), sum_sq(data))
        self.assertIsNone(sys.gettrace())

    def test_supported_ops_have_no_false_unsupported(self):
        trace = trace_function(with_len, ([1, 2],))
        self.assertEqual(trace["unsupported_ops"], [])
        self.assertEqual(trace["function"], "with_len")

    def test_unsupported_ops_are_reported(self):
        trace = trace_function(with_lambda, (1,))
        # S4c supports MAKE_FUNCTION/SET_FUNCTION_ATTRIBUTE so generator
        # expressions and closures can be lowered; the closure-call opcode
        # remains outside the whitelist and must still be reported.
        self.assertIn("PUSH_NULL", trace["unsupported_ops"])
        self.assertEqual(trace["function"], "with_lambda")

    def test_only_target_code_events_are_recorded(self):
        trace = trace_function(outer, ([1.0, 2.0],))
        allowed = {ins.offset for ins in dis.get_instructions(outer)}
        self.assertTrue(trace["events"])
        self.assertTrue(
            all(event["offset"] in allowed for event in trace["events"]),
            "events from a different code object leaked into the trace",
        )
        self.assertEqual(trace["function"], "outer")

    def test_exception_propagates_and_tracer_is_restored(self):
        with self.assertRaises(ValueError):
            trace_function(boom, ([1.0, -2.0],))
        self.assertIsNone(sys.gettrace())

    def test_code_sha_is_stable_and_sensitive(self):
        first = trace_function(variant_a, ([1.0],))
        second = trace_function(variant_a, ([2.0, 3.0],))
        other = trace_function(variant_b, ([1.0],))
        self.assertEqual(first["code_sha"], second["code_sha"])
        self.assertNotEqual(first["code_sha"], other["code_sha"])
        self.assertEqual(len(first["code_sha"]), 64)


if __name__ == "__main__":
    unittest.main()