import unittest

from stress_250 import DetectorConfig, WindowFinalizer, compare


class Deadline250Tests(unittest.TestCase):
    def test_cutoff_is_inclusive(self):
        for gaps in ((100,100), (125,125)):
            result = compare(*gaps)
            self.assertEqual(result["candidate_window"], "REV")
            self.assertTrue(result["early_unchanged"])

    def test_late_confirmation_preserves_early_but_cannot_rewrite_window(self):
        for direction in (-1,1):
            result = compare(140,140,direction)
            self.assertEqual(result["candidate_window"], "CW")
            self.assertEqual(result["baseline_window"], "REV")
            self.assertEqual(result["early_directions"], [-direction])
            self.assertTrue(result["early_unchanged"])

    def test_missing_slot_is_not_an_accepted_window(self):
        self.assertEqual(compare(100,100,missing=True), dict(usable=False, reason="missing_slot"))

    def test_timer_published_window_is_immutable(self):
        finalizer = WindowFinalizer(DetectorConfig())
        for i in range(21):
            t = i/10 if i<20 else 2.04
            finalizer.update(dict(ts=t,statusword=567,velocity=300 if i<19 else -300),
                             "CW" if i==19 else None)
        self.assertEqual(finalizer.advance(2.15)[0].prediction, "CW")
        hit, updates = finalizer.update(dict(ts=2.18,statusword=567,velocity=-300))
        self.assertEqual(hit.direction, -1)
        self.assertFalse(updates)
