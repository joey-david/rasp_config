"""Small runtime helpers shared by actuating skills."""

import math
import threading
import time

from skills.power_gauge import STRAIGHT_TRIM_LIMIT
from skills.tuning import FORWARD_MAX, FORWARD_MIN, TURN_MAX, TURN_MIN


def turn_bounds(robot, default_min=TURN_MIN, default_max=TURN_MAX):
    movement = getattr(robot, "movement", None)
    fn = getattr(movement, "turn_bounds", None)
    if callable(fn):
        return fn(default_max=default_max)
    return float(default_min), float(default_max)


def forward_bounds(robot, default_min=FORWARD_MIN, default_max=FORWARD_MAX):
    movement = getattr(robot, "movement", None)
    fn = getattr(movement, "forward_bounds", None)
    if callable(fn):
        return fn(default_max=default_max)
    return float(default_min), float(default_max)


def centering_turn(error, floor, cap, deadband=0.0, gain=0.0):
    """Use the breakaway duty for a pivot. Pulse duration sets its travel."""
    if abs(error) <= deadband:
        return 0.0
    power = min(cap, max(floor, gain * abs(error)))
    return power if error > 0 else -power


def turn_pulse_seconds(error, spinup_s=0.055, gain=0.55, min_s=0.085, max_s=0.22):
    """Leave time for spin-up and shorten the pulse near center."""
    raw = float(spinup_s) + abs(float(error)) * float(gain)
    return round(max(float(min_s), min(float(max_s), raw)), 3)


class VisualTurnController:
    """Smooth delayed box centers and reject one-frame turn reversals."""

    def __init__(self, stop_deadband, alpha=0.45, reverse_frames=2):
        self.stop_deadband = float(stop_deadband)
        self.alpha = float(alpha)
        self.reverse_frames = int(reverse_frames)
        self.filtered = None
        self.direction = 0
        self.pending_direction = 0
        self.pending_frames = 0

    def update(self, raw_offset):
        raw_offset = float(raw_offset)
        self.filtered = (
            raw_offset
            if self.filtered is None
            else self.alpha * raw_offset + (1 - self.alpha) * self.filtered
        )
        wanted = (
            1
            if self.filtered > self.stop_deadband
            else -1
            if self.filtered < -self.stop_deadband
            else 0
        )
        if not wanted:
            self.direction = self.pending_direction = self.pending_frames = 0
            return self.filtered, True
        # The latest box must still support the proposed turn.
        if wanted * raw_offset <= self.stop_deadband:
            self.pending_direction = self.pending_frames = 0
            return self.filtered, False
        if not self.direction or wanted == self.direction:
            self.direction = wanted
            self.pending_direction = self.pending_frames = 0
            return self.filtered, True
        if wanted != self.pending_direction:
            self.pending_direction, self.pending_frames = wanted, 1
        else:
            self.pending_frames += 1
        if self.pending_frames < self.reverse_frames:
            return self.filtered, False
        self.direction = wanted
        self.pending_direction = self.pending_frames = 0
        return self.filtered, True


class SkillStatus:
    def __init__(self, initial=None):
        self._data = dict(initial or {})

    def update(self, **items):
        self._data = {**self._data, **items}
        return self.snapshot()

    def reset(self, **items):
        self._data = dict(items)
        return self.snapshot()

    def snapshot(self):
        return dict(self._data)


def number(value, default, lo=None, hi=None):
    try:
        out = float(value)
    except Exception:
        out = float(default)
    if lo is not None:
        out = max(lo, out)
    if hi is not None:
        out = min(hi, out)
    return out


def integer(value, default, lo=None, hi=None):
    return int(number(value, default, lo, hi))


def _clip(value, limit):
    return max(-limit, min(limit, value))


class StraightHeading:
    """Hold the heading a straight forward segment started with.

    The odometry's ``heading`` comes from tracked scene points, so the error
    is measured, not integrated from rates. ``bias`` is the learned wheel
    balance: it starts from the power gauge's saved value, integrates the
    heading error while driving, and goes back to the gauge in ``finish`` so
    the next segment, however short, starts balanced.

    Driving forward, it also steers around what looms ahead: when the
    center's time to contact drops and one side is clearly more open, the
    held heading shifts toward that side, stays shifted until the center
    has been clear for a moment, then returns. ``blocked`` reports a wall
    (every sector close) for callers that should stop.
    """

    # Per rad, per rad/s, per rad*s. Tuned on the rug: KP 30 / KD 4 swung
    # +-16 deg; 10 / 8 held a 3 s leg within +-6 deg.
    KP, KD, KI = 10.0, 8.0, 20.0
    LEARN_BAND = 0.1  # rad; larger errors come from new aims, not wheel imbalance
    # Seconds to contact (see perception/odometry/looming.py). Open floor
    # never read below 2.6 s; collisions fell to ~1 s.
    AVOID_TTC, WALL_TTC, OPEN_MARGIN = 1.8, 1.5, 0.8
    DETOUR, DETOUR_HOLD_S = math.radians(25), 1.2

    def __init__(self, robot, limit=6.0, reverse=False):
        # Heading feedback has the same sign in reverse (the turn command
        # sets the wheel difference either way); only the balance differs.
        self.direction = "reverse" if reverse else "forward"
        self.gauge = getattr(robot, "power_gauge", None)
        self.odometry = getattr(robot, "odometry", None)
        self.bias = float(self.gauge.straight_trim(self.direction)) if self.gauge is not None else 0.0
        self.limit = limit
        self.ref = self.last_frame = None
        self.avoid = not reverse  # the camera only sees ahead
        self.detour, self.detour_until, self.blocked = 0.0, 0.0, False

    def _detour(self, sample, now):
        """Heading offset (rad) that steers around a looming obstacle."""
        if self.avoid and sample.get("ttc_fresh"):
            left, center, right = sample["ttc"]
            self.blocked = max(left, center, right) < self.WALL_TTC
            if center < self.AVOID_TTC and max(left, right) > center + self.OPEN_MARGIN:
                if not self.detour:
                    self.detour = self.DETOUR if right > left else -self.DETOUR
                self.detour_until = now + self.DETOUR_HOLD_S
        if now > self.detour_until:
            self.detour = 0.0
        return self.detour

    def trim(self, sample, now=None):
        """Angular command for this instant (+ speeds up the left wheel)."""
        now = time.time() if now is None else now
        frame_at = sample.get("frame_at", 0.0)
        if not sample.get("heading_fresh") or not 0 <= now - frame_at <= 0.2:
            return _clip(self.bias, self.limit)
        if self.ref is None:
            self.ref = sample["heading"]
        error = sample["heading"] - (self.ref + self._detour(sample, now))  # radians, + = right of aim
        if self.last_frame is not None and frame_at != self.last_frame and abs(error) < self.LEARN_BAND:
            step = self.KI * error * (frame_at - self.last_frame)
            self.bias = _clip(self.bias - step, STRAIGHT_TRIM_LIMIT)
        self.last_frame = frame_at
        turn = _clip(self.bias - self.KP * error - self.KD * sample.get("heading_rate", 0.0), self.limit)
        if self.odometry is not None:
            self.odometry.note(hold_ref=round(self.ref, 4), detour=round(self.detour, 3),
                               blocked=self.blocked, bias=round(self.bias, 2), trim=round(turn, 2))
        return turn

    def finish(self):
        if self.gauge is not None and self.ref is not None:
            self.gauge.learn_straight_trim(self.bias, self.direction)


class TurnRate:
    """Hold a turn rate measured on tracked points, for held A/D keys.

    The target rate starts low and rises smoothly while the key is held. A
    pivot first ramps power quickly from just under the last breakaway
    point; once it turns, power drops to what the last turn of this kind
    ended at, since keeping a turn going takes far less than starting it,
    and then follows the rate error. ``memory`` carries both powers from
    one key press to the next.
    """

    KI = 40.0          # power % per (rad/s error * s) once turning
    RAMP = 50.0        # power % per s while waiting for the pivot to break away
    DETECT_S = 0.15    # camera lag: the ramp overshoots breakaway by about this much
    CRUISE_SHARE = 0.65  # first guess at cruise power, as a share of breakaway
    MIN_POWER = 20.0   # on the rug a pivot at 10-15 % stalls

    def __init__(self, robot, sign, moving, memory):
        self.robot, self.sign, self.moving, self.memory = robot, sign, moving, memory
        # Turning while driving adds to forward power, which already rolls.
        self.rolling = moving
        if moving:
            self.power = memory.get("cruise", 0.0)
        else:
            self.power = memory.get("breakaway", float(turn_bounds(robot)[0])) - 4.0
        self.started = time.monotonic()
        self.last_frame = None
        self.rate = 0.0

    def target(self, now):
        start, top = (0.3, 0.9) if self.moving else (0.45, 1.6)  # rad/s; 1.6 is ~90 deg/s
        return start + (top - start) * min(1.0, (now - self.started) / 1.0)

    def _step(self, target, dt):
        if not self.rolling:
            if self.rate < 0.5 * target:
                self.power += self.RAMP * dt
                return
            self.rolling = True
            self.memory["breakaway"] = self.power - self.RAMP * self.DETECT_S
            self.power = self.memory.get("cruise", self.CRUISE_SHARE * self.memory["breakaway"])
        elif not self.moving and self.rate < 0.2 * target:
            self.rolling = False  # stalled: find breakaway again
            return
        self.power += self.KI * (target - self.rate) * dt
        self.memory["cruise"] = self.power

    def command(self, sample, now=None):
        now = time.monotonic() if now is None else now
        frame_at = sample.get("frame_at")
        fresh = sample.get("heading_fresh") and 0 <= time.time() - (frame_at or 0) <= 0.2
        if fresh and frame_at != self.last_frame:
            measured = self.sign * float(sample.get("heading_rate") or 0.0)
            self.rate += 0.5 * (measured - self.rate)  # light smoothing of per-frame rates
            if self.last_frame is not None:
                self._step(self.target(now), frame_at - self.last_frame)
            self.last_frame = frame_at
        self.power = max(0.0 if self.moving else self.MIN_POWER, min(100.0, self.power))
        if hasattr(self.robot, "odometry"):
            self.robot.odometry.note(turn_target=round(self.sign * self.target(now), 2),
                                     turn_rate=round(self.sign * self.rate, 2), turn_power=round(self.sign * self.power, 1))
        return self.sign * self.power


class HeadingSteer:
    """Steer toward a world heading at camera rate between slower detections.

    A skill calls ``aim`` once per detection with the heading its target was
    seen at; a worker keeps steering on the tracked heading until the next
    one. ``pause`` stops the worker's commands before the skill pivots or
    stops. Commands carry the detection, so the motor layer vetoes them once
    it expires and the worker then waits for a new aim.
    """

    def __init__(self, robot, source):
        self.robot, self.source = robot, source
        self.hold = StraightHeading(robot)
        self.turn = self.linear = 0.0
        self._plan = None  # (linear, floor, ceiling, observation)
        self._lock = threading.Lock()
        self._done = threading.Event()
        spawn = getattr(getattr(robot, "owner", None), "thread", None)
        if spawn is not None:
            self._worker = spawn(self._run, name=f"{source}-steer")
        else:
            self._worker = threading.Thread(target=self._run, daemon=True)
            self._worker.start()

    def _command(self):
        # Caller holds the lock. Keep the slower wheel above breakaway.
        linear, floor, ceiling, observation = self._plan
        turn = self.hold.trim(self.robot.odometry.status())
        if self.hold.blocked:
            self.robot.movement.stop(source=self.source)
            self._plan = None
            self.turn = self.linear = 0.0
            return {"ok": False, "veto": "obstacle ahead"}
        command = min(ceiling - abs(turn), max(linear, floor + self.hold.limit))
        result = self.robot.movement.set_velocity(command, turn, source=self.source, observation=observation)
        self.turn, self.linear = turn, command
        if result and result.get("ok") is False:
            self._plan = None
        return result

    def aim(self, heading, linear, floor, ceiling, limit, observation=None, avoid=True):
        with self._lock:
            self.hold.ref, self.hold.limit, self.hold.avoid = heading, limit, avoid
            self._plan = (linear, floor, ceiling, observation)
            return self._command()

    def pause(self):
        with self._lock:
            self._plan = None

    def _run(self):
        while not self._done.wait(1 / 30):
            with self._lock:
                if self._plan is not None:
                    self._command()

    def close(self):
        self.pause()
        self._done.set()
        self._worker.join(timeout=1.0)
        self.hold.finish()


def timed_velocity(
    robot,
    stop_event,
    linear,
    angular,
    seconds,
    source,
    settle_seconds=0.0,
    refresh_seconds=0.2,
    observe_stall=True,
    observation=None,
):
    duration = max(0.0, float(seconds))
    gauge = getattr(robot, "power_gauge", None) if observe_stall else None
    odometry = getattr(robot, "odometry", None) if gauge is not None else None
    pure_turn = bool(angular) and not bool(linear)
    axis = "turn" if pure_turn else None
    before_gray, before_id = None, None
    if (
        axis
        and duration >= 0.085
        and odometry is not None
        and hasattr(odometry, "capture_gray")
        and hasattr(odometry, "measure_shift")
    ):
        before_gray, _, before_id, _ = odometry.capture_gray()

    # Forward travel starts from the learned wheel balance; a straight
    # command also holds its starting heading, refreshed every camera frame.
    heading = StraightHeading(robot, reverse=linear < 0) if linear and hasattr(robot, "odometry") else None
    hold = heading is not None and not angular
    deadline = time.monotonic() + duration
    result = None
    vetoed = False
    try:
        while not stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            command, turn = linear, angular
            if hold:
                # Split the trim across both wheels around a base that keeps
                # the slower one at or above breakaway; at the floor itself a
                # small trim stalls one wheel and the robot swings.
                turn = heading.trim(robot.odometry.status())
                if heading.blocked:
                    result = {"ok": False, "veto": "obstacle ahead"}
                    vetoed = True
                    break
                command = math.copysign(max(abs(linear), forward_bounds(robot)[0] + heading.limit), linear)
            elif heading is not None:
                turn = angular + _clip(heading.bias, heading.limit)
                command = math.copysign(abs(linear) + abs(turn - angular), linear)
            result = robot.movement.set_velocity(command, turn, source=source, observation=observation)
            if result and result.get("ok") is False:
                vetoed = True
                break
            if stop_event.wait(min(refresh_seconds, remaining, 1 / 30 if hold else refresh_seconds)):
                break
    finally:
        robot.movement.stop(source=source)
        if hold:
            heading.finish()
    if settle_seconds and not stop_event.is_set():
        stop_event.wait(settle_seconds)

    if before_gray is not None and not vetoed and not stop_event.is_set():
        stop_id = before_id or 0
        camera = getattr(robot, "camera", None)
        if camera is not None and hasattr(camera, "latest"):
            _, _, latest_id = camera.latest()
            if latest_id:
                stop_id = max(stop_id, latest_id)
        # Wait past camera pipeline latency (~2 frames at 30fps) when no settle delay ran.
        target_id = stop_id + (0 if settle_seconds >= 0.06 else 2)
        after_gray, _, _, _ = odometry.capture_gray(after_frame_id=target_id, timeout=0.14)
        if after_gray is not None:
            shift = odometry.measure_shift(before_gray, after_gray)
            power_cap = getattr(getattr(robot, "motion", None), "power", None)
            if result and result.get("event_id") is not None:
                robot.motion.record_shift(result["event_id"], shift)
            gauge.observe_pulse(axis, abs(angular), shift["dx"], shift["fresh"], power_cap=power_cap)
    return result
