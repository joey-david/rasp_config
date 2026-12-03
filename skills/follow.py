"""Follow a visible target using PC detections and local motion policy."""

import math
import threading
import time

from perception.odometry.runtime import DEFAULT_WIDTH
from perception.vision import DETECT_URL, box_center_x, detect_target, resolve_label
from skills.runtime import (
    centering_turn,
    SkillStatus,
    HeadingSteer,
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
AVOID_MAX_HEIGHT = 0.45  # box height (fraction of frame) above which the target is the looming thing
# After this many detections without the locked track, accept the target
# under a new track id: the detector renumbers a person who was occluded.
REACQUIRE_MISSES = 3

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


def _bearing_deg(robot, last_seen):
    """Turn (degrees, + = right) from the current heading to where the target was last seen."""
    if not last_seen:
        return None
    heading = robot.odometry.status().get("heading")
    if heading is None:
        return None
    return round(math.degrees(last_seen["heading"] - heading), 1)


def _predicted_cx(robot, last_seen, fallback):
    """Image x (0..1) where the last-seen heading lies, given the current tracked heading."""
    heading = robot.odometry.status().get("heading")
    if heading is None:
        return fallback
    cx = 0.5 + (last_seen["heading"] - heading) * robot.odometry.heading.fx_px / DEFAULT_WIDTH
    return min(1.0, max(0.0, cx))


def _forward_range(robot, max_forward=None):
    """Forward power range: gauge floor to a cap with room to steer."""
    min_fwd, max_fwd = forward_bounds(robot, FORWARD_MIN, FORWARD_MAX)
    if max_forward is not None:
        max_fwd = float(max_forward)
    # Keep 10 points above the floor so steering can split across both wheels.
    return min_fwd, min(robot.motion.power, max(max_fwd, min_fwd + 10))


def follow(
    robot,
    target="person",
    hz=DEFAULT_HZ,
    cycles=0,
    detect_timeout=0.45,
    track_id=None,
    stop_on_loss=False,
    max_forward=None,
    pursue_s=1.5,
    scan_deg=180.0,
):
    """Approach and track ``target``.

    ``max_forward`` caps forward power (%), between the gauge floor and the
    motor cap. After losing the target, the robot keeps driving toward the
    world heading it was last seen at for up to ``pursue_s`` seconds (for a
    person stepping around a corner), then turns in short pulses toward the
    side it left from, up to ``scan_deg`` past that heading, and waits.
    """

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
    steering = VisualTurnController(TURN_STOP_DEADBAND, alpha=0.72)
    steer = None
    last_seen = None  # {"heading", "at", "offset", "height"} in the tracker's world frame
    misses = 0
    try:
        # Inside the try: a stop racing this start cancels the worker, and
        # the finally below must still clear "running".
        steer = HeadingSteer(robot, "follow")
        with robot.vision.exclusive():
            while not _stop.is_set() and (not cycles or loop < cycles):
                loop += 1
                started = time.monotonic()
                try:
                    # A planner-assigned identity (stop_on_loss) stays strict.
                    locked = track_id if stop_on_loss or misses < REACQUIRE_MISSES else None
                    if locked is None and last_seen:
                        # Prefer the candidate nearest where the target should appear now.
                        cx = _predicted_cx(robot, last_seen, cx)
                    det, meta = detect_target(robot, label, cx, detect_timeout, track_id=locked)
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
                    misses += 1
                    steering = VisualTurnController(TURN_STOP_DEADBAND, alpha=0.72)
                    lost_for = time.monotonic() - last_seen["at"] if last_seen else None
                    pursuing = (lost_for is not None and lost_for < pursue_s and not stop_on_loss
                                and last_seen["height"] < TARGET_HEIGHT)
                    # Scan toward the side the target left from, measured on tracked heading.
                    side = 1 if last_seen and last_seen["offset"] >= 0 else -1
                    heading_now = robot.odometry.status().get("heading") if last_seen else None
                    swept = (math.degrees(side * (heading_now - last_seen["heading"]))
                             if last_seen and heading_now is not None else None)
                    scanning = not pursuing and not stop_on_loss and swept is not None and swept < scan_deg
                    if pursuing:
                        # Head where the target was last seen. No detection backs
                        # these commands, so the pursuit window bounds them.
                        min_fwd, max_fwd = _forward_range(robot, max_forward)
                        steer.aim(last_seen["heading"], min_fwd, min_fwd, max_fwd, (max_fwd - min_fwd) / 2)
                    elif scanning:
                        steer.pause()
                        min_turn, _ = turn_bounds(robot, TURN_MIN, TURN_MAX)
                        timed_velocity(robot, _stop, 0.0, side * min_turn, 0.15, "follow", settle_seconds=0.05)
                    else:
                        steer.pause()
                        robot.movement.stop(source="follow")
                    _state.update(
                        phase="pursue" if pursuing else "scan" if scanning else "search",
                        veto="",
                        cycle=loop,
                        seen=False,
                        box=None,
                        linear=steer.linear if pursuing else 0,
                        turn=steer.turn if pursuing else 0,
                        lost_s=round(lost_for, 2) if lost_for is not None else None,
                        last_seen_deg=_bearing_deg(robot, last_seen),
                        **meta,
                    )
                    if stop_on_loss:
                        break
                    _stop.wait(max(0, period - (time.monotonic() - started)))
                    continue

                if misses and det.get("track_id", track_id) != track_id:
                    meta["reacquired"] = True
                misses = 0
                track_id = det.get("track_id", track_id)
                cx = box_center_x(det["box"])
                raw_offset = cx - 0.5
                offset, turn_allowed = steering.update(raw_offset)
                box_height = _height(det)
                # World heading the target was seen at (tracked heading for that frame + box bearing).
                aim = robot.odometry.aim_heading(meta.get("frame_id"), raw_offset)
                if aim is not None:
                    last_seen = {"heading": aim, "at": time.monotonic(),
                                 "offset": round(raw_offset, 3), "height": round(box_height, 3)}
                min_turn, max_turn = turn_bounds(robot, TURN_MIN, TURN_MAX)
                min_fwd, max_fwd = _forward_range(robot, max_forward)
                base_linear = _linear(box_height, raw_offset, min_fwd, max_fwd)
                need_pivot = abs(raw_offset) > PIVOT_DEADBAND or (
                    base_linear == 0.0 and abs(raw_offset) > TURN_DEADBAND
                )
                yaw_trim = 0.0
                if need_pivot:
                    steer.pause()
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
                    span = (max_fwd - min_fwd) / 2
                    # Aim at the world heading the target was seen at. The
                    # steering worker tracks it on scene points at camera rate
                    # until the next detection, so box latency does not lag steering.
                    if aim is not None:
                        # Close up, the target itself fills the center and looms:
                        # only steer around obstacles while it is still small.
                        result = steer.aim(aim, base_linear, min_fwd, max_fwd, span, observation=meta,
                                           avoid=box_height < AVOID_MAX_HEIGHT)
                        linear, turn = steer.linear, steer.turn
                        yaw_trim = turn
                    else:
                        # No tracked heading for that frame: steer on the box alone.
                        steer.pause()
                        turn = span * raw_offset / PIVOT_DEADBAND if abs(raw_offset) > TURN_DEADBAND else 0.0
                        linear = min(max_fwd - abs(turn), max(base_linear, min_fwd + abs(turn)))
                        result = robot.movement.set_velocity(linear, turn, source="follow", observation=meta)
                else:
                    steer.pause()
                    linear = turn = 0.0
                    robot.movement.stop(source="follow")
                    result = None
                veto = (result or {}).get("veto") or ""
                if veto:
                    steer.pause()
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
        try:
            if steer is not None:
                steer.close()
            robot.movement.stop(source="follow")
        finally:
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
