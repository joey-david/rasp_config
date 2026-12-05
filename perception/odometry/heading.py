"""Heading from tracked scene points, measured against a keyframe.

Corners in the upper image are followed with Lucas-Kanade optical flow.
A yaw turns every bearing by the same angle, while forward travel pushes
bearings away from the image center in proportion to their offset. So a
robust line fit of bearing change against bearing gives yaw as the intercept,
and people or near furniture that move differently fall out as outliers.

Heading is measured from the keyframe, not summed from per-frame rates, so
a dropped or blurred frame does not lose rotation. When too few points
survive, the current heading becomes the new keyframe's base.
"""

import cv2
import numpy as np

# 11 px windows on two pyramid levels: ~4 ms/frame at 160x120 on a Pi 3B+.
LK = dict(winSize=(11, 11), maxLevel=2,
          criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 20, 0.03))


class HeadingTracker:
    # Below min_points a new keyframe is taken; fresh_points agreeing on the
    # turn are enough to trust it (fast pivots in dim light blur most away).
    def __init__(self, fx_px, max_points=120, min_points=25, fresh_points=10, roi=(0.0, 0.62)):
        # fx_px: pixels per radian of bearing at this image width.
        self.fx_px = float(fx_px)
        self.max_points, self.min_points, self.fresh_points, self.roi = max_points, min_points, fresh_points, roi
        self.reset()

    def reset(self):
        self.heading = 0.0  # radians, positive = robot turned right
        self.restart()

    def restart(self):
        """Drop tracked points after a frame gap but keep the heading value."""
        self.base = self.heading  # heading at the current keyframe
        self.prev = None
        self.key_pts = self.pts = None
        self.last_t = None

    def _keyframe(self, gray):
        h = gray.shape[0]
        mask = np.zeros_like(gray)
        mask[int(h * self.roi[0]):int(h * self.roi[1])] = 255
        pts = cv2.goodFeaturesToTrack(gray, self.max_points, 0.01, 7, mask=mask, blockSize=5)
        self.base = self.heading
        self.key_pts = self.pts = pts.reshape(-1, 2) if pts is not None else np.empty((0, 2), np.float32)

    def _yaw_since_key(self):
        cx = (self.width - 1) / 2
        before = (self.key_pts[:, 0] - cx) / self.fx_px
        change = (self.pts[:, 0] - cx) / self.fx_px - before
        # Theil-Sen slope over every point pair, then a median intercept. A
        # random subset of pairs moved the end heading of one drive by 30 deg
        # from seed to seed; all pairs (at most ~7000) cost about a millisecond.
        i, j = np.triu_indices(len(before), 1)
        keep = np.abs(before[i] - before[j]) > 0.05
        slope = float(np.median((change[i] - change[j])[keep] / (before[i] - before[j])[keep])) if keep.any() else 0.0
        residual = change - slope * before
        intercept = float(np.median(residual))
        inliers = int((np.abs(residual - intercept) < 0.02).sum())
        # Points drift right in the image when the robot turns left.
        return -intercept, inliers

    def update(self, gray, t):
        self.width = gray.shape[1]
        if self.prev is None:
            self.prev, self.last_t = gray, t
            self._keyframe(gray)
            return None
        dt = max(1e-6, t - self.last_t)
        before = self.heading
        inliers = 0
        if len(self.pts):
            nxt, ok, _ = cv2.calcOpticalFlowPyrLK(self.prev, gray, self.pts.reshape(-1, 1, 2), None, **LK)
            ok = ok.reshape(-1).astype(bool)
            self.pts, self.key_pts = nxt.reshape(-1, 2)[ok], self.key_pts[ok]
        if len(self.pts) >= self.fresh_points:
            yaw, inliers = self._yaw_since_key()
            if inliers >= self.fresh_points:
                self.heading = self.base + yaw
        fresh = inliers >= self.fresh_points
        if len(self.pts) < self.min_points or inliers < self.min_points:
            self._keyframe(gray)
        self.prev, self.last_t = gray, t
        return {"heading": self.heading, "rate": (self.heading - before) / dt,
                "dt": dt, "points": inliers, "fresh": fresh}
