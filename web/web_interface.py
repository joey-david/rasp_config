#!/usr/bin/env python3
"""Thin web cockpit. No GPIO, no motor mapping, no movement math."""
import ipaddress
import json
import mimetypes
from pathlib import Path
import shutil
import struct
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from robot_api import robot
from perception.camera import MEDIA_DIR
from web.marks import KINDS as MARK_KINDS, save_mark
from skills import emotes
from skills.find import stop_find, status as find_status
from skills.follow import follow, stop_follow, status as follow_status, is_running as follow_running
from hardware.motion_udp import UDPMotionServer
from skills.lock_on import lock_on, stop_lock, status as lock_status, is_running as lock_running
from skills.procedures import (
    is_running as procedure_running,
    list_procedures,
    run_procedure,
    status as procedure_status,
    history as procedure_history,
    stop_procedure,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
class RobotServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def _runtime_skill_active():
    level2 = robot.skills.status()["layer2"]
    gauge = getattr(robot, "power_gauge", None)
    return bool(
        lock_running()
        or find_status().get("running")
        or follow_running()
        or procedure_running()
        or (gauge and gauge.status().get("running"))
        or level2.get("running")
        or robot.autonomy.status().get("running")
    )


def active_skill():
    return bool(robot.owner.name or _runtime_skill_active())


robot.skill_active = active_skill


def claimed_skill():
    return robot.owner.name


def _claim_skill(name):
    if _runtime_skill_active():
        return None
    return robot.owner.claim(name)


def _call_skill(name, call):
    token = _claim_skill(name)
    if token is None:
        return 409, {"ok": False, "error": "another skill is already running"}
    try:
        return 200, robot.owner.run(token, call)
    except Exception as exc:
        print(f"[web] {name} failed: {exc}", flush=True)
        return 500, {"ok": False, "error": str(exc)}


def _start_skill(name, call, response):
    token = _claim_skill(name)
    if token is None:
        return 409, {"ok": False, "error": "another skill is already running"}

    def run():
        try:
            robot.owner.run(token, call)
        except Exception as exc:
            print(f"[web] {name} failed: {exc}", flush=True)

    try:
        threading.Thread(target=run, daemon=True, name=name).start()
    except RuntimeError:
        robot.owner.release(token)
        raise
    return 200, response


def stop_all_skills():
    with robot.owner.lock:
        robot.operator_stop(source="operator-stop")
        barrier = robot.owner.claim("stopping")
    try:
        _signal_stop()
    finally:
        robot.owner.release(barrier)


def _signal_stop():
    robot.autonomy.stop()
    robot.skills.stop()
    gauge = getattr(robot, "power_gauge", None)
    if gauge:
        gauge.stop()
    stop_find()
    stop_follow()
    stop_lock()
    stop_procedure()
    emotes.stop_emote()


def _camera_post(path, body):
    """Zoom and photos need the robot still: they take the camera from
    perception, and moving drops a zoom."""
    if path == "/camera/view":
        if body and (active_skill() or robot.motion.left or robot.motion.right):
            return 409, {"error": "zoom in only while the robot is still"}
        try:
            return 200, {"camera": robot.camera.set_view(body or None, wait=4)}
        except (KeyError, TypeError, ValueError):
            return 400, {"error": "view needs numbers x, y and w (fractions of the frame)"}
    if active_skill() or robot.motion.left or robot.motion.right:
        return 409, {"error": "stop the robot first"}
    try:
        name = robot.camera.photo()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return 500, {"error": str(exc)}
    return 200, {"name": name, "url": "/media/" + name}


def handle_skill_post(path, body):
    if path == "/skill/stop":
        stop_all_skills()
        return 200, {"ok": True, "stopped": True}
    if path in {"/skill/goto", "/skill/go-to"}:
        return _call_skill("go-to", lambda: robot.goto(body.get("target", "")))
    if path == "/skill/find":
        return _call_skill(
            "find",
            lambda: robot.find(
                body.get("target", ""),
                body.get("search_speed", body.get("search-speed", 35)),
                body.get("max_cycles", 15),
            ),
        )
    if path == "/skill/follow":
        target = str(body.get("target") or "person").strip() or "person"
        return _start_skill(
            "follow",
            lambda: follow(
                robot=robot,
                target=target,
                cycles=int(body.get("cycles") or 0),
            ),
            {"ok": True, "skill": "follow", "target": target},
        )
    if path == "/skill/push":
        return _call_skill("push", lambda: robot.push(body.get("target", "")))
    if path == "/skill/push-to":
        return _call_skill(
            "push-to",
            lambda: robot.push_to(
                body.get("source", body.get("target", "")),
                body.get("destination", ""),
            ),
        )
    if path == "/skill/emote":
        return _call_skill(
            "emote",
            lambda: robot.emote(body.get("name", ""), body.get("scale", 1.0)),
        )
    if path in {"/skill/power-gauge", "/skill/calibrate-power"}:
        kwargs = {
            k: body[k]
            for k in (
                "start_power",
                "step",
                "max_power",
                "pulse_seconds",
                "settle_seconds",
                "margin",
                "confirm_reverse",
            )
            if k in body
        }
        return _call_skill("power-gauge", lambda: robot.calibrate_power(**kwargs))
    if path == "/skill/procedure":
        proc_id = str(body.get("id") or "").strip()
        target = str(body.get("target") or "person").strip() or "person"
        valid = {p["id"] for p in list_procedures()}
        if proc_id not in valid:
            return 400, {"ok": False, "error": f"unknown procedure: {proc_id!r}"}
        return _start_skill(
            "procedure",
            lambda: run_procedure(robot, proc_id, target=target, options=body.get("options")),
            {"ok": True, "skill": "procedure", "id": proc_id, "target": target},
        )
    if path != "/skill/lock-on":
        return None
    target = str(body.get("target") or "person").strip() or "person"
    return _start_skill(
        "lock-on",
        lambda: lock_on(
            robot=robot,
            target=target,
            track_id=body.get("track_id"),
            cycles=int(body.get("cycles") or 0),
        ),
        {"ok": True, "skill": "lock-on", "target": target},
    )


class Handler(BaseHTTPRequestHandler):
    # Keep-alive: the cockpit's drive and state requests reuse one connection
    # instead of a new TCP handshake each. Every reply then needs a length,
    # or must close the connection (the streams).
    protocol_version = "HTTP/1.1"
    # Headers and body go out as two writes; without this, Nagle's algorithm
    # holds the body for the client's delayed ACK (~40 ms per request).
    disable_nagle_algorithm = True

    def log_message(self, *args): pass

    def accepts_control(self):
        if not ipaddress.ip_address(self.client_address[0]).is_loopback:
            return False
        host = self.headers.get("Host", "")
        try:
            local_host = urlparse("//" + host)
            origin = self.headers.get("Origin")
            return (local_host.hostname in {"localhost", "127.0.0.1", "::1"}
                    and (origin is None or origin == "http://" + host))
        except ValueError:
            return False

    def send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)): body = json.dumps(body).encode()
        elif isinstance(body, str): body = body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if code >= 400:  # a refused request's body may still be unread: don't reuse the connection
            self.send_header("Connection", "close"); self.close_connection = True
        for k, v in (headers or {}).items(): self.send_header(k, str(v))
        self.end_headers(); self.wfile.write(body)

    def end_stream_headers(self):
        # Streams have no length: the connection ends with them.
        self.send_header("Connection", "close"); self.close_connection = True
        self.end_headers()

    def send_file(self, folder, name, ctype=None, headers=None):
        path = (folder / name).resolve()
        if folder not in path.parents or not path.is_file():
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items(): self.send_header(k, str(v))
        self.end_headers()
        with path.open("rb") as f:
            shutil.copyfileobj(f, self.wfile)  # videos can outgrow the Pi's memory

    def do_POST(self):
        if not self.accepts_control():
            return self.send(403, {"error": "Use the localhost cockpit through SSH to control the robot"})
        if self.headers.get_content_type() != "application/json":
            return self.send(415, {"error": "application/json required"})
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 16384:
                return self.send(413, {"error": "expected a JSON object up to 16 KiB"})
            b = json.loads(self.rfile.read(size))
            if not isinstance(b, dict):
                raise ValueError("expected an object")
        except (ValueError, TypeError, RecursionError):
            return self.send(400, {"error": "invalid command body"})
        p = urlparse(self.path).path
        if p == "/motion/session":
            out = robot.arm_manual()
            return self.send(200 if out["ok"] else 409, out)
        if p == "/drive":
            out = robot.manual_command(b.get("session"), b.get("seq"), robot.drive_keys,
                                       b.get("keys", ""), b.get("power"))
            return self.send(409 if out.get("error") or out.get("stale") else 200, out)
        if p == "/motion/set_velocity":
            out = robot.manual_command(b.get("session"), b.get("seq"), robot.set_velocity,
                                       b.get("linear", 0), b.get("angular", 0), source="http")
            return self.send(409 if out.get("error") or out.get("stale") else 200, out)
        if p == "/motion/stop": return self.send(200, robot.operator_stop(b.get("seq"), "http"))
        if p == "/api/mark":
            if b.get("kind") not in MARK_KINDS:
                return self.send(400, {"error": f"kind must be one of {sorted(MARK_KINDS)}"})
            return self.send(200, save_mark(robot, b["kind"], lambda: {
                "follow": follow_status(), "procedure": procedure_status(),
                "find": find_status(), "detections": robot.perception.status()}))
        if p in {"/camera/view", "/camera/photo"}:
            return self.send(*_camera_post(p, b))
        if p == "/camera/settings":
            robot.apply_camera_settings(**b)
            return self.send(200, robot.status())
        if p == "/autonomy/start":
            code, payload = _call_skill(
                "autonomy-start",
                lambda: robot.autonomy.start(b.get("goal"), b.get("max_steps", 12), b.get("routine", "planner")),
            )
            return self.send(code, payload)
        if p == "/autonomy/stop":
            stop_all_skills()
            return self.send(200, {"ok": True, "status": robot.autonomy.status()})
        skill_response = handle_skill_post(p, b)
        if skill_response:
            code, body = skill_response
            return self.send(code, body)
        self.send_error(404)

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/": return self.send_file(STATIC_DIR, "index.html", "text/html; charset=utf-8")
        if p.startswith("/static/"): return self.send_file(STATIC_DIR, p.removeprefix("/static/"))
        if p.startswith("/media/"):
            name = p.removeprefix("/media/")
            return self.send_file(MEDIA_DIR.resolve(), name, headers={"Content-Disposition": f'attachment; filename="{name}"'})
        if p == "/api/emotes": return self.send(200, {"emotes": emotes.names()})
        if p == "/api/procedures":
            return self.send(200, {"procedures": list_procedures(), "status": procedure_status(), "history": procedure_history()})
        if p == "/api/state":
            status = robot.status()
            status["skill_runner"] = {
                "claimed": claimed_skill(),
                "find": find_status(),
                "follow": follow_status(),
                "lock_on": lock_status(),
                "procedure": procedure_status(),
            }
            return self.send(200, status)
        if p == "/api/motion/events":
            try:
                after = int(parse_qs(urlparse(self.path).query).get("after", ["0"])[0])
            except ValueError:
                return self.send(400, {"error": "invalid event cursor"})
            return self.send(200, robot.motion.events(after))
        if p == "/api/detections": return self.send(200, robot.perception.status())
        if p == "/api/autonomy": return self.send(200, robot.autonomy.status())
        if p == "/api/odometry": return self.send(200, robot.odometry.status())
        if p == "/api/trace":
            try:
                after = float(parse_qs(urlparse(self.path).query).get("after", ["0"])[0])
            except ValueError:
                return self.send(400, {"error": "invalid trace cursor"})
            return self.send(200, robot.odometry.trace_since(after))
        if p == "/frame/latest.jpg":
            frame, frame_at, frame_id = robot.camera.latest()
            headers = {"X-Captured-At": frame_at, "X-Frame-Id": frame_id}
            return self.send(200, frame, "image/jpeg", headers) if frame else self.send_error(503, "No frame")
        if p == "/snapshot.jpg":
            frame, captured_at, frame_id = robot.camera.snapshot_with_meta()
            headers = {"X-Captured-At": captured_at, "X-Frame-Id": frame_id}
            return self.send(200, frame, "image/jpeg", headers) if frame else self.send_error(503, "No frame")
        if p == "/stream.mjpg": return self.stream()
        if p == "/stream.h264": return self.video()
        if p == "/health":
            r = subprocess.run(["rpicam-hello", "--list-cameras"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
            return self.send(200 if r.returncode == 0 else 503, (("ok\n" if r.returncode == 0 else "fail\n") + r.stdout.decode()), "text/plain; charset=utf-8")
        self.send_error(404)

    def video(self):
        self.send_response(200); self.send_header("Content-Type", "application/octet-stream"); self.send_header("Cache-Control", "no-store"); self.end_stream_headers()
        for chunk in video_packets(robot.camera.video()):
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError): return

    def stream(self):
        self.send_response(200); self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame"); self.send_header("Cache-Control", "no-store"); self.end_stream_headers()
        for frame in robot.camera.frames():
            try:
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n" + f"Content-Length: {len(frame)}\r\n\r\n".encode() + frame + b"\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError): return


# Each cockpit video frame: payload length, keyframe flag, and the zoom region
# (x, y, w as fractions of the full view; w = 0 for the live full view), then
# the H.264 Annex B bytes. The region travels with its frame, so the cockpit
# never draws a frame with the wrong zoom.
VIDEO_HEADER = struct.Struct(">IBfff")


def video_packets(frames):
    for key, view, packet in frames:
        x, y, w = view or (0.0, 0.0, 0.0)
        yield VIDEO_HEADER.pack(len(packet), key, x, y, w) + packet


def shutdown(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, shutdown); signal.signal(signal.SIGTERM, shutdown)
    udp_motion = None
    try:
        robot.start()
        udp_motion = UDPMotionServer(robot).start()
        with RobotServer(("0.0.0.0", 8080), Handler) as server:
            server.serve_forever()
    finally:
        if udp_motion is not None:
            udp_motion.stop()
        robot.close()
