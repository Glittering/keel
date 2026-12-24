"""M3 S2 tests: test manifest, protection and unittest/pytest evidence collection."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from keel import evidence


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


GOOD_TEST = """import unittest
import app


class AppTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(app.add(1, 2), 3)

    def test_add_negative(self):
        self.assertEqual(app.add(-1, -2), -3)


if __name__ == "__main__":
    unittest.main()
"""

APP = """def add(a, b):
    return a + b
"""

WEAK_TEST = """import unittest
import app


class AppTests(unittest.TestCase):
    def test_add(self):
        self.assertTrue(True)

    def test_add_negative(self):
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
"""

FAIL_TEST = """import unittest


class FailingTests(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(1 + 1, 3)


if __name__ == "__main__":
    unittest.main()
"""


class EvidenceTestsCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="keel-evidence-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "project"
        self.tests = self.project / "tests"
        _write(self.project / "app.py", APP)
        _write(self.tests / "test_app.py", GOOD_TEST)

    def test_manifest_roundtrip_detects_modified_missing_and_added(self):
        manifest_path = self.tmp / "manifest.json"
        manifest = evidence.write_test_manifest(self.tests, manifest_path)
        self.assertEqual(manifest["schema"], evidence.TEST_MANIFEST_SCHEMA)
        self.assertIn("test_app.py", manifest["files"])
        self.assertTrue(manifest["files"]["test_app.py"].startswith("sha256:"))
        loaded = evidence.load_test_manifest(manifest_path)
        self.assertEqual(loaded, manifest["files"])

        check = evidence.check_protection(self.tests, loaded)
        self.assertTrue(check["checked"])
        self.assertTrue(check["protected"])
        self.assertEqual(check["modified"], [])
        self.assertEqual(check["missing"], [])
        self.assertEqual(check["added"], [])

        _write(self.tests / "test_new.py", "import unittest\n")
        check = evidence.check_protection(self.tests, loaded)
        self.assertTrue(check["protected"])
        self.assertEqual(check["added"], ["test_new.py"])

        _write(self.tests / "test_app.py", WEAK_TEST)
        check = evidence.check_protection(self.tests, loaded)
        self.assertFalse(check["protected"])
        self.assertEqual(check["modified"], ["test_app.py"])

        (self.tests / "test_app.py").unlink()
        check = evidence.check_protection(self.tests, loaded)
        self.assertFalse(check["protected"])
        self.assertEqual(check["missing"], ["test_app.py"])

    def test_invalid_manifest_is_rejected(self):
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({"schema": "nope", "files": {}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            evidence.load_test_manifest(bad)
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            evidence.load_test_manifest(bad)

    def test_run_unittest_discovery_reports_counts_and_passes(self):
        manifest = evidence.write_test_manifest(self.tests)
        result = evidence.run_test_suite(self.project, self.tests, manifest=manifest)
        self.assertEqual(result["runner"], "unittest", result)
        self.assertEqual(result["source"], "existing")
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertIs(result["protected"], True)
        self.assertEqual(result["modified_tests"], [])
        self.assertEqual(result["added_tests"], [])
        self.assertIn("OK", result["detail"])

    def test_failing_unittest_suite_is_recorded(self):
        _write(self.tests / "test_fail.py", FAIL_TEST)
        result = evidence.run_test_suite(self.project, self.tests)
        self.assertEqual(result["status"], "fail", result)
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["passed"], 2)
        self.assertEqual(result["errors"], 0)
        self.assertIsNone(result["protected"])
        self.assertIn("FAILED", result["detail"])

    def test_modified_test_file_is_rejected_by_protection(self):
        manifest = evidence.write_test_manifest(self.tests)
        _write(self.tests / "test_app.py", WEAK_TEST)
        result = evidence.run_test_suite(self.project, self.tests, manifest=manifest)
        self.assertEqual(result["status"], "rejected", result)
        self.assertIs(result["protected"], False)
        self.assertEqual(result["modified_tests"], ["test_app.py"])
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["passed"], 0)
        self.assertIn("test_app.py", result["detail"])
        self.assertIn("protect", result["detail"].lower())

    def test_deleted_test_file_is_rejected_by_protection(self):
        manifest = evidence.write_test_manifest(self.tests)
        (self.tests / "test_app.py").unlink()
        result = evidence.run_test_suite(self.project, self.tests, manifest=manifest)
        self.assertEqual(result["status"], "rejected", result)
        self.assertIs(result["protected"], False)
        self.assertEqual(result["missing_tests"], ["test_app.py"])

    def test_no_tests_reports_no_tests(self):
        empty = self.tmp / "empty-tests"
        empty.mkdir()
        result = evidence.run_test_suite(self.project, empty)
        self.assertEqual(result["status"], "no_tests", result)
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["passed"], 0)

    def test_pytest_output_parser_and_runner_selection(self):
        parsed = evidence.parse_pytest_output(
            "....\n1 failed, 2 passed, 1 skipped, 1 error in 0.50s\n", 1
        )
        self.assertEqual(parsed["status"], "fail")
        self.assertEqual(parsed["total"], 5)
        self.assertEqual(parsed["passed"], 2)
        self.assertEqual(parsed["failed"], 1)
        self.assertEqual(parsed["errors"], 1)
        self.assertEqual(parsed["skipped"], 1)

        passed = evidence.parse_pytest_output("3 passed in 0.02s\n", 0)
        self.assertEqual(passed["status"], "pass")
        self.assertEqual(passed["total"], 3)
        self.assertEqual(passed["passed"], 3)
        self.assertEqual(passed["failed"], 0)

        self.assertFalse(evidence.wants_pytest(self.project, self.tests))
        _write(self.tests / "conftest.py", "")
        self.assertTrue(evidence.wants_pytest(self.project, self.tests))
        with mock.patch.object(evidence, "pytest_available", return_value=True):
            self.assertEqual(evidence.choose_runner(self.project, self.tests), "pytest")
            self.assertEqual(
                evidence.choose_runner(self.project, self.tmp / "other-tests"),
                "unittest",
            )


if __name__ == "__main__":
    unittest.main()
