import unittest

from skills.follow import StraightHeading


class StraightHeadingTests(unittest.TestCase):
    def test_opposes_yaw_once_per_frame_and_only_while_fresh(self):
        now = 100.0
        for rate in (-0.3, 0.0, 0.3):
            sample = dict(fresh=True, frame_at=now, dt=.1, rad_s=rate)
            heading = StraightHeading()
            self.assertEqual(heading.trim({}, 5, now - 1), 0.)
            trim = heading.trim(sample, 5, now)
            self.assertAlmostEqual(trim, max(-5, min(5, -10 * rate - 15 * rate * .1)))
            error = heading.error
            self.assertEqual(heading.trim(sample, 5, now), trim)
            self.assertEqual(heading.error, error)
            self.assertEqual(heading.trim(sample, 5, now + .3), 0)
            self.assertEqual(heading.trim(dict(sample, fresh=False), 5, now), 0)
            heading.reset()
            self.assertEqual(heading.trim(sample, 5, now), 0)
