"""Bounded layer-2 visual navigation and object-contact skills."""

import math
import os
import threading

from mischief_common.filters import is_environmental
from mischief_common.object_geometry import box_metrics
from perception.contact import displacement
from perception.vision import (
    box_center_x,
    detect_all,
    capture_detect_all,
    detect_target_samples,
    resolve_label,
)
from skills.runtime import centering_turn, forward_bounds, timed_velocity, turn_bounds, turn_pulse_seconds
from skills.tuning import FORWARD_MIN, TURN_MAX, TURN_MIN

FORWARD_POWER = FORWARD_MIN
SETTLE_SECONDS = 0.15
MAX_CYCLES = 24
CENTER_TOLERANCE = 0.065
GOTO_SCALE = 0.43
CONTACT_SCALE = 0.60
PUSH_TO_CYCLES = 12
PUSH_TO_PULSE = 0.20
PUSH_TO_GAP = 0.04

NO_CONTACT = {
    "person", "bird", "cat", "dog", "horse", "sheep", "cow", "elephant",
    "bear", "zebra", "giraffe",
}


def _scale(det):
    return box_metrics(det["box"])["scale"]


def _box_gap(a, b):
    horizontal = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    vertical = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(horizontal, vertical)


class ObjectSkills:
    def __init__(self, robot):
        self.robot = robot
        self.current = {"skill": None, "phase": "idle", "target": None}
        self._stop = threading.Event()
        self._run_lock = threading.RLock()

    def status(self):
        return {"layer2": dict(self.current)}

    def stop(self):
        self._stop.set()
        self.robot.stop(source="level2:stop")
        phase = "stopping" if self.current.get("running") else "stopped"
        self.current = {**self.current, "phase": phase}
        return self.status()

    @staticmethod
    def _resolve(target):
        target = str(target or "").strip()
        if not target:
            raise ValueError("target is required")
        label, meta = resolve_label(target)
        if is_environmental(label):
            raise ValueError(f"{label!r} is not an actionable object")
        return target, label, meta

    def _update(self, **values):
        self.current = {**self.current, **values}
        return self.current

    def _pulse(self, linear, angular, seconds, phase, observation=None):
        if self._stop.is_set():
            return False, "stopped"
        self._update(phase=phase, linear=round(linear, 1), turn=round(angular, 1))
        print(
            f"[level2] {phase}: linear={linear:.1f} angular={angular:.1f} "
            f"duration={seconds:.2f}s",
            flush=True,
        )
        result = timed_velocity(self.robot, self._stop, linear, angular, seconds,
                                f"level2:{phase}", settle_seconds=SETTLE_SECONDS, observation=observation)
        if self._stop.is_set():
            return False, "stopped"
        if result is None or result.get("ok") is False:
            return False, (result or {}).get("veto") or "motion rejected"
        return True, ""

    def _turn_pulse(self, error, observation):
        floor, cap = turn_bounds(self.robot, TURN_MIN, TURN_MAX)
        turn = centering_turn(error, floor, cap, CENTER_TOLERANCE)
        return self._pulse(0, turn, turn_pulse_seconds(error), "centering", observation)

    def _forward_power(self):
        return forward_bounds(self.robot, FORWARD_POWER)[0]

    def _acquire(self, target, label, track_id=None):
        det, meta = detect_target_samples(self.robot, label, attempts=3, timeout=1.5, track_id=track_id)
        if det or track_id is not None:
            return det, meta
        if self._stop.is_set():
            return None, meta
        self._update(phase="finding")
        found = self.robot.find(target, search_speed=35, max_cycles=15)
        return found.get("detection"), found.get("status", {})

    def _blocked(self, target_label, ignored=()):
        counts = {}
        for _ in range(3):
            try:
                detections, meta = detect_all(self.robot, timeout=1.0)
                if meta.get("error"):
                    self._update(error=meta["error"])
                    return "vision unavailable"
            except Exception as exc:
                self._update(error=str(exc))
                return "vision unavailable"
            seen = set()
            for raw in detections:
                det = {**raw, **box_metrics(raw["box"])}
                label = det.get("label", "")
                center = det.get("center") or (0.5, 0.5)
                if label == target_label or label in ignored or is_environmental(label):
                    continue
                if abs(center[0] - 0.5) < 0.16 and _scale(det) >= 0.48:
                    seen.add(label)
            for label in seen:
                counts[label] = counts.get(label, 0) + 1
        return next((label for label, count in counts.items() if count >= 2), None)

    def _approach(self, target, label, contact=False, ignored=(), track_id=None):
        det, meta = self._acquire(target, label, track_id)
        if not det:
            return None, 0, meta, "target not found"

        track = det.get("track_id")
        with self.robot.vision.exclusive():
            for cycle in range(1, MAX_CYCLES + 1):
                if self._stop.is_set():
                    return det, cycle - 1, meta, "stopped"
                if cycle > 1:
                    det, meta = detect_target_samples(
                        self.robot, label, box_center_x(det["box"]), attempts=3, timeout=1.5, track_id=track
                    )
                    if (contact or track_id is not None) and (not det or not track or det.get("track_id") != track):
                        return None, cycle, meta, "contact target lost"
                    if not det:
                        if self._stop.is_set():
                            return None, cycle - 1, meta, "stopped"
                        self._update(phase="reacquire", seen=False)
                        found = self.robot.find(target, search_speed=35, max_cycles=5)
                        det = found.get("detection")
                        meta = found.get("status", meta)
                        if not det:
                            return None, cycle - 1, meta, "target lost"

                cx = box_center_x(det["box"])
                error, scale = cx - 0.5, _scale(det)
                # find()'s status snapshot reuses these keys; explicit values win.
                self._update(**{
                    **meta, "cycle": cycle, "seen": True, "box": det["box"],
                    "score": det.get("score"), "offset": round(error, 3),
                    "scale": round(scale, 3),
                })
                threshold = CONTACT_SCALE if contact else GOTO_SCALE
                close_by_bottom = det["box"][3] >= (0.96 if contact else 0.90) and scale >= 0.25
                if scale >= threshold or close_by_bottom:
                    # Confirm on fresh frames while edge monitoring keeps its stream.
                    if contact:
                        confirmed, final_meta = detect_target_samples(
                            self.robot, label, cx, attempts=3, timeout=1.5
                        )
                        if not confirmed or not track or confirmed.get("track_id") != track:
                            return det, cycle, final_meta, "contact position not confirmed"
                        det, scale = confirmed, _scale(confirmed)
                        if scale < CONTACT_SCALE and confirmed["box"][3] < 0.96:
                            continue
                    self._update(phase="at-target", scale=round(scale, 3))
                    return det, cycle, meta, ""

                if abs(error) > CENTER_TOLERANCE:
                    ok, reason = self._turn_pulse(error, det)
                else:
                    blocker = self._blocked(label, ignored)
                    if blocker:
                        return det, cycle, meta, f"path blocked by {blocker}"
                    ok, reason = self._pulse(self._forward_power(), 0, 0.18, "approaching", det)
                if not ok:
                    return det, cycle, meta, reason
        return det, MAX_CYCLES, meta, "approach cycle limit"

    def goto(self, target, tracks=None):
        return self.go_to(target, tracks)

    def go_to(self, target, tracks=None):
        with self._run_lock:
            self._stop.clear()
            try:
                target, label, resolve_meta = self._resolve(target)
            except Exception as exc:
                return {"ok": False, "action": "go_to", "error": str(exc)}
            self.current = {
                "running": True, "skill": "go_to", "phase": "acquire",
                "target": target, "label": label, **resolve_meta,
            }
            print(f"[level2] go_to start target={target!r} label={label!r}", flush=True)
            try:
                det, cycles, meta, error = self._approach(target, label, track_id=(tracks or {}).get(label))
                return {
                    "ok": not error, "action": "go_to", "target": target,
                    "label": label, "cycles": cycles, "detection": det,
                    "error": error or None, "vision": meta,
                }
            finally:
                self.robot.stop(source="level2:go_to")
                self._update(running=False, phase="failed" if self.current.get("phase") != "at-target" else "done")

    def _contact_view(self, label, destination, track, dest_track):
        frame, detections, meta = capture_detect_all(self.robot)
        selected = []
        for wanted, expected in ((label, track), (destination, dest_track)):
            if not wanted:
                continue
            hits = [d for d in detections if d["label"] == wanted]
            if len(hits) != 1 or hits[0].get("ambiguous") or not hits[0].get("track_id"):
                raise ValueError(f"{wanted} lost or ambiguous")
            if expected is not None and hits[0]["track_id"] != expected:
                raise ValueError(f"{wanted} changed identity")
            selected.append(hits[0])
        boxes = [d["box"] for d in detections]
        for d in detections:
            if d in selected or is_environmental(d["label"]):
                continue
            if abs(box_center_x(d["box"]) - .5) < .16 and _scale(d) >= .48:
                raise ValueError(f"path blocked by {d['label']}")
        return frame, selected, boxes, meta

    def _contact(self, target, destination=None, tracks=None):
        action = "push_to" if destination is not None else "push"
        with self._run_lock:
            self._stop.clear()
            result = {"ok": False, "action": action, "target": target, "push_cycles": 0}
            try:
                _, label, _ = self._resolve(target)
                dest = self._resolve(destination)[1] if destination is not None else None
                if label in NO_CONTACT or dest in NO_CONTACT:
                    raise ValueError("contact with or toward living targets is not allowed")
                allowed = {word.strip() for word in os.getenv("MOVABLE_LABELS", "").split(",")}
                if label not in allowed:
                    raise ValueError(f"{label} is not configured as movable")
                if dest == label:
                    raise ValueError("source and destination must differ")
                self.current = {"running": True, "skill": action, "target": target, "phase": "acquire"}
                det, cycles, _, error = self._approach(target, label, contact=True, ignored=(dest,), track_id=(tracks or {}).get(label))
                result["cycles"] = cycles
                if error or not det or not det.get("track_id"):
                    raise ValueError(error or "contact target unconfirmed")
                with self.robot.vision.exclusive():
                    before, items, boxes, meta = self._contact_view(label, dest, det["track_id"], (tracks or {}).get(dest))
                    for _ in range(PUSH_TO_CYCLES if dest else 1):
                        src = items[0]
                        cx = box_center_x(src["box"])
                        if src["box"][3] >= .98:
                            raise ValueError("contact point outside view")
                        if abs(cx-.5) > CENTER_TOLERANCE or _scale(src) < CONTACT_SCALE:
                            raise ValueError("contact alignment lost")
                        steer = 0.0
                        if dest:
                            dst = items[1]
                            gap = _box_gap(src["box"], dst["box"])
                            level = abs(src["box"][3] - dst["box"][3])
                            if gap <= PUSH_TO_GAP:
                                reason = ("objects already visually adjacent" if level <= PUSH_TO_GAP
                                          else "overlap at different support heights")
                                raise ValueError(reason)
                            steer = max(-18., min(18., 50*(box_center_x(dst["box"])-cx)))
                        ok, error = self._pulse(self._forward_power(), steer, PUSH_TO_PULSE, action, meta)
                        if not ok:
                            raise ValueError(error)
                        result["push_cycles"] += 1
                        after, next_items, next_boxes, next_meta = self._contact_view(
                            label, dest, src["track_id"], items[1]["track_id"] if dest else None)
                        if self._stop.is_set() or next_meta["frame_id"] <= meta["frame_id"]:
                            raise ValueError("push observation interrupted")
                        evidence = displacement(before, after, src["box"], next_items[0]["box"],
                                                boxes, next_boxes)
                        result["evidence"] = evidence
                        if not evidence or not evidence["moved"]:
                            raise ValueError("target displacement unconfirmed")
                        if not dest:
                            break
                        a, b = [item["box"] for item in next_items]
                        if _box_gap(a,b) <= PUSH_TO_GAP:
                            if abs(a[3]-b[3]) > PUSH_TO_GAP:
                                raise ValueError("overlap at different support heights")
                            break
                        if _box_gap(a,b) >= gap and abs(a[3]-b[3]) >= level:
                            raise ValueError("target did not approach destination")
                        before, items, boxes, meta = after, next_items, next_boxes, next_meta
                    else:
                        raise ValueError("push cycle limit")
                result.update(ok=True, outcome="visually adjacent after displacement" if dest else "visual displacement")
            except (ValueError, OSError, RuntimeError) as exc:
                result["error"] = str(exc)
            finally:
                self.robot.stop(source=action)
                self._update(running=False, phase="done" if result["ok"] else "unverified")
            return result

    def push(self, target, tracks=None):
        return self._contact(target, tracks=tracks)

    def push_to(self, source, destination, tracks=None):
        return self._contact(source, destination, tracks)
