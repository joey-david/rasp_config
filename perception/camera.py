"""Camera service on libcamera (picamera2): MJPEG frames, perception gray, zoom, photos.

One camera thread owns the camera. In the live mode the ISP sends two streams
from every sensor frame. The main one is encoded twice in hardware: as H.264
for the cockpit, every frame, and as JPEG for detection, marks and
snapshots, every JPEG_EVERY-th frame. The small 160x120 one's luma plane goes
straight to odometry and edge safety, with no JPEG round trip (about 23 ms
from sensor to Python, against about 61 ms through rpicam-vid and a decode).

A zoomed look ("HD") switches to the full-resolution sensor mode and moves
the crop on the running camera, so panning takes a frame or two rather than
a camera restart. Perception gets no frames while zoomed, and the robot may
not move until the live view is back. Photos switch mode for one capture.
"""

import os
import queue
import threading
import time
from collections import deque
from concurrent.futures import Future
from pathlib import Path

WIDTH = int(os.getenv("CAMERA_WIDTH", 1296))
HEIGHT = int(os.getenv("CAMERA_HEIGHT", 972))
JPEG_EVERY = 2              # detection asks ~4 times a second; half the frames is plenty
H264_BITRATE = 4_000_000    # ~0.5 MB/s: 1296x972 at 30 fps for less than 640x480 MJPEG used
H264_KEEP = 90              # packets kept for viewers that fall behind (~3 s)
FPS = int(os.getenv("CAMERA_FPS", 30))
GRAY_SIZE = (160, 120)      # perception's frame: odometry and edge safety work at this size
GRAY_HZ = float(os.getenv("CAMERA_GRAY_HZ", "30"))
RECENT_HZ = 5.0

SENSOR_SIZE = (2592, 1944)  # OV5647 full resolution: photos and zoomed looks
HD_SIZE = (1296, 972)       # zoomed stream; native sensor pixels from 2x zoom up
HD_FPS = 15                 # the full-resolution mode tops out near 15.6 fps
ZOOM_MIN = 1 / 8            # narrowest zoom region, as a fraction of the frame width
MEDIA_DIR = Path.home() / ".local" / "state" / "mischief-bot" / "media"


def clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


def yes(v, default=False):
    return default if v is None else str(v).lower() in {"1", "true", "yes", "on"}


def clean_view(view):
    """A zoom region (x, y, w) as fractions of the frame, kept 4:3 like the
    frame (so its height fraction is w too) and inside it; None means full view."""
    if not view:
        return None
    x, y, w = (float(view[k]) for k in ("x", "y", "w"))
    w = max(ZOOM_MIN, min(1.0, w))
    return (round(max(0.0, min(1 - w, x)), 4), round(max(0.0, min(1 - w, y)), 4), round(w, 4))


def media_path(suffix):
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    return MEDIA_DIR / (time.strftime("%Y%m%d-%H%M%S") + suffix)


def sensor_to_wall(sensor_ns):
    """libcamera stamps frames on the boot clock; convert to time.time()."""
    return time.time() - (time.clock_gettime_ns(time.CLOCK_BOOTTIME) - sensor_ns) / 1e9


class Camera:
    def __init__(self):
        self.settings = {"fps": clamp(FPS, 1, 30, 30), "hflip": False, "vflip": False}
        self.frame, self.frame_at, self.frame_id, self.error = None, 0, 0, ""
        # Zoom region of the latest cockpit video frame (None: the live full view).
        self.shown = None
        self.view = None      # zoom region the operator asked for
        # live | starting | zoom | photo | resuming (from zoom or photo)
        self.state = "starting"
        self.gray, self.gray_at, self._gray_source_at = None, 0, 0
        self.on_gray = None
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._jobs = queue.Queue()  # work that must run on the camera thread
        self._thread = None
        self._gray_thread = None
        self._gray_id = 0  # frame id of the gray image waiting for on_gray
        self._recent = deque(maxlen=80)  # (captured_at, jpeg) at RECENT_HZ, for operator marks
        # Cockpit video: (seq, keyframe, view, packet); view is the zoom region
        # the frame shows (None for the full live view).
        self._h264 = deque(maxlen=H264_KEEP)
        self._h264_seq = 0
        self._cam = self._encoder = None
        self._hd = False          # camera is in the full-resolution mode
        self._crop_target = None  # region the crop was last set to
        self._crop_view = None    # region the running crop shows, once applied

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
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        for thread in (self._thread, self._gray_thread):
            if thread:
                thread.join(timeout=3)

    # ---- camera thread --------------------------------------------------

    def _run_on_camera(self, fn, timeout=10):
        """Run ``fn(cam)`` on the camera thread and return its result."""
        job = Future()
        self._jobs.put((fn, job))
        return job.result(timeout=timeout)

    def _configs(self, cam):
        from libcamera import Transform
        s = self.settings
        transform = Transform(hflip=s["hflip"], vflip=s["vflip"])
        frame_us = int(1e6 / s["fps"])
        live = cam.create_video_configuration(
            main={"size": (WIDTH, HEIGHT), "format": "YUV420"}, lores={"size": GRAY_SIZE},
            transform=transform, controls={"FrameDurationLimits": (frame_us, frame_us)}, buffer_count=6)
        hd = cam.create_video_configuration(
            main={"size": HD_SIZE, "format": "YUV420"}, raw={"size": SENSOR_SIZE}, transform=transform,
            controls={"FrameDurationLimits": (int(1e6 / HD_FPS),) * 2}, buffer_count=3)
        still = cam.create_still_configuration(main={"size": SENSOR_SIZE}, transform=transform, buffer_count=1)
        return live, hd, still

    def _start_encoder(self, cam):
        from picamera2.encoders import H264Encoder, MJPEGEncoder, Quality
        from picamera2.outputs import Output
        camera = self

        class JpegOutput(Output):
            def outputframe(self, frame, keyframe=True, timestamp=None, packet=None, audio=False):
                camera._publish_jpeg(bytes(frame))

        class H264Output(Output):
            def outputframe(self, frame, keyframe=True, timestamp=None, packet=None, audio=False):
                camera._publish_h264(bytes(frame), keyframe)

        # HD frames exist to show detail: spend the bits there. A keyframe a
        # second lets a new viewer start within a second.
        h264 = H264Encoder(bitrate=H264_BITRATE * (2 if self._hd else 1), repeat=True, iperiod=30)
        cam.start_encoder(h264, H264Output(), name="main")
        if not self._hd:  # perception gets no frames while zoomed
            jpeg = MJPEGEncoder()
            jpeg.frame_skip_count = JPEG_EVERY
            cam.start_encoder(jpeg, JpegOutput(), quality=Quality.HIGH, name="main")

    def _switch(self, cam, config, hd):
        cam.stop_encoder()
        cam.switch_mode(config)
        self._hd = hd
        self._crop_view = self._crop_target = None
        self._start_encoder(cam)

    def _open(self):
        from picamera2 import Picamera2
        cam = Picamera2()
        self._live, self._hd_config, self._still = self._configs(cam)
        cam.configure(self._live)
        self._hd = False
        cam.start()
        self._start_encoder(cam)
        self._crop_max = cam.camera_properties["ScalerCropMaximum"]
        return cam

    def _close(self, cam):
        for step in (cam.stop_encoder, cam.stop, cam.close):
            try:
                step()
            except Exception:
                pass

    def _worker(self):
        while not self._stop.is_set():
            try:
                cam = self._cam = self._open()
            except Exception as exc:
                with self._cv:
                    self.error = f"camera unavailable: {exc}"
                self._stop.wait(2)
                continue
            try:
                while not self._stop.is_set():
                    self._run_jobs(cam)
                    self._sync_view(cam)
                    request = cam.capture_request()
                    try:
                        self._on_request(request)
                    finally:
                        request.release()
            except Exception as exc:
                with self._cv:
                    self.error = f"camera: {exc}"
                print(f"[camera] {exc!r}; reopening", flush=True)
            finally:
                self._close(cam)
                self._cam = None
            self._stop.wait(0.5)

    def _run_jobs(self, cam):
        while True:
            try:
                fn, job = self._jobs.get_nowait()
            except queue.Empty:
                return
            try:
                job.set_result(fn(cam))
            except Exception as exc:
                job.set_exception(exc)

    def _sync_view(self, cam):
        """Bring the camera mode and crop in line with the asked-for view."""
        view = self.view
        if view and not self._hd:
            with self._cv:
                self.state = "zoom"
            self._switch(cam, self._hd_config, True)
        elif not view and self._hd:
            with self._cv:
                self.state = "resuming"
            self._switch(cam, self._live, False)
        if view and self._crop_target != view:
            x0, y0, w, h = self._crop_max
            x, y, fw = view
            cam.set_controls({"ScalerCrop": (x0 + int(x * w), y0 + int(y * h), int(fw * w), int(fw * h))})
            self._crop_target = view

    def _on_request(self, request):
        metadata = request.get_metadata()
        if self._hd:
            # The crop lands a frame or two after it is set; frames carry the one they used.
            crop = metadata.get("ScalerCrop")
            target = self._crop_target
            if crop and target:
                x0, y0, w, _ = self._crop_max
                if abs(crop[0] - (x0 + int(target[0] * w))) <= 16 and abs(crop[2] - int(target[2] * w)) <= 16:
                    self._crop_view = target
            return
        now = sensor_to_wall(metadata["SensorTimestamp"])
        if now - self._gray_source_at < 0.9 / max(1.0, GRAY_HZ):  # 0.9 tolerates frame jitter
            return
        w, h = GRAY_SIZE
        gray = request.make_array("lores")[:h, :w].copy()  # the luma plane of the YUV420 frame
        with self._cv:
            self.gray, self.gray_at, self._gray_source_at = gray, now, now
            self._gray_id += 1
            self._cv.notify_all()

    def _publish_jpeg(self, jpeg):
        """Called on picamera2's encoder thread for each live JPEG."""
        now = time.time()
        with self._cv:
            self.frame, self.frame_at, self.frame_id, self.error = jpeg, now, self.frame_id + 1, ""
            if self.state in ("starting", "resuming"):
                self.state = "live"
            if not self._recent or now - self._recent[-1][0] >= 1 / RECENT_HZ:
                self._recent.append((now, jpeg))
            self._cv.notify_all()

    def _publish_h264(self, packet, keyframe):
        """Called on picamera2's encoder thread for every cockpit video frame."""
        # Until a zoom's crop lands, the HD mode shows the whole sensor.
        view = (self._crop_view or (0.0, 0.0, 1.0)) if self._hd else None
        with self._cv:
            self._h264_seq += 1
            self._h264.append((self._h264_seq, keyframe, view, packet))
            self.shown = view
            self._cv.notify_all()

    def _gray_worker(self):
        # on_gray (odometry) runs here, never on the camera thread: a slow
        # frame there would delay every later frame. Here a slow frame only
        # means the next one handed over is the newest.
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
                except Exception as exc:
                    print(f"[odometry] frame {done}: {exc}", flush=True)

    # ---- controls ------------------------------------------------------------

    def apply_settings(self, **kw):
        with self._cv:
            old = self.settings.copy()
            self.settings |= {
                "fps": clamp(kw.get("fps", old["fps"]), 1, 30, old["fps"]),
                "hflip": yes(kw.get("hflip"), old["hflip"]),
                "vflip": yes(kw.get("vflip"), old["vflip"]),
            }
            changed = old != self.settings
        if changed and self._cam is not None:
            def reconfigure(cam):
                with self._cv:
                    self.state = "starting"
                self._live, self._hd_config, self._still = self._configs(cam)
                self._switch(cam, self._hd_config if self._hd else self._live, self._hd)
            self._run_on_camera(reconfigure)
        return self.status()

    def set_view(self, view, wait=0.0):
        """Zoom the cockpit stream to ``view`` (see clean_view); None restores
        the live full view. Waits up to ``wait`` s for its first frame."""
        view = clean_view(view)
        with self._cv:
            self.view = view
            self._cv.wait_for(lambda: self.shown == view or self._stop.is_set(), timeout=wait)
        return self.status()

    def motion_veto(self):
        """Why the robot may not move now ("" if it may). Moving drops a zoom,
        so the live full view the safety layer and odometry need comes back."""
        if self.view:
            self.set_view(None)
        return f"camera {self.state}" if self.state in {"zoom", "photo", "resuming"} else ""

    def photo(self):
        """Take a full-resolution still; returns its file name in MEDIA_DIR."""
        path = media_path(".jpg")

        def capture(cam):
            with self._cv:
                before, self.state = self.state, "photo"
            try:
                cam.stop_encoder()
                cam.switch_mode_and_capture_file(self._still, str(path))  # returns to the running mode
                self._start_encoder(cam)
            finally:
                with self._cv:
                    self.state = "zoom" if self._hd else "resuming" if before != "starting" else before
        if self._cam is None:
            raise RuntimeError("camera not running")
        self._run_on_camera(capture, timeout=20)
        if not path.is_file():
            raise RuntimeError("photo failed")
        return path.name

    # ---- readers -------------------------------------------------------------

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
        """Live JPEG frames, for MJPEG viewers."""
        seen = 0
        while not self._stop.is_set():
            with self._cv:
                while self.frame_id == seen and not self._stop.is_set():
                    self._cv.wait(10)
                seen, frame = self.frame_id, self.frame
            if frame:
                yield frame

    def video(self):
        """Cockpit H.264 packets as (keyframe, view, packet). A new viewer starts
        at the latest keyframe; one that falls behind the kept packets skips
        ahead to the next keyframe, since a decoder cannot start mid-sequence."""
        seq, started = None, False
        while not self._stop.is_set():
            with self._cv:
                self._cv.wait_for(lambda: self._stop.is_set() or (self._h264 and self._h264[-1][0] != seq), timeout=10)
                kept = list(self._h264)
            if not kept:
                continue
            if seq is None:
                keys = [n for n, key, _, _ in kept if key]
                if not keys:
                    continue
                seq = keys[-1] - 1
            elif kept[0][0] > seq + 1:
                started = False  # fell behind: packets were dropped
            for n, key, view, packet in kept:
                if n <= seq:
                    continue
                seq = n
                started = started or key
                if started:
                    yield key, view, packet

    def status(self):
        return {
            "settings": self.settings.copy(),
            "age": None if not self.frame_at else round(time.time() - self.frame_at, 2),
            "frame_id": self.frame_id,
            "frame_at": self.frame_at,
            "gray": bool(self.gray_at),
            "error": self.error,
            "size": f"{WIDTH}x{HEIGHT}",
            "state": self.state,
            "view": self.shown,
        }

