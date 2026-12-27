"""M13 Phase 2: Keel dual-layer project manifest, build, run, and test (red first)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import run_keel

SCHEMA = "keel.project.v1"

SIMPLE_KERNEL = """\
def add(a: int, b: int) -> int:
    return a + b


def main() -> int:
    value: int = add(2, 3)
    print(value)
    return 0
"""

MUL_KERNEL = """\
def mul(a: int, b: int) -> int:
    return a * b


def main() -> int:
    value: int = mul(6, 7)
    print(value)
    return 0
"""

MIXED_HOST = """\
import os
from pathlib import Path

from keel.host.core_abi import CoreLibrary

root = Path(__file__).resolve().parents[1]
build_dir = Path(os.environ.get("KEEL_PROJECT_BUILD_DIR") or root / ".keel" / "project-build")
add_lib = CoreLibrary.load(build_dir / "add" / "manifest.json")
mul_lib = CoreLibrary.load(build_dir / "mul" / "manifest.json")
print(f"add={add_lib.add(2, 3)}")
print(f"mul={mul_lib.mul(6, 7)}")
print(f"ref_add={2 + 3}")
print(f"ref_mul={6 * 7}")
"""

PURE_HOST = """\
import json
import os
import sys

print("host-ok")
print("args=" + json.dumps(sys.argv[1:]))
print("root-set=" + str(bool(os.environ.get("KEEL_PROJECT_ROOT"))))
print("build-set=" + str(bool(os.environ.get("KEEL_PROJECT_BUILD_DIR"))))
"""

EXIT_HOST = """\
import sys
print("exiting")
sys.exit(3)
"""

FAIL_HOST = """\
raise RuntimeError("host boom")
"""

TEST_PASS = """\
import os
import unittest
from pathlib import Path

from keel.host.core_abi import CoreLibrary


class ProjectKernelTests(unittest.TestCase):
    def test_add(self):
        build_dir = Path(os.environ["KEEL_PROJECT_BUILD_DIR"])
        lib = CoreLibrary.load(build_dir / "add" / "manifest.json")
        self.assertEqual(lib.add(20, 22), 42)
"""

TEST_FAIL = """\
import unittest


class FailingTests(unittest.TestCase):
    def test_fails(self):
        self.assertEqual(1, 2)
"""


def _api():
    try:
        import keel.project as project
    except Exception as exc:  # pragma: no cover - red path
        raise AssertionError(f"keel.project API 尚未实现：{type(exc).__name__}: {exc}") from exc
    return project


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def write_manifest(root: Path, data: dict, name: str = "keel.json") -> Path:
    path = root / name
    if name.endswith(".json"):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        lines = [f'schema = "{data["schema"]}"']
        if data.get("name"):
            lines.append(f'name = "{data["name"]}"')
        if data.get("host"):
            lines.append("")
            lines.append("[host]")
            lines.append(f'entry = "{data["host"]["entry"]}"')
        for kernel in data.get("kernels", []):
            lines.append("")
            lines.append("[[kernels]]")
            lines.append(f'name = "{kernel["name"]}"')
            lines.append(f'source = "{kernel["source"]}"')
        if data.get("tests"):
            lines.append("")
            lines.append("tests = [" + ", ".join(json.dumps(t) for t in data["tests"]) + "]")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class ProjectDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-proj-")
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_discover_pure_host_project(self):
        api = _api()
        write_tree(self.root, {"host/main.py": PURE_HOST})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})
        project = api.discover_project(self.root)
        self.assertEqual(project.root, self.root.resolve())
        self.assertEqual(project.name, self.root.name)
        self.assertEqual(project.host_entry, (self.root / "host/main.py").resolve())
        self.assertEqual(project.kernels, [])
        self.assertEqual(project.tests, [])
        self.assertEqual(project.manifest_path, (self.root / "keel.json").resolve())

    def test_discover_pure_core_and_mixed_multi_kernel(self):
        api = _api()
        write_tree(
            self.root,
            {
                "host/main.py": MIXED_HOST,
                "kernels/add.core": SIMPLE_KERNEL,
                "kernels/mul.py": MUL_KERNEL,
                "tests/test_kernels.py": TEST_PASS,
            },
        )
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "name": "demo",
                "host": {"entry": "host/main.py"},
                "kernels": [
                    {"name": "add", "source": "kernels/add.core"},
                    {"name": "mul", "source": "kernels/mul.py"},
                ],
                "tests": ["tests"],
            },
        )
        project = api.discover_project(self.root)
        self.assertEqual(project.name, "demo")
        self.assertEqual(project.host_entry, (self.root / "host/main.py").resolve())
        self.assertEqual([k.name for k in project.kernels], ["add", "mul"])
        self.assertEqual(project.kernels[0].source, (self.root / "kernels/add.core").resolve())
        self.assertEqual(project.kernels[1].source, (self.root / "kernels/mul.py").resolve())
        self.assertEqual(project.tests, [(self.root / "tests").resolve()])

    def test_auto_discover_kernels_and_pure_core_project(self):
        api = _api()
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL})
        write_manifest(self.root, {"schema": SCHEMA})
        project = api.discover_project(self.root)
        self.assertIsNone(project.host_entry)
        self.assertEqual([(k.name, k.source.name) for k in project.kernels], [("add", "add.core")])

    def test_discover_from_subdirectory_walks_up(self):
        api = _api()
        write_tree(self.root, {"host/main.py": PURE_HOST, "host/sub/.keep": ""})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})
        project = api.discover_project(self.root / "host" / "sub")
        self.assertEqual(project.root, self.root.resolve())

    def test_toml_manifest_is_equivalent(self):
        api = _api()
        try:
            import tomllib  # noqa: F401
        except ImportError:
            self.skipTest("current Python has no tomllib")
        write_tree(self.root, {"host/main.py": PURE_HOST, "kernels/add.core": SIMPLE_KERNEL})
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "name": "toml-demo",
                "host": {"entry": "host/main.py"},
                "kernels": [{"name": "add", "source": "kernels/add.core"}],
                "tests": ["tests"] if False else [],
            },
            name="keel.toml",
        )
        project = api.discover_project(self.root)
        self.assertEqual(project.name, "toml-demo")
        self.assertEqual(project.manifest_path.name, "keel.toml")
        self.assertEqual(project.host_entry, (self.root / "host/main.py").resolve())
        self.assertEqual([k.name for k in project.kernels], ["add"])

    def test_manifest_errors_are_structured(self):
        api = _api()
        cases = [
            (
                "bad_json",
                {"keel.json": "{not json"},
                "project.manifest.parse",
            ),
            (
                "wrong_schema",
                {"keel.json": json.dumps({"schema": "keel.project.v2"})},
                "project.manifest.schema",
            ),
            (
                "missing_schema",
                {"keel.json": json.dumps({"host": {"entry": "host/main.py"}})},
                "project.manifest.schema",
            ),
            (
                "unknown_field",
                {"keel.json": json.dumps({"schema": SCHEMA, "host": {"entry": "host/main.py"}, "bogus": 1}),
                 "host/main.py": PURE_HOST},
                "project.manifest.field",
            ),
            (
                "host_missing_entry",
                {"keel.json": json.dumps({"schema": SCHEMA, "host": {}})},
                "project.manifest.field",
            ),
            (
                "host_missing_file",
                {"keel.json": json.dumps({"schema": SCHEMA, "host": {"entry": "host/main.py"}})},
                "project.manifest.path_missing",
            ),
            (
                "kernel_missing_file",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.core"}]})},
                "project.manifest.path_missing",
            ),
            (
                "kernel_escape",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [{"name": "add", "source": "../evil.core"}]})},
                "project.manifest.path",
            ),
            (
                "kernel_absolute",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [{"name": "add", "source": "/tmp/evil.core"}]})},
                "project.manifest.path",
            ),
            (
                "kernel_bad_name",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [{"name": "1bad", "source": "kernels/add.core"}]}),
                 "kernels/add.core": SIMPLE_KERNEL},
                "project.manifest.field",
            ),
            (
                "kernel_duplicate",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [
                    {"name": "add", "source": "kernels/add.core"},
                    {"name": "add", "source": "kernels/mul.core"},
                ]}),
                 "kernels/add.core": SIMPLE_KERNEL,
                 "kernels/mul.core": MUL_KERNEL},
                "project.manifest.duplicate_kernel",
            ),
            (
                "kernel_bad_ext",
                {"keel.json": json.dumps({"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.txt"}]}),
                 "kernels/add.txt": SIMPLE_KERNEL},
                "project.manifest.kernel_extension",
            ),
            (
                "empty_project",
                {"keel.json": json.dumps({"schema": SCHEMA})},
                "project.manifest.empty",
            ),
            (
                "tests_missing",
                {"keel.json": json.dumps({"schema": SCHEMA, "host": {"entry": "host/main.py"}, "tests": ["tests"]}),
                 "host/main.py": PURE_HOST},
                "project.manifest.path_missing",
            ),
            (
                "both_manifests",
                {"keel.json": json.dumps({"schema": SCHEMA, "host": {"entry": "host/main.py"}}),
                 "keel.toml": f'schema = "{SCHEMA}"\n',
                 "host/main.py": PURE_HOST},
                "project.manifest.multiple",
            ),
        ]
        for label, files, code in cases:
            with self.subTest(label=label):
                case_root = Path(self._tmp.name) / label
                case_root.mkdir()
                write_tree(case_root, files)
                with self.assertRaises(api.ProjectError) as ctx:
                    api.discover_project(case_root)
                self.assertEqual(ctx.exception.code, code)
                self.assertTrue(str(ctx.exception))

    def test_not_found(self):
        api = _api()
        with self.assertRaises(api.ProjectNotFoundError) as ctx:
            api.discover_project(self.root)
        self.assertEqual(ctx.exception.code, "project.not_found")

    def test_auto_discover_duplicate_stem_conflict(self):
        api = _api()
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL, "kernels/add.py": SIMPLE_KERNEL})
        write_manifest(self.root, {"schema": SCHEMA})
        with self.assertRaises(api.ProjectError) as ctx:
            api.discover_project(self.root)
        self.assertEqual(ctx.exception.code, "project.manifest.duplicate_kernel")


class ProjectBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-build-")
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        self.env = {
            "KEEL_HOME": str(Path(self._tmp.name) / "home"),
            "KEEL_CACHE_DIR": str(Path(self._tmp.name) / "cache"),
            "KEEL_CC": "",
            "CC": "",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _pure_host(self):
        write_tree(self.root, {"host/main.py": PURE_HOST})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})

    def test_build_pure_host_project_does_not_compile(self):
        api = _api()
        self._pure_host()
        result = api.build_project(self.root, cc="/nonexistent-cc-should-not-run")
        self.assertEqual(result.kernels, [])
        self.assertEqual(result.host_entry, (self.root / "host/main.py").resolve())
        self.assertTrue(Path(result.build_dir).is_dir())
        meta = Path(result.build_dir) / "project_build.json"
        self.assertTrue(meta.is_file())
        payload = json.loads(meta.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "keel.m13.projectbuild.v1")
        self.assertEqual(payload["kernels"], [])

    def test_build_kernel_cache_reuse_invalidation_and_clean(self):
        api = _api()
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.core"}]})
        first = api.build_project(self.root)
        self.assertEqual(len(first.kernels), 1)
        k1 = first.kernels[0]
        self.assertEqual(k1.name, "add")
        self.assertEqual(k1.cache_status, "compiled")
        self.assertTrue(Path(k1.manifest_path).is_file())
        lib = api.CoreLibrary.load(k1.manifest_path)
        self.assertEqual(lib.add(2, 3), 5)
        hash1 = k1.library_sha256
        source_hash1 = k1.source_hash

        second = api.build_project(self.root)
        self.assertEqual(second.kernels[0].cache_status, "hit")
        self.assertEqual(second.kernels[0].library_sha256, hash1)

        kernel_path = self.root / "kernels/add.core"
        kernel_path.write_text(SIMPLE_KERNEL.replace("a + b", "a + b + 10"), encoding="utf-8")
        third = api.build_project(self.root)
        self.assertNotEqual(third.kernels[0].cache_status, "hit")
        self.assertNotEqual(third.kernels[0].source_hash, source_hash1)
        lib3 = api.CoreLibrary.load(third.kernels[0].manifest_path)
        self.assertEqual(lib3.add(2, 3), 15)

        clean = api.build_project(self.root, clean=True)
        self.assertNotEqual(clean.kernels[0].cache_status, "hit")
        self.assertEqual(clean.kernels[0].source_hash, third.kernels[0].source_hash)

    def test_build_mixed_multi_kernel_and_repeatable_artifact(self):
        api = _api()
        write_tree(
            self.root,
            {
                "host/main.py": MIXED_HOST,
                "kernels/add.core": SIMPLE_KERNEL,
                "kernels/mul.py": MUL_KERNEL,
            },
        )
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "host": {"entry": "host/main.py"},
                "kernels": [
                    {"name": "add", "source": "kernels/add.core"},
                    {"name": "mul", "source": "kernels/mul.py"},
                ],
            },
        )
        result = api.build_project(self.root)
        self.assertEqual([k.name for k in result.kernels], ["add", "mul"])
        for k in result.kernels:
            self.assertTrue(Path(k.library_path).is_file())
            self.assertIn(k.library_sha256, Path(k.manifest_path).read_text(encoding="utf-8"))
        self.assertEqual(api.CoreLibrary.load(result.kernels[0].manifest_path).add(1, 2), 3)
        self.assertEqual(api.CoreLibrary.load(result.kernels[1].manifest_path).mul(6, 7), 42)

        hashes = {k.name: k.library_sha256 for k in result.kernels}
        clean = api.build_project(self.root, clean=True)
        self.assertEqual({k.name: k.library_sha256 for k in clean.kernels}, hashes)

    def test_build_clean_removes_stale_kernel_artifacts(self):
        api = _api()
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL, "kernels/mul.core": MUL_KERNEL})
        write_manifest(
            self.root,
            {"schema": SCHEMA, "kernels": [
                {"name": "add", "source": "kernels/add.core"},
                {"name": "mul", "source": "kernels/mul.core"},
            ]},
        )
        first = api.build_project(self.root)
        self.assertTrue((Path(first.build_dir) / "mul").is_dir())
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.core"}]})
        second = api.build_project(self.root, clean=True)
        self.assertEqual([k.name for k in second.kernels], ["add"])
        self.assertFalse((Path(second.build_dir) / "mul").exists())

    def test_build_compile_failure_is_located(self):
        api = _api()
        bad = "def add(a: int, b: int) -> int:\n    return a +\n"
        write_tree(self.root, {"kernels/bad.core": bad})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "badk", "source": "kernels/bad.core"}]})
        with self.assertRaises(api.ProjectBuildError) as ctx:
            api.build_project(self.root)
        err = ctx.exception
        self.assertEqual(err.code, "project.build.compile_failed")
        self.assertEqual(err.kernel, "badk")
        self.assertEqual(Path(err.source), (self.root / "kernels/bad.core").resolve())
        text = str(err)
        self.assertIn("badk", text)
        self.assertIn("bad.core", text)
        self.assertTrue(err.hint)

    def test_build_abi_mismatch_is_distinct_error(self):
        api = _api()
        # Only main() with side effects: no exportable ABI v1 pure function.
        write_tree(self.root, {"kernels/onlymain.core": "def main() -> int:\n    print(1)\n    return 0\n"})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "onlymain", "source": "kernels/onlymain.core"}]})
        with self.assertRaises(api.ProjectBuildError) as ctx:
            api.build_project(self.root)
        err = ctx.exception
        self.assertEqual(err.code, "project.build.abi_mismatch")
        self.assertEqual(err.kernel, "onlymain")
        self.assertIn("onlymain", str(err))
        self.assertTrue(err.hint)

    def test_build_unsupported_enum_signature_is_abi_mismatch(self):
        api = _api()
        src = """\
class Shape:
    class Circle:
        radius: float
    class Rect:
        width: float


def pick(s: Shape) -> Shape:
    out: Shape = s
    return out


def main() -> int:
    return 0
"""
        write_tree(self.root, {"kernels/color.core": src})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "color", "source": "kernels/color.core"}]})
        with self.assertRaises(api.ProjectBuildError) as ctx:
            api.build_project(self.root)
        self.assertEqual(ctx.exception.code, "project.build.abi_mismatch")

    def test_build_cli_json_output(self):
        api = _api()
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.core"}]})
        proc = run_keel(["project", "build", str(self.root), "--json"], env_extra=self.env, cwd=self.root, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], "keel.m13.projectbuild.v1")
        self.assertEqual([k["name"] for k in payload["kernels"]], ["add"])
        self.assertIn("library_sha256", payload["kernels"][0])


class ProjectRunAndTestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="keel-m13-run-")
        self.root = Path(self._tmp.name) / "proj"
        self.root.mkdir()
        self.env = {
            "KEEL_HOME": str(Path(self._tmp.name) / "home"),
            "KEEL_CACHE_DIR": str(Path(self._tmp.name) / "cache"),
            "KEEL_AOT_DIR": str(Path(self._tmp.name) / "aot"),
            "KEEL_CC": "",
            "CC": "",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def keel(self, args, timeout=120):
        return run_keel(args, env_extra=self.env, cwd=self.root, timeout=timeout)

    def test_run_pure_host_args_exit_code_and_env(self):
        write_tree(self.root, {"host/main.py": PURE_HOST})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})
        proc = self.keel(["project", "run", str(self.root), "--", "alpha", "beta"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("host-ok", proc.stdout)
        self.assertIn('args=["alpha", "beta"]', proc.stdout)
        self.assertIn("root-set=True", proc.stdout)
        self.assertIn("build-set=True", proc.stdout)

        write_tree(self.root, {"host/main.py": EXIT_HOST})
        exited = self.keel(["project", "run", str(self.root)])
        self.assertEqual(exited.returncode, 3, exited.stdout + exited.stderr)
        self.assertIn("exiting", exited.stdout)

    def test_run_missing_manifest_is_readable_error(self):
        proc = self.keel(["project", "run", str(self.root)])
        self.assertNotEqual(proc.returncode, 0)
        text = proc.stdout + proc.stderr
        self.assertIn("project.not_found", text)
        self.assertNotIn("Traceback (most recent call last)", text)

    def test_run_pure_core_kernel_native(self):
        write_tree(self.root, {"kernels/add.core": SIMPLE_KERNEL})
        write_manifest(self.root, {"schema": SCHEMA, "kernels": [{"name": "add", "source": "kernels/add.core"}]})
        proc = self.keel(["project", "run", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("5", proc.stdout)

    def test_run_mixed_matches_python_reference(self):
        write_tree(
            self.root,
            {
                "host/main.py": MIXED_HOST,
                "kernels/add.core": SIMPLE_KERNEL,
                "kernels/mul.py": MUL_KERNEL,
            },
        )
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "host": {"entry": "host/main.py"},
                "kernels": [
                    {"name": "add", "source": "kernels/add.core"},
                    {"name": "mul", "source": "kernels/mul.py"},
                ],
            },
        )
        proc = self.keel(["project", "run", str(self.root)])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for expected in ("add=5", "mul=42", "ref_add=5", "ref_mul=42"):
            self.assertIn(expected, proc.stdout)

    def test_run_default_minimal_permissions_and_explicit_release(self):
        host = """\
from pathlib import Path
target = Path(__file__).resolve().parents[1] / "written.txt"
try:
    target.write_text("ok", encoding="utf-8")
    print("write-allowed")
except Exception as exc:
    print("write-denied:" + type(exc).__name__)
"""
        write_tree(self.root, {"host/main.py": host})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})
        denied = self.keel(["project", "run", str(self.root)])
        self.assertEqual(denied.returncode, 0, denied.stdout + denied.stderr)
        self.assertIn("write-denied", denied.stdout)
        self.assertFalse((self.root / "written.txt").exists())
        allowed = self.keel(["project", "run", str(self.root), "--workspace", "rw"])
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
        self.assertIn("write-allowed", allowed.stdout)
        self.assertTrue((self.root / "written.txt").exists())

    def test_run_host_failure_propagates_nonzero(self):
        write_tree(self.root, {"host/main.py": FAIL_HOST})
        write_manifest(self.root, {"schema": SCHEMA, "host": {"entry": "host/main.py"}})
        proc = self.keel(["project", "run", str(self.root)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("host boom", proc.stdout + proc.stderr)

    def test_project_test_pass_and_fail_summary(self):
        write_tree(
            self.root,
            {
                "kernels/add.core": SIMPLE_KERNEL,
                "tests/test_kernels.py": TEST_PASS,
            },
        )
        write_manifest(
            self.root,
            {
                "schema": SCHEMA,
                "kernels": [{"name": "add", "source": "kernels/add.core"}],
                "tests": ["tests"],
            },
        )
        passed = self.keel(["project", "test", str(self.root)])
        self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
        self.assertRegex(passed.stdout, r"(?i)(pass|通过|ok)")
        self.assertIn("1", passed.stdout)

        write_tree(self.root, {"tests/test_kernels.py": TEST_FAIL})
        failed = self.keel(["project", "test", str(self.root)])
        self.assertNotEqual(failed.returncode, 0)
        text = failed.stdout + failed.stderr
        self.assertIn("test_fails", text)
        self.assertRegex(text, r"(?i)(fail|失败)")


if __name__ == "__main__":
    unittest.main()
