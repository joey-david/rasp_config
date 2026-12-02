"""Sense-plan-act controller that exposes only bounded robot skills."""

import os
import threading
import time

from perception.vision import capture_detect_all
from mischief_common.object_geometry import iou
from skills import emotes
from skills.find import CENTER_DEADBAND, stop_find

from .remote import RemotePlanner

DEFAULT_GOAL = (
    "Explore and perform one harmless, reversible bit of mischief. "
    "Do not touch living beings, fragile objects, edges, or hazards."
)
# (RobotAPI method, ordered action fields). Control actions run in this controller.
ACTIONS = {
    "observe": (None, ()), "wait": (None, ("seconds",)), "stop": (None, ("reason",)),
    "find": ("find", ("target",)), "go_to": ("goto", ("target",)),
    "push": ("push", ("target",)), "push_to": ("push_to", ("source", "destination")),
    "emote": ("emote", ("name",)), "follow": ("follow", ("target",)),
}
CONTACT_ACTIONS = {"push", "push_to"}


class AutonomyController:
    def __init__(self, robot, planner=None):
        self.robot = robot
        self.planner = planner or RemotePlanner()
        self.plan_max_age = float(os.getenv("PLAN_MAX_AGE_SECONDS", "5"))
        self.allow_follow = os.getenv("AUTONOMY_ALLOW_FOLLOW", "0") == "1"
        self.allow_contact = os.getenv("AUTONOMY_ALLOW_CONTACT", "0").lower() in {"1", "true", "yes"}
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self._state = {"running": False, "phase": "idle", "trace": []}

    def status(self):
        with self._lock:
            return {**self._state, "planner": self.planner.status(), "allow_contact": self.allow_contact}

    def _update(self, **items):
        with self._lock:
            self._state = {**self._state, **items}

    def start(self, goal=None, max_steps=12, routine="planner"):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return {"ok": False, "error": "autonomy already running", "status": self.status()}
            if routine not in {"planner", "greet"}:
                return {"ok": False, "error": "unknown autonomy routine"}
            self._stop.clear()
            goal = str(goal or DEFAULT_GOAL).strip()[:1000]
            max_steps = max(1, min(50, int(max_steps)))
            self._state = {
                "running": True, "phase": "starting", "goal": goal,
                "routine": routine, "step": 0, "max_steps": max_steps, "trace": [], "error": "",
            }
            try:
                self._thread = self.robot.owner.thread(lambda: self._run(goal, max_steps, routine), name="autonomy")
            except RuntimeError as exc:
                self._update(running=False, phase="failed")
                return {"ok": False, "error": str(exc)}
        return {"ok": True, "status": self.status()}

    def stop(self):
        self._stop.set()
        stop_find()
        emotes.stop_emote()
        self.robot.skills.stop()
        self.robot.stop(source="autonomy:stop")
        running = bool(self._thread and self._thread.is_alive())
        self._update(phase="stopping" if running else "stopped")
        return {"ok": True, "status": self.status()}

    def _observation(self, frame_detections):
        state = self.robot.status(force=True)
        detections = [
            {
                key: det.get(key)
                for key in ("label", "track_id", "ambiguous", "score", "box", "center", "relative_depth", "quality", "age")
            }
            for det in frame_detections
        ]
        return {
            "detections": detections,
            "last_seen": state["perception"].get("last_seen", []),
            "safety": state["safety"],
            "motion": {"direction": state["motion"]["direction"]},
            "constraints": {
                "one_action_per_step": True,
                "contact_enabled": self.allow_contact,
                "depth_is_metric": False,
                "allowed_actions": {name: list(fields) for name, (_, fields) in ACTIONS.items()
                                    if (self.allow_contact or name not in CONTACT_ACTIONS)
                                    and (self.allow_follow or name != "follow")},
                "emotes": emotes.names(),
            },
            "recent_actions": self._state.get("trace", [])[-4:],
        }

    def _sense(self):
        with self.robot.vision.exclusive():
            self.robot.stop(source="autonomy:observe")
            if self._stop.wait(float(os.getenv("AUTONOMY_SETTLE_SECONDS", "0.15"))):
                return None, None
            frame, detections, meta = capture_detect_all(self.robot, timeout=2.0)
            observation = self._observation(detections)
            observation["frame_id"] = meta.get("frame_id")
            observation["captured_at"] = meta.get("captured_at")
            observation["max_age_seconds"] = self.plan_max_age
        print(
            f"[stack] sense frame={meta.get('frame_id')} detections={len(detections)} "
            f"infer_ms={meta.get('infer_ms')}",
            flush=True,
        )
        return frame, observation

    @staticmethod
    def _validate(raw, allow_contact=False, allow_follow=False):
        if not isinstance(raw, dict):
            raise ValueError("planner action must be an object")
        name = str(raw.get("action") or "").strip()
        if name not in ACTIONS or (name in CONTACT_ACTIONS and not allow_contact) or (name == "follow" and not allow_follow):
            raise ValueError(f"unsupported planner action {name!r}")
        action = {"action": name}
        fields = ACTIONS[name][1]
        if set(raw) - {"action", *fields}:
            raise ValueError(f"unexpected fields for {name}")
        for key in fields:
            if key in {"seconds", "reason"}:
                continue
            value = str(raw.get(key) or "").strip()
            if not value:
                raise ValueError(f"{name} requires {key}")
            if len(value) > 80:
                raise ValueError(f"{name} {key} is too long")
            action[key] = value
        if name == "emote" and action["name"] not in emotes.names():
            raise ValueError("unknown emote")
        if name == "wait":
            action["seconds"] = max(0.0, min(5.0, float(raw.get("seconds", 1.0))))
        if name == "stop":
            action["reason"] = str(raw.get("reason") or "planner finished")[:240]
        return action

    def _target_preconditions(self, action, observation):
        fields = ACTIONS[action["action"]][1]
        _, current, meta = capture_detect_all(self.robot)
        if meta["frame_id"] <= observation["frame_id"]:
            return None
        tracks = {}
        for field in fields:
            label = action[field]
            old = [d for d in observation["detections"] if d["label"] == label]
            new = [d for d in current if d["label"] == label]
            if len(old) != 1 or len(new) != 1:
                return None
            before, after = old[0], new[0]
            key = before.get("track_id")
            if (not key or key != after.get("track_id") or before.get("ambiguous")
                    or after.get("ambiguous") or iou(before["box"], after["box"]) < .5):
                return None
            tracks[label] = key
        return tracks

    def _execute(self, action, tracks=None):
        name = action["action"]
        if name == "observe":
            return {"ok": True, "observed": True}
        method, fields = ACTIONS[name]
        if method:
            kwargs = {"tracks": tracks} if tracks else {}
            return getattr(self.robot, method)(*(action[field] for field in fields), **kwargs)
        if name == "wait":
            self._stop.wait(action["seconds"])
            return {"ok": not self._stop.is_set(), "waited": action["seconds"]}
        return {"ok": True, "done": True, "reason": action.get("reason")}

    @staticmethod
    def _compact(result):
        return {
            key: result.get(key)
            for key in ("ok", "action", "found", "centered", "error", "reason", "cycles")
            if result.get(key) is not None
        }

    def _run(self, goal, max_steps, routine):
        failures = 0
        unchanged = 0
        previous = None
        person_id = None
        owner = self.robot.owner
        token = owner.context.get()
        expired = threading.Event()

        def expire():
            with owner.lock:
                if owner.active is token:
                    expired.set()
                    self._stop.set()
                    self.robot.operator_stop(source="autonomy:deadline")
        timer = threading.Timer(float(os.getenv("AUTONOMY_MAX_SECONDS", "90")), expire)
        timer.daemon = True
        timer.start()
        try:
            state = self.robot.status(force=True)
            edge = state["safety"].get("edge", {})
            print(
                f"[stack] level0 edge_ready={bool(edge.get('ready'))} "
                f"danger={bool(edge.get('danger'))} reason={edge.get('reason')}",
                flush=True,
            )
            print(
                f"[stack] level1 motion={state['motion'].get('direction')} watchdog="
                f"{state['motion'].get('watchdog_alive')}",
                flush=True,
            )
            print("[stack] level2 skills=find,go_to,push,push_to,follow,emote", flush=True)
            print(
                f"[stack] perception detections={len(state['perception'].get('detections') or [])} "
                f"recent_labels={len(state['perception'].get('last_seen', []))}",
                flush=True,
            )
            print(f"[stack] level3 planner={self.planner.status().get('url', 'local')}", flush=True)
            for step in range(1, max_steps + 1):
                if self._stop.is_set():
                    break
                self._update(phase="planning", step=step)
                frame, observation = self._sense()
                if frame is None:
                    break
                if routine == "planner":
                    proposed = self.planner.plan(goal, observation, frame)
                elif step == 1:
                    proposed = {"action": "find", "target": "person"}
                else:
                    people = [d for d in observation["detections"] if d.get("track_id") == person_id
                              and d["label"] == "person" and not d.get("ambiguous")]
                    if len(people) != 1 or abs(people[0]["center"][0] - 0.5) > CENTER_DEADBAND:
                        self._update(phase="abandoned", error="centered person lost before greeting")
                        break
                    proposed = {"action": "emote", "name": "wiggle"}
                if self._stop.is_set():
                    print("[level3] discarded planner response after stop", flush=True)
                    break
                action = self._validate(proposed, self.allow_contact, self.allow_follow)
                captured_at = observation.get("captured_at")
                if action["action"] not in {"stop", "observe", "wait"} and (
                    captured_at is None or not 0 <= time.time() - captured_at <= self.plan_max_age
                ):
                    self._update(phase="expired-plan", error="scene expired before dispatch")
                    continue
                tracks = None
                if action["action"] in {"go_to", "follow", *CONTACT_ACTIONS}:
                    tracks = self._target_preconditions(action, observation)
                    if self._stop.is_set():
                        break
                    if not tracks or not 0 <= time.time() - captured_at <= self.plan_max_age:
                        self._update(phase="expired-plan", error="target precondition changed")
                        continue
                scene = sorted((d["label"], round(d["center"][0], 1), round(d["center"][1], 1))
                               for d in observation["detections"] if d.get("center"))
                signature = (action, scene)
                unchanged = unchanged + 1 if signature == previous else 0
                previous = signature
                if unchanged >= 2:
                    self._update(phase="abandoned", error="repeated action with unchanged scene")
                    break
                print(f"[autonomy] step {step}/{max_steps}: {action}", flush=True)
                self._update(phase="acting", action=action)
                result = self._execute(action, tracks)
                print(f"[autonomy] result: {self._compact(result)}", flush=True)
                entry = {"frame_id": observation["frame_id"], "tracks": tracks, "step": step, "action": action, "result": self._compact(result)}
                trace = self._state.get("trace", []) + [entry]
                self._update(trace=trace[-20:])
                failures = failures + 1 if result.get("ok") is False else 0
                if self._stop.is_set():
                    break
                if routine == "greet":
                    if action["action"] == "find":
                        person_id = (result.get("detection") or {}).get("track_id")
                        if result.get("ok") and result.get("centered") and person_id is not None:
                            continue
                        self._update(phase="abandoned", error="no centered person")
                    else:
                        self.robot.stop(source="autonomy:greet")
                        stopped = self.robot.status(force=True)["motion"]["direction"] == "stopped"
                        if result.get("ok") and stopped:
                            self._update(phase="complete")
                        else:
                            self._update(phase="failed", error=result.get("error") or "stop unconfirmed")
                    break
                if action["action"] == "stop":
                    self._update(phase="planner-stopped")
                    break
                if failures >= 3:
                    raise RuntimeError("three consecutive actions failed")
            else:
                self._update(phase="step-limit")
        except Exception as exc:
            self._update(phase="failed", error=str(exc))
        finally:
            timer.cancel()
            timer.join()
            self.robot.stop(source="autonomy:done")
            if expired.is_set():
                self._update(phase="time-limit")
            elif self._stop.is_set():
                self._update(phase="stopped")
            self._update(running=False)
