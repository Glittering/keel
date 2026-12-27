import os
import unittest
from pathlib import Path

from host.stats import STAT_KEYS, core1_summarize, pure_summarize


VALUES = [1.5, -2.0, 0.0, 4.25, 10.0]


class StatsTests(unittest.TestCase):
    def test_pure_stats_reference(self):
        result = pure_summarize(VALUES)
        self.assertEqual(result["count"], 5)
        self.assertAlmostEqual(result["total"], 13.75, places=12)
        self.assertAlmostEqual(result["mean"], 2.75, places=12)
        self.assertEqual((result["min"], result["max"]), (-2.0, 10.0))

    def test_core1_matches_python_reference(self):
        build_dir = Path(os.environ["KEEL_PROJECT_BUILD_DIR"])
        manifest = build_dir / "summarize" / "manifest.json"
        if not manifest.is_file():
            self.skipTest("kernel not built")
        from keel.host.core_abi import CoreLibrary

        lib = CoreLibrary.load(manifest)
        core = core1_summarize(VALUES, lib)
        py = pure_summarize(VALUES)
        for key in STAT_KEYS:
            if key == "count":
                self.assertEqual(core[key], py[key])
            else:
                self.assertAlmostEqual(core[key], py[key], places=10, msg=key)


if __name__ == "__main__":
    unittest.main()
