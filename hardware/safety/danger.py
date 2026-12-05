"""Drop-off detection from how the floor ahead moves while driving forward.

Driving forward, a floor point spreads away from the image's vertical
center line at a rate of speed / depth, and floor depth shrinks steadily
toward the bottom of the image. So, row band by row band, the spread rate
follows a fixed profile relative to the nearest band. Past a drop the
camera sees lower floor, farther away than flat floor at those rows: its
band spreads much slower than the profile. Rug edges, tile shine and
furniture bases move like floor (or faster, when they stand up), so they
do not trigger.

The check needs motion: at rest it has nothing to measure and allows
driving, and a detected drop stays latched until the robot backs up or
turns away. A robot placed facing a drop sees all bands scaled down
together, which this relative check cannot tell from slow driving.
"""

import threading
import time
from collections import deque

try:
    import cv2
    import numpy as np
except Exception:  # pragma: no cover - reported as unavailable at runtime
    cv2 = np = None

WIDTH, HEIGHT = 160, 120
LK = dict(winSize=(11, 11), maxLevel=2)
# Row bands (fractions of height, top to bottom); the last is the reference.
BANDS = ((0.65, 0.75), (0.75, 0.85), (0.85, 1.0))
# Spread rate of each band over the nearest band's on flat floor, measured
# on rug drives (0.40 / 0.80 / 1.15 per s at about 60 % power).
FLOOR_PROFILE = (0.36, 0.70)
DROP_FRACTION = 0.3  # recorded floor never fell below 0.41; past a drop of 2.5x the camera height it is ~0.3
MIN_NEAR_RATE = 0.5  # per s; below this the robot is not moving enough to judge
SMOOTH_FRAMES = 5  # per-frame rates are noisy (floor points move 1-2 px a frame)


def quantile(values, q):
    """Nearest-rank quantile; np.percentile costs ~0.8 ms a call on the Pi."""
    k = min(len(values) - 1, int(q * len(values)))
    return float(np.partition(values, k)[k])


def band_rates(before, after, dt):
    """Spread rate (1/s) of each row band, or None where it has too few points."""
    h, w = before.shape
    # Find corners band by band: the quality bar is relative to the
    # strongest corner, and one bright tile edge would otherwise leave a
    # dark rug with none.
    found = []
    for lo, hi in BANDS:
        mask = np.zeros_like(before)
        mask[int(h * lo):int(h * hi)] = 255
        corners = cv2.goodFeaturesToTrack(before, 70, 0.01, 4, mask=mask, blockSize=5)
        if corners is not None:
            found.append(corners)
    if not found:
        return [None] * len(BANDS)
    p0 = np.concatenate(found)
    p1, ok, _ = cv2.calcOpticalFlowPyrLK(before, after, p0, None, **LK)
    ok = ok.ravel() == 1
    p0, p1 = p0.reshape(-1, 2)[ok], p1.reshape(-1, 2)[ok]
    rates = []
    for lo, hi in BANDS:
        rows = (p0[:, 1] >= lo * h) & (p0[:, 1] < hi * h)
        if rows.sum() < 6:
            rates.append(None)
            continue
        # Horizontal flow = turn shift + rate * offset from center; the
        # second fit drops outliers such as a person walking past.
        offset = p0[rows, 0] - (w - 1) / 2
        flow = p1[rows, 0] - p0[rows, 0]
        design = np.c_[np.ones(len(offset)), offset]
        coef = np.linalg.lstsq(design, flow, rcond=None)[0]
        residual = np.abs(flow - design @ coef)
        keep = residual <= 2.5 * quantile(residual, 0.5) + 1e-6
        coef = np.linalg.lstsq(design[keep], flow[keep], rcond=None)[0]
        rates.append(float(coef[1]) / dt)
    return rates


def _band_rates(before, after, dt):
    # The C++ port where built (the Pi): same corners and fits, about 2x faster.
    from perception.odometry import native
    return (native.band_rates if native.load() else band_rates)(before, after, dt)


def _median(values):
    values = [v for v in values if v is not None]
    return quantile(np.array(values), 0.5) if len(values) * 2 > SMOOTH_FRAMES else None


class EdgeDetector:
    def __init__(self, enabled=True, confirm_frames=2, clear_frames=3, stale_seconds=0.5):
        self.enabled = bool(enabled)
        self.confirm_frames = int(confirm_frames)
        self.clear_frames = int(clear_frames)
        self.stale_seconds = float(stale_seconds)
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self._prev = self._prev_at = None
            self._recent = deque(maxlen=SMOOTH_FRAMES)
            self._danger_count = self._clear_count = 0
            self._latched = False
            self.last = self._result(False, "reset", ready=False)

    @staticmethod
    def _result(danger, reason, ready=True, **metrics):
        return {"enabled": True, "ready": bool(ready), "danger": bool(danger), "reason": reason,
                "checked_at": time.time(), **metrics}

    def check(self, gray, frame_at=None, linear=0.0, angular=0.0):
        """Judge one camera frame given the motion command it was taken under."""
        with self._lock:
            return self._evaluate(gray, frame_at, linear, angular)

    def _evaluate(self, gray, frame_at, linear, angular):
        if not self.enabled:
            self.last = {"enabled": False, "ready": False, "danger": False, "reason": "disabled"}
            return self.last
        if cv2 is None or np is None:
            self.last = self._result(True, "opencv unavailable")
            return self.last
        age = None if not frame_at else time.time() - float(frame_at)
        if gray is None or age is None or not 0 <= age <= self.stale_seconds:
            self.last = self._result(True, "stale camera", frame_age=None if age is None else round(age, 3))
            return self.last
        # The monitor polls faster than the camera: judge each frame once.
        if self._prev_at is not None and frame_at <= self._prev_at:
            return self.last

        small = cv2.resize(gray, (WIDTH, HEIGHT), interpolation=cv2.INTER_AREA)
        prev, prev_at = self._prev, self._prev_at
        self._prev, self._prev_at = small, frame_at
        rates = [None] * len(BANDS)
        if linear > 0 and prev is not None and 0 < frame_at - prev_at <= 0.2:
            try:
                rates = _band_rates(prev, small, frame_at - prev_at)
            except Exception as exc:
                self.last = self._result(True, f"compute error: {exc}")
                return self.last

        if rates[-1] is None:
            self._recent.clear()  # stopped or lost the floor: start over
        else:
            self._recent.append(rates)
        if len(self._recent) == SMOOTH_FRAMES:
            rates = [_median([r[k] for r in self._recent]) for k in range(len(BANDS))]
        else:
            rates = [None] * len(BANDS)
        near = rates[-1]
        judged = near is not None and near >= MIN_NEAR_RATE
        candidate = judged and any(
            rate is not None and rate < DROP_FRACTION * share * near
            for rate, share in zip(rates, FLOOR_PROFILE)
        )
        if candidate:
            self._danger_count = min(self.confirm_frames, self._danger_count + 1)
        elif judged:
            self._danger_count = 0
        if candidate and self._danger_count >= self.confirm_frames:
            self._latched = True
            self._clear_count = 0
        # A latched drop clears only after backing up or pivoting away, never
        # by stopping: at rest there is nothing to see.
        if self._latched and (linear < 0 or (linear == 0 and angular)):
            self._clear_count += 1
            if self._clear_count >= self.clear_frames:
                self._latched = False
                self._danger_count = 0

        reason = "drop ahead" if self._latched else "candidate" if candidate else "ok" if judged else "ok (not moving)"
        self.last = self._result(
            self._latched, reason,
            frame_age=round(age, 3), frame_at=frame_at, latched=self._latched,
            rates=[None if r is None else round(r, 3) for r in rates],
            danger_count=self._danger_count, clear_count=self._clear_count,
        )
        return self.last
