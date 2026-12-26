"""M11-S4b tests: object-container IR for jieba get_DAG (dict, slicing, self cache)."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from keel import bytecode_opt, cache, runtime_opt
from keel.bytecode_trace import code_fingerprint
from tests.helpers import read_records, run_keel

LIB_SOURCE = '''\
class Tok:
    def __init__(self):
        self.initialized = False
        self.FREQ = {}

    def check_initialized(self):
        if not self.initialized:
            self.initialized = True
            self.FREQ = {"a": 1, "ab": 1, "abc": 1, "b": 1, "ba": 1, "aba": 1}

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
    total += len(dag)
print("RESULT", total)
'''


class ObjectIRTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m11-s4b-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.libdir = self.ws / "site-packages" / "fakelib"
        self.libdir.mkdir(parents=True)
        self.libfile = self.libdir / "__init__.py"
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

    def test_object_ir_compiles_get_DAG_with_dict_attr_guard_and_warm_cache(self):
        import fakelib

        original_check = fakelib.Tok.check_initialized
        before = hashlib.sha256(self.libfile.read_bytes()).hexdigest()
        out = self.tmp / "out-build"
        build = run_keel(
            ["build", "app.py", "--out", str(out), "--observe-lib", "fakelib"],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn("RESULT 72000", build.stdout)
        self.assertEqual(hashlib.sha256(self.libfile.read_bytes()).hexdigest(), before)

        rec = read_records(out)[0]
        opt = rec.get("optimization") or {}
        self.assertEqual(opt.get("status"), "prepared", json.dumps(opt, ensure_ascii=False)[:3000])
        self.assertEqual(opt.get("backend"), "bytecode-c")
        self.assertEqual(opt.get("function"), "get_DAG")
        pattern = opt.get("pattern") or {}
        self.assertEqual(pattern.get("scope"), "library")
        self.assertEqual(pattern.get("library_module"), "fakelib")
        self_spec = pattern.get("self_spec") or {}
        self.assertEqual(self_spec.get("attr_types"), {"FREQ": "dict"})
        self.assertEqual(
            self_spec.get("attrs", {}).get("check_initialized", {}).get("code_sha"),
            code_fingerprint(original_check.__code__),
        )
        benchmark = opt.get("benchmark") or {}
        self.assertTrue(benchmark.get("accepted"), benchmark)
        self.assertGreaterEqual(float(benchmark.get("speedup") or 0.0), 1.2, benchmark)
        self.assertIn("get_DAG", build.stdout)

        # The cached plan must survive cache validation on the warm path.
        hw, platform = (rec.get("hardware"), rec.get("platform"))
        # Environment fingerprint comes from the build machine; reload from meta.
        metas = list((self.tmp / "cache").glob("*/meta.json"))
        self.assertEqual(len(metas), 1)
        meta = json.loads(metas[0].read_text(encoding="utf-8"))
        self.assertEqual(meta.get("status"), "verified")
        plans = cache.load_plans(
            self.tmp / "cache",
            code_hash=rec["code_hash"],
            hardware=meta["hardware"],
            platform=meta["platform"],
        )
        self.assertEqual([p.get("function") for p in plans], ["get_DAG"])
        self.assertEqual(plans[0]["self_spec"], self_spec)

        warm_out = self.tmp / "out-warm"
        warm = run_keel(
            ["run", "app.py", "--out", str(warm_out)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        self.assertIn("RESULT 72000", warm.stdout)
        warm_rec = read_records(warm_out)[0]
        warm_opt = warm_rec.get("optimization") or {}
        self.assertEqual(warm_opt.get("status"), "applied", json.dumps(warm_opt, ensure_ascii=False)[:2500])
        runtime = warm_opt.get("runtime") or {}
        self.assertEqual(runtime.get("kernel_calls"), 400, json.dumps(runtime))
        self.assertEqual(runtime.get("fallback_calls"), 0, json.dumps(runtime))
        self.assertEqual(runtime.get("guard_failed"), 0, json.dumps(runtime))
        self.assertEqual(runtime.get("kernel_errors"), 0, json.dumps(runtime))

    def test_string_benchmark_uses_representative_min_length(self):
        from keel import _bc_verify

        bench_args = _bc_verify._make_args([{"type": "str", "len": 5}], 0, 7, bench=True)
        self.assertEqual(len(bench_args[0]), _bc_verify._BENCH_MIN_STR_LEN)
        self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in bench_args[0]))
        diff_args = _bc_verify._make_args([{"type": "str", "len": 5}], 4, 7, bench=False)
        self.assertEqual(len(diff_args[0]), 5)
        empty_bench = _bc_verify._make_args([{"type": "str", "len": 0}], 0, 7, bench=True)
        self.assertEqual(empty_bench[0], "")

    def test_library_guard_requires_plain_instance_dict_for_FREQ(self):
        import fakelib

        fn = fakelib.Tok.get_DAG
        instance = fakelib.Tok()
        instance.initialized = True
        instance.FREQ = {"a": 1}
        spec = bytecode_opt._library_self_spec(instance, fn.__code__)
        self.assertEqual(spec.get("attr_types"), {"FREQ": "dict"})
        self.assertIn("check_initialized", spec.get("attrs", {}))
        plan = {
            "nargs": 2,
            "scope": "library",
            "method_code_sha": code_fingerprint(fn.__code__),
            "self_spec": spec,
            "global_guards": [],
        }
        ok, reason = runtime_opt._bytecode_guard(fn, (instance, "abc"), plan)
        self.assertTrue(ok, reason)

        # A class-level/shadowed dict is not the instance attribute the C
        # self_dict_cache observes, so the guard must reject it.
        del instance.__dict__["FREQ"]
        fakelib.Tok.FREQ = {"a": 1}
        try:
            ok, reason = runtime_opt._bytecode_guard(fn, (instance, "abc"), plan)
            self.assertFalse(ok)
            self.assertIn("FREQ", reason)
        finally:
            del fakelib.Tok.FREQ
            instance.FREQ = {"a": 1}

        instance.FREQ = []
        ok, reason = runtime_opt._bytecode_guard(fn, (instance, "abc"), plan)
        self.assertFalse(ok)
        self.assertIn("FREQ", reason)
        instance.FREQ = {"a": 1}

        def replacement(self):
            return None

        original = fakelib.Tok.check_initialized
        try:
            fakelib.Tok.check_initialized = replacement
            ok, reason = runtime_opt._bytecode_guard(fn, (instance, "abc"), plan)
            self.assertFalse(ok)
            self.assertIn("check_initialized", reason)
        finally:
            fakelib.Tok.check_initialized = original


if __name__ == "__main__":
    unittest.main()
