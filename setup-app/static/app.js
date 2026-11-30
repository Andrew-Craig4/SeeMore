"use strict";

const byId = (id) => document.getElementById(id);
const lensName = (camera) => camera === "tele" ? "Telephoto" : "Wide";
const numberText = new Intl.NumberFormat(undefined, {maximumFractionDigits: 2});
const clock = new Intl.DateTimeFormat(undefined, {hour: "numeric", minute: "2-digit", second: "2-digit"});
const directions = {
  up: {pan: 0, tilt: 1, label: "Tilt up"},
  right: {pan: 1, tilt: 0, label: "Pan right"},
  down: {pan: 0, tilt: -1, label: "Tilt down"},
  left: {pan: -1, tilt: 0, label: "Pan left"}
};

let state = null;
let serverReachable = true;
let step = 5;
let frame = null;
let pendingFrame = null;
let motion = null;
let requestedJog = null;
let requestedLens = null;
let requestedStop = false;
let requestedLive = null;
let requestedEncryption = null;
let pollTimer;
let pollActive = false;
let pollAgain = false;
let pollRevision = 0;
let noticeTimer;
let lastMotionSerial = null;
let selection = null;
let scaleContext = null;
let targetRequest = false;

function visible(id, show) {
  byId(id).hidden = !show;
}
function write(id, value) {
  const element = byId(id);
  if (element.textContent !== value) element.textContent = value;
}
function requestError(json, response) {
  const error = new Error(json.error || json.detail || json.message || `Request failed (${response.status}).`);
  error.status = response.status;
  return error;
}
async function command(route, data) {
  const response = await fetch("/api/" + route, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data)
  });
  let result = {};
  try { result = await response.json(); } catch { /* A successful empty response also acknowledges a command. */ }
  if (!response.ok) throw requestError(result, response);
  pollRevision++;
  return result;
}
function notice(message) {
  write("notice", message);
  visible("notice", true);
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => visible("notice", false), 7000);
}
function schedulePoll(delay = 0) {
  clearTimeout(pollTimer);
  if (document.hidden) return;
  if (pollActive) { pollAgain = true; return; }
  pollTimer = setTimeout(poll, delay);
}
async function poll() {
  if (pollActive || document.hidden) return;
  pollActive = true;
  const revision = pollRevision;
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch("/api/state", {cache: "no-store", signal: controller.signal});
    if (!response.ok) throw new Error("State unavailable");
    const next = await response.json();
    if (revision === pollRevision) {
      serverReachable = true;
      applyState(next);
    }
  } catch {
    serverReachable = false;
    render();
  } finally {
    clearTimeout(deadline);
    pollActive = false;
    const delay = pollAgain ? 0 : (serverReachable ? 350 : 1400);
    pollAgain = false;
    schedulePoll(delay);
  }
}
function directionFor(move) {
  if (move?.pan > 0) return "right";
  if (move?.pan < 0) return "left";
  if (move?.tilt > 0) return "up";
  if (move?.tilt < 0) return "down";
  return null;
}
function applyState(next) {
  if (state?.port && next.port && state.port !== next.port) clearFrame();
  const direction = directionFor(next.motion_direction);
  if (next.last_motion !== lastMotionSerial) {
    if (next.queued === "stop" || next.phase === "stopping") motion = null;
    else if (direction) {
      motion = {
        dir: direction, serial: next.last_motion,
        version: next.frame_version, camera: next.camera
      };
    }
    lastMotionSerial = next.last_motion;
  }
  state = next;
  if (selection && (!next.online || !next.connected || next.camera !== "tele" || next.last_motion !== selection.motion ||
      !confirmedIdle(next) || poseConflicts(selection.pose, next))) {
    selection = null;
    notice("Camera position changed. Select the gauge again on a settled frame.");
  }
  if (selection && !selection.pose && [next.pan, next.tilt].every(Number.isFinite)) {
    selection.pose = {pan: next.pan, tilt: next.tilt};
  }
  if (!next.online || (motion && motion.camera !== next.camera)) motion = null;
  if (next.queued === "stop" || next.phase === "stopping") motion = null;
  if (motion && next.busy === false && !next.queued && !direction && next.phase === "idle" &&
      /reject|fail|error|timeout|invalid/i.test(next.message || "")) motion = null;
  if (!selection && next.frame_camera && (frame?.version !== next.frame_version || frame?.camera !== next.frame_camera)) {
    loadFrame(next);
  }
  render();
}
function clearFrame() {
  if (frame?.url) URL.revokeObjectURL(frame.url);
  frame = null;
  motion = null;
  selection = null;
  pendingFrame = null;
  byId("frame").removeAttribute("src");
}
async function loadFrame(next) {
  const version = next.frame_version;
  const camera = next.frame_camera;
  const key = `${next.port}/${camera}/${version}`;
  if (pendingFrame === key) return;
  pendingFrame = key;
  let url;
  try {
    const response = await fetch(`/api/frame?v=${encodeURIComponent(version)}`, {cache: "no-store"});
    if (!response.ok) return;
    url = URL.createObjectURL(await response.blob());
    const preload = new Image();
    preload.src = url;
    await preload.decode();
    if (selection || pendingFrame !== key || state?.port !== next.port || state.frame_version !== version ||
        state.frame_camera !== camera) return;
    const old = frame;
    frame = {version, camera, time: next.frame_time, pose: next.frame_pose,
             motion: next.frame_motion, width: preload.naturalWidth, height: preload.naturalHeight, url};
    byId("frame").src = url;
    url = null;
    if (old?.url) URL.revokeObjectURL(old.url);
    render();
  } catch { /* The previous image remains visible until a complete JPEG arrives. */ }
  finally {
    if (url) URL.revokeObjectURL(url);
    if (pendingFrame === key) pendingFrame = null;
  }
}
function poseMatches(pose, current) {
  return !!pose && [pose.pan, pose.tilt, current?.pan, current?.tilt].every(Number.isFinite) &&
    Math.abs(pose.pan - current.pan) < 0.05 && Math.abs(pose.tilt - current.tilt) < 0.05;
}
function poseConflicts(pose, current) {
  return ["pan", "tilt"].some(axis => Number.isFinite(pose?.[axis]) && Number.isFinite(current?.[axis]) &&
    Math.abs(pose[axis] - current[axis]) >= 0.05);
}
function confirmedIdle(s) {
  return s.busy === false && !s.queued && !s.motion_direction && s.phase !== "moving" && s.phase !== "stopping";
}
function reachedFreshFrame() {
  if (!motion || requestedJog || !frame || !state) return false;
  if (state.queued || state.busy !== false || state.motion_direction ||
      frame.camera !== motion.camera || frame.version <= motion.version) return false;
  return (Number.isFinite(frame.motion) && Number.isFinite(motion.serial))
    ? frame.motion >= motion.serial
    : poseMatches(frame.pose, state);
}
function containedImage(width, height, imageWidth, imageHeight) {
  if (![width, height, imageWidth, imageHeight].every(n => n > 0)) return null;
  const scale = Math.min(width / imageWidth, height / imageHeight);
  const w = imageWidth * scale, h = imageHeight * scale;
  return {left: (width - w) / 2, top: (height - h) / 2, width: w, height: h};
}
function paintRegion() {
  const plane = byId("target-plane");
  const stage = byId("monitor").getBoundingClientRect();
  const area = frame && containedImage(stage.width, stage.height, frame.width, frame.height);
  const selectedHere = state?.target && frame?.camera === "tele" && state.camera === "tele" &&
    Number.isInteger(frame.motion) && frame.motion === state.target.motion && state.last_motion === state.target.motion &&
    !poseConflicts(frame.pose, state) && confirmedIdle(state) && !requestedJog && !requestedStop && !requestedLens;
  const region = selection ? selection.region : selectedHere ? state.target.region : null;
  plane.hidden = !area || (!selection && !region);
  visible("target-box", !!region);
  if (plane.hidden) return;
  plane.classList.toggle("selecting", !!selection);
  plane.tabIndex = selection ? 0 : -1;
  Object.assign(plane.style, {left: area.left + "px", top: area.top + "px", width: area.width + "px", height: area.height + "px"});
  if (region) {
    const [x,y,w,h] = region.map(value => (value * 100) + "%");
    Object.assign(byId("target-box").style, {left: x, top: y, width: w, height: h});
  }
}
function targetPoint(event) {
  const rect = byId("target-plane").getBoundingClientRect();
  const clamp = x => Math.max(0, Math.min(1, x));
  return [clamp((event.clientX - rect.left) / rect.width), clamp((event.clientY - rect.top) / rect.height)];
}
function dragRegion(start, end) {
  return [Math.min(start[0], end[0]), Math.min(start[1], end[1]),
          Math.abs(start[0] - end[0]), Math.abs(start[1] - end[1])];
}
function settledTelephoto() {
  return serverReachable && state?.online && state.camera === "tele" && state.frame_camera === "tele" &&
    confirmedIdle(state) && !requestedJog && !requestedLens && !requestedStop &&
    !motion && frame?.camera === "tele" && frame.motion === state.last_motion &&
    Number.isInteger(frame.motion) && !poseConflicts(frame.pose, state);
}
function render() {
  const s = state || {};
  const connected = !!s.connected && serverReachable;
  const online = !!s.online && connected;
  const camera = requestedLens || s.camera || "wide";
  const live = requestedLive ?? s.live ?? true;
  const encryptionPending = requestedEncryption ?? s.encryption_pending;
  const changingEncryption = typeof encryptionPending === "boolean";
  const stale = frame && (!online || !live || !frame.time || Date.now() / 1000 - frame.time > 15);
  const moving = !!(s.busy || s.queued || s.phase === "moving" || s.phase === "stopping");
  if (reachedFreshFrame()) motion = null;
  const direction = requestedStop || !online ? null : (requestedJog || motion?.dir);
  const unsettled = !!direction || moving || !!requestedStop;
  const displayedCurrent = !!frame && frame.camera === camera && frame.version === s.frame_version &&
    !!s.frame_camera && !stale && !unsettled;

  byId("connection").dataset.state = online ? "online" : connected || s.port ? "waiting" : "offline";
  write("connection-label", !serverReachable ? "Server offline" : online ? "Node online" : connected ? "USB linked · node offline" :
    s.port ? "Connecting USB" : state ? "Base disconnected" : "Checking link");
  visible("radio-detail", !!s.port);
  visible("radio-strength", online && Number.isFinite(s.rssi));
  write("usb-port", s.port || "");
  byId("usb-port").title = s.port || "";
  write("radio-value", Number.isFinite(s.rssi) ? `${s.rssi} dBm` : "");
  const encrypted = s.encryption === true;
  const confirmed = online && typeof s.encryption === "boolean";
  const encryptionButton = byId("encryption-toggle");
  encryptionButton.disabled = !confirmed || !s.encryption_supported || changingEncryption || moving || s.busy !== false;
  encryptionButton.dataset.mode = changingEncryption && connected ? "pending" : !confirmed ? "unknown" : encrypted ? "on" : "off";
  encryptionButton.setAttribute("aria-checked", String(online && encrypted));
  encryptionButton.setAttribute("aria-busy", String(changingEncryption));
  let encryptionStatus = "Checking camera status";
  if (changingEncryption && connected) {
    const target = encryptionPending ? "on" : "off";
    encryptionStatus = s.phase === "capturing" ? `Turning ${target} after this frame…` : `Turning ${target} · awaiting camera confirmation…`;
  } else if (!online && state) encryptionStatus = "Camera offline · mode unknown";
  else if (confirmed) {
    encryptionStatus = encrypted ? "On · radio traffic is encrypted" : "Off · radio traffic is readable";
    if (s.encryption_error) encryptionStatus += " · " + s.encryption_error;
  } else if (s.encryption_error) encryptionStatus = s.encryption_error;
  else if (s.encryption_supported === false) encryptionStatus = "Unavailable on this firmware";
  write("encryption-status", encryptionStatus);
  for (const button of document.querySelectorAll("[data-lens]")) {
    button.setAttribute("aria-pressed", String(button.dataset.lens === camera));
    button.disabled = !state || !serverReachable || !!requestedLens || !!selection;
  }
  visible("frame", !!frame);
  visible("empty-state", !frame);
  visible("frame-tag", !!frame);
  byId("monitor").classList.toggle("has-frame", !!frame);
  if (frame) {
    const tag = `${lensName(frame.camera)}${selection ? " · selection paused" : frame.camera !== camera ? " · previous lens" : stale ? " · last image" : ""}`;
    write("frame-tag", tag);
    byId("frame").alt = `${lensName(frame.camera)} camera image${frame.time ? " received at " + clock.format(frame.time * 1000) : ""}`;
  } else {
    const absent = s.cameras?.[camera] === false;
    write("empty-title", absent && online ? "Camera not detected" : "Waiting for first frame");
    write("empty-detail", !serverReachable ? "The setup server is offline." : !state ? "Checking camera connection…" :
      !connected ? "Connect the base station to receive an image." : !online ? "Waiting for a reply from the camera node." :
      absent ? `Check the ${lensName(camera).toLowerCase()} camera connection.` :
      !live ? "Resume updates to receive an image." : `Receiving the ${lensName(camera).toLowerCase()} camera preview.`);
  }
  byId("monitor").dataset.direction = direction || "";
  visible("move-indicator", !!direction);
  if (direction) {
    const phase = s.queued === "jog" || requestedJog ? "queued" : s.busy || s.phase === "moving" ? "moving" :
      live ? "awaiting frame" : "preview paused";
    write("move-indicator", `${directions[direction].label} · ${phase}`);
  }
  write("frame-time", frame?.time ? clock.format(frame.time * 1000) : "—");
  byId("frame-time").dateTime = frame?.time ? new Date(frame.time * 1000).toISOString() : "";
  byId("frame-time").title = frame?.time ? new Date(frame.time * 1000).toLocaleString() : "";
  byId("live-toggle").disabled = !state || !serverReachable || requestedLive !== null || !!selection;
  byId("live-toggle").setAttribute("aria-pressed", String(live));
  byId("live-icon").setAttribute("href", live ? "#i-pause" : "#i-play");
  write("live-label", live ? "Pause updates" : "Resume updates");
  byId("transport-line").dataset.tone = online ? (s.phase === "idle" && !unsettled ? "ready" : "active") : "";
  const msg = !serverReachable ? "Connection to the setup server lost." : selection ? "Holding this frame for gauge selection." : requestedStop ? "Requesting stop…" :
    requestedJog ? `${directions[requestedJog].label} requested…` : requestedLens ? `Selecting ${lensName(requestedLens).toLowerCase()} lens…` :
    !online ? (s.message || "Checking camera connection…") : !live && !moving ? "Image updates paused." :
    stale && s.phase === "idle" && !moving ? "Last image retained. Waiting for a new frame." :
    (s.message || "Waiting for camera status.");
  write("transport-text", msg);
  for (const button of document.querySelectorAll(".pad [data-dir]")) {
    button.disabled = !online || changingEncryption || s.busy !== false || !!s.queued || !!s.motion_direction ||
      s.phase === "moving" || s.phase === "stopping" || !!requestedJog || requestedStop || !!selection;
    button.dataset.active = String(button.dataset.dir === direction);
  }
  byId("stop").disabled = !connected || requestedStop || s.queued === "stop";
  write("pan-angle", Number.isFinite(s.pan) && online ? numberText.format(s.pan) + "°" : "—");
  write("tilt-angle", Number.isFinite(s.tilt) && online ? numberText.format(s.tilt) + "°" : "—");
  const reading = s.reading;
  const hasReading = online && !unsettled && s.gauge && camera === "tele" &&
    frame?.camera === "tele" && s.frame_camera === "tele" &&
    Number.isFinite(reading?.value) && Number.isFinite(reading.frame_id) && reading.frame_id <= frame.version;
  write("reading-value", hasReading ? numberText.format(reading.value) : "—");
  write("reading-unit", hasReading ? reading.unit || "" : "");
  write("reading-status", hasReading ? `From telephoto frame #${reading.frame_id}` :
    !state ? "Waiting for camera status" : !s.vision_available ? (s.target ? "Gauge selected · reader unavailable" :
      online && camera === "wide" ? "Reader unavailable · select a gauge in Telephoto" : "Gauge reader unavailable") :
    !online ? "Waiting for camera node" : camera !== "tele" ? "Select telephoto to read the gauge" :
    !displayedCurrent ? "Waiting for a current telephoto frame" : !s.gauge ? "Set the scale for this gauge" :
    s.vision_message || "Waiting for a reliable reading");
  visible("scale-open", !!s.vision_available);
  byId("scale-open").disabled = !settledTelephoto() || !!selection || targetRequest;
  write("scale-open", s.gauge ? "Edit gauge scale" : "Set gauge scale");
  byId("target-open").disabled = !settledTelephoto() || !!selection || targetRequest;
  byId("target-open").title = byId("target-open").disabled ? "Use a settled telephoto frame to select a gauge." : "Select the gauge in the current frame";
  write("target-label", s.target ? "Reselect gauge" : "Select gauge");
  visible("target-clear", !!s.target && !selection);
  byId("target-clear").disabled = !online || targetRequest;
  visible("target-tools", !!selection);
  byId("target-save").disabled = !selection?.region || selection.region[2] < 0.02 || selection.region[3] < 0.02 ||
    !serverReachable || targetRequest;
  byId("target-cancel").disabled = targetRequest;
  byId("target-full").disabled = targetRequest;
  paintRegion();
}

for (const button of document.querySelectorAll("[data-step]")) {
  button.addEventListener("click", () => {
    step = Number(button.dataset.step);
    for (const option of document.querySelectorAll("[data-step]")) {
      option.setAttribute("aria-pressed", String(option === button));
    }
  });
}
for (const button of document.querySelectorAll(".pad [data-dir]")) {
  button.addEventListener("keydown", (event) => {
    if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
  });
  button.addEventListener("click", async () => {
    const dir = button.dataset.dir;
    const vector = directions[dir];
    requestedJog = dir;
    const localMotion = {dir, version: state.frame_version, camera: state.camera, serial: null};
    motion = localMotion;
    render();
    try {
      const reply = await command("jog", {pan: vector.pan * step, tilt: vector.tilt * step});
      if (reply.phase && !requestedStop) applyState(reply);
    } catch (error) {
      if (motion === localMotion) motion = null;
      notice(error.message);
    } finally {
      requestedJog = null;
      render();
      schedulePoll();
    }
  });
}
byId("stop").addEventListener("click", async () => {
  requestedStop = true;
  motion = null;
  selection = null;
  render();
  try { await command("stop", {}); }
  catch (error) { notice(error.message); }
  finally { requestedStop = false; render(); schedulePoll(); }
});
for (const button of document.querySelectorAll("[data-lens]")) {
  button.addEventListener("click", async () => {
    if (button.dataset.lens === state.camera) return;
    requestedLens = button.dataset.lens;
    render();
    try {
      await command("lens", {lens: requestedLens});
      state.camera = requestedLens;
      motion = null;
    } catch (error) { notice(error.message); }
    finally { requestedLens = null; render(); schedulePoll(); }
  });
}
byId("live-toggle").addEventListener("click", async () => {
  requestedLive = !state.live;
  render();
  try { await command("live", {live: requestedLive}); state.live = requestedLive; }
  catch (error) { notice(error.message); }
  finally { requestedLive = null; render(); schedulePoll(); }
});
byId("encryption-toggle").addEventListener("click", async () => {
  if (byId("encryption-toggle").disabled || typeof state?.encryption !== "boolean") return;
  requestedEncryption = !state.encryption;
  render();
  try {
    const next = await command("encryption", {enabled: requestedEncryption});
    if (next.phase) applyState(next);
  } catch (error) { notice(error.message); }
  finally { requestedEncryption = null; render(); schedulePoll(); }
});
byId("target-open").addEventListener("click", () => {
  if (!settledTelephoto()) return;
  selection = {version: frame.version, motion: frame.motion, pose: frame.pose, region: state.target?.region || null,
               pointer: null, start: null, previous: null};
  pendingFrame = null;
  render();
  byId("monitor").scrollIntoView({block: "center", behavior: "auto"});
  byId("target-plane").focus({preventScroll: true});
});
function finishSelection() {
  selection = null;
  render();
  schedulePoll();
  if (!byId("target-open").disabled) byId("target-open").focus({preventScroll: true});
}
byId("target-cancel").addEventListener("click", finishSelection);
byId("target-full").addEventListener("click", () => {
  if (!selection || targetRequest) return;
  selection.region = [0, 0, 1, 1];
  render();
  byId("target-save").focus();
});
async function saveRegion(clear = false) {
  if (targetRequest || (!clear && (!selection || byId("target-save").disabled))) return;
  const data = clear ? {region: null} : {region: selection.region, frame_version: selection.version, motion: selection.motion};
  targetRequest = true;
  render();
  try {
    const next = await command("target", data);
    selection = null;
    if (next.phase) applyState(next);
  } catch (error) {
    if (error.status === 409) selection = null;
    notice(error.message);
  }
  finally {
    targetRequest = false;
    render();
    schedulePoll();
    if (!selection && !byId("target-open").disabled) byId("target-open").focus({preventScroll: true});
  }
}
byId("target-save").addEventListener("click", () => saveRegion());
byId("target-clear").addEventListener("click", () => saveRegion(true));
const plane = byId("target-plane");
plane.addEventListener("pointerdown", event => {
  if (!selection || targetRequest || event.button !== 0 || selection.pointer !== null) return;
  event.preventDefault();
  plane.focus({preventScroll: true});
  plane.setPointerCapture(event.pointerId);
  selection.pointer = event.pointerId;
  selection.start = targetPoint(event);
  selection.previous = selection.region;
  selection.region = dragRegion(selection.start, selection.start);
  paintRegion();
});
plane.addEventListener("pointermove", event => {
  if (!selection || selection.pointer !== event.pointerId) return;
  selection.region = dragRegion(selection.start, targetPoint(event));
  paintRegion();
});
function endDrag(event) {
  if (!selection || selection.pointer !== event.pointerId) return;
  selection.region = event.type === "pointercancel" ? selection.previous : dragRegion(selection.start, targetPoint(event));
  if (event.type !== "pointercancel" && Math.min(selection.region[2], selection.region[3]) < 0.02) {
    selection.region = selection.previous;
    notice("Drag a box around the whole dial.");
  }
  selection.pointer = null;
  selection.start = null;
  if (plane.hasPointerCapture(event.pointerId)) plane.releasePointerCapture(event.pointerId);
  render();
}
plane.addEventListener("pointerup", endDrag);
plane.addEventListener("pointercancel", endDrag);
plane.addEventListener("keydown", event => {
  if (!selection || targetRequest) return;
  if (event.key === "Enter") { event.preventDefault(); saveRegion(); return; }
  const vectors = {ArrowLeft: [-1,0], ArrowRight: [1,0], ArrowUp: [0,-1], ArrowDown: [0,1]};
  if (!vectors[event.key]) return;
  event.preventDefault();
  const [dx,dy] = vectors[event.key].map(n => n * .025);
  let [x,y,w,h] = selection.region || [.25,.25,.5,.5];
  const clamp = (v,min,max) => Math.max(min, Math.min(v,max));
  if (event.shiftKey) { w = clamp(w + dx, .025, 1 - x); h = clamp(h + dy, .025, 1 - y); }
  else { x = clamp(x + dx, 0, 1 - w); y = clamp(y + dy, 0, 1 - h); }
  selection.region = [x,y,w,h];
  const p = selection.region.map(n => Math.round(n * 100) + "%");
  write("target-key-status", `Left ${p[0]}, top ${p[1]}, width ${p[2]}, height ${p[3]}.`);
  render();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && selection && !targetRequest) { event.preventDefault(); finishSelection(); }
});
if (typeof ResizeObserver === "function") new ResizeObserver(paintRegion).observe(byId("monitor"));
else window.addEventListener("resize", paintRegion);
byId("scale-open").addEventListener("click", () => {
  scaleContext = {motion: state.last_motion, region: JSON.stringify(state.target?.region || null)};
  write("scale-help", state.target ? "Enter the minimum, maximum and unit printed on the selected gauge." :
    "Center one gauge in the telephoto frame and enter the values printed on its scale.");
  const fields = byId("scale-form").elements;
  fields.minimum.value = state.gauge?.minimum ?? "";
  fields.maximum.value = state.gauge?.maximum ?? "";
  fields.unit.value = state.gauge?.unit ?? "";
  visible("scale-error", false);
  byId("scale-dialog").showModal();
});
byId("scale-close").addEventListener("click", () => byId("scale-dialog").close());
byId("scale-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const fields = event.currentTarget.elements;
  const minimum = fields.minimum.valueAsNumber;
  const maximum = fields.maximum.valueAsNumber;
  const unit = fields.unit.value.trim();
  const submit = byId("scale-form").querySelector('[type="submit"]');
  submit.disabled = true;
  try {
    if (!Number.isFinite(minimum) || !Number.isFinite(maximum) || maximum <= minimum || !unit) {
      throw new Error("Enter a unit and a maximum greater than the minimum.");
    }
    if (byId("scale-open").disabled || state.last_motion !== scaleContext?.motion ||
        JSON.stringify(state.target?.region || null) !== scaleContext.region) {
      throw new Error("The view changed. Close this dialog and set the scale again.");
    }
    await command("gauge", {minimum, maximum, unit, motion: scaleContext.motion, region: JSON.parse(scaleContext.region)});
    byId("scale-dialog").close();
    schedulePoll();
  } catch (error) {
    write("scale-error", error.message);
    visible("scale-error", true);
  } finally { submit.disabled = false; }
});
document.addEventListener("visibilitychange", () => schedulePoll());
schedulePoll();
