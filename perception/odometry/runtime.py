"""Robot-facing odometry API using the latest camera frame."""

import os
import time
from collections import deque

try:
    import cv2
    import numpy as np
except Exception:  # pragma: no cover - Pi runtime dependency
    cv2 = np = None

from .angular import AngularSpeedEstimator
from .heading import HeadingTracker
from .looming import LoomingEstimator
from .linear import LinearSpeedEstimator
from . import native

DEFAULT_FX_PX = float(os.environ.get("ODOMETRY_FX_PX", "48.5"))
DEFAULT_MIN_SCORE = float(os.environ.get("ODOMETRY_MIN_SCORE", "0.08"))
DEFAULT_WIDTH = int(os.environ.get("ODOMETRY_WIDTH", "160"))
DEFAULT_HEIGHT = int(os.environ.get("ODOMETRY_HEIGHT", "120"))
ANGULAR_SIGN = float(os.environ.get("ODOMETRY_ANGULAR_SIGN", "-1"))


class RobotOdometry:
    def __init__(self, robot, fx_px=DEFAULT_FX_PX, min_score=DEFAULT_MIN_SCORE):
        self.robot = robot
        self.angular = AngularSpeedEstimator(fx_px=fx_px)
        self.linear = LinearSpeedEstimator()
        self.heading = HeadingTracker(fx_px=fx_px)
        self.looming = LoomingEstimator()
        # The same estimators in C++ where built (the Pi); see native.py.
        self.native = native.Tracker(fx_px) if native.load() else None
        self._headings = deque(maxlen=60)  # (frame_id, heading): ~2 s at 30 Hz
        # Per-frame record for debugging drives (~15 s at 30 Hz), read via /api/trace.
        self.trace = deque(maxlen=450)
        self._notes = {}  # latest state the steering controllers reported
        self.min_score = min_score
        self.last = {"rad_s": 0.0, "fresh": False, "score": 0.0}
        self._frame_id = None

    def _decode_gray(self, frame):
        arr = np.frombuffer(frame, dtype=np.uint8)
        gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            return None
        return cv2.resize(
            gray, (DEFAULT_WIDTH, DEFAULT_HEIGHT), interpolation=cv2.INTER_AREA
        )

    def capture_gray(self, after_frame_id=None, timeout=0.08):
        """Capture one grayscale frame without mutating streaming odometry state."""
        if cv2 is None or np is None:
            return None, 0.0, None, "opencv unavailable"
        if after_frame_id is not None and hasattr(self.robot.camera, "snapshot_with_meta"):
            frame, frame_at, frame_id = self.robot.camera.snapshot_with_meta(
                timeout=timeout, after_frame_id=after_frame_id
            )
            if not frame or frame_id <= after_frame_id:
                return None, frame_at, frame_id, "no new frame"
        else:
            frame, frame_at, frame_id = self.robot.camera.latest()
            if not frame:
                return None, frame_at, frame_id, "no frame"
        gray = self._decode_gray(frame)
        if gray is None:
            return None, frame_at, frame_id, "decode failed"
        return gray, frame_at or time.time(), frame_id, ""

    def measure_shift(self, before_gray, after_gray):
        """Measure horizontal/vertical image shift between two independent frames."""
        if cv2 is None or np is None or before_gray is None or after_gray is None:
            return {"fresh": False, "linear_fresh": False, "dx": 0.0, "dy": 0.0, "score": 0.0, "linear_score": 0.0}
        h = before_gray.shape[0]
        a_lo, a_hi = int(h * self.angular.roi[0]), int(h * self.angular.roi[1])
        l_lo, l_hi = int(h * self.linear.roi[0]), int(h * self.linear.roi[1])
        (dx, _), a_score = cv2.phaseCorrelate(
            before_gray[a_lo:a_hi].astype(np.float32),
            after_gray[a_lo:a_hi].astype(np.float32),
        )
        (_, dy), l_score = cv2.phaseCorrelate(
            before_gray[l_lo:l_hi].astype(np.float32),
            after_gray[l_lo:l_hi].astype(np.float32),
        )
        return {
            "fresh": bool(a_score >= self.min_score),
            "linear_fresh": bool(l_score >= self.min_score),
            "dx": float(dx),
            "dy": float(dy),
            "score": float(a_score),
            "linear_score": float(l_score),
        }

    def reset(self):
        self.angular.prev = None
        self.angular.prev_t = None
        self.linear.prev = None
        self.linear.prev_t = None
        self.heading.restart()
        self.looming.reset()
        if self.native:
            self.native.restart()
        self._frame_id = None
        self.last = {"rad_s": 0.0, "fresh": False, "score": 0.0}

    def observe_gray(self, gray, frame_at, frame_id):
        if frame_id == self._frame_id:
            return
        previous = self.last.get("frame_at")
        if previous is None or not 0 < frame_at - previous <= 0.5:
            self.reset()
        started = time.perf_counter()
        gray = cv2.resize(gray, (DEFAULT_WIDTH, DEFAULT_HEIGHT), interpolation=cv2.INTER_AREA)
        self._frame_id = frame_id
        if self.native:
            angular, linear, tracked, looming = self._native_update(gray, frame_at)
        else:
            angular = self.angular.update(gray, frame_at)
            linear = self.linear.update(gray, frame_at)
            tracked = self.heading.update(gray, frame_at) or {}
            looming = self.looming.update(gray, frame_at) or {}
        if tracked.get("fresh"):
            self._headings.append((frame_id, self.heading.heading))
        # Heading in radians from tracked scene points; positive = turned right.
        heading = {
            "heading": self.heading.heading,
            "heading_rate": tracked.get("rate", 0.0),
            "heading_points": tracked.get("points", 0),
            "heading_fresh": bool(tracked.get("fresh")),
            # Seconds to contact in the left, center and right thirds (10 = clear).
            "ttc": looming.get("ttc", self.looming.ttc()),
            "ttc_fresh": bool(looming.get("fresh")),
        }
        self.trace.append({
            "t": frame_at, "heading": round(self.heading.heading, 4),
            "rate": round(heading["heading_rate"], 3), "points": heading["heading_points"],
            "fresh": heading["heading_fresh"], "ttc": heading["ttc"], "ttc_fresh": heading["ttc_fresh"],
            "ms": round(1000 * (time.perf_counter() - started), 1), **self._notes,
        })
        if not angular or not linear:
            self.last = {
                **heading,
                "rad_s": 0.0,
                "fresh": False,
                "score": 0.0,
                "frame_id": frame_id,
                "frame_at": frame_at,
            }
            return self.last
        angular_fresh = angular["score"] >= self.min_score
        linear_fresh = linear["score"] >= self.min_score
        rad_s = ANGULAR_SIGN * angular["rad_s"]
        self.last = {
            **heading,
            "rad_s": rad_s,
            "visual_rad_s": angular["rad_s"],
            "fresh": angular_fresh,
            "score": angular["score"],
            "dx": angular["dx"],
            "dt": angular["dt"],
            "linear_fresh": linear_fresh,
            "linear_score": linear["score"],
            "dy": linear["dy"],
            "relative_linear_px_s": linear["dy"] / linear["dt"],
            "frame_id": frame_id,
            "frame_at": frame_at,
        }
        return self.last

    def _native_update(self, gray, frame_at):
        """Run the C++ tracker and shape its result like the Python estimators'."""
        o = self.native.update(gray, frame_at)
        self.heading.heading = o.heading  # one source of truth for heading readers
        ttc = [float(v) for v in o.ttc]
        if not o.ready:
            return None, None, {}, {"ttc": ttc, "fresh": False}
        angular = {"rad_s": (o.dx / self.angular.fx_px) / o.dt, "dx": o.dx, "dt": o.dt, "score": o.angular_score}
        linear = {"dy": o.dy, "dt": o.dt, "score": o.linear_score}
        tracked = {"heading": o.heading, "rate": o.heading_rate, "dt": o.dt,
                   "points": o.heading_points, "fresh": bool(o.heading_fresh)}
        return angular, linear, tracked, {"ttc": ttc, "fresh": bool(o.ttc_fresh)}

    def note(self, group, **state):
        """Record a controller's latest state; it rides along on the following trace rows."""
        self._notes = {**self._notes, group: {"at": round(time.time(), 3), **state}}

    def trace_since(self, after):
        return [row for row in list(self.trace) if row["t"] > after]

    def aim_heading(self, frame_id, offset):
        """World heading of a point at ``offset`` (fraction of width from center) in a past frame."""
        for logged_id, heading in reversed(self._headings):
            if logged_id == frame_id:
                return heading + offset * DEFAULT_WIDTH / self.heading.fx_px
        return None

    def status(self):
        sample = dict(self.last)
        if not 0 <= time.time() - sample.get("frame_at", 0) <= 0.5:
            sample.update(fresh=False, linear_fresh=False, heading_fresh=False, ttc_fresh=False)
        return sample
