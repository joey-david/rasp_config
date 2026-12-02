from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from skills import follow


class FollowDeadlineTests(TestCase):
    def run_cycle(self, detect, times):
        robot = SimpleNamespace(movement=Mock(), vision=SimpleNamespace(exclusive=nullcontext))
        with (
            patch.object(follow, "resolve_label", return_value=("person", {})),
            patch.object(follow, "detect_target", side_effect=detect),
            patch.object(follow.time, "monotonic", side_effect=times),
        ):
            follow.follow(robot, cycles=1)
        robot.movement.set_velocity.assert_not_called()
        robot.movement.stop.assert_called()

    def test_late_detection_cannot_advance(self):
        self.run_cycle(lambda *_, **_kw: ({"box": [.4, .2, .6, .5]}, {}), [0, .6, .6])
        self.assertEqual(follow.status()["error"], "detection deadline exceeded")

    def test_planner_follow_stops_at_first_identity_loss(self):
        robot = SimpleNamespace(movement=Mock(), vision=SimpleNamespace(exclusive=nullcontext))
        with patch.object(follow, "resolve_label", return_value=("person", {})), patch.object(
            follow, "detect_target", return_value=(None, {"error": "target identity uncertain"})
        ) as detect:
            result = follow.follow(robot, cycles=8, track_id="p1", stop_on_loss=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["cycles"], 1)
        self.assertEqual(detect.call_args.kwargs["track_id"], "p1")
        robot.movement.set_velocity.assert_not_called()
        robot.movement.stop.assert_called()

    def test_stop_during_inference_discards_reply(self):
        def detect(*_, **_kw):
            follow.stop_follow()
            return {"box": [.4, .2, .6, .5]}, {}

        self.run_cycle(detect, [0])
