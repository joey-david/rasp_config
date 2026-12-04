"""Follow a visible target using PC detections and local motion policy."""

import math
import threading
import time
from collections import deque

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
# Steering strength while driving after a target, relative to straight
# driving's heading hold. 1x with half the forward span let a walking person
# drift out of frame; 2x with the full span whipped the robot around.
FOLLOW_GAIN = 1.4
STEER_SHARE = 0.75  # share of the forward span usable as wheel difference
# Search turns in short steps and holds still long enough for a sharp frame
# to reach the detector; one long sweep blurred the target out of view.
SCAN_PULSE_S, SCAN_LOOK_S = 0.12, 0.35
SEARCH_PAUSE_S = 2.0     # wait between full sweeps, then sweep again
EDGE_OFFSET = 0.3        # last seen this far from center: it left through that edge
MIN_EXIT_RATE = 0.15     # rad/s of target bearing change that shows which way it went
MAX_PREDICT = 0.6        # rad the pursuit aim may lead the last sighting by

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


def _exit(last_seen, sightings):
    """Which way (+1 right, -1 left) the target left the view, and why.

    Its edge of exit when it was last seen near one; otherwise the way its
    world bearing was moving (this cancels the robot's own turning); else
    the side of center it was last seen on.
    """
    offset = last_seen["offset"]
    rate = 0.0
    recent = [(t, h) for t, h in sightings if last_seen["at"] - t <= 1.0]
    if len(recent) >= 2 and recent[-1][0] - recent[0][0] >= 0.2:
        rate = (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0])
    if abs(offset) >= EDGE_OFFSET:
        return (1 if offset > 0 else -1), "edge", rate
    if abs(rate) >= MIN_EXIT_RATE:
        return (1 if rate > 0 else -1), "motion", rate
    return (1 if offset >= 0 else -1), "offset", rate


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
    sightings = deque(maxlen=12)  # (time, world heading) of recent sightings
    exit_side = None  # (side, reason, bearing rate) once the target is lost
    sweep_from = None  # heading the current search sweep started at
    paused_at = None   # when the last sweep ended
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
                    det, meta = detect_target(robot, label, cx, detect_timeout, track_id=locked,
                                              accept_sole=not stop_on_loss)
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
                    if last_seen and exit_side is None:
                        exit_side = _exit(last_seen, sightings)
                        sweep_from, paused_at = last_seen["heading"], None
                    # Scan toward the side the target left from, measured on tracked heading;
                    # after a full sweep, pause, then sweep again from there.
                    side = exit_side[0] if exit_side else 1
                    heading_now = robot.odometry.status().get("heading") if last_seen else None
                    swept = (math.degrees(side * (heading_now - sweep_from))
                             if sweep_from is not None and heading_now is not None else None)
                    if swept is not None and swept >= scan_deg:
                        paused_at = paused_at or time.monotonic()
                        if time.monotonic() - paused_at >= SEARCH_PAUSE_S:
                            sweep_from, paused_at, swept = heading_now, None, 0.0
                    scanning = not pursuing and not stop_on_loss and swept is not None and swept < scan_deg
                    if pursuing:
                        # Head where the target should be by now: its last bearing,
                        # carried on at the rate it was moving. No detection backs
                        # these commands, so the pursuit window bounds them.
                        min_fwd, max_fwd = _forward_range(robot, max_forward)
                        lead = max(-MAX_PREDICT, min(MAX_PREDICT, exit_side[2] * lost_for))
                        steer.aim(last_seen["heading"] + lead, min_fwd, min_fwd, max_fwd,
                                  STEER_SHARE * (max_fwd - min_fwd), gain=FOLLOW_GAIN)
                    elif scanning:
                        steer.pause()
                        min_turn, _ = turn_bounds(robot, TURN_MIN, TURN_MAX)
                        timed_velocity(robot, _stop, 0.0, side * min_turn, SCAN_PULSE_S, "follow",
                                       settle_seconds=SCAN_LOOK_S)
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
                        exit_side=exit_side and ("right" if exit_side[0] > 0 else "left"),
                        exit_reason=exit_side and exit_side[1],
                        **meta,
                    )
                    _note(robot, _state.snapshot())
                    if stop_on_loss:
                        break
                    _stop.wait(max(0, period - (time.monotonic() - started)))
                    continue

                if misses and det.get("track_id", track_id) != track_id:
                    meta["reacquired"] = True
                misses = 0
                exit_side = sweep_from = paused_at = None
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
                    sightings.append((last_seen["at"], aim))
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
                            # Short pulses: at breakaway power a long one whips past the target.
                            turn_pulse_seconds(raw_offset, max_s=0.15),
                            "follow",
                            settle_seconds=0.05, observation=meta,
                        )
                    else:
                        robot.movement.stop(source="follow")
                        result = None
                elif base_linear > 0.0:
                    span = STEER_SHARE * (max_fwd - min_fwd)
                    # Aim at the world heading the target was seen at. The
                    # steering worker tracks it on scene points at camera rate
                    # until the next detection, so box latency does not lag steering.
                    if aim is not None:
                        # Close up, the target itself fills the center and looms:
                        # only steer around obstacles while it is still small.
                        result = steer.aim(aim, base_linear, min_fwd, max_fwd, span, observation=meta,
                                           avoid=box_height < AVOID_MAX_HEIGHT, gain=FOLLOW_GAIN)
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
                _note(robot, _state.snapshot())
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


def _note(robot, state):
    """Put this cycle's follow state on the odometry trace for later review."""
    note = getattr(getattr(robot, "odometry", None), "note", None)
    if note is not None:
        note("follow", **{k: state.get(k) for k in (
            "phase", "seen", "track_id", "raw_offset", "height", "linear", "turn", "veto",
            "lost_s", "last_seen_deg", "exit_side", "exit_reason", "reacquired", "error")})


def stop_follow():
    _stop.set()
    return status()


def is_running():
    return bool(_state.snapshot().get("running"))


def status():
    return _state.snapshot()
