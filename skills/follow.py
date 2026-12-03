"""Follow a visible target using PC detections and local motion policy."""

import threading
import time

from perception.vision import DETECT_URL, box_center_x, detect_target, resolve_label
from skills.runtime import (
    centering_turn,
    SkillStatus,
    VisualTurnController,
    forward_bounds,
    timed_velocity,
    turn_bounds,
    turn_pulse_seconds,
)
from skills.tuning import (
    FORWARD_MAX,
    FORWARD_MIN,
    TURN_DEADBAND,
    TURN_MAX,
    TURN_MIN,
    TURN_STOP_DEADBAND,
)

DEFAULT_HZ = 10
TARGET_HEIGHT = 0.68
PIVOT_DEADBAND = 0.22

_stop = threading.Event()
_state = SkillStatus({"running": False})


def _height(det):
    box = det.get("box") or [0, 0, 0, 0]
    return max(0.0, float(box[3]) - float(box[1]))


def _linear(box_height, offset, min_linear=FORWARD_MIN, max_linear=FORWARD_MAX):
    if box_height >= TARGET_HEIGHT or abs(offset) > PIVOT_DEADBAND:
        return 0.0
    distance = 1 - max(0.0, box_height) / TARGET_HEIGHT
    return min_linear + distance * (max_linear - min_linear)


class StraightHeading:
    """Hold the heading from the start of an uninterrupted straight segment.

    Uses the whole-band visual yaw rate. On recorded floor runs it matched
    feature-tracked heading change; side-band averages read low wherever one
    side was much nearer than the other.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.since = None
        self.last_frame = None
        self.error = 0.0

    def trim(self, sample, limit, now=None):
        now = time.time() if now is None else now
        if self.since is None:
            self.since = now
            return 0.0
        rate = sample.get("rad_s")
        frame_at = sample.get("frame_at", 0.0)
        if (rate is None or not sample.get("fresh")
                or not 0 <= now - frame_at <= .20 or frame_at - sample["dt"] < self.since):
            return 0.0
        if frame_at != self.last_frame:
            self.error = max(-.25, min(.25, self.error + rate * sample["dt"]))
            self.last_frame = frame_at
        return max(-limit, min(limit, -10.0 * rate - 15.0 * self.error))


def follow(
    robot,
    target="person",
    hz=DEFAULT_HZ,
    cycles=0,
    detect_timeout=0.45,
    track_id=None,
    stop_on_loss=False,
):
    _stop.clear()
    target = str(target or "person").strip() or "person"
    period = 1 / max(1, float(hz))
    try:
        label, resolve_meta = resolve_label(target)
    except Exception as e:
        label, resolve_meta = target, {"resolve_error": str(e)}

    _state.reset(
        running=True,
        skill="follow",
        phase="track",
        target=target,
        label=label,
        detector=DETECT_URL,
        target_height=TARGET_HEIGHT,
        stop_height=TARGET_HEIGHT,
        **resolve_meta,
    )
    loop, cx = 0, 0.5
    heading = StraightHeading()
    steering = VisualTurnController(TURN_STOP_DEADBAND, alpha=0.72)
    try:
        with robot.vision.exclusive():
            while not _stop.is_set() and (not cycles or loop < cycles):
                loop += 1
                started = time.monotonic()
                try:
                    det, meta = detect_target(robot, label, cx, detect_timeout, track_id=track_id)
                except Exception as e:
                    det, meta = None, {"error": str(e)}
                meta = {"error": "", **(meta or {})}

                if _stop.is_set():
                    break
                # The stream request waits for a new frame. Bound the entire
                # request, including capture and time spent waiting for inference.
                if time.monotonic() - started > detect_timeout:
                    det = None
                    meta["error"] = "detection deadline exceeded"
                if not det:
                    heading.reset()
                    steering = VisualTurnController(TURN_STOP_DEADBAND, alpha=0.72)
                    robot.movement.stop(source="follow")
                    _state.update(
                        phase="search",
                        veto="",
                        cycle=loop,
                        seen=False,
                        box=None,
                        linear=0,
                        turn=0,
                        **meta,
                    )
                    if stop_on_loss:
                        break
                    _stop.wait(max(0, period - (time.monotonic() - started)))
                    continue

                track_id = det.get("track_id", track_id)
                cx = box_center_x(det["box"])
                raw_offset = cx - 0.5
                offset, turn_allowed = steering.update(raw_offset)
                box_height = _height(det)
                min_turn, max_turn = turn_bounds(robot, TURN_MIN, TURN_MAX)
                min_fwd, max_fwd = forward_bounds(robot, FORWARD_MIN, FORWARD_MAX)
                base_linear = _linear(box_height, raw_offset, min_fwd, max_fwd)
                need_pivot = abs(raw_offset) > PIVOT_DEADBAND or (
                    base_linear == 0.0 and abs(raw_offset) > TURN_DEADBAND
                )
                yaw_trim = 0.0
                if need_pivot:
                    heading.reset()
                    linear = 0.0
                    turn = centering_turn(offset, min_turn, max_turn, TURN_STOP_DEADBAND) if turn_allowed else 0.0
                    if turn:
                        result = timed_velocity(
                            robot,
                            _stop,
                            0.0,
                            turn,
                            turn_pulse_seconds(raw_offset),
                            "follow",
                            settle_seconds=0.05, observation=meta,
                        )
                    else:
                        robot.movement.stop(source="follow")
                        result = None
                elif base_linear > 0.0:
                    # Keep both wheels >= min_fwd while smoothly steering toward center.
                    max_fwd = min(robot.motion.power, max(max_fwd, min_fwd + 10))
                    span = (max_fwd - min_fwd) / 2
                    turn = span * raw_offset / PIVOT_DEADBAND if abs(raw_offset) > TURN_DEADBAND else 0.0
                    if abs(raw_offset) > TURN_DEADBAND:
                        heading.reset()
                    else:
                        # Preserve the forward floor. At the gauge ceiling use
                        # a little motor headroom for the faster wheel only.
                        sample = robot.odometry.status()
                        yaw_trim = heading.trim(sample, min(5., span))
                        turn = yaw_trim
                    linear = min(max_fwd - abs(turn), max(base_linear, min_fwd + abs(turn)))
                    result = robot.movement.set_velocity(linear, turn, source="follow", observation=meta)
                else:
                    heading.reset()
                    linear = turn = 0.0
                    robot.movement.stop(source="follow")
                    result = None
                veto = (result or {}).get("veto") or ""
                if veto:
                    heading.reset()
                    linear = turn = 0.0
                _state.update(
                    phase="blocked" if veto else "follow" if linear else "turn" if turn else "hold",
                    veto=veto,
                    cycle=loop,
                    seen=True,
                    track_id=track_id,
                    box=det["box"],
                    score=det.get("score"),
                    cx=round(cx, 3),
                    yaw_trim=round(yaw_trim, 2),
                    raw_offset=round(raw_offset, 3),
                    offset=round(offset, 3),
                    height=round(box_height, 3),
                    linear=round(linear, 1),
                    turn=round(turn, 1),
                    turn_reversal_held=not turn_allowed,
                    **meta,
                )
                if veto and stop_on_loss:
                    break
                _stop.wait(max(0, period - (time.monotonic() - started)))
    finally:
        robot.movement.stop(source="follow")
        _state.update(running=False)
    final = status()
    return {"ok": bool(final.get("seen") and not final.get("veto") and not _stop.is_set()),
            "action": "follow", "cycles": loop, "track_id": track_id,
            "reason": final.get("veto") or final.get("error") or final.get("phase")}


def stop_follow():
    _stop.set()
    return status()


def is_running():
    return bool(_state.snapshot().get("running"))


def status():
    return _state.snapshot()
