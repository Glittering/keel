"""M3 S4 tests: build_evidence + CLI evidence/manifest end-to-end acceptance."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from keel import codegen
from tests.helpers import EXAMPLES, perf_gate, read_records, run_keel

PASSING_TESTS = """import unittest


class SampleTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(1 + 1, 2)

    def test_sub(self):
        self.assertEqual(3 - 1, 2)


if __name__ == "__main__":
    unittest.main()
"""

WEAKENED_TESTS = """import unittest


class SampleTests(unittest.TestCase):
    def test_add(self):
        self.assertTrue(True)

    def test_sub(self):
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
"""

BASE_DOT = """def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y
    return total
"""

WRONG_DOT = """def dot(a, b):
    total = 0.0
    for x, y in zip(a, b):
        total += x * y + 1.0
    return total
"""

WRONG_42_C = """#include <stdint.h>

double keel_kernel(const double* a0, const double* a1, int64_t n) {
    (void)a0;
    (void)a1;
    (void)n;
    return 42.0;
}
"""


class EvidenceFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-evidence-flow-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.cache = self.tmp / "cache"
        self.env = {
            "KEEL_HOME": str(self.home),
            "KEEL_CACHE_DIR": str(self.cache),
        }

    def _make_tests(self, content: str = PASSING_TESTS, name: str = "tests") -> Path:
        tests = self.tmp / name
        tests.mkdir(parents=True, exist_ok=True)
        (tests / "test_app.py").write_text(content, encoding="utf-8")
        return tests

    def _manifest_for(self, tests: Path, name: str = "manifest.json") -> Path:
        manifest = self.tmp / name
        result = run_keel(["manifest", str(tests), "--out", str(manifest)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return manifest

    def _prepare_cache(self) -> dict:
        out = self.tmp / "prep-run"
        result = run_keel(
            ["run", "examples/hello_hotloop.py", "--out", str(out)],
            env_extra=self.env,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        records = read_records(out)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["optimization"]["status"], "prepared")
        return records[0]

    def _compile_wrong_kernel(self) -> Path:
        cc = codegen.find_compiler()
        if not cc:
            self.skipTest("no C compiler available")
        source = self.tmp / "wrong.c"
        source.write_text(WRONG_42_C, encoding="utf-8")
        ext = "dylib" if sys.platform == "darwin" else "so"
        library = self.tmp / f"wrong.{ext}"
        flags = ["-O2", "-ffp-contract=off", "-fPIC"]
        flags.append("-dynamiclib" if sys.platform == "darwin" else "-shared")
        subprocess.run(
            [cc, *flags, "-o", str(library), str(source)],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return library

    @perf_gate
    def test_cli_manifest_and_passing_kernel_evidence(self):
        self._prepare_cache()
        tests = self._make_tests()
        manifest = self._manifest_for(tests)
        manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest_data["schema"], "keel.m3.test-manifest.v1")
        self.assertIn("test_app.py", manifest_data["files"])

        out = self.tmp / "evidence-pass"
        result = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--out",
                str(out),
                "--tests",
                str(tests),
                "--test-manifest",
                str(manifest),
                "--bench-reps",
                "11",
                "--manual-reps",
                "13",
            ],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pass", result.stdout.lower())
        self.assertTrue((out / "evidence.json").is_file())
        self.assertTrue((out / "evidence.md").is_file())

        bundle = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["schema"], "keel.m3.evidence.v1")
        self.assertTrue(bundle["bundle_id"].startswith("e_"))
        self.assertEqual(bundle["verdict"], "pass", bundle["reasons"])
        self.assertEqual(bundle["reasons"], [])
        candidate = bundle["candidate"]
        self.assertEqual(candidate["kind"], "kernel")
        self.assertEqual(candidate["function"], "dot")
        self.assertEqual(candidate["line"], 19)
        self.assertEqual(candidate["shapes"], [[200_000], [200_000]])
        self.assertTrue(candidate["kernel_sha"].startswith("sha256:"))
        self.assertTrue(candidate["kernel_path"].endswith((".dylib", ".so")))
        self.assertEqual(bundle["baseline"]["entry"], "examples/hello_hotloop.py")
        self.assertTrue(bundle["baseline"]["code_hash"].startswith("sha256:"))

        checks = bundle["checks"]
        tests_check = checks["tests"]
        self.assertEqual(tests_check["status"], "pass", tests_check)
        self.assertEqual(tests_check["runner"], "unittest")
        self.assertEqual(tests_check["total"], 2)
        self.assertEqual(tests_check["passed"], 2)
        self.assertEqual(tests_check["failed"], 0)
        self.assertIs(tests_check["protected"], True)
        self.assertEqual(tests_check["modified_tests"], [])

        diff = checks["differential"]
        self.assertEqual(diff["status"], "pass", diff)
        self.assertEqual(diff["cases"], 3)
        self.assertEqual(diff["mismatches"], 0)
        self.assertEqual(diff["oracle"], "interpreted_python_vs_kernel")

        fuzz = checks["fuzz"]
        self.assertEqual(fuzz["status"], "pass", fuzz)
        self.assertEqual(fuzz["cases"], 12)
        self.assertEqual(fuzz["mismatches"], 0)
        self.assertEqual(fuzz["crashes"], 0)
        self.assertEqual(fuzz["guard_failures"], 0)
        self.assertGreaterEqual(fuzz["guard_rejections"], 3)

        bench = checks["bench"]
        self.assertEqual(bench["status"], "pass", bench)
        self.assertTrue(bench["accepted"])
        self.assertTrue(bench["same_machine"])
        self.assertGreaterEqual(bench["speedup"], 3.0, bench)
        self.assertEqual(bench["threshold"], 1.2)
        manual = bench["manual"]
        self.assertTrue(manual["within_tolerance"], manual)
        self.assertLessEqual(manual["relative_error_pct"], 15.0, manual)
        self.assertEqual(bundle["fallback"]["triggered"], fuzz["guard_rejections"])

        markdown = (out / "evidence.md").read_text(encoding="utf-8")
        self.assertIn(bundle["bundle_id"], markdown)
        self.assertIn("pass", markdown.lower())
        self.assertIn("dot", markdown)
        self.assertIn("Benchmark", markdown)
        self.assertIn("speedup", markdown.lower())
        self.assertIn(str(fuzz["guard_rejections"]), markdown)

    def test_cli_wrong_kernel_evidence_fails(self):
        tests = self._make_tests()
        manifest = self._manifest_for(tests)
        wrong_lib = self._compile_wrong_kernel()
        out = self.tmp / "evidence-wrong"
        result = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--out",
                str(out),
                "--tests",
                str(tests),
                "--test-manifest",
                str(manifest),
                "--kernel",
                str(wrong_lib),
                "--function",
                "dot",
                "--line",
                "19",
                "--shapes",
                "[[200000],[200000]]",
                "--bench-reps",
                "3",
                "--manual-reps",
                "3",
            ],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("fail", result.stdout.lower())
        bundle = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["verdict"], "fail")
        self.assertEqual(bundle["checks"]["tests"]["status"], "pass")
        diff = bundle["checks"]["differential"]
        self.assertEqual(diff["status"], "fail", diff)
        self.assertEqual(diff["mismatches"], 3)
        self.assertEqual(bundle["checks"]["fuzz"]["status"], "fail")
        self.assertEqual(bundle["checks"]["bench"]["status"], "fail")
        joined = " ".join(bundle["reasons"]).lower()
        self.assertIn("differential", joined)
        self.assertIn("mismatch", joined)
        markdown = (out / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("fail", markdown.lower())
        self.assertIn("mismatch", markdown.lower())
        self.assertIn("42.0", markdown)

    def test_cli_modified_tests_rejected(self):
        self._prepare_cache()
        tests = self._make_tests()
        manifest = self._manifest_for(tests)
        (tests / "test_app.py").write_text(WEAKENED_TESTS, encoding="utf-8")
        out = self.tmp / "evidence-weakened"
        result = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--out",
                str(out),
                "--tests",
                str(tests),
                "--test-manifest",
                str(manifest),
                "--bench-reps",
                "3",
                "--manual-reps",
                "3",
            ],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        bundle = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["verdict"], "fail")
        tests_check = bundle["checks"]["tests"]
        self.assertEqual(tests_check["status"], "rejected", tests_check)
        self.assertIs(tests_check["protected"], False)
        self.assertEqual(tests_check["modified_tests"], ["test_app.py"])
        self.assertEqual(tests_check["total"], 0)
        joined = " ".join(bundle["reasons"])
        self.assertIn("test protection", joined.lower())
        self.assertIn("test_app.py", joined)
        markdown = (out / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("test_app.py", markdown)
        self.assertIn("rejected", markdown)
        self.assertIn("fail", markdown.lower())

    def test_cli_patch_candidate_pass_and_fail(self):
        tests = self._make_tests()
        manifest = self._manifest_for(tests)
        base = self.tmp / "base_dot.py"
        good = self.tmp / "candidate_good.py"
        bad = self.tmp / "candidate_bad.py"
        base.write_text(BASE_DOT, encoding="utf-8")
        good.write_text(BASE_DOT, encoding="utf-8")
        bad.write_text(WRONG_DOT, encoding="utf-8")

        common = [
            "evidence",
            str(base),
            "--tests",
            str(tests),
            "--test-manifest",
            str(manifest),
            "--function",
            "dot",
            "--line",
            "1",
            "--shapes",
            "[[64],[64]]",
        ]
        out_good = self.tmp / "evidence-patch-good"
        result = run_keel(
            [*common, "--candidate", str(good), "--out", str(out_good)],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        bundle = json.loads((out_good / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["verdict"], "pass", bundle["reasons"])
        self.assertEqual(bundle["candidate"]["kind"], "patch")
        self.assertTrue(bundle["candidate"]["patch_sha"].startswith("sha256:"))
        self.assertEqual(
            bundle["checks"]["differential"]["oracle"], "baseline_vs_candidate"
        )
        self.assertEqual(bundle["checks"]["differential"]["status"], "pass")
        self.assertEqual(bundle["checks"]["fuzz"]["status"], "pass")
        self.assertEqual(bundle["checks"]["bench"]["status"], "not_applicable")

        out_bad = self.tmp / "evidence-patch-bad"
        result = run_keel(
            [*common, "--candidate", str(bad), "--out", str(out_bad)],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        bundle = json.loads((out_bad / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["verdict"], "fail")
        self.assertEqual(bundle["checks"]["differential"]["status"], "fail")
        self.assertGreaterEqual(bundle["checks"]["differential"]["mismatches"], 1)
        self.assertIn("differential", " ".join(bundle["reasons"]).lower())

    @perf_gate
    def test_cli_insufficient_evidence_when_no_tests(self):
        self._prepare_cache()
        empty = self.tmp / "empty-tests"
        empty.mkdir()
        out = self.tmp / "evidence-insufficient"
        result = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--out",
                str(out),
                "--tests",
                str(empty),
                "--bench-reps",
                "3",
                "--manual-reps",
                "3",
            ],
            env_extra=self.env,
            timeout=60,
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("insufficient_evidence", result.stdout)
        bundle = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(bundle["verdict"], "insufficient_evidence")
        self.assertEqual(bundle["checks"]["tests"]["status"], "no_tests")
        self.assertIn("test", " ".join(bundle["reasons"]).lower())
        markdown = (out / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("insufficient_evidence", markdown)

    def test_cli_usage_errors_for_bad_shapes_and_missing_cache(self):
        tests = self._make_tests()
        bad_shapes = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--tests",
                str(tests),
                "--kernel",
                str(EXAMPLES / "hello_hotloop.py"),
                "--function",
                "dot",
                "--shapes",
                "{not json",
            ],
            env_extra={**self.env, "KEEL_CACHE_DIR": str(self.tmp / "empty-cache")},
        )
        self.assertEqual(bad_shapes.returncode, 2, bad_shapes.stdout + bad_shapes.stderr)
        self.assertIn("keel evidence", bad_shapes.stderr)

        missing_cache = run_keel(
            [
                "evidence",
                "examples/hello_hotloop.py",
                "--tests",
                str(tests),
            ],
            env_extra={**self.env, "KEEL_CACHE_DIR": str(self.tmp / "empty-cache")},
        )
        self.assertEqual(
            missing_cache.returncode, 2,
            missing_cache.stdout + missing_cache.stderr,
        )
        self.assertIn("cached kernel", missing_cache.stderr.lower())


if __name__ == "__main__":
    unittest.main()
