"""Reusable Pi-side vision helpers backed by the PC detector."""
from concurrent.futures import Future
from contextlib import contextmanager
import http.client
import json
import io
import socket
import os
import threading
import time
import urllib.parse
import urllib.request

from PIL import Image

from mischief_common.object_geometry import box_metrics

DETECT_URL = os.getenv("PC_DETECT_URL", "http://192.168.0.24:8081/detect")
VISION_HZ = float(os.getenv("VISION_HZ", "4"))


def box_center_x(box):
    return (float(box[0]) + float(box[2])) * 0.5


def select_target(detections, target=None, last_cx=0.5, continuity_weight=0.35):
    best, best_score = None, -1
    target = target.lower().strip() if target else ""
    for det in detections or []:
        box = det.get("box") or []
        if det.get("ambiguous") or len(box) != 4:
            continue
        if target and det.get("label", "").lower().strip() != target:
            continue
        score = float(det.get("score") or 0.5) - continuity_weight * abs(box_center_x(box) - last_cx)
        if score > best_score:
            best, best_score = det, score
    return best


def _all_url(detect_url):
    return detect_url.rsplit("/", 1)[0] + "/detect-all"


def _resolve_url(detect_url):
    return detect_url.rsplit("/", 1)[0] + "/resolve-label"


def resolve_label(word, timeout=2.0, detect_url=DETECT_URL):
    url = _resolve_url(detect_url) + "?" + urllib.parse.urlencode({"word": word})
    with urllib.request.urlopen(url, timeout=timeout) as response:
        out = json.loads(response.read().decode())
    if not out.get("ok"):
        raise ValueError(out.get("error") or f"could not resolve {word!r}")
    return out["label"], {"resolve_ms": out.get("resolve_ms"), "resolve_method": out.get("method"), "resolve_score": out.get("score")}


def _jpeg_size(frame):
    try:
        img = Image.open(io.BytesIO(frame))
        return f"{img.size[0]}x{img.size[1]}"
    except Exception:
        return None


class _Detector:
    """One kept-open connection to the detector. Resolving the Mac's .local name
    took 36 ms a request and a new TCP connection a few more; both happen once
    now, and again only after an error."""

    def __init__(self):
        self.conn = None

    def post(self, url, body, headers, timeout):
        parts = urllib.parse.urlsplit(url)
        for attempt in (0, 1):
            if self.conn is None:
                ip = socket.getaddrinfo(parts.hostname, parts.port or 80, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
                self.conn = http.client.HTTPConnection(ip, parts.port or 80, timeout=timeout)
            self.conn.timeout = timeout
            if self.conn.sock is not None:
                self.conn.sock.settimeout(timeout)
            try:
                self.conn.request("POST", parts.path, body=body, headers={**headers, "Host": parts.netloc})
                response = self.conn.getresponse()
                return json.loads(response.read().decode())
            except (OSError, http.client.HTTPException) as exc:
                self.conn.close()
                self.conn = None
                # A dropped idle connection gets one retry; a timeout does not.
                if attempt or isinstance(exc, TimeoutError):
                    raise


_detector = _Detector()


def _post_jpeg(robot, url, timeout, frame, captured_at, frame_id):
    if not frame:
        return None, [], {"error": "no frame"}
    image_size = _jpeg_size(frame)

    headers = {
        "Content-Type": "image/jpeg",
        "X-Captured-At": str(captured_at),
        "X-Frame-Id": str(frame_id),
    }
    request_started = time.time()
    frame_age = request_started - captured_at
    if not 0 <= frame_age < timeout:
        return None, [], {"error": "expired camera frame", "frame_id": frame_id}
    deadline = time.monotonic() + timeout - frame_age
    out = _detector.post(url, frame, headers, timeout - frame_age)
    request_done = time.time()
    if time.monotonic() >= deadline:
        return None, [], {"error": "expired detection", "frame_id": frame_id}
    if image_size:
        out["image_size"] = image_size
    return out, (captured_at, frame_id, request_started, request_done), {}


def _ingest(robot, out, timing, source):
    captured_at, frame_id, request_started, request_done = timing
    sent_at = time.time()
    frame_meta = {"frame_id": frame_id, "captured_at": captured_at, "capture_mode": "stream",
                  "deadline": out["deadline"]}
    detections = out.get("detections") or []
    detections = robot.ingest_detections({
        "source": source, "model": out.get("model"),
        **frame_meta,
        "inferred_at": out.get("inferred_at", sent_at),
        "sent_at": sent_at, "detections": detections,
        "pc_timing": {
            "capture_to_request_ms": round(max(0, request_started - captured_at) * 1000, 1),
            "roundtrip_ms": round(max(0, request_done - request_started) * 1000, 1),
            "infer_ms": out.get("infer_ms"),
            "queue_ms": out.get("queue_ms"),
            "server_ms": out.get("server_ms"),
        },
    })
    return detections, {"infer_ms": out.get("infer_ms"), **frame_meta, "image_size": out.get("image_size")}


def capture_detect_all(robot, timeout=2.0):
    return robot.vision.request(timeout)


def detect_all(robot, timeout=0.8):
    _, detections, meta = robot.vision.request(timeout)
    return detections, meta


def detect_target(robot, target_label, last_cx=0.5, timeout=0.45, track_id=None, accept_sole=False):
    """Pick the target; with ``accept_sole``, a lone clear candidate passes even
    under a new track id (fast turns make the detector renumber people)."""
    detections, meta = detect_all(robot, timeout)
    detections = [d for d in detections if d["label"] == target_label]
    clear = [d for d in detections if not d.get("ambiguous")]
    candidates = [d for d in clear if track_id is None or d.get("track_id") == str(track_id)]
    if not candidates and accept_sole and len(clear) == 1:
        candidates = clear
    if detections and not candidates:
        meta = {**meta, "error": "target identity uncertain"}
    return select_target(candidates, target_label, last_cx), meta


def detect_target_samples(
    robot,
    target_label,
    last_cx=0.5,
    attempts=3,
    timeout=2.0,
    track_id=None,
):
    """Localize a target from independent fresh frames and return median cx."""
    found, metadata = [], []
    for _ in range(max(1, int(attempts))):
        try:
            det, meta = detect_target(robot, target_label, last_cx, timeout, track_id=track_id)
            if det and track_id is not None and det.get("track_id") != track_id:
                det, meta = None, {**meta, "error": "target identity changed"}
        except Exception as exc:
            det, meta = None, {"error": str(exc)}
        metadata.append(meta)
        if det:
            track_id = det.get("track_id")
            found.append(({**det, **box_metrics(det["box"])}, meta))
            last_cx = box_center_x(det["box"])
    if not found or det is None:
        errors = [m.get("error") for m in metadata if m.get("error")]
        return None, {
            "attempts": len(metadata),
            "confirmations": 0,
            "error": errors[-1] if errors else "target not detected",
        }
    ordered = sorted(found, key=lambda pair: box_center_x(pair[0]["box"]))
    chosen, chosen_meta = ordered[len(ordered) // 2]
    centers = [box_center_x(d["box"]) for d, _ in found]
    return chosen, {
        **chosen_meta,
        "attempts": len(metadata),
        "confirmations": len(found),
        "cx_spread": round(max(centers) - min(centers), 4),
    }


class VisionScanner:
    """One detector worker with a latest-request slot and idle background scans."""

    def __init__(self, robot, hz=VISION_HZ, timeout=0.8):
        self.robot = robot
        self.hz = max(0.1, float(hz))
        self.timeout = timeout
        self._cv = threading.Condition()
        self._paused = 0
        self._stopped = True
        self._thread = None
        self._pending = None
        self._version = 0

    @contextmanager
    def exclusive(self):
        with self._cv:
            self._paused += 1
            self._version += 1
        try:
            yield
        finally:
            with self._cv:
                self._paused -= 1
                self._cv.notify_all()

    def start(self):
        with self._cv:
            if self._thread and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(target=self._run, daemon=True, name="vision")
            self._thread.start()

    def stop(self):
        with self._cv:
            self._stopped = True
            if self._pending:
                self._pending[1].set_exception(RuntimeError("vision stopped"))
                self._pending = None
            self._cv.notify_all()

    def request(self, timeout):
        deadline = time.monotonic() + timeout
        reply = Future()
        with self._cv:
            if self._stopped:
                raise RuntimeError("vision stopped")
            if self._pending:
                self._pending[1].set_exception(RuntimeError("vision request superseded"))
            self._version += 1
            self._pending = (deadline, reply)
            self._cv.notify_all()
        return reply.result(timeout=max(0, deadline - time.monotonic()))

    def _capture(self, deadline):
        _, _, previous = self.robot.camera.latest()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("vision request expired")
        frame, captured_at, frame_id = self.robot.camera.snapshot_with_meta(
            timeout=remaining, after_frame_id=previous)
        if not frame or frame_id <= previous:
            raise RuntimeError("no fresh camera frame")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("vision request expired during capture")
        out, timing, error = _post_jpeg(self.robot, _all_url(DETECT_URL), remaining,
                                        frame, captured_at, frame_id)
        if error:
            raise RuntimeError(error["error"])
        return frame, out, timing

    def _run(self):
        next_scan = 0
        while True:
            with self._cv:
                while not self._pending and not self._stopped:
                    delay = next_scan - time.monotonic()
                    if not self._paused and delay <= 0:
                        break
                    self._cv.wait(None if self._paused else delay)
                if self._stopped:
                    return
                deadline, reply = self._pending or (time.monotonic() + self.timeout, None)
                self._pending = None
                version = self._version
                next_scan = time.monotonic() + 1 / self.hz
            try:
                frame, out, timing = self._capture(deadline)
                with self._cv:
                    if self._stopped or self._version != version:
                        raise RuntimeError("vision request superseded")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("vision request expired during inference")
                    out["deadline"] = deadline
                    detections, meta = _ingest(self.robot, out, timing, "pc-detect-all")
                    if reply is not None:
                        reply.set_result((frame, detections, meta))
            except Exception as exc:
                if reply is not None:
                    reply.set_exception(exc)
                elif version == self._version:
                    self.robot.perception.error = str(exc)
