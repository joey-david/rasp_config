import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from hardware.ownership import MotionOwner
from hardware.safety.danger import EdgeDetector
from mischief_common.nms import nms
from perception.receiver import DetectionReceiver
from perception.odometry.angular import AngularSpeedEstimator
from perception.odometry.linear import LinearSpeedEstimator
from perception.vision import VisionScanner, capture_detect_all


class DetectionContractTests(unittest.TestCase):
    def test_receiver_adds_geometry_and_dynamic_age(self):
        receiver = DetectionReceiver()
        now = time.time()
        receiver.ingest({
            "captured_at": now,
            "detections": [{"label": "bottle", "score": 0.8, "box": [0.2, 0.3, 0.4, 0.9]}],
        })
        detection = receiver.current(now + 0.2)[0]
        self.assertAlmostEqual(detection["center"][0], 0.3)
        self.assertAlmostEqual(detection["center"][1], 0.6)
        self.assertAlmostEqual(detection["height"], 0.6)
        self.assertAlmostEqual(detection["relative_depth"], 1 / 0.6)
        self.assertAlmostEqual(detection["age"], 0.2, places=2)
        self.assertGreater(detection["quality"], 0.6)

    def test_same_label_overlap_is_deduplicated(self):
        detections = [
            {"label": "car", "score": 0.8, "box": [0.1, 0.1, 0.5, 0.5]},
            {"label": "car", "score": 0.6, "box": [0.11, 0.11, 0.49, 0.49]},
            {"label": "person", "score": 0.7, "box": [0.1, 0.1, 0.5, 0.5]},
        ]
        self.assertEqual([d["label"] for d in nms(detections)], ["car", "person"])


class EdgeDetectorTests(unittest.TestCase):
    def test_repeated_poll_of_one_frame_does_not_warm_up(self):
        safe = np.random.default_rng(2).integers(0, 255, (240, 320), dtype=np.uint8)
        detector = EdgeDetector(warmup_frames=3)
        frame_at = time.time()
        for _ in range(8):
            status = detector.check(safe, frame_at=frame_at, learn=True)
        self.assertFalse(status["ready"])
        self.assertEqual(status["samples"], 1)

    def test_texture_drop_is_confirmed_as_edge(self):
        rng = np.random.default_rng(4)
        safe = rng.integers(0, 255, (240, 320), dtype=np.uint8)
        detector = EdgeDetector(warmup_frames=4, confirm_frames=2)
        for _ in range(5):
            status = detector.check(safe, time.time(), learn=True)
        self.assertTrue(status["ready"])
        self.assertFalse(status["danger"])

        edge = safe.copy()
        edge[170:235, 58:262] = 127
        detector.check(edge, time.time(), learn=False)
        status = detector.check(edge, time.time(), learn=False)
        self.assertTrue(status["danger"])

        samples = status["samples"]
        for _ in range(3):
            status = detector.check(safe, time.time(), learn=True)
            self.assertTrue(status["danger"])
            self.assertEqual(status["samples"], samples)
        status = detector.check(safe, time.time(), learn=True)
        self.assertFalse(status["danger"])

    def test_stale_camera_fails_closed(self):
        detector = EdgeDetector(stale_seconds=0.1)
        status = detector.check(np.zeros((240, 320), np.uint8), time.time() - 1)
        self.assertTrue(status["danger"])
        self.assertEqual(status["reason"], "stale camera")

    def test_dark_object_above_textured_table_is_not_false_edge(self):
        rng = np.random.default_rng(11)
        table = rng.integers(120, 175, (240, 320), dtype=np.uint8)
        detector = EdgeDetector(warmup_frames=4, confirm_frames=2)
        for _ in range(5):
            status = detector.check(table, time.time(), learn=True)
        self.assertTrue(status["ready"])
        self.assertFalse(status["danger"])

        # High-contrast object above y=0.80 with intact wood-grain table below it.
        scene = table.copy()
        scene[120:192, 40:280] = rng.integers(0, 255, (72, 240), dtype=np.uint8)
        for _ in range(3):
            status = detector.check(scene, time.time(), learn=False)
        self.assertFalse(status["danger"])


class SafetyMonitorTests(unittest.TestCase):
    def tearDown(self):
        from hardware.safety import safety
        safety.stop()
        if safety._thread:
            safety._thread.join(1)
        safety._thread = None
        safety.reset()

    @staticmethod
    def _robot(camera):
        motion = type("Motion", (), {"left": 0, "right": 0, "linear": 0, "stop": lambda self: None})()
        return type("Robot", (), {"motion": motion, "motion_surface": "floor", "owner": MotionOwner(), "camera": camera, "control": {}})()

    def test_monitor_survives_a_failing_tick(self):
        from hardware.safety import safety

        class FlakyCamera:
            calls = 0

            def latest_gray(self):
                FlakyCamera.calls += 1
                if FlakyCamera.calls == 1:
                    raise RuntimeError("transient")
                return None, 0

        safety.start(self._robot(FlakyCamera()))
        deadline = time.time() + 2
        while FlakyCamera.calls < 3 and time.time() < deadline:
            time.sleep(0.02)
        self.assertGreaterEqual(FlakyCamera.calls, 3)
        self.assertTrue(safety.status()["monitoring"])

    def test_forward_is_vetoed_when_monitor_thread_died(self):
        from hardware.safety import safety

        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        safety._stop.clear()
        safety._thread = dead
        robot = self._robot(type("Camera", (), {"gray": None, "gray_at": None})())
        self.assertFalse(safety.command_allowed(robot, 30))
        self.assertEqual(safety.status()["last_veto"], "safety monitor stopped")
        self.assertTrue(safety.command_allowed(robot, -30))

    def test_command_waiting_for_new_edge_verdict_cannot_apply_forward(self):
        from hardware.safety import safety

        robot = self._robot(None)
        evaluating, release = threading.Event(), threading.Event()
        allowed = []

        def detect(*args, **kwargs):
            evaluating.set()
            release.wait(2)
            verdict = {"ready": True, "danger": True, "reason": "edge ahead", "frame_at": time.time()}
            safety._edge.last = verdict
            return verdict

        def command():
            with robot.owner.lock:
                allowed.append(safety.command_allowed(robot, 35))

        with patch.object(safety, "check", side_effect=detect):
            safety.start(robot)
            try:
                self.assertTrue(evaluating.wait(1))
                self.assertFalse(robot.owner.lock.acquire(blocking=False))
                worker = threading.Thread(target=command)
                worker.start()
                release.set()
                worker.join(1)
                self.assertEqual(allowed, [False])
            finally:
                release.set()
                safety.stop()
                safety._thread.join(1)

    def test_unqualified_tabletop_blocks_wheel_sweep_in_every_direction(self):
        from hardware.safety import safety
        robot = self._robot(None)
        robot.motion_surface = "tabletop"
        for linear, angular in [(0, 35), (-35, 0), (35, 10)]:
            self.assertFalse(safety.command_allowed(robot, linear, angular))
        self.assertTrue(safety.command_allowed(robot, 0, 0))

    def test_baseline_not_learned_while_a_skill_is_active(self):
        from hardware.safety import safety

        robot = self._robot(type("Camera", (), {"gray": None, "gray_at": None})())
        robot.skill_active = lambda: True
        safety._moving_at = 0.0
        self.assertFalse(safety._idle_for_learning(robot))
        robot.skill_active = lambda: False
        self.assertFalse(safety._idle_for_learning(robot))
        safety._moving_at -= safety.LEARN_IDLE_SECONDS
        self.assertTrue(safety._idle_for_learning(robot))


class SightingTests(unittest.TestCase):
    def test_identity_survives_short_gap_but_ends_at_ambiguous_crossing(self):
        receiver = DetectionReceiver()
        def frame(t, *boxes):
            return receiver.ingest({"captured_at": t, "detections": [
                {"label": "person", "box": box} for box in boxes]})[1]
        left, right = [0, .1, .4, .9], [.6, .1, 1, .9]
        a, b = frame(20, left, right)
        frame(20.1)
        self.assertEqual(frame(20.2, left)[0]["track_id"], a["track_id"])
        merged, = frame(20.3, [.2, .1, .8, .9])
        self.assertTrue(merged["ambiguous"])
        self.assertIsNone(merged["track_id"])
        self.assertTrue({d["track_id"] for d in frame(20.4, left, right)}.isdisjoint(
            {a["track_id"], b["track_id"]}))

    def test_sightings_preserve_ambiguity_and_expire_even_without_new_frames(self):
        receiver = DetectionReceiver()
        boxes = [[0, 0, .2, .4], [.6, .2, 1, .6]]
        receiver.ingest({"captured_at": 20, "frame_id": 4,
                         "detections": [{"label": "person", "box": box} for box in boxes]})
        receiver.ingest({"captured_at": 19, "frame_id": 3, "detections": []})
        sighting, = receiver.sightings(now=22)
        self.assertEqual((sighting["frame_id"], sighting["age"]), (4, 2))
        self.assertEqual(len(sighting["centers"]), 2)
        self.assertFalse(receiver.sightings(now=31))


class VisualOdometryTests(unittest.TestCase):
    def test_estimators_recover_known_image_shift(self):
        frame = np.random.default_rng(7).normal(size=(120, 160)).astype(np.float32)
        shifted = np.roll(np.roll(frame, 4, axis=1), 3, axis=0)
        angular = AngularSpeedEstimator(fx_px=80, roi=(0, 1))
        linear = LinearSpeedEstimator(roi=(0, 1))
        self.assertIsNone(angular.update(frame, 1.0))
        self.assertIsNone(linear.update(frame, 1.0))
        turn = angular.update(shifted, 2.0)
        drive = linear.update(shifted, 2.0)
        self.assertAlmostEqual(turn["dx"], 4, delta=0.1)
        self.assertAlmostEqual(drive["dy"], 3, delta=0.1)
        self.assertGreater(turn["score"], 0.9)
        self.assertGreater(drive["score"], 0.9)


class CoordinatedVisionTests(unittest.TestCase):
    def test_busy_background_discards_its_result_and_only_runs_latest_request(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        robot = SimpleNamespace(perception=SimpleNamespace(error=""))
        scanner = VisionScanner(robot, hz=.1)
        busy, release = threading.Event(), threading.Event()

        def capture(_deadline):
            if not busy.is_set():
                busy.set()
                release.wait(2)
                return b"old", {}, ()
            return b"new", {}, ()

        with patch.object(scanner, "_capture", side_effect=capture), patch(
            "perception.vision._ingest", return_value=([], {"frame_id": 2})
        ) as ingest, ThreadPoolExecutor(2) as pool:
            scanner.start()
            try:
                self.assertTrue(busy.wait(1))
                with scanner.exclusive():
                    first = pool.submit(scanner.request, 2)
                    with scanner._cv:
                        self.assertTrue(scanner._cv.wait_for(lambda: scanner._pending is not None, 1))
                    second = pool.submit(scanner.request, 2)
                    with self.assertRaisesRegex(RuntimeError, "superseded"):
                        first.result(1)
                    release.set()
                    self.assertEqual(second.result(1)[0], b"new")
                    self.assertEqual(ingest.call_count, 1)
            finally:
                release.set()
                scanner.stop()
                scanner._thread.join(1)

    def test_detection_and_planner_share_one_captured_frame(self):
        class Camera:
            @staticmethod
            def latest():
                return b"old", 9.0, 4

            @staticmethod
            def snapshot_with_meta(timeout, after_frame_id):
                self.assertEqual(after_frame_id, 4)
                return b"new-jpeg", 10.0, 5

        class Robot:
            camera = Camera()

            def __init__(self):
                self.payload = None

            def ingest_detections(self, payload):
                self.payload = payload
                return DetectionReceiver().ingest(payload)[1]

        robot = Robot()
        reply = {
            "model": "fake",
            "detections": [{"label": "bottle", "box": [0.4, 0.3, 0.6, 0.8]}],
            "infer_ms": 4.0,
        }
        timing = (10.0, 5, 10.1, 10.2)
        with patch(
            "perception.vision._post_jpeg",
            return_value=(reply, timing, {}),
        ) as post:
            robot.vision = VisionScanner(robot)
            with robot.vision.exclusive():
                robot.vision.start()
                try:
                    frame, detections, meta = capture_detect_all(robot)
                finally:
                    robot.vision.stop()
                    robot.vision._thread.join(1)
        self.assertEqual(frame, b"new-jpeg")
        self.assertEqual(post.call_args.args[3], frame)
        self.assertEqual(detections[0]["label"], "bottle")
        self.assertEqual(meta["frame_id"], 5)
        self.assertEqual(robot.payload["frame_id"], 5)


if __name__ == "__main__":
    unittest.main()
