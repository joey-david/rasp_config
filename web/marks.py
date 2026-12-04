"""Operator marks: save what led up to a moment flagged during a test.

Each mark becomes a folder under MARKS_DIR holding the last ~15 s of the
per-frame trace (tracking, controller and follow state), the motor
command log, skill status and camera frames at 5 Hz.
"""

import json
import threading
import time
from pathlib import Path

MARKS_DIR = Path.home() / ".local" / "state" / "mischief-bot" / "marks"
KINDS = {"bump": "bumped into something", "lost": "lost the target when it should not have"}
SETTLE_S = 1.0  # also keep the second after the press


def save_mark(robot, kind, status):
    """Start saving a mark; ``status`` returns skill state to store with it."""
    pressed = time.time()
    name = time.strftime("%Y%m%d-%H%M%S", time.localtime(pressed)) + f"-{kind}"

    def write():
        time.sleep(SETTLE_S)
        folder = MARKS_DIR / name
        (folder / "frames").mkdir(parents=True, exist_ok=True)
        for at, jpeg in robot.camera.recent_frames():
            (folder / "frames" / f"{at:.3f}.jpg").write_bytes(jpeg)
        record = {
            "kind": kind, "meaning": KINDS[kind], "pressed_at": pressed,
            # Motor events carry monotonic times; add this to get wall clock.
            "monotonic_to_wall": time.time() - time.monotonic(),
            "trace": robot.odometry.trace_since(0),
            "motion_events": robot.motion.events(0)["events"],
            **status(),
        }
        (folder / "mark.json").write_text(json.dumps(record, default=str))
        print(f"[mark] saved {folder}", flush=True)

    threading.Thread(target=write, daemon=True, name="mark").start()
    return {"ok": True, "mark": name}
