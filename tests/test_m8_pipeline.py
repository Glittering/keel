"""M8-S5: batch text-line parsing and filtering/aggregation pipeline.

Written before implementation. Focus for this slice:
- `clean_parse_sum(lines)` batch line strip + float parsing compiles to a
  native kernel, stays bitwise equal to Python on edge cases (blank lines,
  whitespace, nan/inf/-0, invalid lines -> fallback, tuple/non-str input ->
  fallback), and respects the runtime guard for mutated/substituted inputs;
- `io_batch` workload hot speedup >= 2.0x (perf gate on dedicated host).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import PYTHON_SRC, REPO, perf_gate, read_records, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

IO_SCRIPT = '''\
import math
import struct


def clean_parse_sum(lines):
    total = 0.0
    for line in lines:
        text = line.strip()
        if text:
            total += float(text)
    return total


def show(value):
    if isinstance(value, float):
        return f"{value!r}|{struct.pack('!d', value).hex()}"
    return repr(value)


def main():
    warm = [f" {((i * 37) % 1000) / 10.0 - 50.0:.1f} " for i in range(4000)]
    total = 0.0
    for _ in range(60):
        total += clean_parse_sum(warm)
    print(f"WARM {show(total)}")
    cases = [
        [],
        ["", "   ", "\\t\\n", " 1.5 "],
        ["-0.0", "+2.5", "1e400", "nan", "inf", "-inf", "  -1_0.5  "],
        [" 1.25 "] * 140 + ["  2.5"],
        tuple(["3.5", " -4.25 "] * 70),
        ["1.0", 2.0],
        ["1.0", "bad", "3.0"],
        [" 1.5 ", "\u3000 2.5 "],
        ["0." + "0" * 200 + "1", " 3.0 "],
    ]
    mutable = [" 1.0 ", " 2.5 "] * 80
    print(f"MUT1 {show(clean_parse_sum(mutable))}")
    mutable[7] = " -4.5 "
    print(f"MUT2 {show(clean_parse_sum(mutable))}")
    mutable.clear()
    print(f"MUT3 {show(clean_parse_sum(mutable))}")
    mutable.extend([" 6.25 ", " 7.5 "])
    print(f"MUT4 {show(clean_parse_sum(mutable))}")
    for case in cases:
        try:
            value = clean_parse_sum(case)
        except Exception as exc:
            print(f"EXC {type(exc).__name__}")
        else:
            print(f"VAL {show(value)}")


if __name__ == "__main__":
    main()
'''


class IoBatchPipelineTests(unittest.TestCase):
    def setUp(self):
        import shutil
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m8-pipeline-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def test_io_batch_compiles_and_matches_python_on_edges(self):
        script = self.ws / "app.py"
        script.write_text(IO_SCRIPT, encoding="utf-8")
        out_build = self.tmp / "out_build"
        proc = run_keel(
            ["build", str(script), "--out", str(out_build)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rec = read_records(out_build)[0]
        opt = rec.get("optimization") or {}
        self.assertIn(opt.get("status"), ("prepared", "applied"), rec)
        self.assertEqual((opt.get("pattern") or {}).get("kind"), "bytecode", opt)

        out_run = self.tmp / "out_run"
        proc_run = run_keel(
            ["run", str(script), "--out", str(out_run)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )
        self.assertEqual(proc_run.returncode, 0, proc_run.stdout + proc_run.stderr)
        rec_run = read_records(out_run)[0]
        opt_run = rec_run.get("optimization") or {}
        self.assertEqual(opt_run.get("backend"), "bytecode-c", rec_run)
        self.assertEqual(opt_run.get("status"), "applied", rec_run)
        runtime = opt_run.get("runtime") or {}
        self.assertGreater(int(runtime.get("kernel_calls") or 0), 0, rec_run)
        self.assertEqual(int(runtime.get("guard_failed") or 0), 0, rec_run)
        self.assertEqual(int(runtime.get("fallback_calls") or 0), 0, rec_run)

        plain = subprocess.run(
            [sys.executable, "-B", str(script)],
            cwd=self.ws,
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        expected = plain.stdout.strip().splitlines()
        actual_lines = proc_run.stdout.strip().splitlines()
        self.assertTrue(
            all(line in actual_lines for line in expected),
            f"missing data lines:\n{expected}\ngot:\n{actual_lines}",
        )

    @perf_gate
    def test_io_batch_workload_end_to_end_speedup(self):
        out = self.tmp / "bench.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "keel",
                "bench",
                "--workloads",
                "--only",
                "io_batch",
                "--out",
                str(out),
            ],
            cwd=str(REPO),
            env={**os.environ, "PYTHONPATH": str(PYTHON_SRC), "KEEL_HOME": str(self.tmp / "home")},
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        rows = {row["id"]: row for row in report.get("cases", [])}
        row = rows["io_batch"]
        self.assertTrue(row.get("compiled"), row)
        self.assertTrue(row.get("verification_equal"), row)
        self.assertGreaterEqual(float(row.get("e2e_speedup_hot") or 0.0), 2.0, row)


if __name__ == "__main__":
    unittest.main()
