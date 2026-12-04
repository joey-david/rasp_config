"""Raw camera service: rpicam process, MJPEG frames, snapshots."""

import io
import os
import signal
import subprocess
import threading
from collections import deque
import time
from PIL import Image

try:
    import cv2
    import numpy as np
except Exception:  # keep camera usable without tracker deps
    cv2 = np = None

WIDTH = int(os.getenv("CAMERA_WIDTH", 1296))
HEIGHT = int(os.getenv("CAMERA_HEIGHT", 972))
FPS = int(os.getenv("CAMERA_FPS", 30))
MODE = os.getenv("CAMERA_MODE", "").strip()
GRAY_SIZE = (
    int(os.getenv("CAMERA_GRAY_WIDTH", "320")),
    int(os.getenv("CAMERA_GRAY_HEIGHT", "240")),
)
GRAY_HZ = float(os.getenv("CAMERA_GRAY_HZ", "30"))
RECENT_HZ = 5.0


def clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


def yes(v, default=False):
    return default if v is None else str(v).lower() in {"1", "true", "yes", "on"}


def jpeg_frames(stream):
    buf = bytearray()
    while True:
        chunk = stream.read(8192)
        if not chunk:
            return
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                if len(buf) > 1024 * 1024:
                    del buf[:-2]
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                if start > 0:
                    del buf[:start]
                break
            frame = bytes(buf[start : end + 2])
            del buf[: end + 2]
            yield frame


class Camera:
    def __init__(self):
        self.settings = {
            "fps": clamp(FPS, 1, 30, 30),
            "hflip": False,
            "vflip": False,
            "crop": 0,
        }
        self.frame, self.frame_at, self.frame_id, self.error = None, 0, 0, ""
        self.gray, self.gray_at, self._gray_source_at = None, 0, 0
        self.on_gray = None
        self._version = 0
        self._proc = None
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._thread = None
        self._gray_thread = None
        self._gray_id = 0  # frame id of the gray image waiting for on_gray
        self._recent = deque(maxlen=80)  # (captured_at, jpeg) at RECENT_HZ, for operator marks

    def start(self):
        with self._cv:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._worker, daemon=True, name="camera")
            self._thread.start()
            self._gray_thread = threading.Thread(target=self._gray_worker, daemon=True, name="camera-gray")
            self._gray_thread.start()

    def stop(self):
        with self._cv:
            self._stop.set()
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
            self._cv.notify_all()
        for thread in (self._thread, self._gray_thread):
            if thread:
                thread.join(timeout=2)

    def apply_settings(self, **kw):
        with self._cv:
            old = self.settings.copy()
            self.settings |= {
                "fps": clamp(kw.get("fps", old["fps"]), 1, 30, old["fps"]),
                "hflip": yes(kw.get("hflip"), old["hflip"]),
                "vflip": yes(kw.get("vflip"), old["vflip"]),
                "crop": clamp(kw.get("crop", old["crop"]), 0, 75, old["crop"]),
            }
            if any(old[k] != self.settings[k] for k in ("fps", "hflip", "vflip")):
                self._version += 1
            self._cv.notify_all()
        return self.status()

    def cmd(self, s):
        cmd = [
            "rpicam-vid",
            "-n",
            "--codec",
            "mjpeg",
            "--width",
            str(WIDTH),
            "--height",
            str(HEIGHT),
            "--framerate",
            str(s["fps"]),
            "--timeout",
            "0",
            "--output",
            "-",
        ]
        if MODE:
            cmd += ["--mode", MODE]
        if s["hflip"]:
            cmd += ["--hflip"]
        if s["vflip"]:
            cmd += ["--vflip"]
        return cmd

    def crop(self, frame):
        p = self.settings["crop"]
        if p <= 0:
            return frame
        try:
            img = Image.open(io.BytesIO(frame)).convert("RGB")
            w, h = img.size
            keep = max(0.25, 1 - p / 100)
            nw, nh = int(w * keep), int(h * keep)
            x, y = (w - nw) // 2, (h - nh) // 2
            out = io.BytesIO()
            img.crop((x, y, x + nw, y + nh)).save(out, "JPEG", quality=90)
            return out.getvalue()
        except Exception:
            return frame

    def make_gray(self, frame):
        if not (frame and cv2 and np):
            return None
        arr = np.frombuffer(frame, dtype=np.uint8)
        # libjpeg decodes at half size for less work; 640x480 lands on 320x240.
        img = cv2.imdecode(arr, cv2.IMREAD_REDUCED_GRAYSCALE_2)
        if img is None:
            return None
        if img.shape[1::-1] == GRAY_SIZE:
            return img
        return cv2.resize(img, GRAY_SIZE, interpolation=cv2.INTER_AREA)

    def _gray_worker(self):
        # on_gray (odometry) runs here, never in the reader: a slow frame
        # there would back up the camera pipe and delay every later frame,
        # including the cockpit's, while stamping them as fresh. Here a slow
        # frame only means the next one handed over is the newest.
        done = 0
        while not self._stop.is_set():
            with self._cv:
                self._cv.wait_for(lambda: self._stop.is_set() or self._gray_id != done, timeout=1)
                if self._stop.is_set() or self._gray_id == done:
                    continue
                gray, gray_at, done = self.gray, self.gray_at, self._gray_id
            if self.on_gray is not None:
                try:
                    self.on_gray(gray, gray_at, done)
                except cv2.error as exc:
                    print(f"[odometry] frame {done}: {exc}", flush=True)

    def _worker(self):
        while not self._stop.is_set():
            with self._cv:
                version, settings = self._version, self.settings.copy()
                if self._stop.is_set():
                    break
                try:
                    proc = subprocess.Popen(self.cmd(settings), stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, start_new_session=True)
                except OSError as exc:
                    self.error = str(exc)
                    self._cv.wait(.3)
                    continue
                self._proc = proc
            try:
                for frame in jpeg_frames(proc.stdout):
                    if self._stop.is_set() or version != self._version:
                        break
                    cropped = self.crop(frame)
                    now = time.time()
                    gray = None
                    # 0.9 tolerates frame jitter so a 30 Hz stream keeps every frame.
                    if now - self._gray_source_at >= 0.9 / max(1.0, GRAY_HZ):
                        gray = self.make_gray(cropped)
                    with self._cv:
                        self.frame, self.frame_at, self.frame_id, self.error = (
                            cropped,
                            now,
                            self.frame_id + 1,
                            "",
                        )
                        if gray is not None:
                            self.gray = gray
                            self.gray_at = now
                            self._gray_source_at = now
                            self._gray_id = self.frame_id
                        if not self._recent or now - self._recent[-1][0] >= 1 / RECENT_HZ:
                            self._recent.append((now, cropped))
                        self._cv.notify_all()
            except Exception as e:
                with self._cv:
                    self.error = str(e)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    _, err = proc.communicate(timeout=1)
                    with self._cv:
                        expected_restart = version != self._version
                    if err and not self._stop.is_set() and not expected_restart:
                        with self._cv:
                            self.error = err.decode("utf-8", "replace")[-1000:]
                except Exception:
                    pass
                with self._cv:
                    if self._proc is proc:
                        self._proc = None
                    self._cv.notify_all()
            self._stop.wait(0.3)

    def snapshot_with_meta(self, timeout=5, after_frame_id=None):
        end = time.monotonic() + timeout
        with self._cv:
            seen = self.frame_id if after_frame_id is None else int(after_frame_id)
            while not self._stop.is_set():
                if self.frame and self.frame_id > seen:
                    break
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                self._cv.wait(remaining)
            return self.frame, self.frame_at, self.frame_id

    def snapshot(self, timeout=5):
        return self.snapshot_with_meta(timeout)[0]

    def recent_frames(self):
        with self._cv:
            return list(self._recent)

    def latest_gray(self):
        with self._cv:
            return self.gray, self.gray_at

    def latest(self):
        with self._cv:
            return self.frame, self.frame_at, self.frame_id

    def frames(self):
        seen = 0
        while not self._stop.is_set():
            with self._cv:
                while self.frame_at == seen and not self._stop.is_set():
                    self._cv.wait(10)
                seen, frame = self.frame_at, self.frame
            if frame:
                yield frame

    def status(self):
        return {
            "settings": self.settings.copy(),
            "age": None if not self.frame_at else round(time.time() - self.frame_at, 2),
            "frame_id": self.frame_id,
            "frame_at": self.frame_at,
            "gray": bool(self.gray_at),
            "error": self.error,
            "size": f"{WIDTH}x{HEIGHT}",
        }
