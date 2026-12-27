"""M11-S4c tests: closures, max-generator expressions and object heap IR."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from keel import bytecode_codegen, bytecode_ir, bytecode_opt, bytecode_passes
from keel.bytecode_trace import trace_function
from tests.helpers import read_records, run_keel

LIB_SOURCE = '''\
from math import log


class Tok:
    def __init__(self):
        self.total = 16
        self.FREQ = {"a": 1, "ab": 1, "abc": 1, "b": 1, "ba": 1, "aba": 1}

    def check_initialized(self):
        return None

    def get_DAG(self, sentence):
        self.check_initialized()
        DAG = {}
        N = len(sentence)
        for k in range(N):
            tmplist = []
            i = k
            frag = sentence[k]
            while i < N and frag in self.FREQ:
                if self.FREQ[frag]:
                    tmplist.append(i)
                i += 1
                frag = sentence[k:i + 1]
            if not tmplist:
                tmplist.append(k)
            DAG[k] = tmplist
        return DAG

    def calc(self, sentence, DAG, route):
        N = len(sentence)
        route[N] = (0, 0)
        logtotal = log(self.total)
        for idx in range(N - 1, -1, -1):
            route[idx] = max(
                (log(self.FREQ.get(sentence[idx:x + 1]) or 1) - logtotal + route[x + 1][0], x)
                for x in DAG[idx]
            )
'''

APP_SOURCE = '''\
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "site-packages"))
import fakelib

t = fakelib.Tok()
s = ("abcabcababcabcababcabcababcabcab" * 6)[:180]
total = 0
for _ in range(400):
    dag = t.get_DAG(s)
    route = {}
    t.calc(s, dag, route)
    total += len(dag) + route[0][1]
print("RESULT", total)
'''


class ClosureAndHeapIRTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m11-s4c-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        libdir = self.ws / "site-packages" / "fakelib"
        libdir.mkdir(parents=True)
        self.libfile = libdir / "__init__.py"
        self.libfile.write_text(LIB_SOURCE, encoding="utf-8")
        self.entry = self.ws / "app.py"
        self.entry.write_text(APP_SOURCE, encoding="utf-8")
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }
        sys.modules.pop("fakelib", None)
        self.addCleanup(sys.modules.pop, "fakelib", None)
        sys.path.insert(0, str(self.ws / "site-packages"))
        self.addCleanup(sys.path.remove, str(self.ws / "site-packages"))

    def test_real_style_calc_closure_ir_compiles_and_matches_python(self):
        import fakelib

        inst = fakelib.Tok()
        sentence = "abcabcababcaba"
        dag = inst.get_DAG(sentence)
        expected_route = {}
        inst.calc(sentence, dag, expected_route)
        expected_route = dict(expected_route)

        trace = trace_function(fakelib.Tok.calc, (inst, sentence, dag, {}))
        self.assertEqual(trace.get("unsupported_ops"), [], trace.get("unsupported_ops"))
        self.assertIn("logtotal", trace.get("locals_types", {}))
        self.assertIn("idx", trace.get("locals_types", {}))
        self_spec = bytecode_opt._library_self_spec(inst, fakelib.Tok.calc.__code__)
        self.assertEqual(self_spec.get("attr_types"), {"FREQ": "dict", "total": "int"})
        self.assertEqual(self_spec.get("attr_values"), {"total": 16})
        ir = bytecode_ir.build_ir(
            fakelib.Tok.calc.__code__,
            trace,
            library_method=self_spec,
            module_globals=fakelib.__dict__,
        )
        ir = bytecode_passes.optimize_ir(ir)
        ops = {ins["op"] for block in ir.get("blocks", []) for ins in block.get("instrs", block.get("instructions", []))}
        self.assertIn("obj_iter_init", ops)
        self.assertTrue({"obj_max_update", "obj_max_update_pair"} & ops, ops)
        self.assertIn("math_log", ops)
        out = self.tmp / "kernel"
        out.mkdir()
        kernel_path = bytecode_codegen.compile_ir(ir, out)
        kernel = bytecode_codegen.load_kernel(str(kernel_path))
        route = {}
        ok, value = kernel.call(inst, sentence, dag, route)
        self.assertTrue(ok)
        self.assertIsNone(value)
        self.assertEqual(route, expected_route)

    def test_multi_plan_build_compiles_calc_and_warm_uses_kernels(self):
        import fakelib

        build = run_keel(
            ["build", "app.py", "--out", str(self.tmp / "out-build"), "--observe-lib", "fakelib"],
            env_extra=self.env,
            cwd=self.ws,
            timeout=180,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn("RESULT", build.stdout)
        metas = [json.loads(p.read_text(encoding="utf-8")) for p in (self.tmp / "cache").glob("*/meta.json")]
        compiled = sorted(m.get("function") for m in metas)
        self.assertIn("calc", compiled, compiled)
        self.assertIn("get_DAG", compiled, compiled)
        calc_meta = next(m for m in metas if m.get("function") == "calc")
        self.assertEqual(calc_meta.get("status"), "verified")
        self.assertEqual(calc_meta.get("scope"), "library")
        self.assertEqual(calc_meta["arg_spec"][3].get("items"), {"__d__": []})

        warm = run_keel(
            ["run", "app.py", "--out", str(self.tmp / "out-warm")],
            env_extra=self.env,
            cwd=self.ws,
            timeout=180,
        )
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        rec = read_records(self.tmp / "out-warm")[0]
        runtime = (rec.get("optimization") or {}).get("runtime") or {}
        self.assertGreaterEqual(int(runtime.get("kernel_calls") or 0), 400, json.dumps(runtime))
        self.assertEqual(int(runtime.get("fallback_calls") or 0), 0, json.dumps(runtime))
        self.assertEqual(int(runtime.get("guard_failed") or 0), 0, json.dumps(runtime))

    def test_dict_argument_snapshot_roundtrip_preserves_int_keys(self):
        from keel import _bc_verify

        snap = {"__d__": [[0, [0, 1]], [1, [[1, 2], [2]]]]}
        restored = _bc_verify._restore_dict(snap)
        self.assertEqual(restored, {0: [0, 1], 1: [[1, 2], [2]]})
        self.assertIsInstance(restored[1][0], list)


if __name__ == "__main__":
    unittest.main()
