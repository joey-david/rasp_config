"""Small movement emote templates."""

import threading

from skills.runtime import timed_velocity


_stop = threading.Event()


TEMPLATES = {
    "nod": [(45, 0, 0.2), (-45, 0, 0.2), (45, 0, 0.2), (-45, 0, 0.2)],

    "wiggle": [
        (0, 50, 0.2), (0, -50, 0.2), 
        (0, 50, 0.2), (0, -50, 0.2), 
        (0, 50, 0.2), (0, -50, 0.2), 
        ],

    "shake": [
        (0, -100, 0.025), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.05), (0, -100, 0.05), 
        (0, 100, 0.025), 
        ],

    "slow_no": [
        (0, -50, 0.2), 
        (0, 50, 0.4), (0, -50, 0.4), 
        (0, 50, 0.4), (0, -50, 0.2),
        ],

    "superquickspin": [
        (0, 100, 0.37)
        ],

    "TORNADO": [
        (0, -100, 2)
        ],

    "double_take": [
        (0, -40, 0.75), (0, 0, 0.3),
        (0, 100, 0.16), (0, 0, 0.7),
        (0, -40, 0.7)
    ],

    "happy_dance": [
        (35, 55, 0.16), (35, -55, 0.16),
        (45, 65, 0.14), (45, -65, 0.14),
        (-35, 55, 0.16), (-35, -55, 0.16),
        (-45, 65, 0.14), (-45, -65, 0.14),
        (-35, 55, 0.05),
        (55, 0, 0.25), (-55, 0, 0.25),
        (55, 0, 0.25), (-55, 0, 0.1),
    ],

    "confused": [
        (0, 40, 0.4), (0, 0, 0.4),
        (0, -40, 0.4), (0, 0, 0.4),
        (0, 0, 0.8),
        (-40, 0, 0.8),
    ],

    "excited": [
        (0, 100, 0.1),
        (0, -100, 0.1),
        (0, 100, 0.1),
        (0, -100, 0.1),
        (50, 0, 0.3),
        (-50, 0, 0.3),
    ],

    "bounce": [
        (80, 0, 0.12), (-80, 0, 0.12),
        (80, 0, 0.12), (-80, 0, 0.12),
        (80, 0, 0.12), (-80, 0, 0.12),
    ],
}


def names():
    return sorted(TEMPLATES)


def run(robot, name, scale=1.0):
    steps = TEMPLATES.get(str(name or "").strip())
    if not steps:
        return {"ok": False, "error": f"unknown emote {name!r}", "emotes": names()}
    _stop.clear()
    scale = max(0.25, min(2.0, float(scale)))
    print(f"[level2] emote start name={name!r} scale={scale:g}", flush=True)
    try:
        for linear, angular, seconds in steps:
            if _stop.is_set():
                break
            result = timed_velocity(
                robot,
                _stop,
                linear,
                angular,
                seconds * scale,
                f"emote:{name}",
            )
            if result and result.get("ok") is False:
                return {"ok": False, "emote": name, "error": result.get("veto") or "motion rejected"}
    finally:
        robot.stop(source=f"emote:{name}")
    stopped = _stop.is_set()
    return {"ok": not stopped, "emote": name, "scale": scale, "stopped": stopped}


def stop_emote():
    _stop.set()
