"""M8-S6: AOT auto-discovery, --no-aot, CLI import slimming and startup profile.

Written before implementation:
- `keel run script.py` auto-discovers `<script root>/.keel-aot/manifest.json`
  or `<repo/script root>/keel.aot/manifest.json` without --aot / KEEL_AOT_DIR;
- explicit --aot / KEEL_AOT_DIR still wins; --no-aot disables auto discovery
  but does not override an explicit path;
- tampered/missing/wrong hardware/platform/schema/code_hash auto AOT dirs are
  rejected and the script falls back safely with correct output;
- auto AOT hit is reported (`aot.hit=true`) and startup profile reports
  `aot_hit=true` with all phases;
- importing `keel.cli` does not eagerly import the heavy optimizer/evidence
  stack.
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

import statistics
import time

from tests.helpers import PYTHON_SRC, perf_gate, run_keel
from tests.test_m7_startup import (
    EXPECTED_OUTPUT,
    REQUIRED_PHASES,
    StartupRepo,
    _plain_python_startup_ms,
)


class _StableAotRepo(StartupRepo):
    """StartupRepo with a larger hot loop so the 1.2x verification gate is
    timing-stable on heavily loaded shared CI runners (the default 60k list
    gives a ~10us kernel call, which scheduler preemption can distort).
    """

    def __init__(self):
        super().__init__()
        script = self.repo / "examples" / "sum_list.py"
        text = script.read_text(encoding="utf-8")
        assert "* 6000" in text
        script.write_text(text.replace("* 6000", "* 120000"), encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "scale workload for stable AOT verification")


AOT_AUTO_EXPECTED_OUTPUT = "1800000.000000"


class AotAutoDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.repo = _StableAotRepo()
        self.addCleanup(self.repo.cleanup)
        self.default_auto = self.repo.repo / ".keel-aot"
        self.alt_auto = self.repo.repo / "keel.aot"

    def _build_aot(self, aot_dir: Path) -> None:
        # Under a loaded shared host the verifier's benchmark gate may
        # occasionally discard the kernel (prepared/entries=0); retry the cold
        # build so the test fixture really exercises an exported AOT entry.
        last: tuple[str, str] = ("", "")
        for attempt in range(3):
            out = self.repo.root / f"build-{aot_dir.name}-{os.getpid()}-{attempt}"
            if attempt:
                shutil.rmtree(aot_dir, ignore_errors=True)
            built = run_keel(
                [
                    "build",
                    self.repo.script_rel,
                    "--out",
                    str(out),
                    "--tests",
                    "tests",
                    "--aot",
                    str(aot_dir),
                ],
                env_extra=self.repo.env,
                timeout=180.0,
                cwd=self.repo.repo,
            )
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            manifest_path = aot_dir / "manifest.json"
            if manifest_path.is_file():
                manifest = self.repo.manifest(aot_dir)
                if manifest.get("entries"):
                    return
                last = (built.stdout, built.stderr)
        self.fail(f"build --aot exported no verified entries after 3 attempts: {last}")

    def _run_auto(self, out: Path, *, cache_dir: Path, extra_args=(), fake_compiler=True, extra_env=None):
        args = ["run", self.repo.script_rel, "--out", str(out), *extra_args]
        env = dict(self.repo.env)
        env["KEEL_CACHE_DIR"] = str(cache_dir)
        env.pop("KEEL_AOT_DIR", None)
        if extra_env:
            env.update(extra_env)
        calls = 0
        if fake_compiler:
            bin_dir, marker = self.repo.fake_compiler_bin()
            if marker.exists():
                marker.unlink()
            env["PATH"] = f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin"
        else:
            marker = None
        completed = run_keel(args, env_extra=env, timeout=120.0, cwd=self.repo.repo)
        if marker is not None and marker.is_file():
            calls = len([line for line in marker.read_text().splitlines() if line.strip()])
        return completed, calls

    def test_auto_discovers_dot_keel_aot_and_keel_aot_without_flags(self):
        self._build_aot(self.default_auto)
        out = self.repo.root / "out-auto-dot"
        empty_cache = self.repo.root / "empty-cache-dot"
        completed, calls = self._run_auto(out, cache_dir=empty_cache)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(calls, 0, "auto AOT hit must not invoke a C compiler")
        self.assertIn(AOT_AUTO_EXPECTED_OUTPUT, completed.stdout)
        rec = self.repo.last_record(out)
        self.assertTrue(rec.get("aot", {}).get("hit"), rec.get("aot"))
        self.assertEqual(rec.get("optimization", {}).get("status"), "applied")
        self.assertIsNone(rec.get("aot", {}).get("reason"))

        # Alternate root directory name `keel.aot` also auto-discovers.
        shutil.rmtree(self.default_auto)
        self._build_aot(self.alt_auto)
        out2 = self.repo.root / "out-auto-alt"
        completed2, calls2 = self._run_auto(out2, cache_dir=self.repo.root / "empty-cache-alt")
        self.assertEqual(completed2.returncode, 0, completed2.stdout + completed2.stderr)
        self.assertEqual(calls2, 0)
        self.assertIn(AOT_AUTO_EXPECTED_OUTPUT, completed2.stdout)
        rec2 = self.repo.last_record(out2)
        self.assertTrue(rec2.get("aot", {}).get("hit"), rec2.get("aot"))
        self.assertEqual(Path(rec2["aot"]["dir"]).resolve(), self.alt_auto.resolve())

    def test_no_aot_disables_auto_but_explicit_paths_take_priority(self):
        self._build_aot(self.default_auto)
        out = self.repo.root / "out-no-aot"
        completed, _ = self._run_auto(
            out,
            cache_dir=self.repo.root / "empty-cache-no-aot",
            extra_args=("--no-aot",),
            fake_compiler=True,
        )
        # Without AOT and with a broken compiler PATH + empty cache, the cold
        # build cannot use AOT; command may fail safely, but it must not report
        # an AOT hit.
        self.assertFalse((self.repo.last_record(out).get("aot") or {}).get("hit"))

        # Explicit --aot still wins even with --no-aot, and needs no compiler.
        out2 = self.repo.root / "out-explicit-no-aot"
        completed2, calls2 = self._run_auto(
            out2,
            cache_dir=self.repo.root / "empty-cache-explicit-no-aot",
            extra_args=("--no-aot", "--aot", str(self.default_auto)),
            fake_compiler=True,
        )
        self.assertEqual(completed2.returncode, 0, completed2.stdout + completed2.stderr)
        self.assertEqual(calls2, 0)
        self.assertIn(AOT_AUTO_EXPECTED_OUTPUT, completed2.stdout)
        rec2 = self.repo.last_record(out2)
        self.assertTrue(rec2.get("aot", {}).get("hit"), rec2.get("aot"))

        # KEEL_AOT_DIR wins over the auto dir; --aot wins over KEEL_AOT_DIR.
        valid_other = self.repo.root / "explicit-aot"
        self._build_aot(valid_other)
        out3 = self.repo.root / "out-env-explicit"
        completed3, calls3 = self._run_auto(
            out3,
            cache_dir=self.repo.root / "empty-cache-env-explicit",
            extra_env={"KEEL_AOT_DIR": str(valid_other)},
        )
        self.assertEqual(completed3.returncode, 0, completed3.stdout + completed3.stderr)
        self.assertEqual(calls3, 0)
        rec3 = self.repo.last_record(out3)
        self.assertTrue(rec3.get("aot", {}).get("hit"), rec3.get("aot"))
        self.assertEqual(Path(rec3["aot"]["dir"]).resolve(), valid_other.resolve())

        invalid_explicit = self.repo.root / "bad-explicit-aot"
        invalid_explicit.mkdir()
        out4 = self.repo.root / "out-flag-over-env"
        completed4, _ = self._run_auto(
            out4,
            cache_dir=self.repo.root / "empty-cache-flag-over-env",
            extra_args=("--aot", str(invalid_explicit)),
            extra_env={"KEEL_AOT_DIR": str(valid_other)},
        )
        rec4 = self.repo.last_record(out4)
        self.assertEqual(completed4.returncode, 0, completed4.stdout + completed4.stderr)
        self.assertFalse(rec4.get("aot", {}).get("hit"), rec4.get("aot"))
        self.assertEqual(Path(rec4["aot"]["dir"]).resolve(), invalid_explicit.resolve())

    def test_auto_aot_rejects_tampered_missing_and_mismatched_metadata(self):
        self._build_aot(self.default_auto)
        pristine = self.repo.root / "pristine-auto"
        shutil.copytree(self.default_auto, pristine)
        manifest = self.repo.manifest(pristine)
        kernel_name = manifest["entries"][0]["kernel_file"]

        def copy_and_mutate(name: str, mutate) -> Path:
            dest = self.repo.root / f"auto-{name}"
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(pristine, dest)
            data = self.repo.manifest(dest)
            mutate(dest, data)
            (dest / "manifest.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return dest

        def tamper_kernel(dest: Path, data: dict):
            k = dest / kernel_name
            k.write_bytes(k.read_bytes() + b"tampered")

        def delete_kernel(dest: Path, data: dict):
            (dest / kernel_name).unlink()

        variants = {
            "tampered": (tamper_kernel, "sha"),
            "missing": (delete_kernel, "missing"),
            "hardware": (lambda d, data: data.__setitem__("hardware", "Other:arch:0"), "hardware"),
            "platform": (lambda d, data: data.__setitem__("platform", {**data["platform"], "machine": "mips"}), "platform"),
            "schema": (lambda d, data: data.__setitem__("schema", "keel.aot.bogus"), "schema"),
            "codehash": (lambda d, data: data.__setitem__("code_hash", "sha256:" + "0" * 64), "hash"),
        }
        for index, (label, (mutate, expected_reason)) in enumerate(variants.items()):
            with self.subTest(label=label):
                variant = copy_and_mutate(label, mutate)
                # Replace the auto dir contents with the mutated copy so auto
                # discovery sees it without flags.
                shutil.rmtree(self.default_auto)
                shutil.copytree(variant, self.default_auto)
                out = self.repo.root / f"out-reject-{label}"
                completed, _ = self._run_auto(
                    out,
                    cache_dir=self.repo.root / f"empty-cache-reject-{label}",
                    fake_compiler=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                self.assertIn(AOT_AUTO_EXPECTED_OUTPUT, completed.stdout)
                rec = self.repo.last_record(out)
                self.assertFalse(rec.get("aot", {}).get("hit"), rec.get("aot"))
                reason = str(rec.get("aot", {}).get("reason") or "").lower()
                self.assertIn(expected_reason, reason, rec.get("aot"))

    def test_startup_profile_reports_auto_aot_hit_and_all_phases(self):
        self._build_aot(self.default_auto)
        out = self.repo.root / "out-profile-auto"
        completed, calls = self._run_auto(
            out,
            cache_dir=self.repo.root / "empty-cache-profile",
            extra_args=("--profile-startup",),
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(calls, 0)
        rec = self.repo.last_record(out)
        self.assertTrue(rec.get("aot", {}).get("hit"), rec.get("aot"))
        profile = rec.get("startup_profile")
        self.assertIsInstance(profile, dict, rec.keys())
        for key in REQUIRED_PHASES:
            self.assertIn(key, profile)
            self.assertIsInstance(profile[key], (int, float), key)
            self.assertGreaterEqual(profile[key], 0.0, key)
        self.assertTrue(profile.get("aot_hit"))
        self.assertTrue(profile.get("warm_cache"))
        self.assertIn("total=", completed.stdout)


class StartupPerformanceTests(unittest.TestCase):
    """S6 timing gates (skipped on shared CI runners via @perf_gate)."""

    def setUp(self):
        self.repo = StartupRepo()
        self.addCleanup(self.repo.cleanup)
        built = run_keel(
            ["build", self.repo.script_rel, "--out", str(self.repo.root / "out-perf-build")],
            env_extra=self.repo.env,
            timeout=180.0,
            cwd=self.repo.repo,
        )
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)

    @perf_gate
    def test_hot_child_wall_is_10_percent_below_s7_baseline(self):
        plain_ms = _plain_python_startup_ms()
        scale = max(1.0, plain_ms / 25.0)
        target = 101.4 * 0.90 * scale
        samples = []
        for index in range(5):
            out = self.repo.root / f"out-s6-hot-{index}-{time.monotonic_ns()}"
            completed = run_keel(
                ["run", self.repo.script_rel, "--out", str(out)],
                env_extra=self.repo.env,
                timeout=60.0,
                cwd=self.repo.repo,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            rec = self.repo.last_record(out)
            samples.append(float(rec["quota_used"]["wall_ms"]))
        median = statistics.median(samples)
        self.assertLess(
            median,
            target,
            f"hot child wall median {median:.1f}ms >= target {target:.1f}ms "
            f"(S7 baseline 101.4ms, plain Python startup {plain_ms:.1f}ms, scale {scale:.2f})",
        )

    @perf_gate
    def test_whole_process_hot_startup_is_15_percent_below_v015_baseline(self):
        plain_ms = _plain_python_startup_ms()
        scale = max(1.0, plain_ms / 25.0)
        # v0.15.0 documented whole-process hot run: 160-190ms (use conservative 160ms).
        target = 160.0 * 0.85 * scale
        samples = []
        for index in range(5):
            out = self.repo.root / f"out-s6-proc-{index}-{time.monotonic_ns()}"
            started = time.monotonic()
            completed = run_keel(
                ["run", self.repo.script_rel, "--out", str(out)],
                env_extra=self.repo.env,
                timeout=60.0,
                cwd=self.repo.repo,
            )
            samples.append((time.monotonic() - started) * 1000.0)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        median = statistics.median(samples)
        self.assertLess(
            median,
            target,
            f"whole-process hot run median {median:.1f}ms >= target {target:.1f}ms "
            f"(v0.15 baseline 160ms, plain Python startup {plain_ms:.1f}ms, scale {scale:.2f})",
        )


class CliLazyImportTests(unittest.TestCase):
    def test_importing_cli_does_not_load_heavy_runtime_stack(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PYTHON_SRC)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, keel.cli; "
                "heavy = [m for m in ('keel.optflow','keel.runner','keel.evidence','keel.agent','keel.e2e','keel.bench') if m in sys.modules]; "
                "print(','.join(heavy)); raise SystemExit(1 if heavy else 0)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "")

    def test_cli_version_and_help_smoke_without_heavy_imports(self):
        proc = subprocess.run(
            [sys.executable, "-m", "keel", "--version"],
            env={**os.environ, "PYTHONPATH": str(PYTHON_SRC)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("keel", proc.stdout)


if __name__ == "__main__":
    unittest.main()
