"""Layer 1 motion API: normalized movement primitives, no web/camera logic."""

from __future__ import annotations

from collections import deque
import math
import os
import threading
import time

try:
    if __package__:
        from .motors import Motors
    else:  # pragma: no cover - direct script execution
        from motors import Motors
except ModuleNotFoundError as exc:  # permit fake-backend tests off the Pi
    if exc.name != "lgpio":
        raise
    Motors = None

WATCHDOG_SECONDS = float(os.environ.get("MOTOR_WATCHDOG_SECONDS", "0.75"))
RELEASE_IDLE_SECONDS = float(os.environ.get("MOTOR_RELEASE_IDLE_SECONDS", "5.0"))


def clamp(v: float, lo: float = -100.0, hi: float = 100.0) -> float:
    """Clamp a numeric motor command into the safe normalized range."""
    value = float(v)
    if not math.isfinite(value):
        raise ValueError("motor command must be finite")
    return max(lo, min(hi, value))


class Motion:
    """Immediate normalized motion API.

    This layer intentionally does not do acceleration ramps, turn smoothing,
    camera logic, or behavior-specific motion policy. Callers decide what
    commands to send; this class only clamps them, sends them to the motor
    backend, remembers state, and stops stale commands through a watchdog.
    """

    def __init__(
        self,
        backend: Motors | None = None,
        power_cap: float | None = None,
    ):
        if backend is None and Motors is None:
            raise RuntimeError("lgpio is unavailable; pass a motor backend")
        self.backend = backend or Motors()

        self.left = 0.0
        self.right = 0.0
        self.speed = 0.0
        self.linear = 0.0
        self.angular = 0.0
        self.direction = "stopped"
        self.turning = "not"
        configured_cap = os.getenv("MOTOR_POWER", "100") if power_cap is None else power_cap
        self.power = clamp(configured_cap, 0.0, 100.0)
        self._events = deque(maxlen=256)
        self._expires_at = 0.0
        self._observation = None
        self._event_id = 0
        self._action_id = None

        # last command time for watchdog, and last log time for status changes
        self._last_cmd = time.monotonic()
        self._watchdog_alive = 0.0
        self._idle_since = time.monotonic()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _record(self, source, requested, applied, veto=None):
        self._event_id += 1
        self._events.append({
            "event_id": self._event_id, "action_id": self._action_id,
            "at": time.monotonic(), "source": source, "requested": requested,
            "applied": applied, "veto": veto,
            "expires_at": self._expires_at if applied and any(applied) else None,
            "observation": self._observation,
        })

    def record_shift(self, event_id, shift):
        """Attach an observed image shift to the command that produced the pulse."""
        with self._lock:
            for event in reversed(self._events):
                if event["event_id"] == event_id:
                    event["observed_shift"] = dict(shift)
                    return

    def events(self, after=0):
        with self._lock:
            return {"latest": self._event_id,
                    "truncated": bool(self._events and after < self._events[0]["event_id"] - 1),
                    "events": [dict(e) for e in self._events if e["event_id"] > after]}

    def _remember(self, left: float, right: float) -> None:
        self.left = round(clamp(left), 1)
        self.right = round(clamp(right), 1)
        self.linear = (self.left + self.right) / 2
        self.angular = (self.left - self.right) / 2
        self.speed = round(abs(self.linear), 1)
        self.direction = (
            "forward"
            if self.linear > 0
            else "reverse"
            if self.linear < 0
            else "turning"
            if self.left or self.right
            else "stopped"
        )
        self.turning = (
            "right" if self.angular > 0 else "left" if self.angular < 0 else "not"
        )
        self._idle_since = (
            None if (self.left or self.right) else self._idle_since or time.monotonic()
        )

    def tank(self, left: float, right: float, *, source="tank", action_id=None, veto=None, observation=None) -> dict:
        """Drive the left and right motors immediately.

        Args:
            left: Left motor command from -100.0 to 100.0.
            right: Right motor command from -100.0 to 100.0.

        Returns:
            Current motion status.
        """
        # Scale both wheels together so steering survives the power cap.
        requested = (float(left), float(right))
        if veto:
            left = right = 0.0
        peak = max(abs(float(left)), abs(float(right)))
        if peak > self.power > 0:
            left, right = left * self.power / peak, right * self.power / peak
        left = round(clamp(left, -self.power, self.power), 1)
        right = round(clamp(right, -self.power, self.power), 1)

        with self._lock:
            if self._stop.is_set():
                status = self.status()
                if left or right:
                    status.update(ok=False, veto="motor controller closed")
                return status
            if action_id is not None:
                self._action_id = action_id
            self._last_cmd = time.monotonic()
            self._expires_at = self._last_cmd + WATCHDOG_SECONDS
            self._observation = None
            if observation is not None:
                self._observation = {key: observation.get(key) for key in
                                     ("frame_id", "captured_at", "capture_mode", "deadline")}
                deadline = observation.get("deadline")
                if not isinstance(deadline, (float, int)) or not math.isfinite(deadline) or deadline <= self._last_cmd:
                    veto = veto or "expired observation"
                    left = right = 0.0
                else:
                    self._expires_at = min(self._expires_at, deadline)
            if left or right or self.left or self.right:
                try:
                    self.backend.drive(left, right)
                except Exception as e:
                    print(f"[motion] drive error: {e}", flush=True)
                    self._record(source, requested, None, str(e))
                    self.backend.last = (None, None)  # force backend retry next time
                    raise
            self._remember(left, right)
            self._record(source, requested, (left, right), veto)
            status = self.status()
            if veto:
                status.update(ok=False, veto=veto)
            return status

    def set_velocity(self, linear: float, angular: float, **context) -> dict:
        """Drive using normalized linear/angular commands.

        Args:
            linear: Forward/reverse command from -100.0 to 100.0.
            angular: Turn command from -100.0 to 100.0.
                Positive turns right, negative turns left.
        """
        return self.tank(linear + angular, linear - angular, **context)

    def stop(self, source="stop") -> dict:
        """Stop both motors immediately."""
        return self.tank(0, 0, source=source)

    def close(self) -> None:
        """Stop watchdog and release the motor backend."""
        self._stop.set()
        with self._lock:
            if self.left or self.right:
                self.backend.drive(0, 0)
            self._remember(0, 0)
            self.backend.close()
            self._record("close", (0, 0), (0, 0))

    def release(self) -> None:
        """Release GPIO after the motors are already stopped."""
        with self._lock:
            if not (self.left or self.right):
                self.backend.close()

    def _watchdog(self) -> None:
        """Stop the robot if no fresh command arrives within the timeout."""
        while not self._stop.is_set():
            self._watchdog_alive = time.monotonic()
            time.sleep(0.1)

            with self._lock:
                stale = (
                    time.monotonic() >= self._expires_at
                )
                moving = self.left or self.right
                idle_release = (
                    RELEASE_IDLE_SECONDS > 0
                    and self._idle_since
                    and time.monotonic() - self._idle_since > RELEASE_IDLE_SECONDS
                )
                if idle_release:
                    self.backend.close()
                    self._idle_since = time.monotonic()
                if stale and moving:
                    try:
                        self.stop(source="watchdog")
                    except Exception as exc:
                        print(f"[motion] watchdog stop failed: {exc}", flush=True)

    def status(self) -> dict:
        """Return detailed motion and backend state."""
        with self._lock:
            backend = self.backend.status()
            return {
                "event_id": self._event_id,
                "left": self.left,
                "right": self.right,
                "speed": self.speed,
                "linear": self.linear,
                "angular": self.angular,
                "direction": self.direction,
                "turning": self.turning,
                "power": self.power,
                "released": not backend.get("claimed", True),
                "watchdog_alive": round(time.monotonic() - self._watchdog_alive, 2)
                if self._watchdog_alive
                else None,
                "backend": backend,
            }


if __name__ == "__main__":
    # simple test script to verify motors are working, and demonstrate usage of the Motion API
    motion = Motion()
    try:
        print("Driving forward...")
        for i in range(10):
            motion.set_velocity(50, 0)
            time.sleep(0.1)

        print("Driving reverse...")
        for i in range(10):
            motion.set_velocity(-50, 0)
            time.sleep(0.1)

        print("Turning right...")
        for i in range(10):
            motion.set_velocity(0, 50)
            time.sleep(0.1)

        print("Turning left...")
        for i in range(10):
            motion.set_velocity(0, -50)
            time.sleep(0.1)

        print("Stopping...")
        motion.stop()
    finally:
        motion.close()
