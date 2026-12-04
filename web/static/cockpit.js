const down = new Set();
const valid = ["w", "a", "s", "d"];
const CONTROL_MS = 20;
const $ = id => document.getElementById(id);
const power = $("power");
const cv = $("overlay");
const ctx = cv.getContext("2d");

let lockOn = false;
let findRunning = false;
let followRunning = false;
let procedureRunning = false;
let procedures = [];
let level2Running = false;
let autonomyRunning = false;
let lastState = {};
let lastSkillDebug = "";
let driveSeq = 0;
let driveSession = null;
let driveAttempt = 0;

async function armDrive(){
  const attempt = ++driveAttempt;
  driveSession = null;
  try {
    const reply = await post("/motion/session", {});
    if(attempt !== driveAttempt || !down.size) return;
    if(!reply.session){ down.clear(); paintKeys(); showError(reply.error); return; }
    driveSession = reply.session;
    driveSeq = 0;
    sendDrive();
  } catch(error) {
    if(attempt === driveAttempt){ down.clear(); paintKeys(); showError(error.message); }
  }
}

function keys(){ return valid.filter(k => down.has(k)).join("") }
function drivePayload(){ return {session: driveSession, keys: keys(), power: +power.value, seq: ++driveSeq} }

function debugLog(event, data = {}){
  const payload = {
    at: new Date().toISOString(),
    ...data,
  };
  console.log(`[mischief] ${event}`, payload);
}

function paintKeys(){
  for(const k of valid) $("h" + k).classList.toggle("on", down.has(k));
  $("powerOut").textContent = power.value + "%";
}

async function post(path, data, signal){
  const started = performance.now();
  const r = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
    signal,
  });
  const out = await r.json().catch(() => ({}));
  if(!r.ok) out.error = out.error || `HTTP ${r.status}`;
  if(path.startsWith("/skill/")){
    debugLog("skill:response", {
      path,
      request: data,
      status: r.status,
      ms: Math.round(performance.now() - started),
      response: out,
    });
  }
  return out;
}

function frameSize(s){
  const [w, h] = (s.camera?.size || "1296x972").split("x").map(Number);
  return [w || 1296, h || 972];
}

function drawBox(d, style, label){
  const [fw, fh] = frameSize(lastState);
  const scale = Math.min(cv.width / fw, cv.height / fh);
  const dw = fw * scale, dh = fh * scale;
  const ox = (cv.width - dw) / 2, oy = (cv.height - dh) / 2;
  const [x1, y1, x2, y2] = d.box;
  const x = ox + x1 * dw, y = oy + y1 * dh;
  const w = (x2 - x1) * dw, h = (y2 - y1) * dh;

  ctx.save();
  ctx.lineWidth = style.width || 2;
  ctx.strokeStyle = style.stroke;

  if(style.dash){
    ctx.setLineDash(style.dash);
    ctx.strokeRect(x, y, w, h);
    ctx.setLineDash([]);
  }else{
    // Subtle translucent fill + crisp corner-bracket reticle.
    ctx.fillStyle = style.tint || "rgba(34,211,238,0.06)";
    ctx.fillRect(x, y, w, h);
    const arm = Math.max(10, Math.min(22, Math.min(w, h) * 0.22));
    ctx.beginPath();
    ctx.moveTo(x, y + arm); ctx.lineTo(x, y); ctx.lineTo(x + arm, y);
    ctx.moveTo(x + w - arm, y); ctx.lineTo(x + w, y); ctx.lineTo(x + w, y + arm);
    ctx.moveTo(x + w, y + h - arm); ctx.lineTo(x + w, y + h); ctx.lineTo(x + w - arm, y + h);
    ctx.moveTo(x + arm, y + h); ctx.lineTo(x, y + h); ctx.lineTo(x, y + h - arm);
    ctx.stroke();
  }

  const t = label(d);
  ctx.font = "600 12px ui-monospace, SFMono-Regular, Menlo, monospace";
  ctx.textBaseline = "middle";
  const padX = 8, ph = 22;
  const tw = Math.min(cv.width - x, ctx.measureText(t).width + padX * 2);
  const ty = Math.max(6, y - ph - 6);
  ctx.fillStyle = style.fill;
  ctx.beginPath();
  if(ctx.roundRect) ctx.roundRect(x, ty, tw, ph, 7);
  else ctx.rect(x, ty, tw, ph);
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = style.stroke;
  ctx.stroke();
  ctx.fillStyle = style.text;
  ctx.fillText(t, x + padX, ty + ph / 2);
  ctx.restore();
}

function drawOverlay(s){
  lastState = s;
  cv.width = innerWidth;
  cv.height = innerHeight;
  ctx.clearRect(0, 0, cv.width, cv.height);

  if(!$("showDetections").checked) return;

  const lock = s.skill_runner?.lock_on || {};
  const find = s.skill_runner?.find || {};
  const follow = s.skill_runner?.follow || {};

  if(lock.running && lock.box){
    ctx.lineWidth = 3;
    ctx.font = "14px system-ui";
    ctx.textBaseline = "top";
    drawBox(lock, {stroke:"#22c55e", fill:"#052e16dd", text:"#dcfce7", width:3},
      d => `lock off ${d.offset ?? 0} turn ${d.turn ?? 0}`);
    return;
  }

  if(find.running && find.box){
    ctx.lineWidth = 3;
    ctx.font = "14px system-ui";
    ctx.textBaseline = "top";
    drawBox(find, {stroke:"#f59e0b", fill:"#2b1703dd", text:"#ffedd5", width:3},
      d => `find off ${d.offset ?? 0}`);
    return;
  }

  if(follow.running && follow.box){
    ctx.lineWidth = 3;
    ctx.font = "14px system-ui";
    ctx.textBaseline = "top";
    const blocked = follow.phase === "blocked" || !!follow.veto;
    drawBox(
      follow,
      blocked
        ? {stroke:"#ef4444", fill:"#450a0add", text:"#fee2e2", width:3}
        : {stroke:"#a78bfa", fill:"#1f123add", text:"#ede9fe", width:3},
      d => blocked
        ? `follow blocked: ${d.veto || "safety veto"}`
        : `follow fwd ${d.linear ?? 0} turn ${d.turn ?? 0}`
    );
    return;
  }

  if(!["idle", "manual"].includes(s.control?.mode || "idle")) return;

  const p = s.perception || {};
  const det = p.detections || [];

  ctx.lineWidth = 3;
  ctx.font = "14px system-ui";
  ctx.textBaseline = "top";

  for(const d of det){
    drawBox(d, {stroke:"#60a5fa", fill:"#07152bdd", text:"#dbeafe", dash:[8,5], width:2},
      d => `${d.label} pc ${Math.round((d.score || 0) * 100)}%`);
  }


}

function paintHud(s){
  const c = s.control || {};
  const ks = new Set(c.keys || "");
  $("mode").textContent = c.mode || "idle";
  for(const k of valid) $("h" + k).classList.toggle("on", ks.has(k) || down.has(k));
}

function paintVision(p = {}){
  const age = p.age == null ? "no feed" : `${Number(p.age).toFixed(1)}s`;
  const infer = p.latency?.infer_ms == null ? "?" : `${Math.round(Number(p.latency.infer_ms))}ms`;
  $("vision").textContent = `${p.model || p.backend || "none"} · ${infer} · ${age}`;
  const dot = $("visionDot");
  if(dot) dot.className = `dot ${p.fresh ? "ok" : p.error ? "danger" : "warn"}`;
}

function paintSafetyBadge(s = {}){
  const badge = $("safetyBadge");
  const text = $("safetyText");
  if(!badge || !text) return;
  const safety = s.safety || s.layers?.level0 || {};
  const edge = safety.edge || {};
  const veto = (s.skill_runner?.follow?.running && s.skill_runner?.follow?.veto) || safety.last_veto || "";
  let cls = "ok";
  let label = "Safe";
  if(edge.enabled === false){
    cls = "warn";
    label = "Safety off";
  }else if(veto || edge.danger){
    cls = "danger";
    label = veto || edge.reason || "Edge";
  }else if(!edge.ready){
    cls = "warn";
    label = edge.reason || "Calibrating";
  }
  badge.className = `status-pill ${cls}`;
  const dot = badge.querySelector(".dot");
  if(dot) dot.className = `dot ${cls}`;
  text.textContent = label;
}

function paintHeading(o = {}){
  // Heading from tracked scene points, relative to service start, wrapped to ±180°.
  let deg = ((Number(o.heading || 0) * 180 / Math.PI + 540) % 360) - 180;
  if(Math.abs(deg) < 0.05) deg = 0;  // avoid "-0.0"
  $("heading").textContent = `${deg >= 0 ? "+" : ""}${deg.toFixed(1)}° · ${o.heading_points ?? 0} pts`;
  $("headingDot").className = `dot ${o.heading_fresh ? "ok" : "warn"}`;
}

function paintPowerGauge(g = {}){
  const el = $("minPower");
  if(!el) return;
  const turn = g.min_turn ?? 35;
  const fwd = g.min_forward ?? turn;
  el.textContent = turn === fwd ? `${turn}%` : `T${turn}% / F${fwd}%`;
  const trim = Number(g.straight_trim || 0);
  $("balance").textContent = `${trim >= 0 ? "+" : ""}${trim.toFixed(1)}`;
  const btn = $("gaugeBtn");
  if(btn) btn.disabled = !!g.running;
}

function toggleDrawer(id){
  for(const [panelId, btnId] of [["drawer", "menuToggleBtn"]]){
    const el = $(panelId);
    const btn = $(btnId);
    if(!el) continue;
    const open = panelId === id ? el.classList.toggle("open") : (el.classList.remove("open"), false);
    if(btn) btn.classList.toggle("active", open);
  }
}

// ---- Test mode ----
// An overlay on the live camera. Each test in /api/procedures declares its
// options, live readouts and report fields, so a new test needs no code here.
const OUTCOME_CLASS = {passed: "ok", failed: "danger", vetoed: "danger", inconclusive: "warn", cancelled: "muted"};
const MARK_TEXT = {bump: "Bump saved", lost: "Lost moment saved"};
let selectedProcId = localStorage.getItem("procId") || "";
let procWasRunning = false;
let shownRun = null;
let lastProc = {};
let toastTimer = null;
let runHistory = [];

function latestRun(id){ return runHistory.find(r => r.id === id) || null }

function outcomeOf(r){ return r.outcome || (r.ok ? "passed" : r.error === "stopped" ? "cancelled" : "failed") }

function fmt(v, unit = ""){
  if(v == null || v === "") return null;
  if(typeof v === "boolean") return v ? "yes" : "no";
  if(typeof v === "number") return `${Number.isInteger(v) ? v : v.toFixed(Math.abs(v) < 1 ? 2 : 1)}${unit}`;
  return `${v}${unit}`;
}

function driftClass(deg){
  const a = Math.abs(Number(deg));
  return a <= 5 ? "ok" : a <= 10 ? "warn" : "danger";
}

function when(seconds){
  const d = new Date((seconds || 0) * 1000);
  const time = d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hour12: false});
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString([], {day: "numeric", month: "short"})} ${time}`;
}

function runTitle(run){
  // Older logs carry numbered titles with durations, e.g. "4. Follow Approach (6 s, Edge-Safe)".
  return (run.title || run.id).replace(/^\d+\.\s*/, "").replace(/\s*\(.*\)$/, "");
}

function procOptions(proc){
  const saved = JSON.parse(localStorage.getItem(`procOpts:${proc.id}`) || "{}");
  return Object.fromEntries((proc.options || []).map(o => [o.name, saved[o.name] ?? o.default]));
}

function selectedProc(){ return procedures.find(p => p.id === selectedProcId) || procedures[0] }

function el(tag, cls, text){
  const node = document.createElement(tag);
  if(cls) node.className = cls;
  if(text != null) node.textContent = text;
  return node;
}

function setTestMode(on){
  $("testMode").hidden = !on;
  document.body.classList.toggle("testing", on);
  localStorage.setItem("testMode", on ? "1" : "");
  if(on) loadProcedures();
  else $("tmRuns").hidden = true;
}

function renderTests(){
  const nav = $("tmTests");
  nav.innerHTML = "";
  for(const p of procedures){
    const b = el("button", "tm-test", p.title);
    b.setAttribute("aria-pressed", String(p.id === selectedProcId));
    b.disabled = procedureRunning && p.id !== selectedProcId;
    b.onclick = () => {
      selectedProcId = p.id;
      localStorage.setItem("procId", p.id);
      shownRun = latestRun(p.id);
      paintProcedure(lastProc);
    };
    nav.appendChild(b);
  }
}

function renderBrief(){
  const proc = selectedProc();
  if(!proc) return;
  $("tmSetup").textContent = proc.setup;
  const box = $("tmOptions");
  if(box.dataset.proc === proc.id) return;
  box.dataset.proc = proc.id;
  box.innerHTML = "";
  const values = procOptions(proc);
  // The target is shared with the skill bar; the rest are this test's own options.
  for(const o of [{name: "target", label: "Target"}, ...(proc.options || [])]){
    const field = el("label", "tm-opt");
    const input = el("input");
    if(o.name === "target"){
      Object.assign(input, {type: "text", value: currentTarget(), spellcheck: false, autocomplete: "off"});
      input.oninput = () => { $("skillTarget").value = input.value };
    }else{
      Object.assign(input, {type: "number", min: o.min, max: o.max, step: o.unit === "%" ? 1 : 0.5, value: values[o.name]});
      input.oninput = () => {
        const saved = procOptions(proc);
        saved[o.name] = Number(input.value);
        localStorage.setItem(`procOpts:${proc.id}`, JSON.stringify(saved));
      };
    }
    // Size each field to its text so the unit sits right after the number.
    const fit = () => { input.style.width = `${Math.max(1, String(input.value).length) + 0.4}ch` };
    input.addEventListener("input", fit);
    fit();
    const value = el("span", "tm-opt-value");
    value.append(input);
    if(o.unit) value.append(el("span", "tm-unit", o.unit));
    field.append(value, el("span", "tm-opt-label", o.label));
    box.appendChild(field);
  }
}

function readout(label, value, cls = ""){
  const item = el("div", "tm-readout");
  item.append(el("span", `tm-value ${cls}`, value ?? "–"), el("span", "tm-label", label));
  return item;
}

function paintReadouts(proc){
  const spec = selectedProc();
  const grid = $("tmReadoutGrid");
  const panel = $("tmReadouts");
  grid.innerHTML = "";
  $("tmNote").textContent = "";
  if(procedureRunning){
    const values = proc.live || {};
    $("tmReadoutsTitle").textContent = proc.step_label || "Running";
    $("tmCopy").hidden = true;
    for(const [k, label, unit = ""] of spec?.live || []){
      const v = values[k];
      const cls = k === "heading_deg" && v != null ? driftClass(v) : k === "veto" && v ? "danger" : "";
      grid.appendChild(readout(label, fmt(v, unit), cls));
    }
    panel.classList.add("show");
    return;
  }
  const run = shownRun && shownRun.id === spec?.id ? shownRun : null;
  if(!run || !run.results?.length){ panel.classList.remove("show"); return; }
  const outcome = run.stopped ? "cancelled" : outcomeOf(run.results[run.results.length - 1]);
  const title = $("tmReadoutsTitle");
  title.textContent = "";
  title.append(el("b", `tm-outcome ${OUTCOME_CLASS[outcome] || "muted"}`, outcome), ` at ${when(run.started_at)}`);
  $("tmCopy").hidden = false;
  for(const r of run.results){
    for(const [k, label, unit = ""] of spec.report || []){
      const v = fmt(r[k], unit);
      if(v != null) grid.appendChild(readout(label, v, k.endsWith("heading_deg") ? driftClass(r[k]) : ""));
    }
    const reason = r.veto || (r.error && r.error !== "stopped" ? r.error : "");
    if(reason) $("tmNote").textContent = reason;
  }
  panel.classList.add("show");
}

function renderRuns(runs = []){
  const list = $("tmRuns");
  list.innerHTML = "";
  if(!runs.length){ list.appendChild(el("li", "tm-empty", "No runs yet. Pick a test and press Run.")); return; }
  for(const run of runs){
    const li = el("li");
    const row = el("button", "tm-run-row");
    const outcome = run.stopped && !(run.results || []).length ? "cancelled"
      : outcomeOf((run.results || [])[run.results.length - 1] || {});
    row.append(el("span", "", runTitle(run)), el("span", "tm-dim", when(run.started_at)),
               el("span", `tm-outcome ${OUTCOME_CLASS[outcome] || "muted"}`, outcome));
    row.title = run.summary || "";
    row.onclick = () => {
      selectedProcId = run.id;
      shownRun = run;
      list.hidden = true;
      paintProcedure(lastProc);
    };
    li.appendChild(row);
    list.appendChild(li);
  }
}

function toggleRuns(){ $("tmRuns").hidden = !$("tmRuns").hidden }

function paintProcedure(proc = {}){
  lastProc = proc;
  procedureRunning = !!proc.running;
  if(procedureRunning && proc.id) selectedProcId = proc.id;
  $("testMode").classList.toggle("running", procedureRunning);
  const elapsed = procedureRunning && proc.started_at ? Date.now() / 1000 - proc.started_at : 0;
  const total = proc.options?.seconds;
  const share = !procedureRunning ? 0 : total ? Math.min(1, elapsed / total)
    : ((proc.step_index ?? 0) + 0.5) / (proc.step_total || 1);
  $("tmProgress").style.width = `${100 * share}%`;
  $("tmRunLabel").textContent = procedureRunning
    ? `Stop  ${elapsed.toFixed(1)}${total ? ` / ${total}` : ""} s`
    : `Run ${selectedProc()?.title || "test"}`;
  if(!procedureRunning && procWasRunning){
    shownRun = proc;  // the finished status carries the results
    loadProcedures();
  }
  procWasRunning = procedureRunning;
  if(!procedures.length) return;
  renderTests();
  renderBrief();
  for(const input of $("tmOptions").querySelectorAll("input")) input.disabled = procedureRunning;
  paintReadouts(proc);
}

async function copyProcResult(){
  if(!shownRun) return;
  const btn = $("tmCopy");
  try{
    await navigator.clipboard.writeText(JSON.stringify(shownRun, null, 2));
    btn.textContent = "Copied";
  }catch{
    btn.textContent = "Copy failed";
  }
  setTimeout(() => { btn.textContent = "Copy"; }, 1400);
}

async function loadProcedures(){
  const data = await fetch("/api/procedures").then(r => r.json()).catch(() => ({procedures: []}));
  procedures = data.procedures || [];
  runHistory = data.history || [];
  renderRuns(runHistory);
  if(!shownRun) shownRun = latestRun(selectedProc()?.id);
  paintProcedure(data.status || lastProc);
}

function toast(text, kind = ""){
  const t = $("tmToast");
  t.textContent = text;
  t.className = `tm-toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "tm-toast"; }, 2600);
}

async function markMoment(kind){
  // Saves the last ~15 s on the robot (trace, motor log, frames) for later review.
  const mark = document.querySelector(`.tm-mark.${kind}`);
  mark?.classList.remove("flash"); void mark?.offsetWidth; mark?.classList.add("flash");
  const out = await post("/api/mark", {kind}).catch(e => ({error: String(e)}));
  toast(out.ok ? `${MARK_TEXT[kind]} at ${new Date().toLocaleTimeString([], {hour12: false})}` : (out.error || "Mark not saved"),
        out.ok ? kind : "error");
}

async function toggleProcedure(){
  if(procedureRunning){
    debugLog("procedure:stop-request", {});
    await post("/skill/stop", {});
    refreshState();
    return;
  }
  const proc = selectedProc();
  if(!proc) return;
  const target = currentTarget();
  const options = procOptions(proc);
  shownRun = null;
  debugLog("procedure:start-request", {id: proc.id, target, options});
  const out = await post("/skill/procedure", {id: proc.id, target, options});
  if(out.error) showError(out.error);
  refreshState();
}

function paintSkillState(s){
  const claimed = s.skill_runner?.claimed || "";
  const lock = s.skill_runner?.lock_on || {};
  const find = s.skill_runner?.find || {};
  const follow = s.skill_runner?.follow || {};
  const proc = s.skill_runner?.procedure || {};
  paintProcedure(proc);
  const level2 = s.layers?.level2 || {};
  const autonomy = s.layers?.level3?.autonomy || {};
  const debugKey = JSON.stringify({
    lock: {running: !!lock.running, phase: lock.phase, target: lock.target, seen: lock.seen, offset: lock.offset, turn: lock.turn},
    find: {
      running: !!find.running,
      phase: find.phase,
      target: find.target,
      seen: find.seen,
      cycle: find.cycle,
      precheck_seen: find.precheck_seen,
      offset: find.offset,
      turn: find.turn,
      image_size: find.image_size,
      imgsz: find.imgsz,
    },
    follow: {
      running: !!follow.running,
      phase: follow.phase,
      veto: follow.veto,
      target: follow.target,
      seen: follow.seen,
      cycle: follow.cycle,
      offset: follow.offset,
      height: follow.height,
      linear: follow.linear,
      turn: follow.turn,
    },
    level2: {running: !!level2.running, skill: level2.skill, phase: level2.phase, target: level2.target},
    autonomy: {running: !!autonomy.running, phase: autonomy.phase, step: autonomy.step, action: autonomy.action},
  });
  if(debugKey !== lastSkillDebug){
    lastSkillDebug = debugKey;
    debugLog("skill:state", {lock, find, follow, level2, autonomy});
  }
  lockOn = !!lock.running || claimed === "lock-on";
  findRunning = !!find.running || claimed === "find";
  followRunning = !!follow.running || claimed === "follow";
  level2Running = !!level2.running;
  autonomyRunning = !!autonomy.running;

  const b = $("lockBtn");
  if(b){
    b.textContent = lockOn ? "Stop Lock" : "Lock";
    b.classList.toggle("on", lockOn);
    b.setAttribute("aria-pressed", String(lockOn));
  }

  const fb = $("findBtn");
  if(fb){
    fb.textContent = findRunning ? "Stop Find" : "Find";
    fb.classList.toggle("on", findRunning);
    fb.setAttribute("aria-pressed", String(findRunning));
  }

  const followBtn = $("followBtn");
  if(followBtn){
    followBtn.textContent = followRunning ? "Stop Follow" : "Follow";
    followBtn.classList.toggle("on", followRunning);
    followBtn.setAttribute("aria-pressed", String(followRunning));
  }

  const input = $("skillTarget");
  if(input){
    input.disabled = lockOn || findRunning || followRunning || procedureRunning || level2Running || autonomyRunning;
    if(lock.running && lock.target) input.value = lock.target;
    if(find.running && find.target) input.value = find.target;
    if(follow.running && follow.target) input.value = follow.target;
  }

  for(const id of ["gotoBtn", "pushBtn", "pushToBtn"]){
    const button = $(id);
    if(button) button.disabled = procedureRunning || level2Running || autonomyRunning;
  }
  const auto = $("autonomyBtn");
  if(auto){
    auto.textContent = autonomyRunning ? "Stop" : "Start";
    auto.classList.toggle("on", autonomyRunning);
  }
}

function safetyNotice(s){
  const follow = s.skill_runner?.follow || {};
  const safety = s.safety || s.layers?.level0 || {};
  const veto = (follow.running && follow.veto) || safety.last_veto || "";
  if(veto) return `safety veto: ${veto}`;
  const edge = safety.edge || {};
  if(edge.enabled && edge.danger) return `safety: ${edge.reason || "edge danger"}`;
  return "";
}

function applyState(s){
  if(!s.motion) return;

  $("left").textContent = s.motion.left + "%";
  $("right").textContent = s.motion.right + "%";

  const c = s.camera.settings;
  const p = s.perception || {};

  $("crop").value = c.crop;
  $("hflip").checked = !!c.hflip;
  $("vflip").checked = !!c.vflip;
  $("cropOut").textContent = c.crop + "%";

  paintVision(p);
  paintHeading(s.odometry || {});
  paintPowerGauge(s.power_gauge || {});
  paintSafetyBadge(s);

  const err = [s.camera.error, p.error, safetyNotice(s)].filter(Boolean).join("\n");
  $("err").textContent = err;
  $("err").classList.toggle("hide", !err);

  paintHud(s);
  paintSkillState(s);
  drawOverlay(s);
}

function applyDriveState(s){
  if(!s.motion) return;
  $("left").textContent = s.motion.left + "%";
  $("right").textContent = s.motion.right + "%";
  if(s.control) paintHud(s);
  const veto = safetyNotice(s);
  if(veto) showError(veto);
  if(s.stale) showError(`stale drive command; resyncing seq ${s.seq ?? ""}`);
}

function currentTarget(){
  return ($("skillTarget")?.value || "person").trim() || "person";
}

async function toggleLockTarget(){
  const target = currentTarget();
  const running = lockOn || findRunning || followRunning;
  const path = running ? "/skill/stop" : "/skill/lock-on";
  debugLog(running ? "lock:stop-request" : "lock:start-request", {target, running});
  const r = await post(path, {target});
  lockOn = !running && r.ok !== false;
  findRunning = false;
  followRunning = false;

  const b = $("lockBtn");
  if(b){
    b.textContent = lockOn ? "Stop Lock" : "Lock";
    b.classList.toggle("on", lockOn);
    b.setAttribute("aria-pressed", String(lockOn));
  }

  const input = $("skillTarget");
  if(input) input.disabled = lockOn || findRunning || followRunning;
  refreshState();
}

async function toggleFindTarget(){
  const running = lockOn || findRunning || followRunning;
  if(running){
    debugLog("find:stop-request", {lockOn, findRunning});
    const out = await post("/skill/stop", {});
    debugLog("find:stop-response", out);
    lockOn = false;
    findRunning = false;
    followRunning = false;
    refreshState();
    return;
  }

  const target = currentTarget();
  debugLog("find:start-request", {target});
  findRunning = true;
  const fb = $("findBtn");
  if(fb){
    fb.textContent = "Stop Find";
    fb.classList.add("on");
    fb.setAttribute("aria-pressed", "true");
  }
  const input = $("skillTarget");
  if(input) input.disabled = true;

  const r = await post("/skill/find", {target});
  debugLog("find:complete", {
    ok: r.ok,
    found: r.found,
    centered: r.centered,
    precheck_seen: r.precheck_seen ?? r.status?.precheck_seen,
    cycles: r.cycles,
    detection: r.detection,
    status: r.status,
  });
  findRunning = false;
  if(r.error) showError(r.error);
  refreshState();
}

async function toggleFollowTarget(){
  const running = lockOn || findRunning || followRunning;
  if(running){
    debugLog("follow:stop-request", {lockOn, findRunning, followRunning});
    const out = await post("/skill/stop", {});
    debugLog("follow:stop-response", out);
    lockOn = false;
    findRunning = false;
    followRunning = false;
    refreshState();
    return;
  }

  const target = currentTarget();
  debugLog("follow:start-request", {target});
  const r = await post("/skill/follow", {target});
  followRunning = r.ok !== false;
  if(r.error) showError(r.error);
  refreshState();
}

async function runObjectSkill(name){
  const target = currentTarget();
  debugLog(`${name}:start-request`, {target});
  level2Running = true;
  const out = await post(`/skill/${name}`, {target});
  level2Running = false;
  debugLog(`${name}:complete`, out);
  showError(out.error || "");
  refreshState();
}

async function runPowerGauge(){
  const btn = $("gaugeBtn");
  if(btn) btn.disabled = true;
  debugLog("power-gauge:start-request", {});
  const out = await post("/skill/power-gauge", {});
  debugLog("power-gauge:complete", out);
  if(btn) btn.disabled = false;
  showError(out.error || "");
  refreshState();
}

async function pushTargetTo(){
  const source = currentTarget();
  const destination = ($("pushDestination")?.value || "").trim();
  level2Running = true;
  const out = await post("/skill/push-to", {source, destination});
  level2Running = false;
  debugLog("push-to:complete", out);
  showError(out.error || "");
  refreshState();
}

async function toggleAutonomy(){
  const path = autonomyRunning ? "/autonomy/stop" : "/autonomy/start";
  const goal = ($("autonomyGoal")?.value || "").trim();
  const out = await post(path, {goal, routine: $("autonomyRoutine").value});
  autonomyRunning = !autonomyRunning && out.ok !== false;
  debugLog("autonomy:toggle", {path, response: out});
  showError(out.error || "");
  refreshState();
}

let driveInFlight = false;
let driveDirty = false;
let driveAbort = null;
let lastDriveAt = 0;

function showError(msg){
  $("err").textContent = msg || "";
  $("err").classList.toggle("hide", !msg);
  if(msg) debugLog("ui:error", {message: msg});
}

let stateFailed = false;

async function refreshState(){
  try{
    const response = await fetch("/api/state");
    if(!response.ok) throw new Error(`state HTTP ${response.status}`);
    applyState(await response.json());
    if(stateFailed) debugLog("state:restored", {});
    stateFailed = false;
  }catch(error){
    if(!stateFailed) debugLog("state:unavailable", {error: error.message || String(error)});
    stateFailed = true;
  }
}

async function sendDrive(force = false){
  paintKeys();

  if(!driveSession) return;
  const session = driveSession;
  if(driveInFlight){
    driveDirty = true;
    if(force && driveAbort) driveAbort.abort();
    else return;
  }

  const wait = Math.max(0, CONTROL_MS - (performance.now() - lastDriveAt));
  if(wait && !force) await new Promise(r => setTimeout(r, wait));

  if(session !== driveSession) return;
  driveInFlight = true;
  driveDirty = false;
  driveAbort = new AbortController();
  lastDriveAt = performance.now();

  try{
    const out = await post("/drive", drivePayload(), driveAbort.signal);
    if(session !== driveSession) return;
    if(out.error && !out.stale){
      driveSession = null;
      down.clear();
      paintKeys();
    }
    applyDriveState(out);
    if(out.error) showError(out.error);
  }catch(e){
    if(e.name !== "AbortError"){
      showError(e.message || String(e));
      driveDirty = true;
    }
  }finally{
    driveInFlight = false;
    driveAbort = null;
    if(driveDirty) sendDrive();
  }
}

async function stopNow(){
  ++driveAttempt;
  driveSession = null;
  down.clear();
  paintKeys();
  debugLog("stop:request", {});
  const skill = await post("/skill/stop", {});
  const motion = await post("/motion/stop", {});
  debugLog("stop:response", {skill, motion});
}

async function settings(){
  const data = {
    crop: +$("crop").value,
    hflip: $("hflip").checked,
    vflip: $("vflip").checked,
  };
  $("cropOut").textContent = data.crop + "%";
  applyState(await post("/camera/settings", data));
}

async function loadEmotes(){
  const sel = $("emoteSelect");
  if(!sel) return;

  const data = await fetch("/api/emotes").then(r => r.json()).catch(() => ({
    emotes: ["nod", "shake", "wiggle", "backoff"],
  }));

  sel.innerHTML = "";
  const first = document.createElement("option");
  first.value = "";
  first.textContent = "Emote…";
  sel.appendChild(first);

  for(const name of data.emotes || []){
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  }
}

async function runEmote(name){
  if(!name) return;

  down.clear();
  paintKeys();

  debugLog("emote:start-request", {name});
  await post("/skill/stop", {});
  const out = await post("/skill/emote", {name});
  debugLog("emote:response", out);
  showError(out.error || "");

  refreshState();
}

function isTyping(e){
  return ["INPUT", "TEXTAREA", "SELECT"].includes(e.target?.tagName);
}

window.addEventListener("keydown", e => {
  if(isTyping(e)) return;
  // Test mode: B and L mark moments, Esc leaves; T opens it from anywhere.
  const testing = !$("testMode").hidden;
  if(!e.repeat && !e.metaKey && !e.ctrlKey){
    if(testing && e.code === "KeyB"){ e.preventDefault(); markMoment("bump"); return; }
    if(testing && e.code === "KeyL"){ e.preventDefault(); markMoment("lost"); return; }
    if(testing && e.key === "Escape"){
      e.preventDefault();
      if(!$("tmRuns").hidden) $("tmRuns").hidden = true; else setTestMode(false);
      return;
    }
    if(!testing && e.code === "KeyT"){ e.preventDefault(); setTestMode(true); return; }
  }
  const k = e.code?.slice(3).toLowerCase();
  if(valid.includes(k)){
    e.preventDefault();
    if(!down.has(k) && !e.repeat){
      const first = down.size === 0;
      down.add(k);
      if(first) armDrive(); else sendDrive();
    }
  }
});

window.addEventListener("keyup", e => {
  if(isTyping(e)) return;
  const k = e.code?.slice(3).toLowerCase();
  if(valid.includes(k)){
    e.preventDefault();
    down.delete(k);
    sendDrive();
  }
});

window.addEventListener("blur", stopNow);
power.addEventListener("input", sendDrive);

for(const id of ["crop", "hflip", "vflip"]){
  $(id).addEventListener("input", settings);
}

$("showDetections").addEventListener("input", () =>
  refreshState()
);

$("skillTarget").addEventListener("keydown", e => {
  if(e.key === "Enter"){
    e.preventDefault();
    if(!lockOn) toggleLockTarget();
  }
});

$("skillTarget").addEventListener("focus", () => {
  $("mode").textContent = "typing";
  showError("typing target; WASD disabled");
});

$("skillTarget").addEventListener("blur", () => showError(""));

$("emoteSelect").addEventListener("change", e => {
  const name = e.target.value;
  e.target.value = "";
  runEmote(name);
});


setInterval(() => { if(down.size) sendDrive() }, CONTROL_MS);
setInterval(refreshState, 350);

refreshState();
loadEmotes();
loadProcedures();
if(localStorage.getItem("testMode")) setTestMode(true);
document.querySelector("main").focus();
paintKeys();
