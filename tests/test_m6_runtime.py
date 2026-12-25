"""M6-S4 tests: bytecode JIT end-to-end (keel build / warm run / cache / fallback)."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from keel import bytecode_opt
from tests.helpers import read_records, run_keel, perf_gate

SUM_SQ_SCRIPT = '''\
def sum_sq(xs):
    total = 0.0
    for x in xs:
        total += x * x
    return total


n = 200000
xs = [float(i % 100) * 0.5 for i in range(n)]
print(round(sum_sq(xs), 3))
'''

SWITCH_INPUT_SCRIPT = '''\
import os


def sum_sq(xs):
    total = 0.0
    for x in xs:
        total += x * x
    return total


if os.environ.get("KEEL_TEST_MODE") == "bad":
    # Must exceed the M7-S3 small-input bypass length (128) so the call goes
    # through kernel dispatch and exercises the guard-failure fallback path.
    print(sum_sq([1] * 200))
else:
    n = 200000
    xs = [float(i % 100) * 0.5 for i in range(n)]
    print(round(sum_sq(xs), 3))
'''

UNSUPPORTED_SCRIPT = '''\
def total_bits(xs):
    total = 0.0
    for x in xs:
        total += x.bit_length()
    return total


xs = [1 << (i % 60) for i in range(80000)]
print(total_bits(xs))
'''

UNSTABLE_SCRIPT = '''\
def acc(xs):
    total = 0.0
    for x in xs:
        total += x
    return total


xs = [1, 2.5] * 100000
print(acc(xs))
'''

def _truncated_script() -> str:
    # Straight-line function with >20000 bytecode events, no loop: the bounded
    # tracer truncates before seeing any complete loop, so it must be reported
    # as trace_truncated.
    lines = ["def straight(x):", "    total = x"]
    lines.extend("    total = total + 1.0" for _ in range(6000))
    lines.append("    return total")
    lines.append("")
    lines.append("print(straight(0.5))")
    return "\n".join(lines) + "\n"


class BytecodeJitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m6-runtime-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def _write(self, name: str, text: str) -> Path:
        path = self.ws / name
        path.write_text(text, encoding="utf-8")
        return path

    def _build(self, script: str, out: Path):
        return run_keel(
            ["build", script, "--out", str(out)],
            env_extra=self.env,
            cwd=self.ws,
            timeout=120,
        )

    def _run(self, script: str, out: Path, env_extra: dict[str, str] | None = None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return run_keel(
            ["run", script, "--out", str(out)],
            env_extra=env,
            cwd=self.ws,
            timeout=120,
        )

    @perf_gate
    def test_build_accelerates_list_loop_and_caches_verified_plan(self):
        self._write("app.py", SUM_SQ_SCRIPT)
        out = self.tmp / "out-build"
        result = self._build("app.py", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已加速 1 个", result.stdout)
        self.assertIn("sum_sq", result.stdout)

        rec = read_records(out)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "prepared", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertEqual(opt["function"], "sum_sq")
        benchmark = opt["benchmark"]
        self.assertTrue(benchmark["accepted"])
        self.assertGreaterEqual(benchmark["speedup"], 3.0, benchmark)

        adv = rec["advice"]
        self.assertEqual(adv["accelerated"][0]["function"], "sum_sq")
        self.assertGreaterEqual(adv["accelerated"][0]["speedup"], 1.2)
        self.assertEqual(adv["not_accelerated"], [])

        entries = [p for p in self.cache.iterdir() if p.is_dir()]
        self.assertEqual(len(entries), 1)
        meta = json.loads((entries[0] / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["backend"], "bytecode-c")
        self.assertEqual(meta["status"], "verified")
        self.assertEqual(meta["function"], "sum_sq")
        self.assertTrue(meta["trace_signature"])
        self.assertEqual(
            meta["key"],
            bytecode_opt.make_plan_key(
                code_hash=meta["code_hash"],
                function=meta["function"],
                line=meta["line"],
                trace_signature=meta["trace_signature"],
                hardware=meta["hardware"],
                platform=meta["platform"],
            ),
        )

    def test_warm_run_uses_cached_kernel_without_retrace_or_recompile(self):
        self._write("app.py", SUM_SQ_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self._build("app.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        entries = [p for p in self.cache.iterdir() if p.is_dir()]
        self.assertEqual(len(entries), 1)
        meta_path = entries[0] / "meta.json"
        meta_before = meta_path.read_bytes()
        mtime_before = meta_path.stat().st_mtime_ns

        out_run = self.tmp / "out-run"
        run = self._run("app.py", out_run)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(
            run.stdout.splitlines()[0].strip(), build.stdout.splitlines()[0].strip()
        )

        rec = read_records(out_run)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "applied", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertTrue(opt["cache"]["hit"])
        self.assertGreaterEqual(opt["runtime"]["calls"], 1)
        self.assertGreaterEqual(opt["runtime"]["kernel_calls"], 1)
        self.assertEqual(opt["runtime"]["fallback_calls"], 0)
        self.assertTrue(rec["profile"].get("skipped"))
        self.assertEqual(rec["advice"]["accelerated"][0]["function"], "sum_sq")
        # Warm run neither retraces nor recompiles.
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(meta_path.stat().st_mtime_ns, mtime_before)
        payload = json.loads((out_run / "profile.json").read_text(encoding="utf-8"))
        self.assertNotIn("bytecode_traces", payload)

    def test_warm_guard_failure_falls_back_and_is_reported(self):
        self._write("app.py", SWITCH_INPUT_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self._build("app.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

        out_run = self.tmp / "out-run"
        run = self._run("app.py", out_run, env_extra={"KEEL_TEST_MODE": "bad"})
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines()[0].strip(), "200.0")

        rec = read_records(out_run)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "fallback", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertGreaterEqual(opt["runtime"]["fallback_calls"], 1)
        self.assertEqual(opt["runtime"]["kernel_calls"], 0)
        self.assertTrue(opt["runtime"]["reasons"])
        self.assertIn("guard rejected", opt["reason"])

        adv = rec["advice"]
        entry = adv["not_accelerated"][0]
        self.assertEqual(entry["function"], "sum_sq")
        self.assertEqual(entry["category"], "guard_fallback")
        self.assertIn("守卫", entry["reason"])
        report = read_records(out_run)  # sanity: record persisted
        self.assertTrue(report)
        report_text = (out_run / "report.md").read_text(encoding="utf-8")
        self.assertIn("守卫", report_text)

    def test_unsupported_bytecode_gets_reason_and_category(self):
        self._write("app.py", UNSUPPORTED_SCRIPT)
        out = self.tmp / "out-unsupported"
        result = self._build("app.py", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已加速 0 个", result.stdout)
        self.assertIn("没加速 1 个", result.stdout)

        rec = read_records(out)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "not_supported", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertIn("unsupported opcode", opt["reason"])
        entry = rec["advice"]["not_accelerated"][0]
        self.assertEqual(entry["function"], "total_bits")
        self.assertEqual(entry["category"], "unsupported_bytecode")
        self.assertIn("不支持", entry["reason"])
        self.assertIn("unsupported opcode", entry["reason"])
        report_text = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("不支持", report_text)

    def test_unstable_type_gets_reason_and_category(self):
        self._write("app.py", UNSTABLE_SCRIPT)
        out = self.tmp / "out-unstable"
        result = self._build("app.py", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        rec = read_records(out)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "not_supported", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertIn("unstable type", opt["reason"])
        entry = rec["advice"]["not_accelerated"][0]
        self.assertEqual(entry["function"], "acc")
        self.assertEqual(entry["category"], "unstable_type")
        self.assertIn("类型", entry["reason"])
        report_text = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("类型", report_text)

    def test_trace_truncated_gets_reason_and_category(self):
        self._write("app.py", _truncated_script())
        out = self.tmp / "out-truncated"
        result = self._build("app.py", out)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        rec = read_records(out)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "not_supported", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertIn("truncated", opt["reason"])
        entry = rec["advice"]["not_accelerated"][0]
        self.assertEqual(entry["function"], "straight")
        self.assertEqual(entry["category"], "trace_truncated")
        self.assertIn("追踪", entry["reason"])
        report_text = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("追踪", report_text)

    def test_plan_key_depends_on_code_sha_trace_signature_and_hardware(self):
        base = {
            "code_hash": "sha256:code-a",
            "function": "sum_sq",
            "line": 1,
            "trace_signature": "sig-a",
            "hardware": "darwin:arm64:23",
            "platform": {"system": "darwin", "machine": "arm64"},
        }
        key = bytecode_opt.make_plan_key(**base)
        self.assertEqual(key, bytecode_opt.make_plan_key(**base))
        for field, value in (
            ("code_hash", "sha256:code-b"),
            ("trace_signature", "sig-b"),
            ("hardware", "linux:x86_64:6"),
        ):
            changed = dict(base)
            changed[field] = value
            self.assertNotEqual(key, bytecode_opt.make_plan_key(**changed), field)


if __name__ == "__main__":
    unittest.main()
