import unittest

from host.main import sum_squares


class HostTemplateTests(unittest.TestCase):
    def test_sum_squares_five(self):
        self.assertEqual(sum_squares(5), 55)

    def test_sum_squares_zero(self):
        self.assertEqual(sum_squares(0), 0)


if __name__ == "__main__":
    unittest.main()
