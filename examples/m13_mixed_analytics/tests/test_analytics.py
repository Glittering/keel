import os
import unittest
from pathlib import Path

from host.analytics import AnalyticsRequestError, AnalyticsService, pure_python_summarize
from keel.host.core_abi import CoreLibrary


class AnalyticsUnitTests(unittest.TestCase):
    def test_pure_python_summarize_matches_expected(self):
        result = pure_python_summarize([1.0, 2.0, 3.0])
        self.assertEqual(result["count"], 3)
        self.assertAlmostEqual(result["total"], 6.0)
        self.assertAlmostEqual(result["mean"], 2.0)
        self.assertAlmostEqual(result["variance"], 14.0 / 3.0 - 4.0)
        self.assertAlmostEqual(result["third_moment"], 12.0)
        self.assertEqual((result["min"], result["max"]), (1.0, 3.0))

    def test_validation_errors_fields(self):
        from host.analytics import validate_analyze_payload

        with self.assertRaises(AnalyticsRequestError) as ctx:
            validate_analyze_payload({"values": [1, True]})
        self.assertEqual(ctx.exception.code, "validation_error")
        self.assertEqual(ctx.exception.details["field"], "values")

    def test_core1_kernel_matches_python_reference(self):
        build_dir = Path(os.environ["KEEL_PROJECT_BUILD_DIR"])
        lib = CoreLibrary.load(build_dir / "summarize" / "manifest.json")
        service = AnalyticsService(lib)
        values = [1.5, -2.0, 0.0, 4.25, 10.0]
        core = service.analyze({"values": values, "engine": "core1"})
        py = service.analyze({"values": values, "engine": "python"})
        for key in ("count", "total", "mean", "variance", "third_moment", "min", "max"):
            self.assertAlmostEqual(core[key], py[key], places=12, msg=key)


if __name__ == "__main__":
    unittest.main()
