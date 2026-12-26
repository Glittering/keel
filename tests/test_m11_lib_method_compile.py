"""M11-S3b tests: compile real-library class methods with strict library guards."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import bytecode_opt, runtime_opt
from keel.bytecode_trace import code_fingerprint
from tests.helpers import read_records, run_keel

LIB_SOURCE = '''\
numpy = None


class Worker:
    def __init__(self, test_func=None):
        self.test_func = test_func or self._ident

    @staticmethod
    def _ident(a, b):
        return a == b

    def _cycled(self, s1, s2):
        rows = len(s1) + 1
        cols = len(s2) + 1
        prev = None
        if numpy:
            cur = numpy.arange(cols)
        else:
            cur = range(cols)
        for r in range(1, rows):
            prev, cur = cur, [r] + [0] * (cols - 1)
            for c in range(1, cols):
                deletion = prev[c] + 1
                insertion = cur[c - 1] + 1
                dist = self.test_func(s1[r - 1], s2[c - 1])
                edit = prev[c - 1] + (not dist)
                cur[c] = min(edit, deletion, insertion)
        return int(cur[-1])
'''

APP_SOURCE = '''\
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "site-packages"))
import fakelib

w = fakelib.Worker()
A = "a" * 88
B = "b" + ("ab" * 44)[:-1]
total = 0
for _ in range(50):
    total += w._cycled(A, B)
print("RESULT", total)
'''


class LibraryMethodCompileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m11-s3b-"))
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
        import sys

        sys.modules.pop("fakelib", None)
        self.addCleanup(sys.modules.pop, "fakelib", None)

    def test_build_compiles_library_method_and_warm_run_uses_kernel(self):
        import sys

        sys.path.insert(0, str(self.ws / "site-packages"))
        self.addCleanup(sys.path.remove, str(self.ws / "site-packages"))
        import fakelib

        original = fakelib.Worker._ident
        before = hashlib.sha256(self.libfile.read_bytes()).hexdigest()
        out = self.tmp / "out-build"
        build = run_keel(
            ["build", "app.py", "--out", str(out), "--observe-lib", "fakelib"],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertEqual(hashlib.sha256(self.libfile.read_bytes()).hexdigest(), before)
        rec = read_records(out)[0]
        opt = rec.get("optimization") or {}
        self.assertEqual(opt.get("status"), "prepared", json.dumps(opt)[:2000])
        self.assertEqual(opt.get("backend"), "bytecode-c")
        self.assertEqual((opt.get("pattern") or {}).get("scope"), "library")
        self.assertEqual((opt.get("pattern") or {}).get("library_module"), "fakelib")
        self.assertEqual(
            (opt.get("pattern") or {}).get("self_spec", {}).get("attrs", {}).get("test_func", {}).get("code_sha"),
            code_fingerprint(original.__code__),
        )
        speedup = float((opt.get("benchmark") or {}).get("speedup") or 0.0)
        self.assertGreaterEqual(speedup, 10.0, json.dumps(opt.get("benchmark")))
        self.assertIn("_cycled", build.stdout)
        jobs = json.loads((out / "bytecode_traces.json").read_text(encoding="utf-8"))
        self.assertTrue(any(job.get("scope") == "library" and job.get("function") == "_cycled" for job in jobs))

        warm_out = self.tmp / "out-warm"
        warm = run_keel(
            ["run", "app.py", "--out", str(warm_out)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(warm.returncode, 0, warm.stdout + warm.stderr)
        self.assertIn("RESULT 2200", warm.stdout)
        warm_rec = read_records(warm_out)[0]
        runtime = (warm_rec.get("optimization") or {}).get("runtime") or {}
        self.assertEqual(runtime.get("kernel_calls"), 50, json.dumps(runtime))
        self.assertEqual(runtime.get("fallback_calls"), 0, json.dumps(runtime))
        self.assertEqual(runtime.get("guard_failed"), 0, json.dumps(runtime))
        self.assertEqual(runtime.get("kernel_errors"), 0, json.dumps(runtime))
        self.assertEqual(
            (warm_rec.get("library_observation") or {}).get("targets"),
            [str(self.libfile.resolve())],
        )

    def test_library_guard_rejects_changed_self_method_and_globals(self):
        import sys
        sys.path.insert(0, str(self.ws / "site-packages"))
        self.addCleanup(sys.path.remove, str(self.ws / "site-packages"))
        import fakelib

        fn = fakelib.Worker._cycled
        instance = fakelib.Worker()
        spec = bytecode_opt._library_self_spec(instance)
        self.assertEqual(
            spec["attrs"]["test_func"]["code_sha"],
            code_fingerprint(fakelib.Worker._ident.__code__),
        )
        plan = {
            "nargs": 3,
            "scope": "library",
            "method_code_sha": code_fingerprint(fn.__code__),
            "self_spec": spec,
            "global_guards": [{"name": "numpy", "kind": "none"}],
        }
        ok, reason = runtime_opt._bytecode_guard(fn, (instance, "a", "b"), plan)
        self.assertTrue(ok, reason)

        class Other:
            pass

        ok, reason = runtime_opt._bytecode_guard(fn, (Other(), "a", "b"), plan)
        self.assertFalse(ok)
        self.assertIn("self type mismatch", reason)

        instance.test_func = lambda a, b: True
        ok, reason = runtime_opt._bytecode_guard(fn, (instance, "a", "b"), plan)
        self.assertFalse(ok)
        self.assertIn("test_func", reason)
        instance.test_func = fakelib.Worker._ident

        numpy_backup = fakelib.numpy
        try:
            fakelib.numpy = object()
            ok, reason = runtime_opt._bytecode_guard(fn, (instance, "a", "b"), plan)
            self.assertFalse(ok)
            self.assertIn("numpy", reason)
        finally:
            fakelib.numpy = numpy_backup

        bad_plan = dict(plan, method_code_sha="0" * 64)
        ok, reason = runtime_opt._bytecode_guard(fn, (instance, "a", "b"), bad_plan)
        self.assertFalse(ok)
        self.assertIn("method code fingerprint", reason)

    def test_self_spec_unwraps_observe_wrapper_for_default_callable(self):
        import sys
        sys.path.insert(0, str(self.ws / "site-packages"))
        self.addCleanup(sys.path.remove, str(self.ws / "site-packages"))
        import fakelib

        wrapped = runtime_opt.observe(fakelib.Worker._ident, "_ident", 13)
        wrapped.__wrapped__ = fakelib.Worker._ident
        instance = fakelib.Worker(test_func=wrapped)
        spec = bytecode_opt._library_self_spec(instance)
        self.assertEqual(
            spec["attrs"]["test_func"]["code_sha"],
            code_fingerprint(fakelib.Worker._ident.__code__),
        )


if __name__ == "__main__":
    unittest.main()
