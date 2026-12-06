import unittest

from progress import done_fraction, progress_label


class DoneFractionTests(unittest.TestCase):
    def test_half_done(self):
        self.assertEqual(done_fraction(2, 4), 0.5)

    def test_no_items_gives_none(self):
        self.assertIsNone(done_fraction(0, 0))


class ProgressLabelTests(unittest.TestCase):
    def test_full(self):
        self.assertEqual(progress_label(1.0), "100%")

    def test_missing_value(self):
        self.assertEqual(progress_label(None), "no data")

    def test_zero_is_not_missing(self):
        # Criterion C1: zero finished items is 0%, while None means "no data".
        self.assertEqual(progress_label(0.0), "0%")


if __name__ == "__main__":
    unittest.main()
