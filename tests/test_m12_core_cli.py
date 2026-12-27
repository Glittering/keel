"""M12-S3: explicit `keel core run/build` entry points and status/README positioning (red first)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import read_records, run_keel

ROOT = Path(__file__).resolve().parents[1]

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

PLAIN_PYTHON = """\
print("plain python works")
"""


class CoreExplicitCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()
        self.env = {
            "KEEL_HOME": str(self.root / "home"),
            "KEEL_CACHE_DIR": str(self.root / "cache"),
            "KEEL_AOT_DIR": str(self.root / "aot"),
            "KEEL_CC": "",
            "CC": "",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def keel(self, args: list[str]):
        return run_keel(args, env_extra=self.env, cwd=self.ws, timeout=120)

    def test_core_build_then_core_run_uses_core1_native(self):
        script = self.ws / "core_fib.py"
        script.write_text(CORE_FIB, encoding="utf-8")
        out_build = self.root / "out_build"
        built = self.keel(["core", "build", str(script), "--out", str(out_build)])
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.assertIn("Core-1", built.stdout)
        rec_b = read_records(out_build)[0]
        self.assertEqual(rec_b.get("execution_backend"), "core1-native")
        self.assertIs(rec_b["core1"]["cache"]["hit"], False)

        out_run = self.root / "out_run"
        ran = self.keel(["core", "run", str(script), "--out", str(out_run)])
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        self.assertIn("55", ran.stdout)
        rec_r = read_records(out_run)[0]
        self.assertEqual(rec_r.get("execution_backend"), "core1-native")
        self.assertIs(rec_r["core1"]["cache"]["hit"], True)

    def test_core_run_rejects_non_core1_with_diagnostics_and_no_execution(self):
        script = self.ws / "plain.py"
        script.write_text(PLAIN_PYTHON, encoding="utf-8")
        out = self.root / "out_plain"
        proc = self.keel(["core", "run", str(script), "--out", str(out)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Core-1", proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout + proc.stderr, r"core\.[a-z_]+\.[a-z_]+")
        self.assertNotIn("plain python works", proc.stdout)
        self.assertFalse((out / "runs.jsonl").exists())

    def test_core_build_rejects_non_core1_without_compile_cache(self):
        script = self.ws / "plain.py"
        script.write_text(PLAIN_PYTHON, encoding="utf-8")
        out = self.root / "out_plain_build"
        proc = self.keel(["core", "build", str(script), "--out", str(out)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Core-1", proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout + proc.stderr, r"core\.[a-z_]+\.[a-z_]+")
        self.assertFalse((out / "runs.jsonl").exists())

    def test_status_puts_core1_first_and_marks_plain_python_optional(self):
        proc = self.keel(["status"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = proc.stdout
        for needle in ("keel core check", "keel core build", "keel core run", "普通 Python"):
            self.assertIn(needle, text)
        self.assertLess(text.index("keel core run"), text.index("普通 Python"))

    def test_readme_quick_start_leads_with_core1_commands(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for needle in ("keel core check", "keel core build", "keel core run", "keel core migrate"):
            self.assertIn(needle, readme)
        self.assertLess(readme.index("keel core run"), readme.index("普通 Python"))
        for legacy in ("0.19.0", "Core-1", "core1-native", "keel core check", "keel core migrate", "普通 Python"):
            self.assertIn(legacy, readme)


if __name__ == "__main__":
    unittest.main()
