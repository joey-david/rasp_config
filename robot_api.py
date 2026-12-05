"""Central robot facade. Web and skills call this, not hardware directly."""

import time
import os
from pathlib import Path

from autonomy import AutonomyController
from hardware.ownership import MotionOwner, owned_write
from hardware.motion import Motion, WATCHDOG_SECONDS
from hardware.safety.safety import (
    command_allowed,
    reset as reset_safety,
    start as start_safety,
    status as safety_status,
    stop as stop_safety,
)
from perception.camera import Camera
from perception.odometry.runtime import RobotOdometry
from perception.remote import RemotePerception
from perception.vision import VisionScanner
from skills import emotes
from skills import find as find_skill
from skills import follow as follow_skill
from skills.objects import ObjectSkills
from skills.power_gauge import PowerGauge
from skills.runtime import StraightHeading, TurnRate
from skills.tuning import FORWARD_MAX, TURN_MAX



SURFACE_FILE = Path.home() / ".local" / "state" / "mischief-bot" / "motion_surface"


def _saved_surface():
    """Operating surface saved on the robot (e.g. "floor"); survives reboots, unlike
    the runtime systemd drop-in. Anything unreadable means the safe default."""
    try:
        return SURFACE_FILE.read_text().strip() or "tabletop"
    except OSError:
        return "tabletop"


class SkillMovement:
    """Reusable motion policy helpers for skills."""

    def __init__(self, robot):
        self.robot = robot

    def set_velocity(self, linear, angular, seq=None, source="skill", observation=None):
        return self.robot.set_velocity(linear, angular, seq=seq, source=source, observation=observation)

    def stop(self, seq=None, source="skill"):
        return self.robot.stop(seq=seq, source=source)

    def turn_bounds(self, default_max=TURN_MAX):
        return self.robot.power_gauge.turn_bounds(
            default_max=default_max, power_cap=self.robot.motion.power
        )

    def forward_bounds(self, default_max=FORWARD_MAX):
        return self.robot.power_gauge.forward_bounds(
            default_max=default_max, power_cap=self.robot.motion.power
        )


class RobotAPI:
    def __init__(self):
        self.motion_surface = os.getenv("MOTION_SURFACE") or _saved_surface()
        self.owner = MotionOwner()
        self.camera = Camera()
        self.motion = Motion()
        self.perception = RemotePerception()
        self.vision = VisionScanner(self)
        self.odometry = RobotOdometry(self)
        self.camera.on_gray = self.odometry.observe_gray
        self.power_gauge = PowerGauge()
        self.skills = ObjectSkills(self)
        self.movement = SkillMovement(self)
        self.autonomy = AutonomyController(self)
        self.control = {"mode": "idle", "keys": "", "source": "none"}
        # Replaced by the web server with its skill registry; Level 0 learns its
        # edge baseline only while no skill is active.
        self.skill_active = lambda: bool(self.skills.current.get("running"))
        self._status_cache = {}
        self._status_at = 0.0
        self._status_ttl = 0.1
        self._last_motion_seq = -1
        self._last_trace_command = None
        self._key_heading = None  # StraightHeading while W or S alone is held
        self._key_turn = None     # TurnRate while A or D is held
        self._turn_power = {}     # power the last turn of each kind ended with

    @property
    def direction(self):
        return self.motion.direction

    @property
    def speed(self):
        return self.motion.speed

    def start(self):
        self.camera.start()
        print("[perception] camera stream starting", flush=True)
        start_safety(self)
        self.vision.start()
        print(f"[perception] scanner started at {self.vision.hz:g} Hz", flush=True)

    def close(self):
        with self.owner.lock:
            self.operator_stop(source="shutdown")
            self.motion.close()
        self.autonomy.stop()
        self.stop()
        self.vision.stop()
        stop_safety()
        self.camera.stop()

    def arm_manual(self):
        with self.owner.lock:
            token = self.owner.arm_manual()
            if token is None:
                return {"ok": False, "error": "another action owns motion"}
            self.stop(source="operator-arm")
            self._last_motion_seq = -1
            self._manual_deadline = time.monotonic() + WATCHDOG_SECONDS
            return {"ok": True, "session": token}

    def manual_command(self, session, seq, command, *args, **kwargs):
        with self.owner.lock:
            if not session or session != self.owner.manual or time.monotonic() >= self._manual_deadline:
                return {"ok": False, "error": "drive session expired"}
            if type(seq) is not int or seq <= self._last_motion_seq:
                return {"ok": False, "stale": True, "seq": self._last_motion_seq}
            result = command(*args, seq=seq, **kwargs)
            self._manual_deadline = time.monotonic() + WATCHDOG_SECONDS
            return result

    def _fresh_motion_seq(self, seq):
        try:
            seq = int(seq)
        except Exception:
            return True
        if seq <= self._last_motion_seq:
            return False
        self._last_motion_seq = seq
        return True

    @owned_write
    def stop(self, seq=None, source="stop"):
        self._fresh_motion_seq(seq)
        self.control = {"mode": "idle", "keys": "", "source": source}
        self._end_key_heading()
        self._key_turn = None
        self._status_at = 0.0
        was_moving = bool(self.motion.left or self.motion.right)
        out = self.motion.stop(source=source)
        if was_moving:
            self._last_trace_command = None
        if was_moving and source not in {"web", "http"}:
            print(f"[level1] stop source={source}", flush=True)
        return out

    def _end_key_heading(self):
        heading, self._key_heading = self._key_heading, None
        if heading is not None:
            heading.finish()

    def operator_stop(self, seq=None, source="stop"):
        with self.owner.lock:
            self.owner.revoke()
            return self.stop(seq=seq, source=source)

    def _safety_stop(self):
        out = self.motion.stop(source="edge-safety")
        self._last_trace_command = None
        return out

    def _velocity(self, linear, angular, source="unknown", observation=None):
        veto = (linear or angular) and self.camera.motion_veto()
        if not veto and not command_allowed(self, linear, angular):
            veto = safety_status()["last_veto"] or "safety veto"
        if veto:
            self._last_trace_command = None
            out = self.motion.set_velocity(linear, angular, source=source, action_id=self.owner.generation, veto=veto, observation=observation)
            return {**out, "ok": False, "veto": veto}
        trace = (source, round(float(linear), 1), round(float(angular), 1))
        if source not in {"web", "http"} and trace != self._last_trace_command:
            print(
                f"[level1] command source={source} linear={float(linear):.1f} "
                f"angular={float(angular):.1f}",
                flush=True,
            )
        self._last_trace_command = trace
        out = self.motion.set_velocity(linear, angular, source=source, action_id=self.owner.generation, observation=observation)
        return {"ok": True, **out}

    @owned_write
    def drive_keys(self, keys, power=None, seq=None):
        if not self._fresh_motion_seq(seq):
            return self.drive_status(stale=True)

        clean = "".join(c for c in str(keys).lower() if c in "wasd")
        self.control = {
            "mode": "manual" if clean else "idle",
            "keys": clean,
            "source": "web",
        }

        p = max(0, min(100, int(power if power is not None else self.motion.power)))
        y = int("w" in clean) - int("s" in clean)
        x = int("d" in clean) - int("a" in clean)
        sample = self.odometry.status()

        if x:
            # A/D hold a measured turn rate rather than ramping raw power.
            self._end_key_heading()
            kind = (x, bool(y))
            if self._key_turn is None or (self._key_turn.sign, self._key_turn.moving) != kind:
                self._key_turn = TurnRate(self, x, bool(y), self._turn_power.get(kind))
            turn = self._key_turn.command(sample)
            self._turn_power[kind] = self._key_turn.power
        else:
            self._key_turn = None
            turn = 0.0
            if y:
                # Plain W or S holds the heading it started on and keeps
                # learning that direction's wheel balance while held.
                self._key_heading = self._key_heading or StraightHeading(self, reverse=y < 0)
                turn = self._key_heading.trim(sample)
            else:
                self._end_key_heading()
        self._velocity(y * p, turn, "web")
        return self.drive_status()

    @owned_write
    def drive_tank(self, left, right, seq=None, source="tank"):
        if not self._fresh_motion_seq(seq):
            return self.drive_status(stale=True)
        self.control = {"mode": "manual", "keys": "", "source": source}
        linear = (float(left) + float(right)) / 2
        camera_veto = (float(left) or float(right)) and self.camera.motion_veto()
        if not camera_veto and command_allowed(self, linear, (float(left) - float(right)) / 2):
            self.motion.tank(left, right, source=source, action_id=self.owner.generation)
        else:
            self._safety_stop()
        return self.drive_status()

    @owned_write
    def set_velocity(self, linear, angular, seq=None, source="layer2", observation=None):
        if not self._fresh_motion_seq(seq):
            return self.drive_status(stale=True)
        self.control = {"mode": "auto", "keys": "", "source": source}
        self._status_at = 0.0
        return self._velocity(linear, angular, source, observation)

    def snapshot(self):
        return self.camera.snapshot()

    def apply_camera_settings(self, **settings):
        with self.owner.lock:
            out = self.camera.apply_settings(**settings)
            reset_safety()
            if self.motion.linear > 0:
                self._safety_stop()
        self._status_at = 0.0
        print("[level0] camera settings changed; edge baseline reset", flush=True)
        return out

    def ingest_detections(self, payload):
        self._status_at = 0.0
        return self.perception.ingest(payload)

    def drive_status(self, stale=False):
        self._status_at = 0.0
        return {
            "motion": self.motion.status(),
            "control": self.control,
            "safety": safety_status(),
            "stale": stale,
            "seq": self._last_motion_seq,
        }

    #
    def resolve_object(self, query, prefer_visible=True):
        from mischief_common.filters import is_environmental

        if is_environmental(query):
            return None
        return self.perception.best(query)

    def goto(self, target, tracks=None):
        return self.skills.goto(target, tracks=tracks)

    def find(self, target, search_speed=35, max_cycles=15):
        return find_skill.find(self, target, search_speed, max_cycles)

    def follow(self, target, cycles=0, tracks=None):
        if tracks is not None:
            return follow_skill.follow(self, target, cycles=8, track_id=tracks[target], stop_on_loss=True)
        return follow_skill.follow(self, target, cycles=cycles)

    def push(self, target, tracks=None):
        return self.skills.push(target, tracks=tracks)

    def push_to(self, source, destination, tracks=None):
        return self.skills.push_to(source, destination, tracks=tracks)

    def emote(self, name, scale=1.0):
        return emotes.run(self, name, scale)

    def calibrate_power(self, **kwargs):
        return self.power_gauge.calibrate(self, **kwargs)

    def status(self, force=False):
        now = time.time()
        if (
            not force
            and self._status_cache
            and now - self._status_at <= self._status_ttl
        ):
            return self._status_cache
        motion = self.motion.status()
        safety = safety_status()
        self._status_cache = {
            "motion": motion,
            "camera": self.camera.status(),
            "perception": self.perception.status(),
            "odometry": self.odometry.status(),
            "power_gauge": self.power_gauge.status(),
            "motion_surface": self.motion_surface,
            "safety": safety,
            "layers": {
                "level3": {
                    "mode": "remote-vlm",
                    "source": self.perception.receiver.last_packet.get(
                        "source", "none"
                    ),
                    "autonomy": self.autonomy.status(),
                },
                "level2": self.skills.status()["layer2"],
                "level1": motion,
                "level0": safety,
            },
            "control": self.control,
        }
        self._status_at = now
        return self._status_cache


try:
    robot = RobotAPI()
except Exception as e:
    import sys

    if "GPIO busy" in str(e) or "busy" in str(e).lower():
        print("GPIO busy — service already running. Stop it first:", file=sys.stderr)
        print("  sudo systemctl stop mischief-bot.service", file=sys.stderr)
        sys.exit(1)
    raise
