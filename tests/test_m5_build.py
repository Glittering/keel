"""M5-P0 tests: `keel build` + plain-language advice (已加速 / 没加速)."""

from __future__ import annotations

import ast
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import advice
from tests.helpers import EXAMPLES, read_records, run_keel

DICT_SUM_SCRIPT = '''\
def total_prices(rows):
    s = 0.0
    for r in rows:
        s += r["price"] * r["qty"]
    return s


# Mixed field shape (float/int) is deliberate: S7 rejects this container
# layout with a clear reason, so the M5 advice/rewrite path stays observable.
rows = [
    {"price": 1.5 if i % 2 == 0 else 2, "qty": i % 7 + 1}
    for i in range(1, 300000)
]
print(total_prices(rows))
'''

INT_ACC_SCRIPT = '''\
import numpy as np


def dot_int(a, b):
    total = 0
    for x, y in zip(a, b):
        total += x * y
    return total


n = 100000
a = np.full(n, 2.0, dtype=np.float64)
b = np.full(n, 3.0, dtype=np.float64)
print(dot_int(a, b))
'''

INDEX_SCRIPT = '''\
import numpy as np


def dot_idx(a, b):
    total = 0.0
    n = len(a)
    for i in range(n):
        total += (a[i] * b[i]) / 2.0
    return total


n = 100000
a = np.full(n, 2.0, dtype=np.float64)
b = np.full(n, 3.0, dtype=np.float64)
print(dot_idx(a, b))
'''

FAIL_SCRIPT = '''\
while True:
    pass
'''


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m5-build-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.out = self.tmp / "out"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }

    def _write(self, name: str, text: str) -> Path:
        path = self.ws / name
        path.write_text(text, encoding="utf-8")
        return path

    def _build(self, script: str, out: Path | None = None, extra: list[str] | None = None):
        args = ["build", script, "--out", str(out or self.out)]
        if extra:
            args.extend(extra)
        return run_keel(args, env_extra=self.env, cwd=self.ws, timeout=120)

    # -- plain-language advice on an un-optimizable hotspot ------------------

    def test_build_explains_dict_loop_with_rewritten_code(self):
        self._write("app.py", DICT_SUM_SCRIPT)
        result = self._build("app.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已加速 0 个", result.stdout)
        self.assertIn("没加速 1 个", result.stdout)
        self.assertIn("total_prices", result.stdout)
        self.assertIn("改法见报告", result.stdout)

        rec = read_records(self.out)[0]
        adv = rec["advice"]
        self.assertEqual(adv["schema"], "keel.m5.advice.v1")
        self.assertTrue(adv["available"])
        self.assertEqual(adv["accelerated"], [])
        self.assertEqual(len(adv["not_accelerated"]), 1)
        entry = adv["not_accelerated"][0]
        self.assertEqual(entry["function"], "total_prices")
        self.assertNotEqual(entry["function"], "<module>")
        self.assertEqual(entry["category"], "field_access_in_loop")
        self.assertIn("字段", entry["reason"])
        # Chinese reason, not the raw English optimizer message
        self.assertNotIn("stays interpreted", entry["reason"])
        suggestion = entry["suggestion"]
        self.assertTrue(suggestion["summary"])
        self.assertIn("高", suggestion["est_gain"])
        after = suggestion["after"]
        self.assertIn("np.sum", after)
        self.assertIn("price", after)
        ast.parse(after)  # the rewritten code must be valid Python
        self.assertTrue(suggestion["before"])

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("## 已加速", report)
        self.assertIn("## 没加速", report)
        self.assertIn("total_prices", report)
        self.assertIn("改前：", report)
        self.assertIn("改后：", report)
        self.assertIn("预计收益：", report)
        self.assertIn("np.sum", report)

    def test_int_accumulator_suggestion_changes_init_to_float(self):
        self._write("app.py", INT_ACC_SCRIPT)
        result = self._build("app.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rec = read_records(self.out)[0]
        entries = {e["function"]: e for e in rec["advice"]["not_accelerated"]}
        self.assertIn("dot_int", entries)
        entry = entries["dot_int"]
        self.assertEqual(entry["category"], "int_accumulator")
        self.assertIn("0.0", entry["suggestion"]["after"])
        ast.parse(entry["suggestion"]["after"])
        self.assertIn("浮点", entry["reason"])

    # -- accelerated path -----------------------------------------------------

    def test_build_reports_accelerated_kernel_then_cache_hit(self):
        script = self._write("hot.py", (EXAMPLES / "hello_hotloop.py").read_text(encoding="utf-8"))
        first = self._build("hot.py")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("已加速 1 个", first.stdout)
        self.assertIn("dot", first.stdout)
        self.assertIn("缓存已写入", first.stdout)

        rec1 = read_records(self.out)[0]
        self.assertEqual(rec1["optimization"]["status"], "prepared")
        acc = rec1["advice"]["accelerated"]
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc[0]["function"], "dot")
        self.assertEqual(acc[0]["cache"], "written")
        self.assertGreater(float(acc[0]["speedup"]), 1.2)
        # dot is accelerated, so it must not appear in "没加速"
        self.assertEqual(
            [e["function"] for e in rec1["advice"]["not_accelerated"] if e["function"] == "dot"],
            [],
        )
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("| `dot` |", report)

        second = self._build("hot.py")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("缓存命中", second.stdout)
        rec2 = read_records(self.out)[1]
        self.assertEqual(rec2["optimization"]["status"], "applied")
        self.assertEqual(rec2["advice"]["accelerated"][0]["cache"], "hit")

    # -- baseline failure ------------------------------------------------------

    def test_build_baseline_failure_returns_one_with_clear_message(self):
        self._write("loop.py", FAIL_SCRIPT)
        result = self._build("loop.py", extra=["--wall-ms", "300"])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("基线运行没有成功完成", result.stdout)
        rec = read_records(self.out)[0]
        self.assertFalse(rec["advice"]["available"])

    def test_build_missing_script_returns_two(self):
        result = self._build("nope.py")
        self.assertEqual(result.returncode, 2)
        self.assertIn("file not found", result.stderr)

    # -- hotspot selection ------------------------------------------------------

    def test_module_frame_is_never_selected_as_hotspot(self):
        path = self._write("idx.py", INDEX_SCRIPT)
        record = {
            "entry": "idx.py",
            "workspace": str(self.ws),
            "status": "ok",
            "profile": {
                "available": True,
                "total_ms": 10.0,
                "top": [
                    {
                        "func": "<module>",
                        "file": str(path),
                        "line": 1,
                        "calls": 1,
                        "self_ms": 8.0,
                        "cum_ms": 9.0,
                        "share": 0.8,
                    },
                    {
                        "func": "dot_idx",
                        "file": str(path),
                        "line": 4,
                        "calls": 1,
                        "self_ms": 2.0,
                        "cum_ms": 2.0,
                        "share": 0.2,
                    },
                ],
            },
        }
        hotspots = advice.select_hotspots(record, workspace=self.ws)
        self.assertEqual([h["function"] for h in hotspots], ["dot_idx"])

    def test_index_loop_advice_rewrites_to_zip(self):
        path = self._write("idx.py", INDEX_SCRIPT)
        record = {
            "entry": "idx.py",
            "workspace": str(self.ws),
            "status": "ok",
            "profile": {
                "available": True,
                "total_ms": 10.0,
                "top": [
                    {
                        "func": "dot_idx",
                        "file": str(path),
                        "line": 4,
                        "calls": 1,
                        "self_ms": 5.0,
                        "cum_ms": 5.0,
                        "share": 0.5,
                    }
                ],
            },
            "optimization": {
                "status": "not_supported",
                "function": "dot_idx",
                "line": 4,
                "reason": "only `for x in <arg>` and `for x, y in zip(<arg>, <arg>)` loops are supported",
            },
        }
        result = advice.build_advice(record, workspace=self.ws)
        self.assertTrue(result["available"])
        self.assertEqual(result["accelerated"], [])
        entry = result["not_accelerated"][0]
        self.assertEqual(entry["category"], "index_loop")
        self.assertIn("zip(a, b)", entry["suggestion"]["after"])
        ast.parse(entry["suggestion"]["after"])
        self.assertIn("zip", entry["reason"] + entry["suggestion"]["summary"])

    def test_advice_is_saved_on_record_as_json(self):
        self._write("app.py", DICT_SUM_SCRIPT)
        self._build("app.py")
        raw = (self.out / "runs.jsonl").read_text(encoding="utf-8").splitlines()[0]
        rec = json.loads(raw)
        self.assertIn("advice", rec)
        self.assertEqual(rec["advice"]["schema"], "keel.m5.advice.v1")


if __name__ == "__main__":
    unittest.main()