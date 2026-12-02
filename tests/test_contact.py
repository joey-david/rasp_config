import unittest
import cv2
import numpy as np

from perception.contact import displacement


class DisplacementTests(unittest.TestCase):
    def test_camera_shift_and_independent_object_shift(self):
        image = np.random.default_rng(42).integers(0, 256, (240, 320), np.uint8)
        shifted = cv2.warpAffine(image, np.float32([[1, 0, 5], [0, 1, 3]]), (320, 240))

        def jpeg(img):
            return cv2.imencode(".jpg", img)[1].tobytes()

        a = np.array([0.40, 0.40, 0.55, 0.70])
        for extra in (0, 14):
            b = a + np.tile([(5 + extra) / 320, 3 / 240], 2)
            result = displacement(jpeg(image), jpeg(shifted), a, b, [a], [b])
            self.assertIsNotNone(result)
            self.assertEqual(result["moved"], bool(extra))
        blank = jpeg(np.zeros_like(image))
        self.assertIsNone(displacement(blank, blank, a, a, [a], [a]))
