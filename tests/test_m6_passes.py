"""M6-S6 tests: IR optimization passes (`bytecode_passes.py`).

Every pass gets before/after IR assertions (constant folding/reassociation,
copy propagation, dead-code elimination, LICM, bounds/type guard hoisting,
strength reduction), the pass manager is checked for toggling/composability/
idempotence, and the optimized kernels are differentially tested and benchmarked
against unoptimized kernels (never slower on the representative suite).
"""

from __future__ import annotations
from tests.helpers import perf_gate

import copy
import math
import statistics
import tempfile
import time
import unittest
from pathlib import Path

from keel.bytecode_codegen import compile_ir, generate_c, load_kernel
from keel.bytecode_ir import build_ir
from keel.bytecode_trace import trace_function

try:
    from keel import bytecode_passes
except ImportError:  # pragma: no cover - red phase before implementation
    bytecode_passes = None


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


def index_loop(xs):
    s = 0.0
    for i in range(len(xs)):
        s += xs[i]
    return s


def while_index(xs):
    i = 0
    s = 0.0
    while i < len(xs):
        s += xs[i]
        i += 1
    return s


def invariant_scale(xs, scale):
    s = 0.0
    for x in xs:
        s += x * (scale * scale)
    return s


def dead_junk(xs):
    s = 0.0
    for x in xs:
        s += x
        junk = x + 1.0
    return s


def keep_div(x, y):
    unused_div = 1.0 / x
    return y


def scale_chain(x):
    return x * 2 * 2


def fold_consts(n):
    a = 2
    b = a + 3
    return b + n


def copy_chain(x, y):
    a = x
    b = a
    return b + y


def times_two(i):
    return i * 2


def double_loop(n):
    s = 0
    for i in range(n):
        s += i * 2
    return s


def _ir(fn, *args):
    trace = trace_function(fn, args)
    return build_ir(fn, trace=trace)


def _iter_instrs(ir):
    for block in ir["blocks"]:
        for instr in block["instrs"]:
            yield block, instr


def _block_by_label(ir, label):
    return {b["label"]: b for b in ir["blocks"]}[label]


def _loop_blocks(ir):
    """Small independent natural-loop finder used to assert pass effects."""
    blocks = {b["label"]: b for b in ir["blocks"]}

    def succs(block):
        term = block["term"]
        op = term["op"]
        if op == "jump":
            return [term["target"]]
        if op == "branch":
            return [term["if_true"], term["if_false"]]
        if op in ("iter_next", "range_next", "enum_next"):
            return [term["if_done"], term["continue"]]
        return []

    labels = list(blocks)
    preds = {l: [] for l in labels}
    for l, b in blocks.items():
        for s in succs(b):
            if s in preds:
                preds[s].append(l)
    entry = ir["entry"]
    dom = {l: set(labels) for l in labels}
    dom[entry] = {entry}
    changed = True
    while changed:
        changed = False
        for l in labels:
            if l == entry:
                continue
            ps = preds.get(l) or []
            if not ps:
                continue
            new = set(dom[ps[0]])
            for p in ps[1:]:
                new &= dom[p]
            new.add(l)
            if new != dom[l]:
                dom[l] = new
                changed = True
    # backedge tail -> header (header dominates tail)
    loops = {}
    for tail in labels:
        for h in succs(blocks[tail]):
            if h in blocks and h in dom[tail] and h != tail:
                body = {h, tail}
                stack = [tail]
                while stack:
                    n = stack.pop()
                    for p in preds[n]:
                        if p not in body:
                            body.add(p)
                            stack.append(p)
                loops.setdefault(h, set()).update(body)
    # Rotated while loops can also have a self-backedge target that dominates.
    return [{"header": h, "blocks": body} for h, body in loops.items()]


class PassManagerTests(unittest.TestCase):
    def test_requires_pass_module_and_preserves_schema_and_input(self):
        self.assertIsNotNone(bytecode_passes, "bytecode_passes.py is not implemented")
        ir = _ir(sum_sq, [1.0, 2.0, 3.0])
        before = copy.deepcopy(ir)
        opt = bytecode_passes.optimize_ir(ir)
        self.assertEqual(ir, before, "optimize_ir must not mutate its input")
        self.assertEqual(opt["schema"], "keel.m6.ir.v1")
        self.assertEqual(opt["schema"], ir["schema"])

    def test_toggle_composition_and_idempotence(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(scale_chain, 3)
        self.assertEqual(bytecode_passes.optimize_ir(ir, passes=[]), ir)
        once = bytecode_passes.optimize_ir(ir)
        twice = bytecode_passes.optimize_ir(once)
        self.assertEqual(once, twice, "optimize_ir must be idempotent")
        for name in bytecode_passes.PASS_NAMES:
            p1 = bytecode_passes.optimize_ir(ir, passes=[name])
            p2 = bytecode_passes.optimize_ir(p1, passes=[name])
            self.assertEqual(p1, p2, f"pass {name} must be idempotent")
        with self.assertRaises(ValueError):
            bytecode_passes.optimize_ir(ir, passes=["no_such_pass"])


class IndividualPassTests(unittest.TestCase):
    def test_constant_folding_and_reassociation(self):
        self.assertIsNotNone(bytecode_passes)
        # constant folding: a=2; b=a+3; return b+n  ->  n + 5
        ir = _ir(fold_consts, 7)
        opt = bytecode_passes.optimize_ir(ir, passes=["constant_fold", "copy_prop", "dce"])
        binops = [ins for _, ins in _iter_instrs(opt) if ins["op"] == "binop"]
        const_binops = [
            ins
            for ins in binops
            if isinstance(ins["left"], dict) and isinstance(ins["right"], dict)
        ]
        self.assertFalse(const_binops, "constant binop should have been folded")
        self.assertTrue(
            any(
                (isinstance(ins["left"], dict) and ins["left"].get("const") == 5)
                or (isinstance(ins["right"], dict) and ins["right"].get("const") == 5)
                for ins in binops
            ),
            f"expected folded constant 5 in IR, got {opt['blocks']}",
        )

        # reassociation: x * 2 * 2 -> x * 4 (one multiply left)
        ir2 = _ir(scale_chain, 3)
        opt2 = bytecode_passes.optimize_ir(ir2)
        muls = [
            ins
            for _, ins in _iter_instrs(opt2)
            if ins["op"] == "binop" and ins["kind"] == "mul"
        ]
        self.assertEqual(len(muls), 1, f"expected one mul, got {opt2['blocks']}")
        self.assertEqual(muls[0]["left"], "x")
        self.assertEqual(muls[0]["right"].get("const"), 4)

    def test_copy_propagation_replaces_moves(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(copy_chain, 2, 3)
        opt = bytecode_passes.optimize_ir(ir, passes=["copy_prop"])
        binops = [ins for _, ins in _iter_instrs(opt) if ins["op"] == "binop"]
        self.assertTrue(binops)
        self.assertFalse(
            any(
                ins["left"] in ("a", "b") or ins["right"] in ("a", "b")
                for ins in binops
            ),
            f"copy propagation left a/b in binop operands: {opt['blocks']}",
        )
        # copies themselves are dead-code eliminated afterwards
        opt2 = bytecode_passes.optimize_ir(ir, passes=["copy_prop", "dce"])
        moves = [ins for _, ins in _iter_instrs(opt2) if ins["op"] == "move"]
        self.assertFalse(any(ins["dst"] in ("a", "b") for ins in moves))

    def test_dead_code_elimination_keeps_potential_errors(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(dead_junk, [1.0, 2.0])
        opt = bytecode_passes.optimize_ir(ir, passes=["dce"])
        ops = [(ins["op"], ins.get("dst")) for _, ins in _iter_instrs(opt)]
        self.assertNotIn(("move", "junk"), ops)
        junk_muls = [
            ins
            for _, ins in _iter_instrs(opt)
            if ins["op"] == "binop" and ins.get("dst") not in (None,) and
            isinstance(ins["right"], dict) and ins["right"].get("const") == 1.0
        ]
        # the x + 1.0 computation feeding only junk is gone
        self.assertFalse(any(ins.get("dst") == "t2" for _, ins in _iter_instrs(opt)))
        self.assertEqual(junk_muls, [])

        # a dead division still triggers fallback / Python error semantics: keep it
        ir2 = _ir(keep_div, 2.0, 1.0)
        opt2 = bytecode_passes.optimize_ir(ir2, passes=["dce"])
        divs = [
            ins
            for _, ins in _iter_instrs(opt2)
            if ins["op"] == "binop" and ins.get("kind") == "truediv"
        ]
        self.assertEqual(len(divs), 1, "DCE must keep divisions (ZeroDivisionError)")

    def test_licm_hoists_loop_invariant_binop_and_len_guard(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(invariant_scale, [1.0, 2.0, 3.0], 1.5)
        loops = _loop_blocks(ir)
        self.assertTrue(loops)
        opt = bytecode_passes.optimize_ir(ir, passes=["licm"])
        entry = _block_by_label(opt, opt["entry"])
        self.assertTrue(
            any(
                ins["op"] == "binop"
                and ins.get("left") == "scale"
                and ins.get("right") == "scale"
                for ins in entry["instrs"]
            ),
            f"scale*scale was not hoisted into preheader: {opt['blocks']}",
        )
        opt_loops = _loop_blocks(opt)
        self.assertTrue(opt_loops)
        loop_labels = set().union(*(lp["blocks"] for lp in opt_loops))
        for block in opt["blocks"]:
            if block["label"] in loop_labels and block["label"] != opt["entry"]:
                self.assertFalse(
                    any(
                        ins["op"] == "binop"
                        and ins.get("left") == "scale"
                        and ins.get("right") == "scale"
                        for ins in block["instrs"]
                    ),
                    f"invariant binop still inside loop block {block['label']}",
                )

        # while i < len(xs): len guard (container type/length load) must move
        # out of the loop body and be deduplicated with the pre-loop len.
        ir2 = _ir(while_index, [1.0, 2.0, 3.0])
        opt2 = bytecode_passes.optimize_ir(ir2, passes=["licm"])
        entry2 = _block_by_label(opt2, opt2["entry"])
        entry_lens = [ins for ins in entry2["instrs"] if ins["op"] == "len"]
        self.assertEqual(len(entry_lens), 1, f"expected one hoisted len: {opt2['blocks']}")
        opt2_loops = _loop_blocks(opt2)
        loop_labels2 = set().union(*(lp["blocks"] for lp in opt2_loops))
        for block in opt2["blocks"]:
            if block["label"] in loop_labels2 and block["label"] != opt2["entry"]:
                self.assertFalse(
                    any(ins["op"] == "len" for ins in block["instrs"]),
                    f"len still inside loop block {block['label']}",
                )

    def test_strength_reduction_multiply_by_two(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(times_two, 3)
        opt = bytecode_passes.optimize_ir(ir, passes=["strength_reduce"])
        instrs = [ins for _, ins in _iter_instrs(opt)]
        self.assertFalse(
            any(ins["op"] == "binop" and ins["kind"] == "mul" for ins in instrs),
            f"i * 2 was not strength-reduced: {opt['blocks']}",
        )
        self.assertTrue(
            any(
                ins["op"] == "binop"
                and ins["kind"] == "add"
                and ins["left"] == "i"
                and ins["right"] == "i"
                for ins in instrs
            ),
            f"expected i + i in {opt['blocks']}",
        )

    def test_guard_hoisting_marks_proven_bounds_and_keeps_other_guards(self):
        self.assertIsNotNone(bytecode_passes)
        ir = _ir(index_loop, [1.0, 2.0, 3.0])
        opt = bytecode_passes.optimize_ir(ir, passes=["hoist_guards"])
        subscrs = [ins for _, ins in _iter_instrs(opt) if ins["op"] == "subscr"]
        self.assertTrue(subscrs)
        self.assertTrue(all(ins.get("bounds_checked") is True for ins in subscrs))
        # unproven loop index must keep per-access bounds guards
        ir2 = _ir(while_index, [1.0, 2.0, 3.0])
        opt2 = bytecode_passes.optimize_ir(ir2, passes=["hoist_guards"])
        subscrs2 = [ins for _, ins in _iter_instrs(opt2) if ins["op"] == "subscr"]
        self.assertTrue(subscrs2)
        self.assertFalse(any(ins.get("bounds_checked") for ins in subscrs2))
        source = generate_c(opt, optimize=False)
        self.assertIn("keel_subscr_f_checked", source)


class OptimizedKernelTests(unittest.TestCase):
    def _kernels(self, fn, args, *, optimize):
        tmp = Path(tempfile.mkdtemp(prefix="keel-bc-passes-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        trace = trace_function(fn, args)
        ir = build_ir(fn, trace=trace)
        path = compile_ir(ir, tmp / "build", optimize=optimize)
        return load_kernel(path)

    def assertMatches(self, kernel, fn, args, *, expect_ok=True):
        ok, value = kernel.call(*args)
        self.assertEqual(ok, expect_ok, f"unexpected kernel status for {args!r}")
        if not ok:
            return
        expected = fn(*args)
        if isinstance(expected, float) and math.isnan(expected):
            self.assertTrue(math.isnan(value))
        else:
            self.assertEqual(value, expected)
        self.assertIs(type(value), type(expected))

    def test_optimized_kernels_are_differentially_correct(self):
        cases = [
            (
                sum_sq,
                ([1.0, 2.0, 3.0],),
                [
                    ([],),
                    ([1.0],),
                    ([1.0, -2.5, 3.25],),
                    ([1e150, 1e150],),
                    ((1.5, 2.5),),
                    ([float("nan"), 1.0],),
                ],
            ),
            (
                count_pos,
                ([1, -2, 3],),
                [
                    ([],),
                    ([0],),
                    ([1, -2, 3, 0, 5],),
                    (list(range(-50, 50)),),
                ],
            ),
            (
                index_loop,
                ([1.0, 2.0, 3.0],),
                [
                    ([],),
                    ([2.5],),
                    ([1.0, -2.0, 3.0],),
                    ((4.0, 5.0, 6.0),),
                    ([7.5] * 64,),
                ],
            ),
            (
                while_index,
                ([1.0, 2.0, 3.0],),
                [
                    ([],),
                    ([2.5],),
                    ([1.0, -2.0, 3.0],),
                    ([7.5] * 64,),
                ],
            ),
            (
                invariant_scale,
                ([1.0, 2.0, 3.0], 1.5),
                [
                    ([], 2.0),
                    ([1.0], 2.0),
                    ([1.0, -2.0, 3.0], 1.5),
                    ([0.5] * 32, -3.0),
                ],
            ),
            (
                dead_junk,
                ([1.0, 2.0],),
                [
                    ([],),
                    ([1.0],),
                    ([1.0, -2.0, 3.0],),
                ],
            ),
            (
                times_two,
                (3,),
                [
                    (0,),
                    (3,),
                    (-4,),
                    (2**40,),
                ],
            ),
            (
                double_loop,
                (5,),
                [
                    (0,),
                    (1,),
                    (7,),
                    (100,),
                ],
            ),
        ]
        for fn, trace_args, arg_tuples in cases:
            kernel = self._kernels(fn, trace_args, optimize=True)
            for args in arg_tuples:
                self.assertMatches(kernel, fn, args)

    def test_optimized_guard_failures_still_deopt(self):
        # wrong element type triggers fallback for checked subscript
        kernel = self._kernels(index_loop, ([1.0, 2.0],), optimize=True)
        self.assertMatches(kernel, index_loop, ([1.0, 2],), expect_ok=False)
        self.assertMatches(kernel, index_loop, ("oops",), expect_ok=False)
        kernel2 = self._kernels(invariant_scale, ([1.0, 2.0], 1.5), optimize=True)
        self.assertMatches(kernel2, invariant_scale, ([1.0, 2.0], 2), expect_ok=False)
        self.assertMatches(kernel2, invariant_scale, ([1.0, 2], 1.5), expect_ok=False)
        kernel3 = self._kernels(times_two, (3,), optimize=True)
        self.assertMatches(kernel3, times_two, (2**62,), expect_ok=False)
        self.assertMatches(kernel3, times_two, (2.5,), expect_ok=False)

    @perf_gate
    def test_optimized_vs_unoptimized_benchmark_does_not_regress(self):
        n = 200_000
        xs = [float(i % 97) - 40.0 for i in range(n)]
        ints = [i - n // 2 for i in range(n)]
        specs = [
            (sum_sq, (xs,), 9),
            (count_pos, (ints,), 9),
            (index_loop, (xs,), 9),
        ]
        total_opt = 0.0
        total_base = 0.0
        for fn, args, reps in specs:
            base = self._kernels(fn, args, optimize=False)
            opt = self._kernels(fn, args, optimize=True)
            # correctness before timing
            ok_i, v_i = opt.call(*args)
            ok_b, v_b = base.call(*args)
            self.assertTrue(ok_i and ok_b)
            self.assertEqual(v_i, fn(*args))
            self.assertEqual(v_b, fn(*args))
            # warmup
            for _ in range(3):
                base.call(*args)
                opt.call(*args)
            base_times = []
            opt_times = []
            for rep in range(reps):
                if rep % 2 == 0:
                    t0 = time.perf_counter()
                    base.call(*args)
                    base_times.append(time.perf_counter() - t0)
                    t1 = time.perf_counter()
                    opt.call(*args)
                    opt_times.append(time.perf_counter() - t1)
                else:
                    t1 = time.perf_counter()
                    opt.call(*args)
                    opt_times.append(time.perf_counter() - t1)
                    t0 = time.perf_counter()
                    base.call(*args)
                    base_times.append(time.perf_counter() - t0)
            base_med = statistics.median(base_times)
            opt_med = statistics.median(opt_times)
            total_base += base_med
            total_opt += opt_med
            self.assertLessEqual(
                opt_med,
                base_med * 1.20 + 0.02,
                f"optimized kernel regressed for {fn.__name__}: "
                f"base={base_med:.6f}s opt={opt_med:.6f}s",
            )
        self.assertLessEqual(
            total_opt,
            total_base * 1.05 + 0.05,
            f"overall optimized suite regressed: base={total_base:.6f}s opt={total_opt:.6f}s",
        )


if __name__ == "__main__":
    unittest.main()
