"""M9-S5: `keel build/run` Core-1 native integration, cache, sandbox and reports.

Written before implementation (red first):
- Core-1 files pass `core check` and run as native executables end-to-end;
- non-Core-1 files stay on the existing bytecode hotspot path and explain why;
- native cache keys depend on source/compiler/platform-hardware, hit without a
  compiler, rebuild on changes, and reject tampered artifacts;
- native executables still obey sandbox and wall/CPU/memory quotas;
- build/run/report/doctor UX explains Core-1 clearly.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel

CORE_FIB = """\
def fib(n: int) -> int:
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)


def main() -> int:
    value: int = fib(10)
    print(value)
    return value
"""

CORE_INFINITE = """\
def main() -> int:
    x: int = 0
    while x >= 0:
        x += 1
    return x
"""

CORE_DIV_ZERO = """\
def main() -> int:
    a: int = 1
    b: int = 0
    return a // b
"""

PLAIN_PYTHON = """\
print("plain python works")
"""


class _CoreCliBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.home = self.root / "home"
        self.cache = self.root / "cache"
        self.aot = self.root / "aot"
        self.env = {
            "KEEL_HOME": str(self.home),
            "KEEL_CACHE_DIR": str(self.cache),
            "KEEL_AOT_DIR": str(self.aot),
            "KEEL_CC": "",
            "CC": "",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def write_script(self, name: str, source: str) -> Path:
        path = self.ws / name
        path.write_text(source, encoding="utf-8")
        return path

    def keel(self, args: list[str], *, env: dict[str, str] | None = None, timeout: float = 120.0):
        merged = dict(self.env)
        if env:
            merged.update(env)
        return run_keel(args, env_extra=merged, cwd=self.ws, timeout=timeout)

    def manifests(self) -> list[Path]:
        core_cache = self.cache / "core-cache"
        if not core_cache.exists():
            return []
        return sorted(core_cache.rglob("manifest.json"))


class Core1AutoDetectTests(_CoreCliBase):
    def test_build_compiles_core1_natively_then_run_hits_cache_without_python_profile(self):
        script = self.write_script("core_fib.py", CORE_FIB)
        out1 = self.root / "out1"
        built = self.keel(["build", str(script), "--out", str(out1)])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.assertIn("Core-1 原生", built.stdout)
        self.assertIn("已编译", built.stdout)
        records = read_records(out1)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec.get("execution_backend"), "core1-native")
        self.assertEqual(rec.get("core_version"), 1)
        self.assertEqual(rec.get("status"), "ok")
        self.assertIsNone(rec.get("profile"))
        core1 = rec.get("core1") or {}
        self.assertEqual(core1.get("backend"), "core1-native")
        self.assertEqual(core1.get("core_version"), 1)
        self.assertIs(core1.get("cache", {}).get("hit"), False)
        self.assertEqual(core1.get("compile", {}).get("status"), "compiled")
        self.assertEqual(core1.get("run", {}).get("value"), 55)
        self.assertIsNone(core1.get("run", {}).get("error_code"))
        report = (out1 / "report.md").read_text(encoding="utf-8")
        self.assertIn("core1-native", report)
        self.assertIn("Core-1", report)

        out2 = self.root / "out2"
        ran = self.keel(
            ["run", str(script), "--out", str(out2)],
            env={"CC": "/nonexistent/keel-cc", "KEEL_CC": ""},
        )
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("55", ran.stdout)
        self.assertIn("Core-1 原生", ran.stdout)
        rec2 = read_records(out2)[0]
        self.assertEqual(rec2.get("execution_backend"), "core1-native")
        core1_2 = rec2.get("core1") or {}
        self.assertIs(core1_2.get("cache", {}).get("hit"), True)
        self.assertEqual(core1_2.get("compile", {}).get("status"), "cache_hit")
        self.assertEqual(core1_2.get("run", {}).get("value"), 55)

    def test_non_core1_file_stays_on_python_path_and_explains_core_check_failure(self):
        script = self.write_script("plain.py", PLAIN_PYTHON)
        out = self.root / "out_plain"
        built = self.keel(["build", str(script), "--out", str(out)])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        rec = read_records(out)[0]
        self.assertNotEqual(rec.get("execution_backend"), "core1-native")
        check = rec.get("core_check") or {}
        self.assertIs(check.get("ok"), False)
        diags = check.get("diagnostics") or []
        self.assertTrue(diags)
        first = diags[0]
        self.assertTrue(first.get("code"))
        self.assertTrue(first.get("reason"))
        self.assertTrue(first.get("hint"))
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("Core-1 检查", report)
        self.assertIn(str(first.get("code")), report)
        self.assertIn(str(first.get("reason")), report)

        out_run = self.root / "out_plain_run"
        ran = self.keel(["run", str(script), "--out", str(out_run)])
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("plain python works", ran.stdout)
        run_rec = read_records(out_run)[0]
        self.assertIs((run_rec.get("core_check") or {}).get("ok"), False)
        self.assertNotEqual(run_rec.get("execution_backend"), "core1-native")


class Core1CacheTests(_CoreCliBase):
    def test_cache_depends_on_source_hardware_and_compiler(self):
        script = self.write_script("core_cache.py", CORE_FIB)
        out1 = self.root / "o1"
        first = self.keel(["build", str(script), "--out", str(out1)])
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        rec1 = read_records(out1)[0]
        key1 = rec1["core1"]["cache"]["key"]
        self.assertFalse((self.ws / ".keel" / "core-cache").exists())
        self.assertTrue(self.manifests(), "cache manifest should live under KEEL_CACHE_DIR/core-cache")

        # Source change rebuilds.
        script.write_text(CORE_FIB.replace("fib(10)", "fib(9)"), encoding="utf-8")
        out2 = self.root / "o2"
        second = self.keel(["run", str(script), "--out", str(out2)])
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("34", second.stdout)
        rec2 = read_records(out2)[0]
        self.assertIs(rec2["core1"]["cache"]["hit"], False)
        self.assertEqual(rec2["core1"]["run"]["value"], 34)
        key2 = rec2["core1"]["cache"]["key"]
        self.assertNotEqual(key1, key2)

        # Hardware fingerprint change rebuilds.
        out3 = self.root / "o3"
        third = self.keel(
            ["run", str(script), "--out", str(out3)],
            env={"KEEL_HW_FINGERPRINT": "test-hw-fingerprint-b"},
        )
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        rec3 = read_records(out3)[0]
        self.assertIs(rec3["core1"]["cache"]["hit"], False)
        self.assertNotEqual(rec3["core1"]["cache"]["key"], key2)

        # Compiler identity change rebuilds (same source/hardware).
        real = shutil.which("clang") or shutil.which("cc") or shutil.which("gcc")
        if not real:
            self.skipTest("no C compiler on host")
        wrapper = self.root / "mock-cc"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "--version" ]; then\n'
            '  echo "stub-clang 9.9"\n'
            "  exit 0\n"
            "fi\n"
            f'exec "{real}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        out4 = self.root / "o4"
        fourth = self.keel(
            ["run", str(script), "--out", str(out4)],
            env={"CC": str(wrapper), "KEEL_CC": ""},
        )
        self.assertEqual(fourth.returncode, 0, fourth.stdout + fourth.stderr)
        rec4 = read_records(out4)[0]
        self.assertIs(rec4["core1"]["cache"]["hit"], False)
        self.assertEqual(rec4["core1"]["compile"]["status"], "compiled")
        self.assertIn("stub-clang 9.9", rec4["core1"]["compiler"]["version"])
        self.assertNotEqual(rec4["core1"]["cache"]["key"], rec3["core1"]["cache"]["key"])

    def test_tampered_cache_is_rejected_rebuilt_or_errors_without_compiler(self):
        script = self.write_script("core_tamper.py", CORE_FIB)
        out1 = self.root / "t1"
        built = self.keel(["build", str(script), "--out", str(out1)])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        manifests = self.manifests()
        self.assertTrue(manifests)
        manifest_path = manifests[0]
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        exe = manifest_path.parent / manifest["exe_name"]
        self.assertTrue(exe.exists())
        exe.write_bytes(b"tampered-native-binary")

        out2 = self.root / "t2"
        rebuilt = self.keel(["run", str(script), "--out", str(out2)])
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stdout + rebuilt.stderr)
        self.assertIn("55", rebuilt.stdout)
        rec2 = read_records(out2)[0]
        self.assertIs(rec2["core1"]["cache"]["hit"], False)
        self.assertEqual(rec2["core1"]["compile"]["status"], "rebuilt")
        self.assertIn("校验", rec2["core1"]["cache"].get("reason", "") + rec2["core1"]["compile"].get("reason", ""))
        self.assertGreater(exe.stat().st_size, 1000)

        # Tamper again; without a compiler the run must fail loudly, not execute it.
        exe.write_bytes(b"tampered-again")
        out3 = self.root / "t3"
        failed = self.keel(
            ["run", str(script), "--out", str(out3)],
            env={"CC": "/nonexistent/keel-cc", "KEEL_CC": ""},
        )
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        combined = failed.stdout + failed.stderr
        self.assertIn("缓存", combined)
        self.assertTrue(
            any(word in combined for word in ("校验", "篡改", "损坏")),
            combined,
        )
        records = read_records(out3)
        if records:
            self.assertEqual(records[-1].get("status"), "compile_error")


class Core1SandboxQuotaTests(_CoreCliBase):
    def test_timeout_is_attributed_and_sandbox_metadata_present(self):
        script = self.write_script("core_loop.py", CORE_INFINITE)
        out = self.root / "q_timeout"
        res = self.keel(
            ["run", str(script), "--out", str(out), "--wall-ms", "300"],
            timeout=30.0,
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        rec = read_records(out)[0]
        self.assertEqual(rec.get("execution_backend"), "core1-native")
        self.assertEqual(rec.get("status"), "timeout")
        self.assertIs(rec.get("exit", {}).get("timeout"), True)
        self.assertEqual(rec.get("exit", {}).get("reason"), "timeout")
        sandbox = rec.get("sandbox") or {}
        self.assertEqual(sandbox.get("network"), "deny")
        self.assertEqual(sandbox.get("workspace"), "ro")
        self.assertIn(sandbox.get("strength"), ("partial", "full", "none"))

    def test_memory_quota_is_attributed(self):
        script = self.write_script("core_loop_mem.py", CORE_INFINITE)
        out = self.root / "q_mem"
        res = self.keel(
            ["run", str(script), "--out", str(out), "--mem-mb", "1", "--wall-ms", "5000"],
            timeout=30.0,
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        rec = read_records(out)[0]
        self.assertEqual(rec.get("execution_backend"), "core1-native")
        self.assertEqual(rec.get("status"), "memory_limit")
        self.assertIs(rec.get("exit", {}).get("memory_limit"), True)

    def test_core_runtime_error_is_reported_like_python_exception(self):
        script = self.write_script("core_div.py", CORE_DIV_ZERO)
        out = self.root / "q_div"
        res = self.keel(["run", str(script), "--out", str(out)])
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        rec = read_records(out)[0]
        self.assertEqual(rec.get("execution_backend"), "core1-native")
        self.assertNotEqual(rec.get("status"), "ok")
        self.assertEqual(rec.get("core1", {}).get("run", {}).get("error_code"), "core.runtime.div_zero")
        self.assertIn("core.runtime.div_zero", res.stdout + res.stderr)


class Core1ReportDoctorTests(_CoreCliBase):
    def test_build_summary_reports_compiled_and_cached_and_report_details(self):
        script = self.write_script("core_report.py", CORE_FIB)
        out1 = self.root / "r1"
        first = self.keel(["build", str(script), "--out", str(out1)])
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("Core-1 原生", first.stdout)
        self.assertIn("已编译", first.stdout)
        report = (out1 / "report.md").read_text(encoding="utf-8")
        for needle in ("core1-native", "core_version", "缓存", "编译", "sandbox"):
            self.assertIn(needle, report.lower() if needle in ("sandbox",) else report)

        out2 = self.root / "r2"
        second = self.keel(["build", str(script), "--out", str(out2)])
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("已缓存", second.stdout)
        rec2 = read_records(out2)[0]
        self.assertIs(rec2["core1"]["cache"]["hit"], True)

    def test_doctor_checks_core1_backend_compiler(self):
        res = self.keel(["doctor"])
        data = json.loads(res.stdout)
        checks = {item.get("id"): item for item in data.get("checks", [])}
        self.assertIn("core1_compiler", checks)
        self.assertIn("ok", checks["core1_compiler"])
        self.assertIn("detail", checks["core1_compiler"])
        self.assertIs(checks["core1_compiler"]["ok"], True)
        self.assertTrue(checks["core1_compiler"].get("detail"))

    def test_core_check_and_build_hint_point_to_same_fix(self):
        script = self.write_script("bad_core.py", "import os\n")
        checked = self.keel(["core", "check", str(script)])
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("core.syntax.import", checked.stdout)
        self.assertIn("移除 import", checked.stdout)

        out = self.root / "bad_out"
        built = self.keel(["build", str(script), "--out", str(out)])
        # Non-Core-1 Python still builds/runs via the legacy path; report records why.
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        rec = read_records(out)[0]
        first = (rec.get("core_check") or {}).get("diagnostics", [{}])[0]
        self.assertEqual(first.get("code"), "core.syntax.import")
        self.assertIn("移除 import", first.get("hint", ""))


if __name__ == "__main__":
    unittest.main()
