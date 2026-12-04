"""Scripted benchmark procedures for tuning find, lock-on, follow, and power gauge."""

from __future__ import annotations

import json
import math
from collections import deque
import os
from pathlib import Path
from statistics import median
import threading
import time

from skills import find as find_skill
from skills import follow as follow_skill
from skills import lock_on as lock_skill
from skills.runtime import SkillStatus, forward_bounds, timed_velocity, turn_bounds

LOG_PATH = Path(
    os.environ.get(
        "PROCEDURE_LOG_FILE",
        Path.home() / ".local" / "state" / "mischief-bot" / "procedures.jsonl",
    )
)

PROCEDURES = [
    {
        "id": "power_gauge",
        "title": "Power Gauge",
        "live": [["wheels", "Wheels"]],
        "report": [["breakaway_turn", "Breakaway", "%"], ["min_turn", "Turn floor", "%"], ["trials", "Trials"],
                   ["elapsed_s", "Time", " s"]],
        "plan": lambda robot, target, opts: [("Calibrate min power", lambda: _step_power_gauge(robot))],
        "setup": "Place the robot on flat floor with ~20 cm spin clearance and stay still.",
        "steps": [
            "Ramp in-place turn duty from 15%. Require continued rotation after gear play is taken up.",
            "Confirm both turn directions and save the minimum power floor.",
        ],
    },
    {
        "id": "find_bench",
        "title": "Find",
        "live": [["phase", "Phase"], ["raw_offset", "Offset"], ["wheels", "Wheels"]],
        "report": [["elapsed_s", "Time", " s"], ["cycles", "Scans"], ["offset", "Offset"], ["centered", "Centered"]],
        "plan": lambda robot, target, opts: [("Turn away & find target", lambda: _step_find(robot, target))],
        "setup": "Sit 1–3 m from the robot, in its view, and stay still.",
        "steps": [
            "Turn the robot ~120° away from you in place.",
            "Run find(target) to scan back and center on you.",
            "Record search duration, scan cycles, and final offset.",
        ],
    },
    {
        "id": "lock_bench",
        "title": "Lock-On",
        "live": [["phase", "Phase"], ["raw_offset", "Offset"], ["turn", "Turn", "%"], ["veto", "Veto"]],
        "report": [["seen_pct", "Seen", "%"], ["mean_abs_offset", "Mean offset"], ["final_offset", "Final offset"],
                   ["centered_s", "Centered", " s"], ["reversals", "Reversals"],
                   ["max_visibility_gap_s", "Longest gap", " s"]],
        "plan": lambda robot, target, opts: [
            (f"Lock-on ({opts['seconds']:g} s)", lambda: _step_lock(robot, target, opts["seconds"]))],
        "options": [{"name": "seconds", "label": "Duration", "unit": "s", "default": 8, "min": 2, "max": 60}],
        "setup": "Sit facing the robot. After 2 s, lean left, pause 2 s, then lean right.",
        "steps": [
            "Run lock_on(target) while logging offset and turn commands.",
            "Compute mean offset, direction reversals, and seen rate.",
        ],
    },
    {
        "id": "follow_bench",
        "title": "Follow",
        "live": [["phase", "Phase"], ["raw_offset", "Offset"], ["height", "Box height"], ["lost_s", "Lost for", " s"],
                 ["exit_side", "Left via"], ["veto", "Veto"]],
        "report": [["seen_pct", "Seen", "%"], ["mean_abs_offset", "Mean offset"],
                   ["max_visibility_gap_s", "Longest gap", " s"], ["reversals", "Reversals"],
                   ["height_start", "Box start"], ["height_end", "Box end"]],
        "plan": lambda robot, target, opts: [
            (f"Follow ({opts['seconds']:g} s)", lambda: _step_follow(
                robot, target, opts["seconds"], opts["speed"], opts["pursue"], opts["scan"]))],
        "options": [
            {"name": "seconds", "label": "Duration", "unit": "s", "default": 6, "min": 2, "max": 120},
            {"name": "speed", "label": "Speed", "unit": "%", "default": 58, "min": 40, "max": 70},
            {"name": "pursue", "label": "Pursue", "unit": "s", "default": 1.5, "min": 0, "max": 5},
            {"name": "scan", "label": "Scan", "unit": "°", "default": 180, "min": 0, "max": 360},
        ],
        "setup": "Place the robot 2–3 m from you, facing you, with clear floor between.",
        "steps": [
            "Check that Level 0 edge safety is ready and clear.",
            "Run follow(target) while logging steering, reversals, and vetoes.",
            "On loss, drive toward where the target was last seen for the pursue time, then turn toward the side it left from, up to the scan angle.",
            "Report height progress, pulse counts, and any safety vetoes.",
        ],
    },
    {
        "id": "straight_bench",
        "title": "Straight Drive",
        "live": [["heading_deg", "Drift", "°"], ["wheels", "Wheels"], ["tracking", "Tracking"]],
        "report": [["end_heading_deg", "End drift", "°"], ["peak_heading_deg", "Peak drift", "°"],
                   ["heading_fresh_pct", "Tracked", "%"], ["balance_before", "Balance in"],
                   ["balance_after", "Balance out"]],
        "plan": lambda robot, target, opts: [
            (f"Straight drive ({opts['seconds']:g} s)", lambda: _step_straight(robot, opts["seconds"], opts["speed"]))],
        "options": [
            {"name": "seconds", "label": "Duration", "unit": "s", "default": 3, "min": 1, "max": 10},
            {"name": "speed", "label": "Speed", "unit": "%", "default": 54, "min": 40, "max": 70},
        ],
        "setup": "Aim the robot down at least 2 m of clear floor. It drives about 1.5 m.",
        "steps": [
            "Drive straight with the shared heading hold.",
            "Report end and peak heading drift from tracked scene points, and the learned wheel balance.",
        ],
    },
]

_BY_ID = {p["id"]: p for p in PROCEDURES}
_stop = threading.Event()
_state = SkillStatus({"running": False})


def _options(proc: dict, given: dict | None) -> dict:
    """Clamp requested option values to each procedure's declared range."""
    out = {}
    for spec in proc.get("options", []):
        try:
            value = float((given or {}).get(spec["name"], spec["default"]))
        except (TypeError, ValueError):
            value = spec["default"]
        out[spec["name"]] = max(spec["min"], min(spec["max"], value))
    return out


def list_procedures() -> list[dict]:
    """Procedure descriptions for the cockpit (everything but the run plan)."""
    return [{k: v for k, v in p.items() if k != "plan"} for p in PROCEDURES]


def _append_log(record: dict) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception as exc:
        print(f"[procedure] log write failed: {exc}", flush=True)


def _heading(robot) -> tuple[float | None, bool]:
    odometry = getattr(robot, "odometry", None)
    sample = odometry.status() if odometry is not None else {}
    return sample.get("heading"), bool(sample.get("heading_fresh"))


def _publish_live(robot, heading_start, fields=None) -> None:
    """Expose what the cockpit shows while a step runs."""
    heading, fresh = _heading(robot)
    motion = robot.motion.status() if hasattr(getattr(robot, "motion", None), "status") else {}
    drift = math.degrees(heading - heading_start) if heading is not None and heading_start is not None else None
    live = {
        "heading_deg": round(drift, 1) if drift is not None else None,
        "tracking": "yes" if fresh else "lost",
        "wheels": f"{motion.get('left', 0):.0f} / {motion.get('right', 0):.0f}" if motion else None,
    }
    # Pass on whatever this procedure declared as live readouts.
    proc = _BY_ID.get(_state.snapshot().get("id"), {})
    for key, *_ in proc.get("live", []):
        if fields and fields.get(key) is not None:
            live[key] = fields[key]
    _state.update(live=live)


def _step_power_gauge(robot) -> dict:
    started = time.monotonic()
    out = robot.calibrate_power()
    elapsed = round(time.monotonic() - started, 2)
    return {
        "step": "power_gauge",
        "ok": bool(out.get("ok")),
        "elapsed_s": elapsed,
        "breakaway_turn": out.get("breakaway_turn"),
        "min_turn": out.get("min_turn"),
        "trials": len(out.get("trials") or []),
        "error": out.get("error") or "",
        "summary": (
            f"breakaway {out.get('breakaway_turn')}% -> min {out.get('min_turn')}% ({elapsed}s)"
            if out.get("ok")
            else f"failed: {out.get('error', 'unknown')}"
        ),
    }


def _step_find(robot, target: str) -> dict:
    min_turn, _ = turn_bounds(robot)
    timed_velocity(
        robot,
        _stop,
        0,
        max(35.0, min_turn),
        1.15,
        "proc:turn-away",
        settle_seconds=0.25,
    )
    if _stop.is_set():
        return {"step": "find", "ok": False, "error": "stopped", "summary": "stopped"}
    started = time.monotonic()
    out = find_skill.find(robot, target=target, max_cycles=14)
    elapsed = round(time.monotonic() - started, 2)
    st = out.get("status") or {}
    offset = st.get("offset")
    ok = bool(out.get("found") and out.get("centered"))
    return {
        "step": "find",
        "ok": ok,
        "elapsed_s": elapsed,
        "found": bool(out.get("found")),
        "centered": bool(out.get("centered")),
        "cycles": out.get("cycles"),
        "offset": offset,
        "summary": (
            f"found in {elapsed}s ({out.get('cycles')} scans, off {offset})"
            if ok
            else f"seen but uncentered (offset {offset})" if out.get("found") else f"not found after {elapsed}s"
        ),
    }


def _step_straight(robot, seconds: float = 3.0, speed: float = 54.0) -> dict:
    gauge = getattr(robot, "power_gauge", None)
    trim_before = gauge.straight_trim() if gauge is not None else None
    start, _ = _heading(robot)
    if start is None:
        return {"step": "straight", "ok": False, "outcome": "inconclusive",
                "error": "no tracked heading", "summary": "inconclusive · no tracked heading"}
    floor, _ = forward_bounds(robot)
    result = {}
    worker = robot.owner.thread(
        lambda: result.update(timed_velocity(robot, _stop, max(floor, speed), 0, seconds, "proc:straight") or {}),
        name="straight")
    drift, fresh = [], 0
    while worker.is_alive():
        heading, ok = _heading(robot)
        if heading is not None:
            drift.append(math.degrees(heading - start))
            fresh += ok
        _publish_live(robot, start, {"phase": "straight"})
        _stop.wait(0.05)
    worker.join(timeout=1.0)
    _stop.wait(0.3)  # let the last frames land before reading the end heading
    end, _ = _heading(robot)
    end_deg = round(math.degrees(end - start), 1)
    peak = round(max(map(abs, drift), default=0.0), 1)
    fresh_pct = round(100 * fresh / len(drift)) if drift else 0
    veto = result.get("veto") or ""
    if _stop.is_set():
        outcome = "cancelled"
    elif veto:
        outcome = "vetoed"
    elif fresh_pct < 60:
        outcome = "inconclusive"
    else:
        outcome = "passed" if abs(end_deg) <= 5 and peak <= 10 else "failed"
    trim_after = gauge.straight_trim() if gauge is not None else None
    return {
        "step": "straight",
        "ok": outcome == "passed",
        "outcome": outcome,
        "elapsed_s": seconds,
        "end_heading_deg": end_deg,
        "peak_heading_deg": peak,
        "heading_fresh_pct": fresh_pct,
        "balance_before": trim_before,
        "balance_after": trim_after,
        "veto": veto,
        "summary": f"{outcome} · end {end_deg:+.1f}° · peak {peak:.1f}° · balance {trim_before} → {trim_after}",
    }


def _run_sampled_skill(robot, target_fn, status_fn, stop_fn, duration_s: float, step_name: str) -> dict:
    started = time.monotonic()
    heading_start, _ = _heading(robot)
    reference = os.getenv("BENCH_REFERENCE_LABEL", "").strip().lower() if step_name == "follow" else ""
    samples = []
    worker = robot.owner.thread(target_fn, name=step_name)
    last_key = None
    deadline = started + float(duration_s)
    try:
        while worker.is_alive() and time.monotonic() < deadline and not _stop.is_set():
            st = status_fn()
            key = (st.get("frame_id"), st.get("cycle"), st.get("turn"), st.get("linear"), st.get("phase"))
            if st.get("running") and key != last_key:
                sample = dict(st, sample_at=time.monotonic() - started)
                if reference and reference != st.get("label"):
                    refs = [d for d in robot.perception.receiver.current()
                            if d["label"] == reference and d["frame_id"] == st.get("frame_id")
                            and d.get("track_id") and not d.get("truncated")]
                    if len(refs) == 1:
                        sample.update(ref_height=refs[0]["height"], ref_id=refs[0]["track_id"])
                samples.append(sample)
                last_key = key
            _publish_live(robot, heading_start, st)
            _stop.wait(0.05)
    finally:
        stop_fn()
        worker.join(timeout=2.0)

    elapsed = round(time.monotonic() - started, 2)
    return _score_samples(samples, elapsed, step_name, _stop.is_set(), worker.is_alive())


def _score_samples(samples, elapsed, step_name, cancelled=False, worker_busy=False):
    seen = [s for s in samples if s.get("seen")]
    offsets = [abs(float(s["raw_offset"])) for s in seen if s.get("raw_offset") is not None]
    turns = [float(s["turn"]) for s in seen if s.get("turn")]
    reversals = sum(1 for a, b in zip(turns, turns[1:]) if a * b < 0)
    heights = [float(s["height"]) for s in seen if s.get("height") is not None]
    vetoes = [s.get("veto") for s in samples if s.get("veto")]
    fwd_pulses = sum(1 for s in seen if (s.get("linear") or 0) > 0)
    turn_pulses = sum(1 for s in seen if s.get("turn") and not (s.get("linear") or 0))
    mean_off = round(sum(offsets) / len(offsets), 3) if offsets else None
    final_off = round(float(seen[-1]["raw_offset"]), 3) if seen and seen[-1].get("raw_offset") is not None else None
    seen_pct = round(100 * len(seen) / len(samples)) if samples else 0

    centered_since = previous = None
    longest_gap = 0.0
    last_visible = 0.0
    for sample in samples:
        at = sample["sample_at"]
        if sample.get("seen"):
            longest_gap = max(longest_gap, at - last_visible)
            last_visible = at
        if not sample.get("seen") or abs(sample.get("raw_offset", 1)) > lock_skill.TURN_DEADBAND:
            centered_since = None
        elif centered_since is None or previous is None or at - previous > .45:
            centered_since = at
        previous = at
    longest_gap = max(longest_gap, elapsed - last_visible)
    fresh_end = bool(samples and samples[-1].get("seen") and elapsed - samples[-1]["sample_at"] <= .45)
    held = previous - centered_since if fresh_end and centered_since is not None else 0.0
    outcome = "failed"
    if step_name == "lock":
        if held >= .5:
            outcome = "passed"
        summary = (
            f"{elapsed}s · seen {seen_pct}% · mean off {mean_off} · final {final_off} · {reversals} rev"
            if seen
            else f"{elapsed}s · target not seen"
        )
    else:
        dh = round(heights[-1] - heights[0], 3) if len(heights) >= 2 else 0.0
        paired = [s for s in seen if s.get("ref_id") and s.get("height") and s.get("track_id")]
        # Disjoint three-frame windows suppress one-frame box jitter.
        if len(paired) < 6 or len({(s["ref_id"], s["track_id"]) for s in paired}) != 1:
            outcome = "inconclusive"
        elif fresh_end and paired[0]["sample_at"] <= 1 and elapsed - paired[-1]["sample_at"] <= .45:
            growth = []
            for field in ("height", "ref_height"):
                first = median(s[field] for s in paired[:3])
                last = median(s[field] for s in paired[-3:])
                growth.append(last >= first * 1.05)
            if fwd_pulses and all(growth):
                outcome = "passed"
        else:
            outcome = "inconclusive"
        veto_note = f" · veto:{vetoes[-1]}" if vetoes else ""
        summary = (
            f"{elapsed}s · fwd {fwd_pulses} turn {turn_pulses} · {reversals} rev · dh {dh:+.2f}{veto_note}"
            if seen
            else f"{elapsed}s · target not seen"
        )

    if cancelled:
        outcome = "cancelled"
    elif worker_busy:
        outcome = "inconclusive"
    elif vetoes:
        outcome = "vetoed"
    return {
        "step": step_name,
        "ok": outcome == "passed",
        "outcome": outcome,
        "centered_s": round(held, 3),
        "max_visibility_gap_s": round(longest_gap, 3),
        "elapsed_s": elapsed,
        "samples": len(samples),
        "seen_pct": seen_pct,
        "mean_abs_offset": mean_off,
        "final_offset": final_off,
        "reversals": reversals,
        "fwd_pulses": fwd_pulses,
        "turn_pulses": turn_pulses,
        "height_start": round(heights[0], 3) if heights else None,
        "height_end": round(heights[-1], 3) if heights else None,
        "veto": vetoes[-1] if vetoes else "",
        "summary": f"{outcome} · {summary}",
    }


def _step_lock(robot, target: str, duration_s: float = 8.0) -> dict:
    return _run_sampled_skill(
        robot,
        lambda: lock_skill.lock_on(robot, target=target),
        lock_skill.status,
        lock_skill.stop_lock,
        duration_s,
        "lock",
    )


def _step_follow(robot, target: str, duration_s: float = 6.0, speed: float | None = None,
                 pursue_s: float = 1.5, scan_deg: float = 180.0) -> dict:
    safety = (robot.status(force=True).get("safety") or {}) if hasattr(robot, "status") else {}
    edge = safety.get("edge") or {}
    if edge.get("enabled") and (edge.get("danger") or not edge.get("ready")):
        reason = edge.get("reason") or "edge safety not ready"
        return {"step": "follow", "ok": False, "error": reason, "summary": f"blocked: {reason}"}
    return _run_sampled_skill(
        robot,
        lambda: follow_skill.follow(robot, target=target, max_forward=speed, pursue_s=pursue_s, scan_deg=scan_deg),
        follow_skill.status,
        follow_skill.stop_follow,
        duration_s,
        "follow",
    )


def run_procedure(robot, proc_id: str, target: str = "person", options: dict | None = None) -> dict:
    proc = _BY_ID.get(str(proc_id or "").strip())
    if not proc:
        return {"ok": False, "error": f"unknown procedure: {proc_id!r}"}

    _stop.clear()
    target = str(target or "person").strip() or "person"
    started_at = time.time()
    opts = _options(proc, options)
    plan = proc["plan"](robot, target, opts)

    results = []
    pg_before = robot.power_gauge.status() if hasattr(robot, "power_gauge") else {}
    _state.reset(
        running=True,
        id=proc["id"],
        title=proc["title"],
        target=target,
        setup=proc["setup"],
        steps=list(proc["steps"]),
        step_index=0,
        step_total=len(plan),
        step_label=plan[0][0],
        results=[],
        summary="",
        error="",
        started_at=round(started_at, 3),
        options=opts,
        live={},
    )
    print(f"[procedure] start id={proc['id']} target={target!r}", flush=True)
    try:
        for idx, (label, fn) in enumerate(plan):
            if _stop.is_set():
                break
            _state.update(step_index=idx, step_label=label)
            res = fn()
            results.append(res)
            _state.update(results=list(results))
            print(f"[procedure] {proc['id']} step {idx + 1}/{len(plan)} ({label}): {res.get('summary')}", flush=True)
            if idx + 1 < len(plan) and not _stop.is_set():
                _stop.wait(0.5)

        stopped = _stop.is_set()
        ok = bool(results) and all(r.get("ok") for r in results) and not stopped
        summary = " | ".join(f"{r['step']}: {r.get('summary', '')}" for r in results)
        if stopped:
            summary = f"stopped ({summary})" if summary else "stopped"
        pg_after = robot.power_gauge.status() if hasattr(robot, "power_gauge") else {}
        if pg_after.get("min_turn") is not None and proc["id"] != "power_gauge":
            summary = f"{summary} | min {pg_after['min_turn']}%"
        out = {
            "ok": ok,
            "id": proc["id"],
            "title": proc["title"],
            "target": target,
            "options": opts,
            "stopped": stopped,
            "started_at": round(started_at, 3),
            "elapsed_s": round(time.time() - started_at, 2),
            "results": results,
            "summary": summary,
            "power_before": {"min_turn": pg_before.get("min_turn"), "min_forward": pg_before.get("min_forward")},
            "power_after": {"min_turn": pg_after.get("min_turn"), "min_forward": pg_after.get("min_forward")},
        }
        _append_log(out)
        _state.update(
            running=False,
            step_index=len(plan),
            step_label="stopped" if stopped else "done",
            results=results,
            summary=summary,
            ok=ok,
            error="" if ok else (results[-1].get("error", "") if results else "stopped"),
        )
        return out
    finally:
        robot.movement.stop(source="procedure")
        _state.update(running=False)


def stop_procedure() -> dict:
    _stop.set()
    find_skill.stop_find()
    follow_skill.stop_follow()
    lock_skill.stop_lock()
    return status()


def is_running() -> bool:
    return bool(_state.snapshot().get("running"))


def status() -> dict:
    return _state.snapshot()


def history(limit: int = 12) -> list[dict]:
    """Most recent logged runs, newest first."""
    try:
        with LOG_PATH.open() as f:
            lines = deque(f, maxlen=limit)
    except OSError:
        return []
    runs = []
    for line in reversed(lines):
        try:
            runs.append(json.loads(line))
        except ValueError:
            continue
    return runs
