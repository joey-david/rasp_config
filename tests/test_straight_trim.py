import math
import unittest

import cv2
import numpy as np

from perception.odometry.heading import HeadingTracker
from perception.odometry.looming import LoomingEstimator
import time

from skills.runtime import HeadingSteer, StraightHeading, TurnRate
from skills.tuning import TURN_MIN


def scene(seed=4):
    noise = np.random.default_rng(seed).integers(0, 256, (120, 160)).astype(np.uint8)
    return cv2.GaussianBlur(noise, (5, 5), 1.2)


class HeadingTrackerTests(unittest.TestCase):
    def test_yaw_survives_forward_zoom_and_a_moving_center(self):
        image, fx = scene(), 48.5
        for shift in (-4, 4):
            tracker = HeadingTracker(fx_px=fx)
            tracker.update(image, 0.0)
            moved = np.roll(image, shift, axis=1)
            # A person in the middle moving the other way must not count.
            moved[:, 60:100] = np.roll(image[:, 60:100], -3 * shift, axis=1)
            out = tracker.update(moved, 0.1)
            self.assertTrue(out["fresh"])
            # Scene drifting right means the robot turned left (negative).
            self.assertAlmostEqual(out["heading"], -shift / fx, delta=0.3 / fx)
        tracker = HeadingTracker(fx_px=fx)
        tracker.update(image, 0.0)
        zoom = cv2.warpAffine(image, cv2.getRotationMatrix2D((79.5, 59.5), 0, 1.06), (160, 120))
        self.assertAlmostEqual(tracker.update(zoom, 0.1)["heading"], 0.0, delta=0.5 / fx)


class Gauge:
    learned = None

    @staticmethod
    def straight_trim(direction="forward"):
        return 2.0 if direction == "forward" else -2.0

    def learn_straight_trim(self, trim, direction="forward"):
        self.learned = (trim, direction)


class StraightHeadingTests(unittest.TestCase):
    def test_holds_start_heading_and_hands_back_learned_balance(self):
        robot = type("Robot", (), {"power_gauge": Gauge()})()
        heading = StraightHeading(robot, limit=6.0)
        stale = dict(heading_fresh=True, heading=0.0, frame_at=0.0)
        self.assertEqual(heading.trim(stale, now=1.0), 2.0)  # stale: feedforward only
        self.assertEqual(heading.trim(dict(stale, frame_at=1.0), now=1.0), 2.0)
        drifted = dict(heading_fresh=True, heading=math.radians(-5), heading_rate=-0.2, frame_at=1.1)
        trim = heading.trim(drifted, now=1.1)
        self.assertGreater(heading.bias, 2.0)  # drifting left raises the left wheel's share
        self.assertAlmostEqual(trim, min(6.0, heading.bias + heading.KP * math.radians(5) + heading.KD * 0.2))
        self.assertEqual(heading.trim(drifted, now=1.1), trim)  # same frame: no double learning
        heading.finish()
        self.assertEqual(robot.power_gauge.learned, (heading.bias, "forward"))
        self.assertEqual(StraightHeading(robot, reverse=True).bias, -2.0)

    def test_waits_for_a_turn_to_settle_before_locking_the_heading(self):
        heading = StraightHeading(type("Robot", (), {})())
        now = time.time()
        spinning = dict(heading_fresh=True, heading=0.3, heading_rate=2.5, frame_at=now)
        self.assertEqual(heading.trim(spinning, now=now), 0.0)  # balance only, no pull-back
        self.assertIsNone(heading.ref)
        heading.trim(dict(spinning, heading=0.5, heading_rate=0.1), now=now)
        self.assertEqual(heading.ref, 0.5)  # held where it settled


class SteerRobot:
    def __init__(self):
        self.commands = []
        self.movement = self
        self.odometry = self

    def status(self):
        return {"heading_fresh": True, "heading": 0.0, "heading_rate": 0.0, "frame_at": time.time()}

    def note(self, *_, **__):
        pass

    def set_velocity(self, linear, angular, **_):
        self.commands.append((linear, angular))
        return {"ok": True}


class HeadingSteerTests(unittest.TestCase):
    def test_turns_toward_aim_and_pause_stops_commands(self):
        robot = SteerRobot()
        steer = HeadingSteer(robot, "test")
        try:
            steer.aim(math.radians(10), linear=48, floor=48, ceiling=58, limit=5)
            linear, turn = robot.commands[0]
            self.assertGreater(turn, 0)  # target to the right: speed up the left wheel
            self.assertGreaterEqual(linear - turn, 48)  # slower wheel stays at the floor
            time.sleep(0.1)
            self.assertGreater(len(robot.commands), 1)  # worker keeps steering between aims
            steer.pause()
            sent = len(robot.commands)
            time.sleep(0.1)
            self.assertEqual(len(robot.commands), sent)
        finally:
            steer.close()


class TurnRateTests(unittest.TestCase):
    def test_starts_at_floor_and_adapts_power_to_measured_rate(self):
        robot = type("Robot", (), {})()
        turn = TurnRate(robot, sign=-1, moving=False, start_power=TURN_MIN - 8)
        self.assertEqual(turn.command({}), -TURN_MIN)  # from rest: never below the floor

        def feed(rate, frames=10):
            base = time.time() - 0.15  # recent frames, 10 ms apart
            for i in range(frames):
                turn.command({"heading_fresh": True, "heading_rate": rate, "frame_at": base + i / 100}, now=turn.started + 0.1)
            return turn.power

        stalled = feed(0.0)
        self.assertGreater(stalled, TURN_MIN)  # not turning: push harder
        self.assertLess(feed(-3.0), stalled)  # turning left far too fast: back off


class ObstacleTests(unittest.TestCase):
    def test_approaching_texture_looms_and_a_still_one_does_not(self):
        image = scene(7)
        still, closing = LoomingEstimator(smoothing=1.0), LoomingEstimator(smoothing=1.0)
        still.update(image, 0.0)
        closing.update(image, 0.0)
        zoom = cv2.warpAffine(image, cv2.getRotationMatrix2D((79.5, 59.5), 0, 1.05), (160, 120))
        self.assertEqual(still.update(image, 0.1)["ttc"], [10.0] * 3)
        # 5 % growth in 0.1 s is about 2 s to contact.
        ttc = closing.update(zoom, 0.1)["ttc"]
        self.assertTrue(all(type(t) is float and 1.0 < t < 3.5 for t in ttc))

    def test_detours_toward_the_open_side_then_returns_and_flags_walls(self):
        heading = StraightHeading(type("Robot", (), {})())
        base = dict(heading_fresh=True, heading=0.0, heading_rate=0.0, ttc_fresh=True)
        now = time.time()
        heading.trim(dict(base, frame_at=now, ttc=[10, 10, 10]), now=now)
        turn = heading.trim(dict(base, frame_at=now, ttc=[1.2, 1.0, 6.0]), now=now)
        self.assertGreater(turn, 0)  # right is open: steer right
        self.assertFalse(heading.blocked)
        later = now + heading.DETOUR_HOLD_S + 0.1
        self.assertAlmostEqual(heading.trim(dict(base, frame_at=later, ttc=[10, 10, 10]), now=later), 0.0)
        heading.trim(dict(base, frame_at=later, ttc=[1.0, 1.1, 1.2]), now=later)
        self.assertTrue(heading.blocked)
