"""M11-S2 tests: third-party hotspot visibility and opt-in library observation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import advice, report
from tests.helpers import PYTHON_SRC, read_records, run_keel

LIB_SOURCE = '''\
class Worker:
    def run(self, values):
        total = 0.0
        acc = []
        mapping = {0: 1}
        for value in values:
            total += value * 1.5
            acc.append(value)
            acc[0] = total
            if 0 in mapping:
                total += mapping[0]
                del mapping[0]
        return total + len(acc)


def run_lib(values):
    total = 0.0
    for value in values:
        total += value * 2.0
    return total
'''

APP_SOURCE = '''\
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "site-packages"))
import fakelib

values = list(range(2000))
w = fakelib.Worker()
print(int(w.run(values)))
print(int(fakelib.run_lib(values)))
'''


def _line_of(source: str, needle: str) -> int:
    for lineno, line in enumerate(source.splitlines(), start=1):
        if needle in line:
            return lineno
    raise AssertionError(f"missing {needle!r}")


class ThirdPartyVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m11-observe-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.libdir = self.ws / "site-packages" / "fakelib"
        self.libdir.mkdir(parents=True)
        self.libfile = self.libdir / "__init__.py"
        self.libfile.write_text(LIB_SOURCE, encoding="utf-8")
        self.entry = self.ws / "app.py"
        self.entry.write_text(APP_SOURCE, encoding="utf-8")

    def _record(self, *, line: int | None = None) -> dict:
        method_line = line if line is not None else _line_of(LIB_SOURCE, "def run(self")
        return {
            "entry": str(self.entry),
            "workspace": str(self.ws),
            "status": "ok",
            "profile": {
                "available": True,
                "total_ms": 20.0,
                "top": [
                    {
                        "func": "run",
                        "file": str(self.libfile),
                        "line": method_line,
                        "calls": 1,
                        "self_ms": 12.0,
                        "cum_ms": 12.0,
                        "share": 0.6,
                    }
                ],
            },
        }

    def test_select_hotspots_keeps_library_functions_but_still_drops_synthetic_frames(self):
        rec = self._record()
        rec["profile"]["top"].insert(
            0,
            {
                "func": "<module>",
                "file": str(self.libfile),
                "line": 1,
                "calls": 1,
                "self_ms": 1.0,
                "cum_ms": 1.0,
                "share": 0.05,
            },
        )
        hotspots = advice.select_hotspots(rec, workspace=self.ws)
        self.assertEqual([h["function"] for h in hotspots], ["run"])
        self.assertEqual(hotspots[0]["scope"], "library")

    def test_advice_and_report_expose_library_hotspot_unsupported_ops_and_reason(self):
        rec = self._record()
        result = advice.build_advice(rec, workspace=self.ws)
        self.assertTrue(result["available"])
        self.assertEqual(result["accelerated"], [])
        self.assertEqual(len(result["not_accelerated"]), 1)
        entry = result["not_accelerated"][0]
        self.assertEqual(entry["function"], "run")
        self.assertEqual(entry["category"], "third_party_library")
        self.assertEqual(entry["scope"], "library")
        self.assertTrue(entry["unsupported_ops"])
        self.assertIn("DELETE_SUBSCR", entry["unsupported_ops"])
        self.assertIn("第三方库", entry["reason"])
        self.assertIn("DELETE_SUBSCR", entry["reason"])
        self.assertIsNone(entry["trace_truncated"])

        rec["advice"] = result
        md = report.render_markdown(rec)
        self.assertIn("run", md)
        self.assertIn("第三方库", md)
        self.assertIn("DELETE_SUBSCR", md)
        self.assertIn("字节码阻塞", md)

    def test_truncated_library_trace_is_marked_as_partial_events(self):
        rec = self._record()
        line = rec["profile"]["top"][0]["line"]
        traces = [
            {
                "function": "run",
                "line": line,
                "trace": {
                    "file": str(self.libfile),
                    "firstlineno": line,
                    "unsupported_ops": ["BUILD_MAP", "CONTAINS_OP"],
                    "truncated": True,
                    "loop": {"ops": ["FOR_ITER", "STORE_SUBSCR"], "iterations": 5},
                },
            }
        ]
        result = advice.build_advice(rec, workspace=self.ws, bytecode_traces=traces)
        entry = result["not_accelerated"][0]
        self.assertTrue(entry["trace_truncated"])
        self.assertIn("DELETE_SUBSCR", entry["unsupported_ops"])
        self.assertIn("只采集到部分事件", entry["reason"])
        self.assertIn("truncated=true", entry["reason"])

        rec["advice"] = result
        md = report.render_markdown(rec)
        self.assertIn("追踪完整性", md)
        self.assertIn("只采集到部分事件", md)
        self.assertIn("truncated=true", md)

    def test_build_observe_lib_traces_library_without_modifying_it(self):
        before = hashlib.sha256(self.libfile.read_bytes()).hexdigest()
        out = self.tmp / "out-optin"
        env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache"),
        }
        result = run_keel(
            ["build", "app.py", "--out", str(out), "--observe-lib", "fakelib"],
            env_extra=env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = hashlib.sha256(self.libfile.read_bytes()).hexdigest()
        self.assertEqual(before, after)

        rec = read_records(out)[0]
        lib_obs = rec.get("library_observation")
        self.assertIsInstance(lib_obs, dict)
        self.assertTrue(lib_obs.get("enabled"))
        self.assertEqual(lib_obs.get("targets"), ["fakelib"])
        wrapped_names = {item.get("function") for item in lib_obs.get("wrapped") or []}
        self.assertIn("run", wrapped_names)
        self.assertIn("run_lib", wrapped_names)

        traces_path = out / "bytecode_traces.json"
        self.assertTrue(traces_path.is_file(), result.stdout + result.stderr)
        jobs = json.loads(traces_path.read_text(encoding="utf-8"))
        lib_jobs = [
            job for job in jobs
            if (job.get("trace") or {}).get("file") == str(self.libfile.resolve())
        ]
        self.assertTrue(lib_jobs, jobs)
        self.assertIn("run", {job.get("function") for job in lib_jobs})

        md = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("第三方库", md)
        self.assertIn("run_lib", md + result.stdout)
        self.assertIn("DELETE_SUBSCR", md)

    def test_build_without_observe_lib_still_reports_library_hotspot_but_does_not_wrap(self):
        out = self.tmp / "out-default"
        env = {
            "KEEL_HOME": str(self.tmp / "home-default"),
            "KEEL_CACHE_DIR": str(self.tmp / "cache-default"),
        }
        result = run_keel(
            ["build", "app.py", "--out", str(out)],
            env_extra=env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rec = read_records(out)[0]
        lib_obs = rec.get("library_observation")
        self.assertFalse(isinstance(lib_obs, dict) and lib_obs.get("enabled"))
        traces_path = out / "bytecode_traces.json"
        if traces_path.is_file():
            jobs = json.loads(traces_path.read_text(encoding="utf-8"))
            self.assertFalse(
                [job for job in jobs if (job.get("trace") or {}).get("file") == str(self.libfile.resolve())]
            )
        md = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("第三方库", md)
        self.assertIn("fakelib", md)


if __name__ == "__main__":
    unittest.main()