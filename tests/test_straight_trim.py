import time
import unittest

import cv2
import numpy as np

from perception.odometry.angular import AngularSpeedEstimator
from skills.follow import straight_trim


class StraightTravelTests(unittest.TestCase):
    def test_background_direction_and_moving_center(self):
        image = np.random.default_rng(4).integers(0, 256, (120, 160), np.uint8)
        now = time.time()
        for shift in (-3, 0, 3):
            estimator = AngularSpeedEstimator(fx_px=48.5)
            estimator.update(image, now-.1)
            moved = np.roll(image, shift, axis=1)
            moved[:, 50:110] = np.roll(image[:, 50:110], 7, axis=1)
            out = estimator.update(moved, now)
            self.assertAlmostEqual(out["background_dx"], shift, delta=.25)
            sample = dict(fresh=True, frame_at=now, dt=.1,
                          background_yaw_rate=-out["background_dx"]/4.85)
            trim = straight_trim(sample, now-1, 3.)
            self.assertAlmostEqual(trim, 4*shift/4.85, delta=.22)
            self.assertEqual(straight_trim(sample, now, 3.), 0.)
            self.assertEqual(straight_trim(dict(sample,fresh=False), now-1, 3.), 0.)
        estimator = AngularSpeedEstimator()
        estimator.update(image, now-.1)
        zoom = cv2.warpAffine(image,cv2.getRotationMatrix2D((80,60),0,1.08),(160,120))
        self.assertIsNone(estimator.update(zoom,now)["background_dx"])
