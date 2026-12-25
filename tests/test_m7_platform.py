"""M7-S8: platform self-diagnosis (`keel doctor`), platform selection and release checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO, run_keel


def _fake_bin(base: Path) -> Path:
    bindir = base / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    cc = bindir / "cc"
    cc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cc.chmod(cc.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bindir


class DoctorTests(unittest.TestCase):
    def _doctor(self, env: dict[str, str], args: list[str] | None = None):
        cp = run_keel(["doctor", *(args or [])], env_extra=env, timeout=30.0)
        return cp

    def _checks(self, data: dict) -> dict[str, dict]:
        return {str(item.get("id")): item for item in data.get("checks", [])}

    def test_doctor_reports_machine_readable_checks_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bindir = _fake_bin(base)
            cache = base / "cache"
            env = {
                "PATH": str(bindir) + os.pathsep + "/usr/bin:/bin",
                "KEEL_CC": "",
                "KEEL_CACHE_DIR": str(cache),
                "KEEL_AOT_DIR": "",
            }
            completed = self._doctor(env)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            data = json.loads(completed.stdout)
            self.assertEqual(data.get("schema"), "keel.m7.doctor.v1")
            self.assertIs(data.get("ok"), True)
            checks = self._checks(data)
            for required in (
                "python_version",
                "platform",
                "compiler",
                "cache_dir",
                "sandbox",
                "aot_dir",
                "bytecode_schema",
            ):
                self.assertIn(required, checks, required)
                self.assertIn("ok", checks[required], required)
                self.assertIn("detail", checks[required], required)
            self.assertIs(checks["compiler"]["ok"], True)
            self.assertIn("cc", str(checks["compiler"]["detail"]))
            self.assertIs(checks["cache_dir"]["ok"], True)
            self.assertTrue(cache.exists())
            self.assertIn(sys.version.split()[0], str(checks["python_version"]["detail"]))
            self.assertIn("keel.m6.cache.v2", str(checks["bytecode_schema"]["detail"]))
            self.assertIn(checks["sandbox"].get("status"), ("ok", "warn"))

    def test_doctor_missing_compiler_fails_with_chinese_repair_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            empty_bin = base / "empty-bin"
            empty_bin.mkdir()
            env = {
                "PATH": str(empty_bin),
                "KEEL_CC": "",
                "KEEL_CACHE_DIR": str(base / "cache"),
                "KEEL_AOT_DIR": "",
            }
            completed = self._doctor(env)
            self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
            data = json.loads(completed.stdout)
            self.assertIs(data.get("ok"), False)
            checks = self._checks(data)
            compiler = checks["compiler"]
            self.assertIs(compiler["ok"], False)
            hint = str(compiler.get("hint") or "")
            self.assertTrue(
                "编译器" in hint and ("安装" in hint or "xcode-select" in hint),
                hint,
            )
            self.assertIn("sandbox", checks)

    def test_doctor_unwritable_cache_dir_fails_with_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bindir = _fake_bin(base)
            blocker = base / "blocker"
            blocker.write_text("not a directory", encoding="utf-8")
            env = {
                "PATH": str(bindir) + os.pathsep + "/usr/bin:/bin",
                "KEEL_CC": "",
                "KEEL_CACHE_DIR": str(blocker / "cache"),
                "KEEL_AOT_DIR": "",
            }
            completed = self._doctor(env)
            self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
            data = json.loads(completed.stdout)
            self.assertIs(data.get("ok"), False)
            checks = self._checks(data)
            cache = checks["cache_dir"]
            self.assertIs(cache["ok"], False)
            hint = str(cache.get("hint") or "")
            self.assertIn("缓存", hint)

    def test_doctor_reports_aot_directory_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bindir = _fake_bin(base)
            env = {
                "PATH": str(bindir) + os.pathsep + "/usr/bin:/bin",
                "KEEL_CC": "",
                "KEEL_CACHE_DIR": str(base / "cache"),
                "KEEL_AOT_DIR": "",
            }
            missing = base / "missing-aot"
            completed = self._doctor(env, ["--aot", str(missing)])
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            data = json.loads(completed.stdout)
            aot = self._checks(data)["aot_dir"]
            self.assertIs(aot["ok"], False)
            self.assertIn("AOT", str(aot.get("hint") or ""))

            aot_dir = base / "aot"
            aot_dir.mkdir()
            kernel = aot_dir / "kernel-f-abc.dylib"
            kernel.write_bytes(b"fake-kernel-bytes")
            digest = hashlib.sha256(kernel.read_bytes()).hexdigest()
            manifest = {
                "schema": "keel.m7.aot.v1",
                "entries": [
                    {
                        "function": "f",
                        "kernel_file": kernel.name,
                        "kernel_sha256": digest,
                    }
                ],
            }
            (aot_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            env2 = dict(env, KEEL_AOT_DIR=str(aot_dir))
            completed = self._doctor(env2)
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            data = json.loads(completed.stdout)
            aot = self._checks(data)["aot_dir"]
            self.assertIs(aot["ok"], True)
            self.assertIn("1", str(aot["detail"]))


class PlatformSupportTests(unittest.TestCase):
    def test_shared_library_names_and_flags_per_platform(self):
        try:
            from keel import platform_support
        except ImportError as exc:  # red test before implementation
            self.fail(f"keel.platform_support missing: {exc}")
        self.assertEqual(platform_support.library_suffix("darwin"), ".dylib")
        self.assertEqual(platform_support.library_suffix("linux"), ".so")
        self.assertEqual(
            platform_support.library_path(Path("/tmp/out"), "kernel", "darwin").name,
            "kernel.dylib",
        )
        self.assertEqual(
            platform_support.library_path(Path("/tmp/out"), "kernel", "linux").name,
            "kernel.so",
        )
        mac = platform_support.kernel_compile_command(
            "clang", Path("k.c"), Path("k.dylib"), platform="darwin"
        )
        self.assertIn("-dynamiclib", mac)
        self.assertNotIn("-shared", mac)
        self.assertIn("-ffp-contract=off", mac)
        lin = platform_support.kernel_compile_command(
            "clang", Path("k.c"), Path("k.so"), platform="linux"
        )
        self.assertIn("-shared", lin)
        self.assertNotIn("-dynamiclib", lin)
        bc_mac = platform_support.bytecode_compile_command(
            "clang",
            Path("b.c"),
            Path("b.dylib"),
            include="/usr/include/python3.13",
            platform="darwin",
        )
        self.assertIn("-dynamiclib", bc_mac)
        self.assertIn("-undefined", bc_mac)
        self.assertIn("dynamic_lookup", bc_mac)
        self.assertNotIn("-ldl", bc_mac)
        self.assertIn("-fno-strict-aliasing", bc_mac)
        bc_lin = platform_support.bytecode_compile_command(
            "clang",
            Path("b.c"),
            Path("b.so"),
            include="/usr/include/python3.13",
            platform="linux",
        )
        self.assertIn("-shared", bc_lin)
        self.assertIn("-ldl", bc_lin)
        self.assertIn("-lm", bc_lin)
        self.assertNotIn("-dynamiclib", bc_lin)

    def test_linux_sandbox_bwrap_probe_or_fallback(self):
        from keel.sandbox import build_sandbox

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            prev = None
            plan_linux = build_sandbox(
                ["python3", "-c", "pass"],
                workspace=ws,
                writable_dir=ws,
                platform="linux",
                which=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
            )
            self.assertEqual(plan_linux.strength, "full")
            self.assertEqual(plan_linux.kind, "linux-bwrap")
            plan_fallback = build_sandbox(
                ["python3", "-c", "pass"],
                workspace=ws,
                writable_dir=ws,
                platform="linux",
                which=lambda name: None,
            )
            self.assertEqual(plan_fallback.strength, "none")
            self.assertTrue(plan_fallback.warn)
            if not sys.platform.startswith("linux"):
                self.skipTest("actual bwrap probe only runs on Linux")
            real = build_sandbox(
                ["python3", "-c", "pass"], workspace=ws, writable_dir=ws, platform="linux"
            )
            self.assertIn(real.kind, ("linux-bwrap", "none"))


class CiWorkflowTests(unittest.TestCase):
    def test_ci_workflow_covers_macos_linux_and_python_matrix(self):
        path = REPO / ".github" / "workflows" / "ci.yml"
        self.assertTrue(path.is_file(), f"missing {path}")
        text = path.read_text(encoding="utf-8")
        for required in (
            "macos-latest",
            "ubuntu-latest",
            "3.12",
            "3.13",
            "3.14",
            "actions/checkout",
            "actions/setup-python",
            "pip install",
            "unittest discover -s tests",
            "bench/run_ci.sh",
        ):
            self.assertIn(required, text)
        self.assertRegex(text, r"(?m)^name:\s*\S+")
        self.assertRegex(text, r"(?m)^on:\s*$")
        self.assertRegex(text, r"(?m)^jobs:\s*$")
        self.assertTrue((REPO / "bench" / "run_ci.sh").is_file())
        self.assertTrue(os.access(REPO / "bench" / "run_ci.sh", os.X_OK))

        try:
            import yaml  # type: ignore
        except Exception:
            yaml = None
        if yaml is not None:
            parsed = yaml.safe_load(text)
            self.assertIsInstance(parsed, dict)
            self.assertIn("jobs", parsed)
            matrix = (
                parsed["jobs"]["test"]["strategy"]["matrix"]
                if "test" in parsed["jobs"]
                else None
            )
            self.assertIsNotNone(matrix)
            self.assertEqual(set(matrix["os"]), {"macos-latest", "ubuntu-latest"})
            self.assertEqual(set(map(str, matrix["python-version"])), {"3.12", "3.13", "3.14"})


class ReleaseDocsTests(unittest.TestCase):
    def test_version_is_consistent_and_docs_cover_m7_features(self):
        import tomllib

        from keel import __version__

        pyproject = tomllib.loads((REPO / "python" / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], "0.18.0")
        self.assertEqual(__version__, "0.18.0")
        from keel import cli

        self.assertIn("0.18.0", cli.STAGE)
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for needle in (
            "0.18.0",
            "keel doctor",
            "keel optimize",
            "--aot",
            "--profile-startup",
            "macOS",
            "Linux",
            "已知限制",
            "支持矩阵",
        ):
            self.assertIn(needle, readme)
        self.assertRegex(readme, r"支持矩阵[\s\S]{0,400}macOS[\s\S]{0,400}Linux")


if __name__ == "__main__":
    unittest.main()