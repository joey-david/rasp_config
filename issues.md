# Software redesign issues

## L0 — Edge safety

- [ ] The robot cannot reliably detect a drop and stop before the edge.

## L1 — Wheel control

- [ ] Equal wheel commands appear to produce unequal travel.
- [~] Battery charge changes wheel response, making timed moves and emotes inconsistent (adaptive `PowerGauge` ramp calibration + 3-stall auto-bump added for skill floors; emote scaling still open).
- [x] Mixing forward and turn commands can leave one wheel below its starting duty (follow now separates turning from advancing and enforces the minimum turn floor).
- [x] Watchdog could stop a fresh command after its timeout check (fixed and replayed offline).
- [x] HTTP and UDP drive now require an active operator session. Offline replay covers stale worker cleanup and operator takeover.

## L2 — Tracking and contact

- [x] Follow and lock-on issued wrong-side turns after a detected center crossing (fixed in offline replay).
- [x] Lock-on kept turning during inference (bounded pulses centered a person in a live 20-cycle test).
- [x] Follow and lock-on pass the frame deadline to the wheel writer. An expired start or refresh stops motion in offline replay.
- [x] Lock-on honors a requested track ID. Follow and lock-on retain their chosen track through short gaps and suppress motion on ambiguous crossings (offline replay).
- [x] Follow reports requested motion even when edge safety vetoes it (follow now reports `phase="blocked"` with zero linear/turn and the cockpit displays safety vetoes).
- [ ] Pushing fails in practice. At close range the detector can lose the object before contact is confirmed.

## L3 — Autonomous decisions

- [x] Removed command-derived landmark positions. The planner gets dated image-space sightings.
- [x] Expired or changed target observations prevent planner movement dispatch in offline replay.

## Architecture review · 2026-11-28 · revision 227cdad

**Build order.** First make the Pi the sole authority for who can move, for how long, and on which safety evidence. Next give L2 a fresh, identified observation and a measured action result. Then let L3 choose among the skills that demonstrably work. Keep camera capture, edge checks and stopping on the Pi, YOLO on the Mac, and the slower VLM at action boundaries. All four levels can stay in the existing Pi process.

**Bench evidence.** Neon recorded 28 distinct procedure runs. Across six completed six-second follow runs, forward-command sample counts ranged from 0 to 15 and normalized box-height change ranged from −0.06 to +0.12. Two runs with zero forward samples had different causes: one reported an edge veto, the other issued seven pivot samples with six reversals. These are sampled commands and image measurements. They cannot identify wheel travel, isolate battery effects, or prove that a tuning change caused the difference.

### First — ownership, stopping and support

- [x] RobotAPI revokes ownership before stopping. Fake-backend tests cover delayed inference, stale cleanup, nested startup after takeover, and writes after shutdown. See `tests/test_motion_owner.py`.
- [x] Scope ordered HTTP and UDP motion to a server-issued session. Stop ignores sequence and revokes the session. Offline replay covers reconnect, reordered packets and late movement after stop. See `RobotAPI.manual_command` and `tests/test_motion_owner.py`.
- [x] The monitor publishes and enforces the verdict under the same lock as the wheel command. A fake-camera replay checks that a waiting command sees the new veto. See `RobotAPI._velocity`, `safety.enforce`, `Motion.tank`.
- [x] The monitor takes the grayscale frame and timestamp together. Commands read its completed verdict and require a fresh, ready frame for forward movement. See `hardware/safety/danger.py` and `hardware/safety/safety.py`.
- [~] Tabletop or unknown support now vetoes forward, backward and pivot commands. The floor and restrained modes retain forward edge monitoring. Measure coverage and stopping distance at corners, under glare and on low-texture surfaces before enabling any unrestricted tabletop mode.
- [~] Monotonic watchdog expiry and nonfinite-command rejection pass offline tests. Measure residual travel and driver behavior after process or power loss on the rig.
- [~] A failed wheel write latches a driver fault and attempts to lower standby. Fake GPIO tests cover both channels and restart-only re-arm. Verify the actual standby line under fault.
- [x] SSH forwards the localhost control cockpit. LAN HTTP is read-only, UDP binds loopback, and the HTTP handler rejects foreign origins, invalid JSON and oversized commands before dispatch. See `tests/test_web_routes.py`.

### Next — one observation and one motion result

- [~] Stream observations carry frame ID, local frame-ready time, capture mode and deadline to wheel writes. The watchdog also respects the observation deadline. Physical camera buffering still needs measurement.
- [x] Removed the skill still-capture path. Contact and planning use the uninterrupted camera stream. Camera startup errors retry on the camera worker.
- [x] One detector worker serves a single pending request slot. Newer skill requests supersede queued work, stale replies expire, and background scans run only while idle. The delayed-detector test in `tests/test_core.py` checks dispatch and publication order.
- [x] Skills, planning and telemetry consume receiver-enriched detections. Historical sightings carry frame time and image-space positions. Removed both redundant map representations.
- [x] The receiver retains one-to-one box tracks across short gaps and drops ambiguous crossings. Label aliases must resolve to a supported class. Selected tracks bind lock, follow, approach and contact. See `test_core.py`, `test_label_resolver.py`, `test_autonomy.py` and `test_contact.py`.
- [~] The wheel writer records requested and applied duties, veto, owner generation and monotonic expiry. Pure-turn gauge pulses attach observed image shift to their command ID. Independent physical displacement still requires the rig.
- [~] Calibration requires a confident fresh post-pulse frame and opposite signed motion on confirmation. Inconclusive probes stop the ramp. Only a confirmed floor is saved, per axis. Measure each wheel and direction under matched load, battery and surface conditions before fitting compensation.
- [x] Find, lock-on, follow pivots, object skills and emotes share the bounded pulse helper. Object centering uses the same turn floor and duration law. Removed unused stuck-bonus and rotation-setpoint code. See `skills/runtime.py`.
- [~] Offline tests cover camera-only shift, independent object shift, missing floor texture and overlapping boxes at different support heights. Contact skills now check identity, a configured movable label and visual displacement after each pulse. Physical contact and displacement on actual surfaces still need measurement. Original finding: box height, bottom-edge proximity and two-dimensional overlap do not establish contact or arrival. Restrict push to an allowed movable object, stop on loss of identity or support, and verify object displacement relative to the scene after each push. Treat target loss near the bumper as unknown. Test foreground/background overlap and a stationary object while the camera moves. See `ObjectSkills._approach`, `push`, `_push_toward`.

### Then — bounded autonomy for a prankster robot

- [x] The Pi records the source frame, enforces an age budget, and requires a newer frame with the same unambiguous overlapping target before approach, contact or bounded follow. Replay covers motion during planning, expiry and cancellation. See `tests/test_autonomy.py`.
- [x] The Pi advertises, validates and dispatches from `ACTIONS`. The shim directs the model to the supplied capabilities. Contact and eight-cycle follow have separate opt-ins. Enable planner follow only after physical target-loss and stop tests.
- [x] Free-form planner stop reports `planner-stopped`. The operator can select find–center–wiggle once. The Pi checks the same centered person again, the emote result and stopped wheel commands. A wall-time limit revokes motion, and repeated actions in an unchanged scene end the run as abandoned. Fake-planner tests cover these outcomes. Physical interaction still needs a bench run.
- [x] Pi and shim propagate the remaining planning budget and discard expired output. `/health` checks the shim and `/ready` checks model discovery. Releasing a blocked planner after stop issues no movement in replay. Model discovery alone does not verify response quality.
- [x] Replaced the 120 s landmark map with last-seen centers, frame ID and age per label. Sightings expire at read time, even if the detector goes offline. See `DetectionReceiver.sightings` and `SightingTests`.

### Make the design diagnosable and deployable

- [x] GET odometry reads a frame-produced estimate. GET /api/motion/events?after=N returns wheel writes, stops, watchdog expiry and overflow since a cursor. Detector timings distinguish queue, compute, server and HTTP round trip.
- [~] Bench scoring requires sustained center time or matched target/reference growth. It reports visibility gaps, reversals, vetoes and interruptions. Repeat matched physical trials to validate the image-based thresholds and measure travel.
- [~] Detector, planner shim, optional local VLM and Pi dependencies are separate. Pinned Mac detector ran on MPS; pinned shim readiness and MLX launcher flags passed. Qualify Pi system packages against the installed camera/GPIO image and record those versions on the rig.
- [~] Versioned release activation validates imports, stops motion, switches atomically and waits for fresh camera, ready safety and stopped wheels. Simulated activation/rollback passed. Verify the service migration on the Pi.

**First end-to-end acceptance run.** Delay a detection, revoke the skill, then deliver the detection while a new manual owner is active. The old skill must issue zero accepted wheel writes and must never stop the new owner in its cleanup. Next measure physical stop distance on the supported surfaces. Only then compare tracking on matched runs and score one complete find–center–emote routine. Keep contact disabled until its separate physical checks pass.
