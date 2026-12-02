"""Remote detection payload validation and latency accounting."""
import math
import threading
import time

from mischief_common.object_geometry import box_metrics, clamp_box, iou, num


class DetectionReceiver:
    def __init__(self):
        self.latest = []
        self._sightings = {}
        self._tracks = {}
        self._next_track_id = 1
        self.last_packet = {}
        self.received_at = 0.0
        self._lock = threading.RLock()

    def _associate(self, detections, captured):
        """Keep identity only for one-to-one overlaps within a one-second gap."""
        previous = {key: det for key, det in self._tracks.items()
                    if 0 <= captured - det["captured_at"] <= 1}
        matches = [[key for key, old in previous.items()
                    if old["label"] == det["label"] and iou(old["box"], det["box"]) > 0]
                   for det in detections]
        used = [key for group in matches for key in group]
        self._tracks = previous.copy()
        for det, keys in zip(detections, matches):
            if len(keys) > 1 or any(used.count(key) > 1 for key in keys):
                for key in keys:
                    self._tracks.pop(key, None)
                det.update(track_id=None, ambiguous=True)
                continue
            if keys:
                key = keys[0]
            else:
                key = str(self._next_track_id)
                self._next_track_id += 1
            det.update(track_id=key, ambiguous=False)
            self._tracks[key] = {"box": det["box"], "label": det["label"], "captured_at": captured}

    def ingest(self, payload):
        now = time.time()
        packet = dict(payload or {})
        packet.setdefault("source", "pc-yolo")
        packet["received_at"] = now
        detections = []

        for i, item in enumerate(packet.get("detections") or []):
            box = clamp_box(item.get("box"))
            label = str(item.get("label") or item.get("name") or "").strip()
            if not label or not box:
                continue
            score = num(item.get("score", item.get("confidence", 1.0)), 1.0)
            metrics = box_metrics(box)
            detections.append({
                **item,
                "id": item.get("id") or f"{packet.get('frame_id', 'frame')}:{i}",
                "label": label,
                "score": score,
                "box": box,
                **metrics,
                "quality": score * (0.8 if metrics["truncated"] else 1.0),
                "source": packet["source"],
                "model": packet.get("model", item.get("model", "remote")),
                "frame_id": packet.get("frame_id"),
                "captured_at": packet.get("captured_at"),
                "deadline": packet.get("deadline"),
                "capture_mode": packet.get("capture_mode"),
                "inferred_at": packet.get("inferred_at"),
                "sent_at": packet.get("sent_at"),
                "received_at": now,
            })

        with self._lock:
            captured = packet.get("captured_at") or now
            if captured >= (self.last_packet.get("captured_at") or 0):
                self._associate(detections, captured)
                self.latest = detections
                self.last_packet = packet
                self.received_at = now
                by_label = {}
                for det in detections:
                    by_label.setdefault(det["label"], []).append(det["center"])
                for label, centers in by_label.items():
                    self._sightings[label] = {
                        "label": label, "centers": centers, "frame_id": packet.get("frame_id"),
                        "captured_at": captured,
                    }
        return packet, detections

    def sightings(self, now=None):
        """Image coordinates belong to the camera pose at the time of capture."""
        now = time.time() if now is None else now
        with self._lock:
            return [{**s, "age": round(now - s["captured_at"], 3)}
                    for s in self._sightings.values() if 0 <= now - s["captured_at"] <= 10]

    def current(self, now=None):
        """Return copies with age and confidence decayed at read time."""
        now = time.time() if now is None else now
        with self._lock:
            detections = [dict(item) for item in self.latest]
        for item in detections:
            at = item.get("captured_at") or item.get("received_at") or now
            age = max(0.0, now - num(at, now))
            item["age"] = age
            item["quality"] = item.get("quality", item.get("score", 0)) * math.exp(-age / 1.5)
            item["fresh"] = age <= 1.0
        return detections

    def latency_status(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            p = dict(self.last_packet)
            received_at = self.received_at
        pc = p.get("pc_timing") or {}
        try:
            infer_ms = pc.get("infer_ms")
            roundtrip_ms = pc.get("roundtrip_ms")
            total_ms = None if not (p.get("captured_at") and received_at) else round((received_at - p["captured_at"]) * 1000, 1)
            return {
                "snapshot_ms": pc.get("capture_to_request_ms"),
                "infer_ms": infer_ms,
                "queue_ms": pc.get("queue_ms"),
                "server_ms": pc.get("server_ms"),
                "roundtrip_ms": roundtrip_ms,
                "total_ms": total_ms,
                "age_on_pi_ms": None if not received_at else round((now - received_at) * 1000, 1),
            }
        except Exception:
            return {}
