"""M8-S4: cross-function inlining of pure-Python leaf helpers.

Written before implementation:
- pure leaf helpers (parameters/constants/arithmetic, single return) called in
  a hot loop are inlined in IR, fingerprinted, and reported in build summary;
- semantics stay bitwise equal to Python (edges, exceptions, fallback);
- helper redefinition/monkey-patch or helper/main source change invalidates or
  bypasses the old kernel (runtime guard);
- non-inlinable helpers, recursion, excessive depth/size are rejected with a
  clear Chinese reason and rewrite suggestion;
- call_chain end-to-end hot speedup reaches >= 2.0x (perf gate, dedicated host).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import PYTHON_SRC, perf_gate, read_records, run_keel

if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))

from keel import advice as advice_mod  # noqa: E402
from keel import bytecode_ir, bytecode_opt, bytecode_trace  # noqa: E402

CALLCHAIN_SCRIPT = '''\
def scale(x):
    return x * 1.5 + 0.25


def bias(x):
    return x - 3.0


def call_chain(xs):
    total = 0.0
    for x in xs:
        total += bias(scale(x))
    return total


def main():
    data = [((i * 37) % 1000) / 10.0 - 50.0 for i in range(4000)]
    if __import__("os").environ.get("KEEL_TEST_PATCH") == "1":
        global scale
        scale = lambda x: x * 100.0 + 1.0
    total = 0.0
    for _ in range(80):
        total += call_chain(data)
    print(f"RESULT {total:.1f}")


if __name__ == "__main__":
    main()
'''

EDGE_SCRIPT = '''\
import math
import struct


def div_scale(x):
    return (10.0 / x) * 2.0 + 1.0


def hot(xs):
    total = 0.0
    for x in xs:
        total += div_scale(x)
    return total


def show(value):
    if isinstance(value, float):
        return f"{value!r}|{struct.pack('!d', value).hex()}"
    return repr(value)


def main():
    warm = [((i * 37) % 1000) / 10.0 + 0.5 for i in range(4000)]
    total = 0.0
    for _ in range(60):
        total += hot(warm)
    print(f"WARM {show(total)}")
    cases = [
        [1.0, 2.0, -3.5],
        [],
        [0.0, 2.0],
        [1.0] * 140 + [0.0, 2.0],
        [float("nan"), float("inf"), float("-inf"), -0.0, 1e-320] * 30,
        [1e308, 1e-308] * 70,
        tuple([1.5, -2.25] * 80),
        [1, 2] * 70,
    ]
    for case in cases:
        try:
            value = hot(case)
        except Exception as exc:
            print(f"EXC {type(exc).__name__}")
        else:
            print(f"VAL {show(value)}")


if __name__ == "__main__":
    main()
'''

BAD_HELPER_SCRIPT = '''\
def mangle(x):
    return x.real + 1.0


def hot(xs):
    total = 0.0
    for x in xs:
        total += mangle(x)
    return total


def main():
    data = [float(i % 17) for i in range(3000)]
    total = 0.0
    for _ in range(60):
        total += hot(data)
    print(f"RESULT {total:.1f}")


if __name__ == "__main__":
    main()
'''


def _build_ir_from_source(source: str, hot_name: str = "hot", args=([1.0, -2.0],)):
    ns: dict = {}
    exec(compile(source, "<m8-callchain-test>", "exec"), ns)
    result, trace = bytecode_trace.trace_call(ns[hot_name], args)
    del result
    return bytecode_ir.build_ir(ns[hot_name], trace)


class InlineIrUnitTests(unittest.TestCase):
    def test_pure_leaf_helpers_are_inlined_with_fingerprints(self):
        ir = _build_ir_from_source(
            "def scale(x):\n"
            "    return x * 1.5 + 0.25\n"
            "def bias(x):\n"
            "    return x - 3.0\n"
            "def hot(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += bias(scale(x))\n"
            "    return total\n"
        )
        helpers = ir.get("inlined_helpers") or []
        names = sorted(item["name"] for item in helpers)
        self.assertEqual(names, ["bias", "scale"], helpers)
        for item in helpers:
            self.assertRegex(item.get("code_sha") or "", r"^[0-9a-f]{64}$")
        # No CALL-like op remains; arithmetic from both helpers is present.
        ops = [
            instr.get("op")
            for block in ir["blocks"]
            for instr in block.get("instrs") or []
        ]
        self.assertNotIn("call", ops)
        self.assertIn("binop", ops)
        kinds = {
            instr.get("kind")
            for block in ir["blocks"]
            for instr in block.get("instrs") or []
            if instr.get("op") == "binop"
        }
        self.assertTrue({"mul", "add", "sub"}.issubset(kinds), kinds)

    def test_nested_pure_helpers_record_transitive_fingerprints(self):
        ir = _build_ir_from_source(
            "def leaf(x):\n"
            "    return x * 2.0\n"
            "def mid(x):\n"
            "    return leaf(x) + 1.0\n"
            "def hot(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += mid(x)\n"
            "    return total\n"
        )
        names = sorted(item["name"] for item in ir.get("inlined_helpers") or [])
        self.assertEqual(names, ["leaf", "mid"], ir.get("inlined_helpers"))

    def test_non_inlinable_helpers_raise_clear_chinese_reason(self):
        cases = {
            "attribute": (
                "def helper(x):\n"
                "    return x.real + 1.0\n"
                "def hot(xs):\n"
                "    total = 0.0\n"
                "    for x in xs:\n"
                "        total += helper(x)\n"
                "    return total\n"
            ),
            "branch": (
                "def helper(x):\n"
                "    if x > 0.0:\n"
                "        return x + 1.0\n"
                "    return x - 1.0\n"
                "def hot(xs):\n"
                "    total = 0.0\n"
                "    for x in xs:\n"
                "        total += helper(x)\n"
                "    return total\n"
            ),
            "arbitrary_call": (
                "def helper(x):\n"
                "    return abs(x) + 1.0\n"
                "def hot(xs):\n"
                "    total = 0.0\n"
                "    for x in xs:\n"
                "        total += helper(x)\n"
                "    return total\n"
            ),
            "non_numeric_return": (
                "def helper(x):\n"
                "    return x > 0.0\n"
                "def hot(xs):\n"
                "    total = 0.0\n"
                "    for x in xs:\n"
                "        total += helper(x)\n"
                "    return total\n"
            ),
        }
        for label, source in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(bytecode_ir.NotCompilable) as ctx:
                    _build_ir_from_source(source)
                message = str(ctx.exception)
                self.assertTrue(
                    ("辅助函数" in message and "不可内联" in message)
                    or "not inlinable" in message.lower(),
                    message,
                )

    def test_recursion_and_depth_budget_are_rejected(self):
        ns: dict = {}
        exec(
            compile(
                "def rec(x):\n"
                "    return rec(x) + 1.0\n"
                "def hot(xs):\n"
                "    total = 0.0\n"
                "    for x in xs:\n"
                "        total += rec(x)\n"
                "    return total\n",
                "<m8-callchain-recursion>",
                "exec",
            ),
            ns,
        )
        recursive_rec = ns["rec"]
        # Trace with a harmless stand-in so the test reaches build_ir instead
        # of blowing Python's recursion limit during tracing.
        ns["rec"] = lambda x: x + 1.0
        _, trace = bytecode_trace.trace_call(ns["hot"], ([1.0, -2.0],))
        ns["rec"] = recursive_rec
        with self.assertRaises(bytecode_ir.NotCompilable) as ctx:
            bytecode_ir.build_ir(ns["hot"], trace)
        self.assertIn("递归", str(ctx.exception))

        chain = (
            "def h3(x):\n    return x + 1.0\n"
            "def h2(x):\n    return h3(x) * 2.0\n"
            "def h1(x):\n    return h2(x) + 3.0\n"
            "def h0(x):\n    return h1(x) - 4.0\n"
            "def hot(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += h0(x)\n"
            "    return total\n"
        )
        with self.assertRaises(bytecode_ir.NotCompilable) as ctx:
            _build_ir_from_source(chain)
        self.assertIn("深度", str(ctx.exception))

    def test_oversized_helper_is_rejected_by_size_budget(self):
        ops = "\n".join("    y = y + 1.0" for _ in range(96))
        source = (
            "def huge(x):\n"
            "    y = x\n"
            f"{ops}\n"
            "    return y\n"
            "def hot(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += huge(x)\n"
            "    return total\n"
        )
        with self.assertRaises(bytecode_ir.NotCompilable) as ctx:
            _build_ir_from_source(source)
        message = str(ctx.exception)
        self.assertTrue("过大" in message or "size budget" in message, message)

    def test_ir_signature_changes_when_helper_code_changes(self):
        source_a = (
            "def helper(x):\n    return x * 1.5 + 0.25\n"
            "def hot(xs):\n"
            "    total = 0.0\n"
            "    for x in xs:\n"
            "        total += helper(x)\n"
            "    return total\n"
        )
        source_b = source_a.replace("1.5", "2.5")
        ir_a = _build_ir_from_source(source_a)
        ir_b = _build_ir_from_source(source_b)
        self.assertNotEqual(
            bytecode_opt._ir_signature(ir_a), bytecode_opt._ir_signature(ir_b)
        )
        sha_a = ir_a["inlined_helpers"][0]["code_sha"]
        sha_b = ir_b["inlined_helpers"][0]["code_sha"]
        self.assertNotEqual(sha_a, sha_b)


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-m8-callchain-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.tmp / "home"),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def write(self, name: str, text: str) -> Path:
        path = self.ws / name
        path.write_text(text, encoding="utf-8")
        return path

    def build(self, script: str, out: Path, env_extra: dict[str, str] | None = None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return run_keel(
            ["build", script, "--out", str(out)],
            env_extra=env,
            cwd=self.ws,
            timeout=180,
        )

    def run_keel_script(
        self, script: str, out: Path, env_extra: dict[str, str] | None = None
    ):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return run_keel(
            ["run", script, "--out", str(out)],
            env_extra=env,
            cwd=self.ws,
            timeout=180,
        )

    def plain(self, script: str, env_extra: dict[str, str] | None = None) -> str:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, "-B", str(self.ws / script)],
            cwd=self.ws,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout.strip()

    def cache_meta(self) -> list[dict]:
        metas = []
        if self.cache.is_dir():
            for entry in sorted(self.cache.iterdir()):
                meta = entry / "meta.json"
                if meta.is_file():
                    metas.append(json.loads(meta.read_text(encoding="utf-8")))
        return metas


class CallChainBuildAndRuntimeTests(_RepoCase):
    @perf_gate
    def test_build_inlines_helpers_reports_them_and_warm_run_uses_kernel(self):
        self.write("app.py", CALLCHAIN_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self.build("app.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn("已加速 1 个", build.stdout)
        self.assertIn("call_chain", build.stdout)
        self.assertIn("内联", build.stdout)
        self.assertIn("scale", build.stdout)
        self.assertIn("bias", build.stdout)

        rec = read_records(out_build)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "prepared", opt)
        self.assertEqual(opt["backend"], "bytecode-c")
        self.assertTrue(opt["benchmark"]["accepted"], opt)
        self.assertTrue(opt["verification"]["outputs_equal"], opt)
        self.assertEqual(
            sorted(opt["pattern"].get("inlined_helpers") or []), ["bias", "scale"]
        )
        adv = rec["advice"]["accelerated"][0]
        self.assertEqual(sorted(adv.get("inlined_helpers") or []), ["bias", "scale"])
        report_md = (out_build / "report.md").read_text(encoding="utf-8")
        self.assertIn("内联", report_md)
        self.assertIn("scale", report_md)

        metas = self.cache_meta()
        self.assertEqual(len(metas), 1, metas)
        meta = metas[0]
        self.assertEqual(meta["status"], "verified")
        helpers = meta.get("inlined_helpers") or []
        self.assertEqual(sorted(h["name"] for h in helpers), ["bias", "scale"])
        self.assertTrue(all(len(h.get("code_sha") or "") == 64 for h in helpers))
        meta_before = self.cache / meta["key"] / "meta.json"
        raw_before = meta_before.read_bytes()

        expected = self.plain("app.py")
        out_run = self.tmp / "out-run"
        run = self.run_keel_script("app.py", out_run)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines()[0].strip(), expected)
        rec_run = read_records(out_run)[0]
        opt_run = rec_run["optimization"]
        self.assertEqual(opt_run["status"], "applied", opt_run)
        self.assertTrue(opt_run["cache"]["hit"])
        self.assertGreaterEqual(opt_run["runtime"]["kernel_calls"], 1)
        self.assertEqual(opt_run["runtime"]["fallback_calls"], 0)
        self.assertEqual(meta_before.read_bytes(), raw_before)

    @perf_gate
    def test_monkey_patched_helper_falls_back_and_matches_python(self):
        self.write("app.py", CALLCHAIN_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self.build("app.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        patched_env = {"KEEL_TEST_PATCH": "1"}
        expected = self.plain("app.py", env_extra=patched_env)
        plain_unpatched = self.plain("app.py")
        self.assertNotEqual(expected, plain_unpatched)

        out_run = self.tmp / "out-run"
        run = self.run_keel_script("app.py", out_run, env_extra=patched_env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines()[0].strip(), expected)
        rec = read_records(out_run)[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "fallback", opt)
        runtime = opt["runtime"]
        self.assertEqual(runtime["kernel_calls"], 0)
        self.assertGreaterEqual(runtime["fallback_calls"], 1)
        joined = " ".join(runtime.get("reasons") or [])
        self.assertIn("scale", joined)
        self.assertTrue("内联" in joined or "helper" in joined.lower(), joined)

    @perf_gate
    def test_helper_source_change_invalidates_old_kernel_and_rebuilds_new_key(self):
        self.write("app.py", CALLCHAIN_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self.build("app.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        old_metas = self.cache_meta()
        self.assertEqual(len(old_metas), 1)
        old_meta = old_metas[0]
        old_helper_sha = {
            h["name"]: h["code_sha"] for h in old_meta["inlined_helpers"]
        }["scale"]

        modified = CALLCHAIN_SCRIPT.replace("x * 1.5 + 0.25", "x * 2.5 + 0.25")
        self.write("app.py", modified)
        expected = self.plain("app.py")
        out_run = self.tmp / "out-run"
        run = self.run_keel_script("app.py", out_run)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.splitlines()[0].strip(), expected)
        rec = read_records(out_run)[0]
        runtime = (rec.get("optimization") or {}).get("runtime") or {}
        self.assertEqual(runtime.get("kernel_calls", 0), 0, rec.get("optimization"))

        out_rebuild = self.tmp / "out-rebuild"
        rebuild = self.build("app.py", out_rebuild)
        self.assertEqual(rebuild.returncode, 0, rebuild.stdout + rebuild.stderr)
        new_metas = [
            m
            for m in self.cache_meta()
            if m.get("key") != old_meta["key"]
        ]
        self.assertEqual(len(new_metas), 1, self.cache_meta())
        new_meta = new_metas[0]
        new_helper_sha = {
            h["name"]: h["code_sha"] for h in new_meta["inlined_helpers"]
        }["scale"]
        self.assertNotEqual(new_helper_sha, old_helper_sha)
        self.assertEqual(new_meta["status"], "verified")

    @perf_gate
    def test_callchain_edge_cases_and_exceptions_match_python_bitwise(self):
        self.write("edge.py", EDGE_SCRIPT)
        out_build = self.tmp / "out-build"
        build = self.build("edge.py", out_build)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        expected = self.plain("edge.py")
        self.assertIn("EXC ZeroDivisionError", expected)
        self.assertIn("VAL", expected)

        out_run = self.tmp / "out-run"
        run = self.run_keel_script("edge.py", out_run)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        lines = run.stdout.splitlines()
        self.assertEqual("\n".join(lines[: len(expected.splitlines())]), expected)
        rec = read_records(out_run)[0]
        runtime = rec["optimization"]["runtime"]
        self.assertGreaterEqual(runtime["kernel_calls"], 1, runtime)
        self.assertGreaterEqual(runtime["fallback_calls"], 1, runtime)


class NonInlinableBuildAdviceTests(_RepoCase):
    def test_non_inlinable_helper_build_gives_chinese_reason_and_suggestion(self):
        self.write("bad.py", BAD_HELPER_SCRIPT)
        out = self.tmp / "out-bad"
        build = self.build("bad.py", out)
        self.assertIn(build.returncode, (0, 3), build.stdout + build.stderr)
        recs = read_records(out)
        self.assertTrue(recs, build.stdout + build.stderr)
        rec = recs[0]
        opt = rec["optimization"]
        self.assertEqual(opt["status"], "not_supported", opt)
        self.assertIn("辅助函数", opt["reason"])
        self.assertIn("不可内联", opt["reason"])
        adv = rec["advice"]
        self.assertEqual(adv["accelerated"], [])
        entry = adv["not_accelerated"][0]
        self.assertEqual(entry["category"], "unsupported_bytecode")
        self.assertIn("辅助函数", entry["reason"])
        self.assertIn("不可内联", entry["reason"])
        suggestion = entry.get("suggestion") or {}
        summary = suggestion.get("summary") or ""
        self.assertIn("辅助函数", summary)
        self.assertTrue("直线" in summary or "改写" in summary, summary)
        self.assertIn("辅助函数", build.stdout)


class WorkloadCallChainPerfTests(unittest.TestCase):
    @perf_gate
    def test_callchain_workload_compiles_and_hot_e2e_speedup_at_least_2x(self):
        tmp = Path(tempfile.mkdtemp(prefix="keel-m8-s4-perf-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "report.json"
        result = run_keel(
            ["bench", "--workloads", "--only", "call_chain", "--out", str(out)],
            timeout=420.0,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(out.read_text(encoding="utf-8"))
        case = report["cases"][0]
        self.assertTrue(case["compiled"], case)
        self.assertIs(case["verification_equal"], True, case)
        self.assertTrue(case["cache_written"], case)
        self.assertTrue(case["hot_cache_hit"], case)
        self.assertGreaterEqual(case["e2e_speedup_hot"], 2.0, case)
        self.assertGreaterEqual(case["python_speedup"], 5.0, case)


if __name__ == "__main__":
    unittest.main()
