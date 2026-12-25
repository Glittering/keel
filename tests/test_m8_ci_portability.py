"""M8-S2: CI matrix test portability, quotas and same-machine startup baseline."""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests.helpers import (
    REPO,
    S1_HOT_TARGET_MS,
    denial_matches,
    hot_startup_target_ms,
)


class DenialOutputTests(unittest.TestCase):
    def test_accepts_macos_permission_denied_forms(self):
        self.assertTrue(denial_matches("WRITE_DENIED:PermissionError\n", "WRITE_DENIED"))
        self.assertTrue(
            denial_matches("OUTSIDE_WRITE_DENIED:PermissionError", "OUTSIDE_WRITE_DENIED")
        )
        self.assertTrue(denial_matches("NETWORK_DENIED:PermissionError\n", "NETWORK_DENIED"))

    def test_accepts_linux_bwrap_denied_forms(self):
        self.assertTrue(denial_matches("WRITE_DENIED:OSError:30", "WRITE_DENIED"))
        self.assertTrue(
            denial_matches("OUTSIDE_WRITE_DENIED:OSError:30", "OUTSIDE_WRITE_DENIED")
        )
        self.assertTrue(
            denial_matches("NETWORK_DENIED:ConnectionRefusedError", "NETWORK_DENIED")
        )

    def test_rejects_allowed_or_unrelated_denials(self):
        self.assertFalse(denial_matches("WRITE_ALLOWED", "WRITE_DENIED"))
        self.assertFalse(denial_matches("WRITE_DENIED:PermissionError\nWRITE_ALLOWED", "WRITE_DENIED"))
        self.assertFalse(denial_matches("WRITE_DENIED:OSError:2", "WRITE_DENIED"))
        self.assertFalse(denial_matches("NETWORK_DENIED:OSError:30", "NETWORK_DENIED"))
        self.assertFalse(denial_matches("", "NETWORK_DENIED"))
        self.assertFalse(denial_matches("NETWORK_DENIED:PermissionError", "WRITE_DENIED"))


class QuotaPortabilityTests(unittest.TestCase):
    def test_wrapped_signal_exit_status_maps_to_signal_number(self):
        from keel import runner

        self.assertEqual(runner._terminated_by_signal(-24), 24)
        self.assertEqual(runner._terminated_by_signal(128 + 24), 24)
        self.assertEqual(runner._terminated_by_signal(-9), 9)
        self.assertEqual(runner._terminated_by_signal(128 + 9), 9)
        self.assertIsNone(runner._terminated_by_signal(0))
        self.assertIsNone(runner._terminated_by_signal(1))
        self.assertIsNone(runner._terminated_by_signal(2))

    def test_group_rss_includes_child_in_new_session(self):
        from keel import runner

        child = (
            "import time\n"
            "buf = bytearray(48 * 1024 * 1024)\n"
            "for i in range(0, len(buf), 4096): buf[i] = 1\n"
            "print('READY', flush=True)\n"
            "time.sleep(10)\n"
        )
        script = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', {child!r}], stdout=sys.stdout)\n"
            "time.sleep(10)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            start_new_session=True,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "READY")
            deadline = time.monotonic() + 3.0
            rss_kb = 0
            while time.monotonic() < deadline:
                rss_kb = runner._sample_rss_kb(proc.pid)
                if rss_kb >= 30 * 1024:
                    break
                time.sleep(0.05)
            self.assertGreaterEqual(
                rss_kb, 30 * 1024, "sampled RSS must include group children, not only leader"
            )
        finally:
            try:
                import os, signal
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()


class LinuxKernelFlagTests(unittest.TestCase):
    def test_linux_bytecode_kernels_use_host_isa_and_darwin_does_not(self):
        from keel import platform_support

        linux = platform_support.bytecode_compile_command(
            "gcc", "k.c", "k.so", include="inc", platform="linux", openmp=True
        )
        mac = platform_support.bytecode_compile_command(
            "clang", "k.c", "k.dylib", include="inc", platform="darwin", openmp=False
        )
        self.assertIn("-march=native", linux)
        self.assertIn("-fopenmp", linux)
        self.assertNotIn("-march=native", mac)


class StartupCalibrationTests(unittest.TestCase):
    def test_local_threshold_stays_absolute_without_calibration(self):
        self.assertEqual(hot_startup_target_ms(None, ci=False), S1_HOT_TARGET_MS)
        self.assertEqual(hot_startup_target_ms(25.0, ci=False), S1_HOT_TARGET_MS)

    def test_ci_threshold_scales_with_same_machine_startup(self):
        fast = hot_startup_target_ms(25.0, ci=True)
        slow = hot_startup_target_ms(50.0, ci=True)
        self.assertEqual(fast, S1_HOT_TARGET_MS)
        self.assertAlmostEqual(slow, S1_HOT_TARGET_MS * 2.0)
        # Never below the original baseline threshold.
        self.assertGreaterEqual(hot_startup_target_ms(1.0, ci=True), S1_HOT_TARGET_MS)


class CiWorkflowDoctorTests(unittest.TestCase):
    def test_ci_workflow_runs_doctor_json_smoke(self):
        text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("\n      - name: Doctor smoke", text)
        self.assertIn("doctor", text)
        self.assertIn('"ok"', text)


if __name__ == "__main__":
    unittest.main()


class TraceCompatibilityTests(unittest.TestCase):
    def test_trace_records_opcodes_and_loop_on_all_supported_pythons(self):
        from keel.bytecode_ir import build_ir
        from keel.bytecode_trace import trace_call

        def sum_rows(rows):
            total = 0.0
            for r in rows:
                total += r["price"] * r["qty"]
            return total

        rows = [{"price": float(i), "qty": float(i % 5)} for i in range(20)]
        (result, trace) = trace_call(sum_rows, (rows,))
        self.assertAlmostEqual(result, sum(r["price"] * r["qty"] for r in rows))
        self.assertGreater(trace["event_count"], 0, trace)
        self.assertIsNotNone(trace["loop"], trace)
        self.assertIn("rows", trace["container_layouts"], trace["container_layouts"])
        ir = build_ir(sum_rows, trace)
        self.assertEqual(ir.get("schema"), "keel.m6.ir.v1", ir)
        self.assertTrue(any(i.get("op") == "field_get" for b in ir["blocks"] for i in b["instrs"]), ir)


class DotKernelVectorTests(unittest.TestCase):
    def test_dot_fast_shard_emits_guarded_openmp_simd(self):
        from tests.test_m6_vector import _make_kernel, dot_values

        _kernel, source = _make_kernel(self, dot_values, [1.0, 2.0], [3.0, 4.0])
        shard = source.split("static void keel_fast_1_shard", 1)[1]
        lines = [line.strip() for line in shard.splitlines()]
        for start in range(len(lines) - 2):
            if lines[start : start + 3] == [
                "#if defined(_OPENMP)",
                "#pragma omp simd",
                "#endif",
            ]:
                break
        else:
            self.fail("chunked shard is missing guarded omp simd")


class TraceSelectionFallbackTests(unittest.TestCase):
    def test_truncated_trace_is_reported_when_profile_top_misses_user_code(self):
        """Shared-runner wall-clock noise can push the only user function out of
        cProfile top-N; the bounded bytecode trace still knows it was truncated
        and must not be masked as `no_hotspot`."""
        import tempfile

        from keel import bytecode_opt

        tmp = Path(tempfile.mkdtemp(prefix="keel-m8-trace-fallback-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        ws = tmp / "ws"
        ws.mkdir()
        entry = ws / "app.py"
        entry.write_text("def straight(x):\n    return x + 1.0\n", encoding="utf-8")
        job = {
            "function": "straight",
            "line": 1,
            "trace": {
                "file": str(entry),
                "firstlineno": 1,
                "truncated": True,
                "loop": None,
            },
        }
        record = {
            "workspace": str(ws),
            "entry": str(entry),
            "profile": {
                "available": True,
                "top": [
                    {
                        "func": "disable",
                        "file": "<frozen importlib._bootstrap>",
                        "line": 1,
                        "self_ms": 50.0,
                    }
                ],
            },
        }
        result = bytecode_opt.cold_optimization(
            record,
            [job],
            tmp / "cache",
            "test:machine",
            {"system": "test", "machine": "arm64"},
            entry,
        )
        self.assertTrue(result.get("attempted"), result)
        opt = result["optimization"]
        self.assertEqual(opt["status"], "not_supported", opt)
        self.assertIn("truncated", opt["reason"])
        self.assertEqual(opt["function"], "straight")
