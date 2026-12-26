"""M11-S4a tests: structured blocker diagnostics and actionable library suggestions."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import advice
from tests.helpers import read_records, run_keel

LIB_SOURCE = '''\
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
            if k < 0:
                del DAG[k]
        return DAG

    def calc(self, sentence, DAG, route):
        N = len(sentence)
        route[N] = (0, 0)
        for idx in range(N - 1, -1, -1):
            route[idx] = max((len(sentence[idx:x + 1]), x) for x in DAG[idx])
'''

APP_SOURCE = '''\
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "site-packages"))
import fakelib

t = fakelib.Tok()
s = "abcabcababcabcababcabcababcabcab"
total = 0
for _ in range(1500):
    dag = t.get_DAG(s)
    route = {}
    t.calc(s, dag, route)
    total += len(dag) + len(route)
print("RESULT", total)
'''


class LibraryBlockerDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m11-s4a-"))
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

    def test_classify_library_blockers_groups_ops_and_keeps_order(self):
        blockers = advice.classify_library_blockers(
            [
                "MAKE_CELL",
                "BUILD_MAP",
                "SOMETHING_NEW",
                "CONTAINS_OP",
                "BINARY_SLICE",
                "YIELD_VALUE",
                "BUILD_MAP",
            ]
        )
        self.assertEqual(
            [b["kind"] for b in blockers],
            ["closure_generator", "dict_container", "other", "string_slice", "generator_yield"],
        )
        by_kind = {b["kind"]: b for b in blockers}
        self.assertEqual(by_kind["closure_generator"]["ops"], ["MAKE_CELL"])
        self.assertEqual(by_kind["dict_container"]["ops"], ["BUILD_MAP", "CONTAINS_OP"])
        self.assertEqual(by_kind["other"]["ops"], ["SOMETHING_NEW"])
        self.assertEqual(by_kind["string_slice"]["ops"], ["BINARY_SLICE"])
        self.assertEqual(by_kind["generator_yield"]["ops"], ["YIELD_VALUE"])
        closure = by_kind["closure_generator"]
        self.assertIn("生成器", closure["suggestion"])
        self.assertIn("for", closure["after"])
        self.assertIn("max(", closure["before"])
        self.assertEqual(by_kind["string_slice"]["before"], "")
        self.assertEqual(by_kind["string_slice"]["after"], "")

    def test_build_reports_structured_blockers_and_rewrite_examples(self):
        before = hashlib.sha256(self.libfile.read_bytes()).hexdigest()
        out = self.tmp / "out"
        proc = run_keel(
            ["build", "app.py", "--out", str(out), "--observe-lib", "fakelib"],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("RESULT", proc.stdout)
        self.assertEqual(hashlib.sha256(self.libfile.read_bytes()).hexdigest(), before)
        rec = read_records(out)[0]
        entries = {
            e["function"]: e
            for e in (rec.get("advice") or {}).get("not_accelerated", [])
            if isinstance(e, dict) and e.get("function")
        }
        self.assertIn("get_DAG", entries, json.dumps(rec.get("advice"), ensure_ascii=False)[:3000])
        self.assertIn("calc", entries, json.dumps(rec.get("advice"), ensure_ascii=False)[:3000])

        dag = entries["get_DAG"]
        dag_kinds = {b["kind"]: b for b in dag.get("blockers") or []}
        self.assertIn("dict_container", dag_kinds)
        self.assertIn("DELETE_SUBSCR", dag_kinds["dict_container"]["ops"])
        # S4b moved BUILD_MAP/CONTAINS_OP/BINARY_SLICE into the compiled object
        # IR; DELETE_SUBSCR remains an explicit blocker in this fixture.
        self.assertNotIn("string_slice", dag_kinds)
        self.assertIn("字典/成员测试/下标写入", dag["suggestion"]["summary"])
        self.assertIn("del d[k]", dag["suggestion"]["summary"])

        calc = entries["calc"]
        calc_kinds = {b["kind"]: b for b in calc.get("blockers") or []}
        self.assertIn("closure_generator", calc_kinds)
        closure = calc_kinds["closure_generator"]
        self.assertTrue(
            {"LOAD_DEREF", "STORE_DEREF", "MAKE_FUNCTION", "SET_FUNCTION_ATTRIBUTE"}.issubset(
                set(closure["ops"])
            ),
            json.dumps(closure, ensure_ascii=False),
        )
        self.assertIn("生成器", closure["suggestion"])
        self.assertIn("for", closure["after"])
        self.assertIn("max(", closure["before"])
        self.assertIn("闭包/生成器表达式", calc["suggestion"]["summary"])
        self.assertTrue(calc["suggestion"]["before"].startswith("route[idx] = max("))
        self.assertEqual(calc["suggestion"]["before"], closure["before"])
        self.assertEqual(calc["suggestion"]["after"], closure["after"])

        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("阻塞分类", report)
        self.assertIn("闭包/生成器表达式", report)
        self.assertIn("字典/成员测试/下标写入", report)
        self.assertIn("改前：", report)
        self.assertIn("改后：", report)


if __name__ == "__main__":
    unittest.main()
