"""Byline tier rules (pure)."""
import unittest

from mn import authorship as a


class BylineTest(unittest.TestCase):
    def test_tiers(self):
        cases = [
            (('coco', 0, 0), 0), (('coco', 5, 0), 0), (('coco', 2, 1), 0),
            (('coco', 3, 1), 1), (('coco', 3, 2), 2), (('coco', 0, 2), 2),
            (('human', 0, 0), 3), (('human', 9, 4), 3),
        ]
        for args, tier in cases:
            self.assertEqual(a.byline(*args), a.BYLINES[tier], args)

    def test_date_line(self):
        import time
        stamp = time.mktime((2026, 11, 7, 12, 0, 0, 0, 0, -1))
        self.assertEqual(a.date_line(stamp), 'November 7, 2026')


if __name__ == '__main__':
    unittest.main()
