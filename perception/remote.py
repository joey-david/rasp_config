"""Remote perception ingest from the PC visual cortex."""

import time

from mischief_common.object_geometry import label_score

from .receiver import DetectionReceiver


class RemotePerception:
    def __init__(self, fresh_seconds=1.0, stale_seconds=10.0):
        self.receiver = DetectionReceiver()
        self.fresh_seconds = fresh_seconds
        self.stale_seconds = stale_seconds
        self.error = ""

    def ingest(self, payload):
        _, detections = self.receiver.ingest(payload)
        self.error = ""
        return detections

    def is_fresh(self):
        return bool(
            self.receiver.received_at
            and time.time() - self.receiver.received_at <= self.fresh_seconds
        )

    def best(self, query):
        matches = [
            (label_score(query, d), d) for d in self.receiver.current()
        ]
        matches = [(s, d) for s, d in matches if s > 0.35]
        return (
            max(matches, key=lambda x: (x[0], x[1].get("score", 0)))[1]
            if matches
            else None
        )

    def status(self):
        now = time.time()
        current = self.receiver.current(now)
        age = (
            None
            if not self.receiver.received_at
            else round(now - self.receiver.received_at, 3)
        )
        return {
            "detections": current,
            "last_seen": self.receiver.sightings(now),
            "age": age,
            "fresh": self.is_fresh(),
            "stale": bool(age is None or age > self.stale_seconds),
            "latency": self.receiver.latency_status(now),
            "error": self.error,
            "backend": "remote-pc",
            "source": self.receiver.last_packet.get("source", "pc"),
            "model": self.receiver.last_packet.get("model"),
            "tracker": {"backend": "box-overlap", "active": sum(d.get("track_id") is not None for d in current if d["fresh"])},
        }
