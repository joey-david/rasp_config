import importlib.util
from pathlib import Path
import sys
import unittest
import time
from unittest.mock import Mock, patch

from hardware.motion import Motion


class FakeMotors:
    def __init__(self):
        self.last = (0, 0)
        self.closed = False

    def drive(self, left, right):
        self.last = (left, right)

    def close(self):
        self.closed = True

    def status(self):
        return {"backend": "fake", "last": self.last, "claimed": not self.closed}


class MotionTests(unittest.TestCase):
    @patch("hardware.motion.WATCHDOG_SECONDS", 0.05)
    def test_watchdog_stops_a_stale_command(self):
        backend = FakeMotors()
        motion = Motion(backend)
        try:
            motion.set_velocity(35, 0)
            time.sleep(0.25)
            self.assertEqual(backend.last, (0.0, 0.0))
            self.assertEqual(motion.direction, "stopped")
        finally:
            motion.close()

    def test_events_keep_applied_pulse_and_stop_between_polls(self):
        motion = Motion(FakeMotors())
        try:
            motion.set_velocity(35, 10, action_id=7)
            motion.stop()
            self.assertEqual(motion.backend.last, (0, 0))
            start, end = motion.events()["events"]
            motion.record_shift(start["event_id"], {"fresh": True, "dx": 2})
            self.assertEqual(motion.events()["events"][0]["observed_shift"]["dx"], 2)
            self.assertEqual(start["applied"], (45, 25))
            self.assertEqual(end["applied"], (0, 0))
            self.assertEqual((start["action_id"], end["action_id"]), (7, 7))
            self.assertEqual(motion.events(start["event_id"])["events"], [end])
        finally:
            motion.close()

    def test_partial_write_disables_driver_until_restart(self):
        spec = importlib.util.spec_from_file_location("test_gpio_backend", Path(__file__).resolve().parents[1] / "hardware/motors.py")
        module = importlib.util.module_from_spec(spec)
        gpio = Mock()
        with patch.dict(sys.modules, {"lgpio": gpio}):
            spec.loader.exec_module(module)
        for fail_at in (1, 2):
            driver = module.Motors()
            driver.drive(20, 20)
            gpio.tx_pwm.side_effect = [None] * (fail_at - 1) + [OSError("PWM failure")]
            with self.assertRaises(OSError):
                driver.drive(35, 35)
            gpio.gpio_write.assert_called_with(driver.handle, driver.cfg["standby"], 0)
            gpio.tx_pwm.side_effect = None
            driver.stop()
            with self.assertRaises(RuntimeError):
                driver.drive(20, 20)
            driver.close()

    def test_old_frame_cannot_start_or_refresh_motion(self):
        motion = Motion(FakeMotors())
        try:
            frame = {"frame_id": 7, "deadline": time.monotonic() + 1}
            motion.set_velocity(30, 0, observation=frame)
            frame["deadline"] = time.monotonic() - .1
            reply = motion.set_velocity(30, 0, observation=frame)
            self.assertFalse(reply["ok"])
            self.assertEqual(motion.backend.last, (0, 0))
            event = motion.events()["events"][-1]
            self.assertEqual(event["observation"]["frame_id"], 7)
            self.assertEqual(event["veto"], "expired observation")
        finally:
            motion.close()

    def test_nonfinite_command_never_reaches_wheels(self):
        backend = FakeMotors()
        motion = Motion(backend)
        try:
            for value in (float("nan"), float("inf"), -float("inf")):
                with self.assertRaises(ValueError):
                    motion.tank(10, value)
                self.assertEqual(backend.last, (0, 0))
        finally:
            motion.close()

    def test_power_cap_scales_both_wheels_to_keep_steering(self):
        backend = FakeMotors()
        motion = Motion(backend, power_cap=50)
        try:
            status = motion.set_velocity(80, 40)
            self.assertEqual(backend.last, (50.0, 16.7))
            self.assertEqual(status["power"], 50.0)
            self.assertAlmostEqual(status["linear"], 33.35)
        finally:
            motion.close()


if __name__ == "__main__":
    unittest.main()
