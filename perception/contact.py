"""Estimate target travel relative to the visible support surface."""

import cv2
import numpy as np


def foot(box):
    return np.array([(box[0] + box[2]) / 2, box[3]])


def displacement(before, after, source, target, excluded_before, excluded_after):
    """Compare box feet after warping nearby floor features into the new view."""
    images = [
        cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_GRAYSCALE)
        for jpg in (before, after)
    ]
    if any(img is None for img in images) or images[0].shape != images[1].shape:
        return None
    h, w = images[0].shape
    scale = np.array([w, h])
    start, end = foot(source) * scale, foot(target) * scale
    if max(source[3], target[3]) >= 0.98:
        return None  # The lower image boundary hides the object's foot.
    masks = []
    for pos, boxes in ((start, excluded_before), (end, excluded_after)):
        mask = np.zeros((h, w), np.uint8)
        row = int(pos[1])
        mask[max(0, row - h // 6) : min(h, row + h // 6 + 1)] = 255
        for box in boxes:
            x1, y1, x2, y2 = np.rint(np.array(box) * [w, h, w, h]).astype(int)
            cv2.rectangle(mask, (x1 - 3, y1 - 3), (x2 + 3, y2 + 3), 0, -1)
        masks.append(mask)
    pts = cv2.goodFeaturesToTrack(images[0], 160, 0.015, 5, mask=masks[0])
    if pts is None or len(pts) < 8:
        return None
    flow, ok, _ = cv2.calcOpticalFlowPyrLK(images[0], images[1], pts, None)
    if flow is None:
        return None
    src, dst = pts.reshape(-1, 2), flow.reshape(-1, 2)
    x, y = np.rint(dst).astype(int).T
    keep = (ok.ravel() != 0) & (x >= 0) & (x < w) & (y >= 0) & (y < h)
    keep &= masks[1][np.clip(y, 0, h - 1), np.clip(x, 0, w - 1)] != 0
    src, dst = src[keep], dst[keep]
    if len(src) < 8:
        return None
    H, used = cv2.findHomography(src, dst, cv2.RANSAC, 2.0)
    if H is None or used.sum() < max(8, 0.7 * len(src)):
        return None
    src, dst = src[used.ravel() != 0], dst[used.ravel() != 0]
    if cv2.pointPolygonTest(cv2.convexHull(src), tuple(start), False) < 0:
        return None
    predicted = cv2.perspectiveTransform(
        np.vstack([src, start]).reshape(-1, 1, 2), H
    ).reshape(-1, 2)
    noise = np.percentile(np.linalg.norm(predicted[:-1] - dst, axis=1), 90)
    travel = np.linalg.norm(predicted[-1] - end)
    return {
        "displacement_px": round(float(travel), 2),
        "floor_error_px": round(float(noise), 2),
        "moved": bool(travel > max(0.015 * w, 3 * noise)),
    }
