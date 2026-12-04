"""Time to contact per image sector, from how fast tracked points spread.

Driving straight at a surface makes its points move away from the image
center at a rate set by distance over speed. After removing the shift a
turn or a pitch bob adds to every point, each point's outward flow over
its offset from center gives 1 / time-to-contact. A robust value per
left / center / right sector shows which way is blocked and which is open.

On recorded rug drives the center fell from ~4 s to ~1 s before hitting a
table leg and a couch, while open stretches stayed above 2.6 s. Flat,
textureless faces give few points and read as far.
"""

import cv2
import numpy as np

LK = dict(winSize=(11, 11), maxLevel=2,
          criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03))
SECTORS = ((0.0, 0.35), (0.35, 0.65), (0.65, 1.0))
FAR_S = 10.0  # reported when nothing in a sector looms


def quantile(values, q):
    """Nearest-rank quantile; np.percentile costs ~0.8 ms a call on the Pi."""
    k = min(len(values) - 1, int(q * len(values)))
    return float(np.partition(values, k)[k])


class LoomingEstimator:
    def __init__(self, rows=(0.1, 0.65), smoothing=0.4):
        # Rows above the floor: ground points near the robot always loom.
        self.rows, self.smoothing = rows, smoothing
        self.prev = self.prev_t = None
        self.inverse = None  # smoothed 1/TTC per sector

    def reset(self):
        self.prev = self.prev_t = None
        self.inverse = None

    def _sector_inverse(self, before, after, dt):
        h, w = before.shape
        mask = np.zeros_like(before)
        mask[int(h * self.rows[0]):int(h * self.rows[1])] = 255
        p0 = cv2.goodFeaturesToTrack(before, 150, 0.01, 5, mask=mask, blockSize=5)
        if p0 is None:
            return None
        p1, ok, _ = cv2.calcOpticalFlowPyrLK(before, after, p0, None, **LK)
        ok = ok.ravel() == 1
        p0, p1 = p0.reshape(-1, 2)[ok], p1.reshape(-1, 2)[ok]
        if len(p0) < 12:
            return None
        offset = p0 - np.array([(w - 1) / 2, (h - 1) / 2])
        flow = p1 - p0
        for axis in (0, 1):
            # Flow = shift (turn or bob) + expansion * offset; drop the shift.
            # Refit without outliers so a moving person does not set it.
            design = np.c_[np.ones(len(offset)), offset[:, axis]]
            coef = np.linalg.lstsq(design, flow[:, axis], rcond=None)[0]
            residual = flow[:, axis] - design @ coef
            keep = np.abs(residual) <= 2.5 * quantile(np.abs(residual), 0.5) + 1e-6
            coef = np.linalg.lstsq(design[keep], flow[keep, axis], rcond=None)[0]
            flow[:, axis] -= coef[0]
        spread = (offset ** 2).sum(1)
        usable = spread > 10 ** 2  # points near center carry no expansion signal
        inverse = (flow * offset).sum(1)[usable] / spread[usable] / dt
        x = p0[usable, 0] / w
        out = []
        for lo, hi in SECTORS:
            values = inverse[(x >= lo) & (x < hi)]
            # 70th percentile: an obstacle needs only part of a sector.
            out.append(quantile(values, 0.7) if len(values) >= 4 else 0.0)
        return np.array(out)

    def update(self, gray, t):
        if self.prev is None:
            self.prev, self.prev_t = gray, t
            return None
        dt = t - self.prev_t
        inverse = self._sector_inverse(self.prev, gray, dt) if 0 < dt <= 0.2 else None
        self.prev, self.prev_t = gray, t
        if inverse is None:
            return {"ttc": self.ttc(), "fresh": False}
        if self.inverse is None:
            self.inverse = inverse
        else:
            self.inverse += self.smoothing * (inverse - self.inverse)
        return {"ttc": self.ttc(), "fresh": True}

    def ttc(self):
        if self.inverse is None:
            return [FAR_S] * 3
        # Plain floats: these go out as JSON.
        return [round(min(FAR_S, 1 / float(v)), 2) if v > 1 / FAR_S else FAR_S for v in self.inverse]
