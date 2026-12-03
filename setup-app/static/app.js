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
let scaleContext = null;
let deleteContext = null;
let displayedProfileId = null;
let targetRequest = false;
let stateAt = 0;
let rejectedView = null;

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
  const restarted = state && (next.frame_version < state.frame_version ||
    (next.frame_version === state.frame_version && Number.isFinite(next.frame_time) &&
     Number.isFinite(state.frame_time) && next.frame_time !== state.frame_time));
  if (restarted || (state?.port && next.port && state.port !== next.port)) clearFrame();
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
  stateAt = performance.now();
  if (rejectedView && (restarted || rejectedView.camera !== next.camera || rejectedView.motion !== next.last_motion)) {
    // Once the old image is hidden, changing lens or reconnecting must not
    // reveal it while the first usable frame from the new view is loading.
    rejectedView = rejectedView.hidden ? {camera: next.camera, motion: next.last_motion,
      version: restarted ? -1 : rejectedView.version, hidden: true} : null;
  }
  if (next.preview_issue) {
    if (!rejectedView) rejectedView = {camera: next.camera, motion: next.last_motion, version: next.frame_version, hidden: false};
    if (next.preview_reject_streak >= 3) rejectedView.hidden = true;
  }
  if (!next.online || (motion && motion.camera !== next.camera)) motion = null;
  if (next.queued === "stop" || next.phase === "stopping") motion = null;
  if (motion && next.busy === false && !next.queued && !direction && next.phase === "idle" &&
      /reject|fail|error|timeout|invalid/i.test(next.message || "")) motion = null;
  const preview = desiredFrame(next);
  if (preview && !sameFrame(frame, preview)) loadFrame(preview, next.port);
  render();
}
function clearFrame() {
  if (frame?.url) URL.revokeObjectURL(frame.url);
  frame = null;
  motion = null;
  pendingFrame = null;
  byId("frame").removeAttribute("src");
}
function currentDetection(s) {
  const d = s?.detection_frame;
  return d && serverReachable && s.connected && s.online && s.vision_available && confirmedIdle(s) &&
    !s.preview_issue && (!rejectedView || d.version > rejectedView.version) &&
    !requestedLens && !requestedJog && !requestedStop && d.camera === s.camera &&
    Number.isInteger(d.motion) && d.motion === s.last_motion && Number.isInteger(d.version) &&
    Number.isFinite(d.time) && Array.isArray(d.boxes) ? d : null;
}
function desiredFrame(s) {
  const d = currentDetection(s);
  if (d) return d;  // Slow inference may complete after a newer live JPEG arrives.
  return s?.frame_camera ? {version: s.frame_version, camera: s.frame_camera, motion: s.frame_motion,
    time: s.frame_time, pose: s.frame_pose, gain: s.frame_gain} : null;
}
async function loadFrame(preview, port) {
  const {version, camera} = preview;
  const key = `${port}/${camera}/${preview.motion}/${version}/${preview.time}`;
  if (pendingFrame === key) return;
  pendingFrame = key;
  let url;
  try {
    const query = new URLSearchParams({v: String(version)});
    if (Number.isFinite(preview.time)) query.set("time", String(preview.time));
    const response = await fetch("/api/frame?" + query, {cache: "no-store"});
    if (!response.ok) return;
    url = URL.createObjectURL(await response.blob());
    const preload = new Image();
    preload.src = url;
    await preload.decode();
    const desired = desiredFrame(state);
    if (pendingFrame !== key || state?.port !== port || !sameFrame(desired, preview)) return;
    const old = frame;
    frame = {version, camera, time: preview.time, pose: preview.pose, motion: preview.motion,
             width: preload.naturalWidth, height: preload.naturalHeight, url};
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
function sameFrame(a, b) {
  return !!a && !!b && a.version === b.version && a.camera === b.camera && a.motion === b.motion && a.time === b.time;
}
function settledTarget() {
  const t = state?.target;
  return t && !rejectedView && !state.preview_issue && serverReachable && state.online && state.connected && state.vision_available && confirmedIdle(state) &&
    !requestedJog && !requestedStop && !requestedLens && t.camera === state.camera && t.motion === state.last_motion ? t : null;
}
function calibrationTarget() {
  const t = state?.target;
  return t && serverReachable && !requestedJog && !requestedStop && !requestedLens &&
    t.camera === state.camera && t.motion === state.last_motion ? t : null;
}
function displayDetection() {
  const d = currentDetection(state);
  if (!d || !frame || motion || rejectedView || frame.camera !== d.camera || frame.motion !== d.motion) return null;
  if (sameFrame(d, frame)) frame.analysis = d;
  else if (d.version === frame.version) return null;
  return frame.analysis || null;
}
function layoutBoxes() {
  const plane = byId("target-plane");
  if (!frame || plane.hidden) return;
  const stage = byId("monitor").getBoundingClientRect();
  const area = containedImage(stage.width, stage.height, frame.width, frame.height);
  if (area) Object.assign(plane.style, {left: area.left + "px", top: area.top + "px", width: area.width + "px", height: area.height + "px"});
}
function chooseButton(container, d, boxes, active, selectedId) {
  // Update existing buttons in place so polling does not steal keyboard focus.
  const overlay = container.id === "target-plane";
  container.hidden = !boxes.length;
  if (!boxes.length) return;
  while (container.children.length > boxes.length) container.lastElementChild.remove();
  boxes.forEach((box, index) => {
    let button = container.children[index];
    if (!button) {
      button = document.createElement("button");
      button.type = "button";
      button.className = overlay ? "dial-box" : "gauge-choice";
      button.appendChild(document.createElement("span"));
      container.appendChild(button);
    }
    const name = "Gauge " + (index + 1);
    const token = [d.camera, d.motion, d.version, d.time, box.id].join("/");
    button.dataset.token = token;
    button.dataset.box = box.id;
    const text = overlay ? String(index + 1) : name;
    if (button.firstElementChild.textContent !== text) button.firstElementChild.textContent = text;
    button.setAttribute("aria-label", name);
    button.setAttribute("aria-pressed", String(box.id === selectedId));
    button.setAttribute("aria-disabled", String(!active || targetRequest));
    button.title = box.id === selectedId ? name + " selected" : "Select " + name.toLowerCase();
    if (overlay) {
      const [left,top,width,height] = box.region.map(n => (100*n) + "%");
      Object.assign(button.style, {left,top,width,height});
    }
  });
}
function paintGauges() {
  const d = displayDetection();
  const latest = currentDetection(state);
  const active = sameFrame(d, latest);
  const boxes = (d?.boxes || []).filter(box => Number.isInteger(box.id) && Array.isArray(box.region) &&
    box.region.length === 4 && box.region.every(Number.isFinite) && box.region[2] > 0 && box.region[3] > 0);
  const selected = active ? settledTarget()?.box_id : null;
  for (const id of ["target-plane", "gauge-options"]) chooseButton(byId(id), d, boxes, !!d, selected);
  layoutBoxes();
  const online = serverReachable && state?.connected && state.online;
  let status;
  if (!state) status = "Waiting for the camera";
  else if (!serverReachable) status = "Setup server offline";
  else if (!online) status = "Camera offline · detection paused";
  else if (rejectedView || state.preview_issue) status = "Detection paused until a usable frame arrives";
  else if (!state.vision_available) status = state.vision_message || "Gauge detector unavailable";
  else if (!confirmedIdle(state) || motion || requestedJog || requestedStop || requestedLens) status = "Waiting for the camera to settle";
  else if (!frame || frame.camera !== state.camera || frame.motion !== state.last_motion) status = "Waiting for a frame from this view";
  else if (!d) status = state.vision_state === "fault" ? state.vision_message || "Gauge detector unavailable" : "Finding gauges…";
  else if (!boxes.length) status = "No gauges detected in this frame";
  else if (Number.isInteger(selected)) status = `Tracking gauge ${selected + 1} of ${boxes.length}`;
  else status = boxes.length === 1 ? "1 gauge found · select its box" : boxes.length + " gauges found · select a box";
  write("detection-status", status);
}
function renderProfiles(s) {
  const profiles = s.saved_gauges || [];
  const select = byId("saved-gauges");
  // Keep the user's dropdown choice across live polls. Follow an explicitly
  // applied profile when selection changes in this browser or another viewer.
  const activeId = s.active_gauge_id || null;
  const oldChoice = select.value;
  if (profiles.length) {
    while (select.options.length > profiles.length) select.remove(select.options.length - 1);
    profiles.forEach((profile, index) => {
      const option = select.options[index] || select.appendChild(document.createElement("option"));
      if (option.value !== profile.id) option.value = profile.id;
      const label = `${profile.name} · ${profile.minimum} → ${profile.maximum} ${profile.unit}`;
      if (option.textContent !== label) option.textContent = label;
    });
    select.value = activeId && activeId !== displayedProfileId ? activeId :
      profiles.some(p => p.id === oldChoice) ? oldChoice : activeId || profiles[0].id;
  } else if (select.options.length !== 1 || select.options[0].value) {
    select.replaceChildren(new Option("No saved gauges", ""));
  }
  displayedProfileId = activeId;
  const available = profiles.length > 0 && serverReachable && !targetRequest && !s.saved_gauge_error;
  select.disabled = !available;
  byId("profile-use").disabled = !available || select.value === activeId || !!(s.target && !calibrationTarget());
  byId("profile-delete").disabled = !available;
  visible("profile-error", !!s.saved_gauge_error);
  if (s.saved_gauge_error) write("profile-error", s.saved_gauge_error);
  return profiles.find(p => p.id === activeId);
}
function render() {
  const s = state || {};
  const connected = !!s.connected && serverReachable;
  const online = !!s.online && connected;
  const camera = requestedLens || s.camera || "wide";
  const live = requestedLive ?? s.live ?? true;
  const encryptionPending = requestedEncryption ?? s.encryption_pending;
  const changingEncryption = typeof encryptionPending === "boolean";
  const age = frame && Number.isFinite(s.server_time) && Number.isFinite(frame.time) ?
    Math.max(0, s.server_time - frame.time + (performance.now() - stateAt) / 1000) : null;
  const shown = desiredFrame(s);
  if (sameFrame(shown, frame)) {
    const gain = Number.isFinite(shown.gain) && shown.gain > 0 ? shown.gain : (frame.gain ?? 1);
    if (frame.gain !== gain) {
      frame.gain = gain;
      byId("frame").style.filter = gain === 1 ? "" : `brightness(${gain})`;
    }
  }
  const stale = frame && (!online || !live || !frame.time || (age !== null && age > 15));
  if (rejectedView && !s.preview_issue && frame?.camera === rejectedView.camera &&
      frame.motion === rejectedView.motion && frame.version > rejectedView.version) rejectedView = null;
  const retrying = !!s.preview_issue || !!rejectedView;
  const showImage = !!frame && (!retrying || (!rejectedView?.hidden && frame.camera === camera && frame.motion === s.last_motion));
  const retryStatus = !online ? "Camera offline. Waiting to retry." : !live ? "Resume updates to retry." : "Retrying capture…";
  const moving = !!(s.busy || s.queued || s.phase === "moving" || s.phase === "stopping");
  if (reachedFreshFrame()) motion = null;
  const direction = requestedStop || !online ? null : (requestedJog || motion?.dir);
  const unsettled = !!direction || moving || !!requestedStop;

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
    button.disabled = !state || !serverReachable || !!requestedLens;
  }
  visible("frame", showImage);
  visible("empty-state", !showImage);
  visible("frame-tag", showImage);
  byId("monitor").classList.toggle("has-frame", showImage);
  if (showImage) {
    const tag = lensName(frame.camera) + (retrying ? " · last usable frame" : frame.camera !== camera ? " · previous lens" : stale ? " · last image" : "") +
      (displayDetection() ? " · analyzed #" + frame.version : "");
    write("frame-tag", tag);
    byId("frame").alt = `${lensName(frame.camera)} camera image, frame #${frame.version}`;
  } else if (retrying) {
    write("empty-title", "Waiting for a usable frame");
    write("empty-detail", retryStatus);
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
  const relativeTime = age === null ? null : age < 1 ? "Just now" : age < 60 ? `${Math.floor(age)} s ago` :
    age < 3600 ? `${Math.floor(age / 60)} min ago` : `${Math.floor(age / 3600)} h ago`;
  write("frame-time", relativeTime || (frame?.time ? clock.format(frame.time * 1000) + " (base)" : "—"));
  byId("frame-time").dateTime = frame?.time ? new Date(frame.time * 1000).toISOString() : "";
  byId("frame-time").title = frame?.time ? "Base station capture time: " + new Date(frame.time * 1000).toLocaleString() : "";
  byId("live-toggle").disabled = !state || !serverReachable || requestedLive !== null;
  byId("live-toggle").setAttribute("aria-pressed", String(live));
  byId("live-icon").setAttribute("href", live ? "#i-pause" : "#i-play");
  write("live-label", live ? "Pause updates" : "Resume updates");
  byId("transport-line").dataset.tone = online ? (s.phase === "idle" && !unsettled ? "ready" : "active") : "";
  const msg = retrying ? `${s.preview_issue || "Waiting for the next usable frame."} ${retryStatus}` :
    !serverReachable ? "Connection to the setup server lost." : requestedStop ? "Requesting stop…" :
    requestedJog ? `${directions[requestedJog].label} requested…` : requestedLens ? `Selecting ${lensName(requestedLens).toLowerCase()} lens…` :
    !online ? (s.message || "Checking camera connection…") : !live && !moving ? "Image updates paused." :
    stale && s.phase === "idle" && !moving ? "Last image retained. Waiting for a new frame." :
    (s.message || "Waiting for camera status.");
  write("transport-text", msg);
  for (const button of document.querySelectorAll(".pad [data-dir]")) {
    button.disabled = !online || changingEncryption || s.busy !== false || !!s.queued || !!s.motion_direction ||
      s.phase === "moving" || s.phase === "stopping" || !!requestedJog || requestedStop;
    button.dataset.active = String(button.dataset.dir === direction);
  }
  byId("stop").disabled = !connected || requestedStop || s.queued === "stop";
  write("pan-angle", Number.isFinite(s.pan) && online ? numberText.format(s.pan) + "°" : "—");
  write("tilt-angle", Number.isFinite(s.tilt) && online ? numberText.format(s.tilt) + "°" : "—");
  const target = settledTarget();
  const selectedTarget = calibrationTarget();
  const profile = renderProfiles(s);
  const reading = s.reading;
  const matched = target && Number.isInteger(target.box_id);
  const readingReady = matched && !targetRequest && !unsettled && s.gauge &&
    Number.isFinite(reading?.value) && Number.isInteger(reading.frame_id);
  const analyzedHere = sameFrame(currentDetection(s), frame);
  const hasReading = readingReady && analyzedHere && reading.frame_id === frame.version;
  write("gauge-heading", profile?.name || "Gauge reading");
  write("reading-value", hasReading ? numberText.format(reading.value) : "—");
  write("reading-unit", hasReading ? reading.unit || "" : "");
  const crop = target && !targetRequest && analyzedHere ? s.compression : null;
  const width = crop?.width ?? crop?.size, height = crop?.height ?? crop?.size;
  const hasCrop = crop && typeof crop.format === "string" && Number.isInteger(crop.bytes) && Number.isInteger(width) && Number.isInteger(height);
  visible("crop-info", !!hasCrop);
  if (hasCrop) write("crop-info", `Reader input · ${width} × ${height} · ${crop.format.toUpperCase()} · ${crop.bytes.toLocaleString()} bytes`);
  write("reading-status", hasReading ? `From ${lensName(target.camera).toLowerCase()} frame #${reading.frame_id}` :
    readingReady ? "Loading the frame for this reading…" :
    !state || !online ? "Waiting for camera connection" : retrying ? "Waiting for a usable frame" : !s.vision_available ? "Gauge reader unavailable" :
    targetRequest ? "Updating gauge selection…" : !target ? (profile ? "Select this gauge’s box to apply its saved scale" : "Select a detected gauge to read its dial") :
    !matched ? "Waiting for this gauge to reappear in the same position" : !s.gauge ? "Set a scale or use a saved gauge" :
    s.vision_message || "Reading the selected gauge…");
  visible("scale-open", !!selectedTarget);
  byId("scale-open").disabled = !selectedTarget || targetRequest || !!s.saved_gauge_error;
  write("scale-open", profile ? "Edit saved gauge" : "Set scale & save");
  visible("target-clear", !!(selectedTarget || profile));
  byId("target-clear").disabled = !serverReachable || targetRequest;
  byId("target-clear").parentElement.hidden = !selectedTarget && !profile;
  paintGauges();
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
async function selectGauge(button) {
  if (targetRequest) return;
  let data = {detection_id: null};
  if (button) {
    const d = displayDetection(), id = Number(button.dataset.box);
    if (!sameFrame(d, frame) || motion || button.getAttribute("aria-disabled") === "true" ||
        button.dataset.token !== [d.camera, d.motion, d.version, d.time, id].join("/") ||
        !d.boxes.some(box => box.id === id)) return;
    if (sameFrame(d, currentDetection(state)) && settledTarget()?.box_id === id) return;
    data = {detection_id: id, frame_version: d.version, frame_time: d.time, motion: d.motion, camera: d.camera};
  } else if (!calibrationTarget() && !state?.active_gauge_id) return;
  targetRequest = true;
  render();
  try {
    const next = await command("target", data);
    if (next.phase) applyState(next);
  } catch (error) { notice(error.message); }
  finally { targetRequest = false; render(); schedulePoll(); }
}
for (const id of ["target-plane", "gauge-options"]) {
  const container = byId(id);
  // A new result can arrive between pointer-down and click (or Space and key-up).
  let start = null;
  function remember(event) {
    const button = event.target.closest("button");
    start = button ? {button, token: button.dataset.token} : null;
  }
  container.addEventListener("pointerdown", remember);
  container.addEventListener("pointercancel", () => { start = null; });
  container.addEventListener("keydown", event => { if (event.key === " " || event.key === "Enter") remember(event); });
  container.addEventListener("click", event => {
    const button = event.target.closest("button");
    const changed = start && (start.button !== button || start.token !== button?.dataset.token);
    start = null;
    if (changed) { notice("The frame changed. Choose the gauge on the current image."); return; }
    if (button) selectGauge(button);
  });
}
byId("target-clear").addEventListener("click", () => selectGauge(null));
if (typeof ResizeObserver === "function") new ResizeObserver(layoutBoxes).observe(byId("monitor"));
else window.addEventListener("resize", layoutBoxes);
byId("scale-open").addEventListener("click", () => {
  const target = calibrationTarget();
  if (!target) return;
  const profile = state.saved_gauges.find(p => p.id === state.active_gauge_id);
  scaleContext = {motion: target.motion, id: target.id, profileId: profile?.id || null};
  const fields = byId("scale-form").elements;
  fields.profileName.value = profile?.name || "";
  fields.minimum.value = state.gauge?.minimum ?? "";
  fields.maximum.value = state.gauge?.maximum ?? "";
  fields.unit.value = state.gauge?.unit ?? "";
  write("scale-title", profile ? "Edit saved gauge" : "Save gauge");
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
  const name = fields.profileName.value.trim();
  const submit = byId("scale-form").querySelector('[type="submit"]');
  submit.disabled = true;
  try {
    if (!Number.isFinite(minimum) || !Number.isFinite(maximum) || maximum === minimum || !unit) {
      throw new Error("Enter two different endpoint values and a unit.");
    }
    if (byId("scale-open").disabled || !scaleContext || state.last_motion !== scaleContext.motion ||
        calibrationTarget()?.id !== scaleContext.id || (state.active_gauge_id || null) !== scaleContext.profileId) {
      throw new Error("The selected gauge changed. Reopen its scale settings.");
    }
    const next = await command("gauge", {minimum, maximum, unit, ...(name ? {name} : {}),
      motion: scaleContext.motion, target_id: scaleContext.id, profile_id: scaleContext.profileId});
    applyState(next);
    byId("scale-dialog").close();
    schedulePoll();
  } catch (error) {
    write("scale-error", error.message);
    visible("scale-error", true);
  } finally { submit.disabled = false; }
});
byId("saved-gauges").addEventListener("change", render);
byId("profile-use").addEventListener("click", async () => {
  const id = byId("saved-gauges").value;
  if (byId("profile-use").disabled || !id) return;
  const target = calibrationTarget();
  targetRequest = true;
  render();
  try {
    const next = await command("profile", {action: "use", id, target_id: target?.id ?? null, motion: target?.motion ?? state.last_motion});
    applyState(next);
  } catch (error) { notice(error.message); }
  finally { targetRequest = false; render(); schedulePoll(); }
});
byId("profile-delete").addEventListener("click", () => {
  const profile = state?.saved_gauges.find(p => p.id === byId("saved-gauges").value);
  if (byId("profile-delete").disabled || !profile) return;
  deleteContext = profile.id;
  write("delete-detail", `“${profile.name}” and its calibration will be removed from saved gauges.`);
  visible("delete-error", false);
  byId("delete-dialog").showModal();
});
byId("delete-cancel").addEventListener("click", () => byId("delete-dialog").close());
byId("delete-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!deleteContext || targetRequest) return;
  const submit = byId("delete-form").querySelector('[type="submit"]');
  submit.disabled = true;
  targetRequest = true;
  render();
  try {
    applyState(await command("profile", {action: "delete", id: deleteContext}));
    byId("delete-dialog").close();
  } catch (error) {
    write("delete-error", error.message);
    visible("delete-error", true);
  } finally {
    submit.disabled = false;
    targetRequest = false;
    render();
    schedulePoll();
  }
});
document.addEventListener("visibilitychange", () => schedulePoll());
schedulePoll();
