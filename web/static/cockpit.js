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
let showBoxes = localStorage.getItem("boxes") !== "0";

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

// Where the frame sits on screen at 1x (the stream is object-fit: contain).
function contentRect(){
  const [fw, fh] = frameSize(lastState);
  const k = Math.min(innerWidth / fw, innerHeight / fh);
  const dw = fw * k, dh = fh * k;
  return {ox: (innerWidth - dw) / 2, oy: (innerHeight - dh) / 2, dw, dh};
}

function drawBox(d, style, label){
  const {ox, oy, dw, dh} = contentRect();
  const [x1, y1, x2, y2] = d.box;
  const x = ox + (x1 - view.x) / view.w * dw, y = oy + (y1 - view.y) / view.w * dh;
  const w = (x2 - x1) / view.w * dw, h = (y2 - y1) / view.w * dh;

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

  if(!showBoxes) return;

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
  const safety = s.safety || s.layers?.level0 || {};
  const edge = safety.edge || {};
  const veto = (s.skill_runner?.follow?.running && s.skill_runner?.follow?.veto) || safety.last_veto || "";
  let cls = "ok";
  let label = "Safe";
  if(s.camera?.state === "zoom"){
    label = "HD view";  // perception waits for the live view; moving brings it back
  }else if(edge.enabled === false){
    cls = "warn";
    label = "Safety off";
  }else if(veto || edge.danger){
    cls = "danger";
    label = veto || edge.reason || "Edge";
  }else if(!edge.ready){
    cls = "warn";
    label = edge.reason || "Calibrating";
  }
  $("island").dataset.safety = cls;
  $("safetyDot").className = `dot ${cls}`;
  $("safetyText").textContent = label[0].toUpperCase() + label.slice(1);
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
}

function toggleSheet(open){
  $("sheet").hidden = !open;
}

function toggleIsland(){
  const open = $("island").getAttribute("aria-expanded") !== "true";
  $("island").setAttribute("aria-expanded", String(open));
  localStorage.setItem("island", open ? "1" : "");
}

function toggleFullscreen(){
  if(document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen?.();
}

function toggleBoxes(){
  showBoxes = !showBoxes;
  localStorage.setItem("boxes", showBoxes ? "1" : "0");
  $("boxesBtn").setAttribute("aria-pressed", String(showBoxes));
  drawOverlay(lastState);
}

// ---- Modes and the shutter ----
// As on a phone camera, the carousel picks what the shutter does. While
// anything runs, the shutter stops it.
const MODES = [
  {id: "photo", label: "Photo"},
  {id: "video", label: "Video"},
  {id: "lock", label: "Lock", verb: "Lock on", busy: "Locked on"},
  {id: "find", label: "Find", verb: "Find", busy: "Finding"},
  {id: "follow", label: "Follow", verb: "Follow", busy: "Following"},
  {id: "go", label: "Go", verb: "Go to", busy: "Going to"},
  {id: "push", label: "Push", verb: "Push", busy: "Pushing"},
  {id: "test", label: "Test"},
];
let mode = MODES.some(m => m.id === localStorage.getItem("mode")) ? localStorage.getItem("mode") : "follow";
let shutterBusy = false;

function setMode(id){
  mode = id;
  localStorage.setItem("mode", id);
  document.body.dataset.mode = id;
  if(id === "test") loadProcedures();
  else $("tmRuns").hidden = true;
  for(const b of $("modes").querySelectorAll(".mode")) b.setAttribute("aria-selected", String(b.dataset.mode === id));
  placeModeIndicator();
  paintShutter();
}

// Slide the highlight under the chosen mode.
function placeModeIndicator(){
  const chosen = $("modes").querySelector(`[data-mode="${mode}"]`);
  if(!chosen) return;
  $("modeInd").style.width = `${chosen.offsetWidth}px`;
  $("modeInd").style.transform = `translateX(${chosen.offsetLeft}px)`;
  chosen.scrollIntoView({block: "nearest", inline: "nearest"});
}

function renderModes(){
  for(const m of MODES){
    const b = el("button", "mode", m.label);
    b.dataset.mode = m.id;
    b.onclick = () => setMode(m.id);
    $("modes").appendChild(b);
  }
}

function anyRunning(){
  return lockOn || findRunning || followRunning || procedureRunning || level2Running || autonomyRunning;
}

// The running skill's mode, so its prompt reads "Following person".
function runningMode(){
  if(lockOn) return "lock";
  if(findRunning) return "find";
  if(followRunning) return "follow";
  if(level2Running){
    const skill = lastState.layers?.level2?.skill || "";
    return skill.startsWith("push") ? "push" : "go";
  }
  return "";
}

function paintShutter(){
  const running = anyRunning();
  const m = MODES.find(x => x.id === mode);
  const shutter = $("shutter");
  let kind = "go", label, verb = m.verb || "", short = m.label;
  if(mode === "photo") verb = "Full-resolution photo";
  if(mode === "video") verb = recorder ? "Recording what the screen shows" : "Records what the screen shows";
  if(mode === "test"){
    const proc = lastProc, total = proc.options?.seconds;
    const elapsed = procedureRunning && proc.started_at ? Date.now() / 1000 - proc.started_at : 0;
    verb = procedureRunning ? `${proc.step_label || "Running"}, ${elapsed.toFixed(1)}${total ? ` of ${total}` : ""} s`
      : `Run ${selectedProc()?.title || "test"}`;
  }
  if(running){
    kind = "stop";
    label = short = "Stop";
    const busy = MODES.find(x => x.id === runningMode());
    if(busy && mode === busy.id) verb = busy.busy;
    else if(autonomyRunning && mode !== "test") verb = "Autonomy running";
  }else if(mode === "photo"){
    kind = "photo";
    label = short = "Take photo";
  }else if(mode === "video"){
    kind = recorder ? "stop" : "record";
    label = recorder ? "Stop recording" : "Start recording";
    short = recorder ? "Stop" : "Record";
  }else if(mode === "test"){
    kind = "record";
    label = verb;
    short = "Run test";
  }else{
    label = `${verb} ${currentTarget()}`;
  }
  shutter.dataset.kind = kind;
  shutter.classList.toggle("busy", shutterBusy);
  shutter.setAttribute("aria-label", label);
  shutter.title = label;
  $("actLabel").textContent = short;
  $("verb").textContent = verb;
  for(const id of ["skillTarget", "pushDestination"]) $(id).disabled = running;
  fitWord($("skillTarget"));
  fitWord($("pushDestination"));
}

function fitWord(input){
  input.style.width = `${Math.max(3, (input.value || input.placeholder).length) + 2}ch`;
}

async function pressShutter(){
  if(shutterBusy) return;
  if(anyRunning()){
    debugLog("shutter:stop", {mode});
    await post("/skill/stop", {});
    return refreshState();
  }
  if(mode === "photo") return takePhoto();
  if(mode === "video") return toggleRecording();
  if(mode === "test") return toggleProcedure();
  const target = currentTarget();
  if(mode === "lock" || mode === "follow"){
    const out = await post(mode === "lock" ? "/skill/lock-on" : "/skill/follow", {target});
    if(out.error) showError(out.error);
    return refreshState();
  }
  // Find, go and push answer only when done; show them running meanwhile.
  const destination = $("pushDestination").value.trim();
  if(mode === "find") findRunning = true; else level2Running = true;
  paintShutter();
  const out = mode === "find" ? await post("/skill/find", {target})
    : mode === "push" && destination ? await post("/skill/push-to", {source: target, destination})
    : await post(mode === "go" ? "/skill/go-to" : "/skill/push", {target});
  findRunning = level2Running = false;
  if(out.error) showError(out.error);
  refreshState();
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

function renderTests(){
  const nav = $("tmTests");
  nav.innerHTML = "";
  for(const p of procedures){
    const b = el("button", "tm-test", p.title);
    const chosen = p.id === selectedProc()?.id;
    b.setAttribute("aria-pressed", String(chosen));
    b.disabled = procedureRunning && !chosen;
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
  document.body.classList.toggle("running", procedureRunning);
  const elapsed = procedureRunning && proc.started_at ? Date.now() / 1000 - proc.started_at : 0;
  const total = proc.options?.seconds;
  const share = !procedureRunning ? 0 : total ? Math.min(1, elapsed / total)
    : ((proc.step_index ?? 0) + 0.5) / (proc.step_total || 1);
  $("tmProgress").style.width = `${100 * share}%`;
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
  paintShutter();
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
  t.className = `notice toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "notice toast"; }, 2600);
}

async function markMoment(kind){
  // Saves the last ~15 s on the robot (trace, motor log, frames) for later review.
  const mark = document.querySelector(`.mark.${kind}`);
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

  const input = $("skillTarget");
  if(lock.running && lock.target) input.value = lock.target;
  if(find.running && find.target) input.value = find.target;
  if(follow.running && follow.target) input.value = follow.target;
  $("gaugeBtn").disabled = anyRunning() || !!s.power_gauge?.running;
  $("autonomyBtn").textContent = autonomyRunning ? "Stop autonomy" : "Start autonomy";
  $("autonomyBtn").classList.toggle("on", autonomyRunning);
  paintShutter();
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

  $("wheels").textContent = `${s.motion.left} / ${s.motion.right}`;

  const c = s.camera.settings;
  const p = s.perception || {};

  $("hflip").checked = !!c.hflip;
  $("vflip").checked = !!c.vflip;
  paintCamera(s);

  paintVision(p);
  paintHeading(s.odometry || {});
  paintPowerGauge(s.power_gauge || {});
  paintSafetyBadge(s);

  const note = performance.now() < cameraNoteUntil && cameraNote;
  // While zoomed, perception has no live frames by design; don't flag it.
  const live = s.camera.state !== "zoom";
  const err = [note, s.camera.error, live && p.error, live && safetyNotice(s)].filter(Boolean).join("\n");
  $("err").textContent = err;
  $("err").classList.toggle("hide", !err);

  paintHud(s);
  paintSkillState(s);
  drawOverlay(s);
}

function applyDriveState(s){
  if(!s.motion) return;
  $("wheels").textContent = `${s.motion.left} / ${s.motion.right}`;
  if(s.control) paintHud(s);
  const veto = safetyNotice(s);
  if(veto) showError(veto);
  if(s.stale) showError(`stale drive command; resyncing seq ${s.seq ?? ""}`);
}

function currentTarget(){
  return ($("skillTarget")?.value || "person").trim() || "person";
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
    hflip: $("hflip").checked,
    vflip: $("vflip").checked,
  };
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

// ---- Zoom, photos and video ------------------------------------------------
// The operator zooms with the wheel (or a pinch) and drags to look around.
// Regions are fractions of the full frame, 4:3 like it, so height = w. At
// first the browser enlarges the live stream; once the robot has sat still
// for STILL_MS the robot streams a region around the view from the
// full-resolution sensor ("HD"), and drops back to the live view as soon as
// it moves. Moving the view is always instant: both layers move by CSS, the
// HD region overscans the view so small pans need no new region, and the
// last live frame (the backdrop) fills in wherever HD does not reach.
const FULL_VIEW = {x: 0, y: 0, w: 1};
const ZOOM_MIN = 1 / 8;
const STILL_MS = 300;
const OVERSCAN = 1.5;  // HD region width over view width
const MAX_SPARE = 2.2; // past this, the HD region is too wide to add detail
let view = FULL_VIEW;   // region the operator wants
let shownView = null;   // region the stream's frames show; null = full frame
let viewBusy = false;
let viewTimer = 0;
let cameraNote = "", cameraNoteUntil = 0;
let recorder = null;

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

function noteCamera(msg){
  cameraNote = msg || "";
  cameraNoteUntil = performance.now() + 4000;
  showError(cameraNote);
}

function sameView(a, b){
  if(!a || !b) return !a && !b;
  return ["x", "y", "w"].every(k => Math.abs(a[k] - b[k]) < 0.002);
}

function robotStill(s = lastState){
  return !down.size && (s.control?.mode || "idle") === "idle" && !s.motion?.left && !s.motion?.right;
}

function covers(r, v){
  return r && r.x <= v.x + 1e-3 && r.y <= v.y + 1e-3 && r.x + r.w >= v.x + v.w - 1e-3
    && r.y + r.w >= v.y + v.w - 1e-3 && r.w <= v.w * MAX_SPARE;
}

// Whether the stream should change: HD that covers the view while zoomed
// and still, the live view otherwise.
function needsSync(s){
  return view.w < 1 && robotStill(s) ? !covers(shownView, view) : !!shownView;
}

function hdRegion(){
  const w = Math.min(1, view.w * OVERSCAN);
  const cx = view.x + view.w / 2, cy = view.y + view.w / 2;
  return {x: clamp(cx - w / 2, 0, 1 - w), y: clamp(cy - w / 2, 0, 1 - w), w};
}

function setView(v){
  const w = clamp(v.w, ZOOM_MIN, 1);
  view = w > 0.95 ? FULL_VIEW : {x: clamp(v.x, 0, 1 - w), y: clamp(v.y, 0, 1 - w), w};
  paintZoom();
  clearTimeout(viewTimer);
  viewTimer = setTimeout(syncView, STILL_MS);
}

async function syncView(){
  viewTimer = 0;
  if(viewBusy || !needsSync(lastState)) return;
  const want = view.w < 1 && robotStill() ? hdRegion() : null;
  viewBusy = true;
  try{
    // Replies once the stream shows the new region, so the zoom switches with it.
    const out = await post("/camera/view", want || {});
    if(out.camera){ if(!videoDecoding) setShown(out.camera.view); }
    else noteCamera(out.error);
  }finally{
    viewBusy = false;
  }
}

function setShown(v){
  const shown = v && {x: v[0], y: v[1], w: v[2]};
  if(sameView(shown, shownView)) return;
  shownView = shown;
  paintZoom();
}

// Scale and shift the stream so `view` fills the frame's place on screen,
// whether its frames show the full frame or a zoomed region.
function paintZoom(){
  const s = shownView || FULL_VIEW;
  const {ox, oy, dw, dh} = contentRect();
  const tx = (view.x - s.x) / s.w * dw, ty = (view.y - s.y) / s.w * dh;
  const img = $("stream"), back = $("backdrop");
  img.style.transformOrigin = back.style.transformOrigin = `${ox}px ${oy}px`;
  img.style.transform = `scale(${s.w / view.w}) translate(${-tx}px, ${-ty}px)`;
  back.style.transform = `scale(${1 / view.w}) translate(${-view.x * dw}px, ${-view.y * dh}px)`;
  img.classList.toggle("zoomed", view.w < 1);
  const z = 1 / view.w;
  $("zoomPill").textContent = `${z < 1.05 ? "1" : z.toFixed(1)}×${shownView ? " HD" : ""}`;
  $("zoomPill").classList.toggle("on", view.w < 1);
  drawOverlay(lastState);
}

// The pill toggles between the full view and 2x on the middle.
function toggleZoom(){
  setView(view.w < 1 ? FULL_VIEW : {x: 0.25, y: 0.25, w: 0.5});
}

function paintCamera(s){
  const cam = s.camera;
  if(!viewBusy && !videoDecoding) setShown(cam.view);
  if(!viewTimer && !viewBusy && needsSync(s)) viewTimer = setTimeout(syncView, STILL_MS);
}

// Copy live frames into the backdrop so it holds the latest full view.
// A page opened mid-zoom has none yet: the robot keeps its last live frame.
function paintBackdrop(img){
  const back = $("backdrop");
  if(back.width !== img.width){ back.width = img.width; back.height = img.height; }
  back.getContext("2d").drawImage(img, 0, 0);
}
setInterval(() => {
  const img = $("stream");
  if(!shownView && img.width) paintBackdrop(img);
  else if(shownView && !$("backdrop").width){
    const still = new Image();
    still.onload = () => paintBackdrop(still);
    still.src = `/frame/latest.jpg?t=${Date.now()}`;
  }
}, 200);

function download(url, name = ""){
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
}

let lastMedia = null;  // {url, name} of the last photo or video, for the thumbnail

function showMedia(url, name, preview){
  lastMedia = {url, name};
  $("thumbImg").src = preview;
  $("thumb").disabled = false;
}

function openLastMedia(){
  if(lastMedia) download(lastMedia.url, lastMedia.name);
}

async function takePhoto(){
  shutterBusy = true;
  paintShutter();
  const out = await post("/camera/photo", {}).catch(e => ({error: String(e)}));
  shutterBusy = false;
  paintShutter();
  if(!out.url) return noteCamera(out.error);
  download(out.url);
  showMedia(out.url, "", out.url);
}

// Video is recorded here, from the frames the cockpit already receives, so
// the camera stays free and the robot may drive: HD while it sits zoomed and
// still, the live stream while it moves. It records what the screen shows.
const REC_SIZE = [1296, 972];  // the largest zoomed frame the robot sends
const REC_FPS = 30;

function recordFrame(){
  if(!recorder) return;
  const {canvas, ctx2d, started} = recorder;
  const img = $("stream"), s = shownView || FULL_VIEW;
  const nw = img.width, nh = img.height;
  if(nw){
    // The part of the current frame that `view` covers.
    ctx2d.fillRect(0, 0, canvas.width, canvas.height);
    ctx2d.drawImage(img, (view.x - s.x) / s.w * nw, (view.y - s.y) / s.w * nh,
                    view.w / s.w * nw, view.w / s.w * nh, 0, 0, canvas.width, canvas.height);
  }
  const sec = Math.floor((performance.now() - started) / 1000);
  $("recTime").textContent = `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;
}

function toggleRecording(){
  if(recorder){
    recorder.media.stop();
    clearInterval(recorder.timer);
    recorder.preview = recorder.canvas.toDataURL("image/jpeg", 0.6);
    recorder = null;
    $("recTimer").hidden = true;
    paintShutter();
    return;
  }
  const canvas = Object.assign(document.createElement("canvas"), {width: REC_SIZE[0], height: REC_SIZE[1]});
  const type = ["video/mp4;codecs=avc1", "video/webm;codecs=vp9", "video/webm"].find(t => MediaRecorder.isTypeSupported(t));
  const media = new MediaRecorder(canvas.captureStream(REC_FPS), {mimeType: type, videoBitsPerSecond: 8e6});
  const chunks = [];
  const name = `mischief-${new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-")}.${type.startsWith("video/mp4") ? "mp4" : "webm"}`;
  media.ondataavailable = e => chunks.push(e.data);
  const ctx2d = canvas.getContext("2d");
  const rec = recorder = {media, canvas, ctx2d, started: performance.now()};
  media.onstop = () => {
    // Kept for the thumbnail, so the video can be fetched again.
    const url = URL.createObjectURL(new Blob(chunks, {type}));
    download(url, name);
    showMedia(url, name, rec.preview);
  };
  // A timer, not requestAnimationFrame, so a hidden tab keeps recording (at
  // whatever rate the browser allows).
  recorder.timer = setInterval(recordFrame, 1000 / REC_FPS);
  media.start(1000);
  $("recTime").textContent = "0:00";
  $("recTimer").hidden = false;
  paintShutter();
}

{
  const img = $("stream");
  img.addEventListener("wheel", e => {
    e.preventDefault();
    const {ox, oy, dw, dh} = contentRect();
    const fx = (e.clientX - ox) / dw, fy = (e.clientY - oy) / dh;
    // Pinches arrive as ctrl+wheel with small deltas.
    const w = clamp(view.w * Math.exp(e.deltaY * (e.ctrlKey ? 0.01 : 0.0015)), ZOOM_MIN, 1);
    // Keep the frame point under the cursor in place.
    setView({x: view.x + fx * (view.w - w), y: view.y + fy * (view.w - w), w});
  }, {passive: false});

  let drag = null;
  img.addEventListener("pointerdown", e => {
    if(view.w >= 1 || e.button !== 0) return;
    drag = {x: e.clientX, y: e.clientY, from: view};
    img.setPointerCapture(e.pointerId);
  });
  img.addEventListener("pointermove", e => {
    if(!drag) return;
    const {dw, dh} = contentRect(), f = drag.from;
    setView({x: f.x - (e.clientX - drag.x) / dw * f.w, y: f.y - (e.clientY - drag.y) / dh * f.w, w: f.w});
  });
  for(const type of ["pointerup", "pointercancel"]) img.addEventListener(type, () => { drag = null; });
  img.addEventListener("dblclick", () => setView(FULL_VIEW));
  window.addEventListener("resize", () => { paintZoom(); placeModeIndicator(); });
}

function isTyping(e){
  return ["INPUT", "TEXTAREA", "SELECT"].includes(e.target?.tagName);
}

window.addEventListener("keydown", e => {
  if(isTyping(e)) return;
  // B and L mark moments in test mode; T opens it; arrows change mode;
  // Esc closes what is open, else stops everything.
  const testing = mode === "test";
  if(!e.repeat && !e.metaKey && !e.ctrlKey){
    if(testing && e.code === "KeyB"){ e.preventDefault(); markMoment("bump"); return; }
    if(testing && e.code === "KeyL"){ e.preventDefault(); markMoment("lost"); return; }
    if(e.code === "KeyT"){ e.preventDefault(); setMode("test"); return; }
    if(e.key === "ArrowLeft" || e.key === "ArrowRight"){
      e.preventDefault();
      const i = MODES.findIndex(m => m.id === mode) + (e.key === "ArrowLeft" ? -1 : 1);
      if(MODES[i]) setMode(MODES[i].id);
      return;
    }
    if(e.key === "Escape"){
      e.preventDefault();
      if(!$("sheet").hidden) toggleSheet(false);
      else if(!$("tmRuns").hidden) $("tmRuns").hidden = true;
      else stopNow();
      return;
    }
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

for(const id of ["hflip", "vflip"]){
  $(id).addEventListener("input", settings);
}

const paintPower = () => power.style.setProperty("--pct", `${power.value}%`);
power.addEventListener("input", paintPower);

for(const id of ["skillTarget", "pushDestination"]){
  $(id).addEventListener("keydown", e => {
    if(e.key === "Enter"){ e.preventDefault(); e.target.blur(); pressShutter(); }
  });
  $(id).addEventListener("input", e => { fitWord(e.target); paintShutter(); });
}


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
renderModes();
setMode(mode);
$("boxesBtn").setAttribute("aria-pressed", String(showBoxes));
$("island").setAttribute("aria-expanded", String(!!localStorage.getItem("island")));
paintPower();
paintKeys();

// Cockpit video. The robot sends H.264 (/stream.h264), which the browser
// decodes in hardware with WebCodecs; each frame carries the zoom region it
// shows, so the zoom switches on the exact frame. Without WebCodecs (a page
// served over plain http from another host) the live MJPEG stream stands in.
let videoDecoding = false;
const VIDEO_HEADER = 17;  // u32 length, u8 keyframe, f32 x, y, w (see web_interface.py)

function drawFrame(src, w, h){
  const c = $("stream");
  if(c.width !== w || c.height !== h){ c.width = w; c.height = h; }
  c.getContext("2d").drawImage(src, 0, 0);
}

// "avc1.PPCCLL" from the stream's SPS (the NAL unit with type 7).
function avcCodec(bytes){
  for(let i = 0; i + 7 < bytes.length; i++){
    if(bytes[i] === 0 && bytes[i + 1] === 0 && bytes[i + 2] === 1 && (bytes[i + 3] & 0x1f) === 7){
      const hex = b => b.toString(16).padStart(2, "0");
      return `avc1.${hex(bytes[i + 4])}${hex(bytes[i + 5])}${hex(bytes[i + 6])}`;
    }
  }
  return null;
}

async function playVideo(){
  const views = new Map();  // frame number -> zoom region, until the frame is decoded
  let codec = null, n = 0;
  const decoder = new VideoDecoder({
    output: frame => {
      drawFrame(frame, frame.displayWidth, frame.displayHeight);
      setShown(views.get(frame.timestamp));
      views.delete(frame.timestamp);
      frame.close();
    },
    error: e => console.warn("video", e),
  });
  const res = await fetch("/stream.h264", {cache: "no-store"});
  const reader = res.body.getReader();
  let buf = new Uint8Array(0);
  videoDecoding = true;
  try{
    for(;;){
      const {value, done} = await reader.read();
      if(done) break;
      const joined = new Uint8Array(buf.length + value.length);
      joined.set(buf); joined.set(value, buf.length); buf = joined;
      while(buf.length >= VIDEO_HEADER){
        const dv = new DataView(buf.buffer, buf.byteOffset);
        const len = dv.getUint32(0), key = dv.getUint8(4) === 1;
        if(buf.length < VIDEO_HEADER + len) break;
        const x = dv.getFloat32(5), y = dv.getFloat32(9), w = dv.getFloat32(13);
        const data = buf.slice(VIDEO_HEADER, VIDEO_HEADER + len);
        buf = buf.subarray(VIDEO_HEADER + len);
        if(key){
          const c = avcCodec(data);
          if(c && c !== codec){ codec = c; decoder.configure({codec, optimizeForLatency: true}); }
        }
        if(!codec) continue;
        // A backed-up decoder only adds lag: drop frames until the next keyframe.
        if(decoder.decodeQueueSize > 3 && !key) continue;
        n += 1;
        views.set(n, w > 0 ? [x, y, w] : null);
        decoder.decode(new EncodedVideoChunk({type: key ? "key" : "delta", timestamp: n, data}));
      }
    }
  }finally{
    videoDecoding = false;
    if(decoder.state !== "closed") decoder.close();
  }
}

function playMjpeg(){
  const img = new Image();
  // A multipart image never reports `complete`; it has a size once a frame arrives.
  setInterval(() => { if(img.naturalWidth) drawFrame(img, img.naturalWidth, img.naturalHeight); }, 33);
  img.src = "/stream.mjpg";
}

if(window.VideoDecoder){
  (async function keepPlaying(){
    try{ await playVideo(); }catch(e){ console.warn("video", e); }
    setTimeout(keepPlaying, 1000);
  })();
}else{
  playMjpeg();
}
