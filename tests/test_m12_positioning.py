"""M12-S4: project positioning / portfolio document contract (red first)."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "PROJECT_POSITIONING.md"


class PositioningDocTests(unittest.TestCase):
    def test_positioning_doc_exists_and_covers_required_sections(self):
        self.assertTrue(DOC.is_file(), "docs/PROJECT_POSITIONING.md missing")
        text = DOC.read_text(encoding="utf-8")
        for needle in (
            "适合做什么",
            "不适合做什么",
            "怎么用",
            "未来前景",
            "明确优势",
            "keel core check",
            "keel core build",
            "keel core run",
            "keel core migrate",
            "Numba",
            "Cython",
            "PyPy",
            "Core-1",
            "普通 Python",
            "0.19.0",
        ):
            self.assertIn(needle, text)

    def test_positioning_doc_uses_honest_measured_facts_and_negative_conclusions(self):
        text = DOC.read_text(encoding="utf-8")
        for needle in (
            "1.23x",
            "39.38x",
            "0.66",
            "jieba",
            "1.01x",
            "2x",
            "D077",
            "D078",
            "D079",
            "array_pipeline",
            "不降低",
        ):
            self.assertIn(needle, text)

    def test_readme_links_positioning_doc(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("docs/PROJECT_POSITIONING.md", readme)


if __name__ == "__main__":
    unittest.main()
