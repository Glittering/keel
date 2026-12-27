import unittest

from host.stats import pure_summarize


class ExtraRegressionTests(unittest.TestCase):
    def test_empty_input_regression(self):
        result = pure_summarize([])
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["total"], 0.0)


if __name__ == "__main__":
    unittest.main()
