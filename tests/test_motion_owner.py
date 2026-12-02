import importlib.util
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from hardware.motion import Motion


class MotorSink:
    def __init__(self):
        self.last = (0, 0)

    def drive(self, left, right):
        self.last = left, right

    def status(self):
        return {"claimed": True}

    def close(self):
        pass


class OwnershipTests(unittest.TestCase):
    def test_revoked_parent_cannot_launch_nested_motion_or_release_replacement(self):
        from hardware.ownership import MotionOwner
        owner = MotionOwner()
        old = owner.claim("procedure")
        entered, resume = threading.Event(), threading.Event()
        actions = []
        def nested():
            entered.set()
            resume.wait(2)
            try:
                owner.thread(lambda: actions.append("move"), name="stale-child")
            except RuntimeError as exc:
                actions.append(str(exc))
        parent = threading.Thread(target=owner.run, args=(old, nested))
        parent.start()
        self.assertTrue(entered.wait(1))
        owner.revoke()
        new = owner.claim("operator-action")
        resume.set()
        parent.join(2)
        self.assertEqual(actions, ["action cancelled"])
        self.assertIs(owner.active, new)

    def test_late_movement_and_cleanup_after_operator_takeover(self):
        spec = importlib.util.spec_from_file_location("isolated_robot", Path(__file__).resolve().parents[1] / "robot_api.py")
        api = importlib.util.module_from_spec(spec)
        sink = MotorSink()
        with patch("hardware.motion.Motion", side_effect=lambda **kw: Motion(sink, **kw)):
            spec.loader.exec_module(api)
        robot = api.robot
        robot.motion_surface = "floor"
        entered, resume = threading.Event(), threading.Event()
        token = robot.owner.claim("follow")
        outcomes = []

        def worker():
            entered.set()
            resume.wait(2)
            outcomes.append(robot.set_velocity(0, 35))
            outcomes.append(robot.stop(source="follow"))

        thread = threading.Thread(target=robot.owner.run, args=(token, worker))
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertFalse(robot.set_velocity(0, 40, source="udp")["ok"])
            robot.operator_stop(seq=0)
            session = robot.arm_manual()["session"]
            def drive(key, seq):
                return robot.manual_command(key, seq, robot.set_velocity, 0, -35, source="udp")
            self.assertTrue(drive(session, 9)["ok"])
            self.assertTrue(drive(session, 8)["stale"])
            resume.set()
            thread.join(2)
            self.assertEqual([r["ok"] for r in outcomes], [False, False])
            self.assertEqual(sink.last, (-35, 35))
            robot.operator_stop(seq=1)
            self.assertFalse(drive(session, 10)["ok"])
            self.assertEqual(sink.last, (0, 0))
            replacement = robot.arm_manual()["session"]
            self.assertTrue(drive(replacement, 1)["ok"])
            self.assertFalse(drive(session, 11)["ok"])
            robot._manual_deadline = 0
            self.assertFalse(drive(replacement, 2)["ok"])
        finally:
            resume.set()
            thread.join(2)
            robot.close()
            self.assertFalse(robot.motion.tank(35, -35)["ok"])
            self.assertEqual(sink.last, (0, 0))
