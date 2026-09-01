"use strict";

const ui = Object.fromEntries([
  "connection", "device-select", "device-state", "estop-state", "stop-button", "estop-button",
  "command-form", "command-input", "send-button", "record-button", "recording-status",
  "transcript-text", "api-error", "tts-toggle", "action-status", "action-capability",
  "action-arguments", "action-risk", "action-policy", "action-progress", "action-message",
  "confirmation-panel", "confirmation-summary", "confirmation-expiry", "confirm-button",
  "execution-result", "capability-list", "audit-timeline"
].map((id) => [id, document.getElementById(id)]));

let busy = false;
let currentActionId = null;
let confirmationToken = null;
let confirmationExpiresAt = null;
let mediaRecorder = null;
let recordedChunks = [];
let recordTimer = null;
let recordingStartedAt = null;
let recordedDurationSeconds = null;
let sse = null;

function selectedDevice() { return ui["device-select"].value || "sim-01"; }

async function api(path, options = {}) {
  const response = await fetch(path, { ...options, headers: { Accept: "application/json", ...(options.headers || {}) } });
  const payload = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(payload?.detail || payload?.title || `HTTP ${response.status}`);
    error.payload = payload;
    throw error;
  }
  return payload;
}

function showError(error) {
  ui["api-error"].textContent = error instanceof Error ? error.message : String(error);
  ui["api-error"].hidden = false;
}

function clearError() { ui["api-error"].hidden = true; ui["api-error"].textContent = ""; }

function setBusy(value) {
  busy = value;
  ui["send-button"].disabled = value;
  ui["record-button"].disabled = value;
}

function readResult(text) {
  if (ui["tts-toggle"].checked && "speechSynthesis" in window && text) {
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = "ko-KR";
    window.speechSynthesis.speak(utterance);
  }
}

function renderState(state) {
  ui["device-state"].replaceChildren();
  const flattened = [
    ["Online", state.online], ["Controller", state.controller_ready],
    ["Motion", state.motion_state], ["LED", state.led?.on],
    ["Servo", state.servo?.angle_deg], ["Distance", state.distance_sensor?.distance_m],
    ["Obstacle clear", state.obstacle_clear], ["Revision", state.state_revision]
  ];
  for (const [label, value] of flattened) {
    const row = document.createElement("div");
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = label;
    dd.textContent = value === undefined ? "—" : String(value);
    row.append(dt, dd);
    ui["device-state"].append(row);
  }
  const latched = Boolean(state.estop_latched);
  ui["estop-state"].textContent = latched ? "E-STOP LATCHED — 로컬 CLI/물리 reset 필요" : "E-Stop released";
  ui["estop-state"].classList.toggle("latched", latched);
}

async function refreshState() {
  try { renderState(await api(`/api/v1/devices/${encodeURIComponent(selectedDevice())}/state`)); }
  catch (error) { showError(error); }
}

function renderAction(response) {
  currentActionId = response.action_id || currentActionId;
  ui["action-status"].textContent = response.status || "UNKNOWN";
  ui["action-capability"].textContent = response.capability_id || response.selected_capability || "—";
  ui["action-arguments"].textContent = JSON.stringify(response.validated_arguments || response.arguments || {}, null, 2);
  ui["action-risk"].textContent = response.risk_level || "—";
  ui["action-policy"].textContent = response.policy_decision?.decision || response.policy_decision || "—";
  ui["action-message"].textContent = response.message || "";
  const confirmation = response.confirmation;
  if (response.requires_confirmation && confirmation?.token) {
    confirmationToken = confirmation.token;
    confirmationExpiresAt = new Date(confirmation.expires_at);
    ui["confirmation-summary"].textContent = confirmation.summary;
    ui["confirmation-panel"].hidden = false;
    updateConfirmationClock();
  } else {
    confirmationToken = null;
    confirmationExpiresAt = null;
    ui["confirmation-panel"].hidden = true;
  }
  const result = response.result || response.execution_result;
  if (result) {
    ui["execution-result"].textContent = typeof result === "string" ? result : JSON.stringify(result, null, 2);
    readResult(response.message || "작업이 완료되었습니다.");
  }
}

function updateConfirmationClock() {
  if (!confirmationExpiresAt) return;
  const remaining = Math.max(0, Math.ceil((confirmationExpiresAt.getTime() - Date.now()) / 1000));
  ui["confirmation-expiry"].textContent = `${remaining}초`;
  ui["confirm-button"].disabled = remaining === 0;
  if (remaining > 0) window.setTimeout(updateConfirmationClock, 1000);
}

async function submitText(text) {
  if (busy) return;
  clearError();
  setBusy(true);
  try {
    const response = await api("/api/v1/commands/text", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device_id: selectedDevice(), text, locale: "ko-KR", idempotency_key: crypto.randomUUID() })
    });
    renderAction(response);
    await refreshState();
  } catch (error) { showError(error); }
  finally { setBusy(false); }
}

ui["command-form"].addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = ui["command-input"].value.trim();
  if (text) await submitText(text);
});

ui["confirm-button"].addEventListener("click", async () => {
  if (!currentActionId || !confirmationToken || busy) return;
  setBusy(true);
  const token = confirmationToken;
  confirmationToken = null;
  ui["confirm-button"].disabled = true;
  try {
    renderAction(await api(`/api/v1/actions/${currentActionId}/confirm`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token })
    }));
    await refreshState();
  } catch (error) { showError(error); }
  finally { setBusy(false); }
});

ui["stop-button"].addEventListener("click", async () => {
  try { renderAction(await api(`/api/v1/devices/${encodeURIComponent(selectedDevice())}/stop`, { method: "POST" })); await refreshState(); }
  catch (error) { showError(error); }
});

ui["estop-button"].addEventListener("click", async () => {
  try { renderAction(await api(`/api/v1/devices/${encodeURIComponent(selectedDevice())}/emergency-stop`, { method: "POST" })); await refreshState(); }
  catch (error) { showError(error); }
});

async function stopRecording() {
  if (recordTimer) window.clearTimeout(recordTimer);
  if (mediaRecorder?.state === "recording") {
    recordedDurationSeconds = recordingStartedAt === null
      ? null
      : Math.min(15, Math.max(0, (performance.now() - recordingStartedAt) / 1000));
    recordingStartedAt = null;
    mediaRecorder.stop();
  }
}

ui["record-button"].addEventListener("click", async () => {
  if (mediaRecorder?.state === "recording") { await stopRecording(); return; }
  if (busy) return;
  clearError();
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    recordedChunks = [];
    mediaRecorder = new MediaRecorder(stream);
    mediaRecorder.addEventListener("dataavailable", (event) => { if (event.data.size) recordedChunks.push(event.data); });
    mediaRecorder.addEventListener("stop", async () => {
      stream.getTracks().forEach((track) => track.stop());
      ui["record-button"].classList.remove("recording");
      ui["record-button"].setAttribute("aria-pressed", "false");
      ui["record-button"].textContent = "Push-to-talk 시작";
      ui["recording-status"].textContent = "전송 중";
      setBusy(true);
      try {
        const blob = new Blob(recordedChunks, { type: mediaRecorder.mimeType || "audio/webm" });
        const form = new FormData();
        form.append("audio", blob, "command.webm");
        form.append("device_id", selectedDevice());
        form.append("locale", "ko-KR");
        form.append("idempotency_key", crypto.randomUUID());
        if (recordedDurationSeconds !== null) {
          form.append("duration_seconds", recordedDurationSeconds.toFixed(3));
          recordedDurationSeconds = null;
        }
        const response = await api("/api/v1/commands/voice", { method: "POST", body: form });
        ui["transcript-text"].textContent = response.transcript || "—";
        renderAction(response);
        await refreshState();
      } catch (error) { showError(error); }
      finally { setBusy(false); ui["recording-status"].textContent = "마이크 대기"; }
    });
    recordedDurationSeconds = null;
    mediaRecorder.start();
    recordingStartedAt = performance.now();
    ui["record-button"].classList.add("recording");
    ui["record-button"].setAttribute("aria-pressed", "true");
    ui["record-button"].textContent = "녹음 중지";
    ui["recording-status"].textContent = "녹음 중 (최대 15초)";
    recordTimer = window.setTimeout(stopRecording, 15_000);
  } catch (error) { showError(new Error(`마이크를 사용할 수 없습니다: ${error.message}`)); }
});

function addTimelineEvent(event) {
  const item = document.createElement("li");
  const time = document.createElement("time");
  time.textContent = new Date(event.created_at || Date.now()).toLocaleTimeString();
  const text = document.createElement("span");
  text.textContent = ` ${event.event_type}`;
  item.append(time, text);
  ui["audit-timeline"].prepend(item);
  while (ui["audit-timeline"].children.length > 20) ui["audit-timeline"].lastElementChild.remove();
}

function connectEvents() {
  if (sse) sse.close();
  sse = new EventSource("/api/v1/events");
  sse.onopen = () => { ui.connection.textContent = "실시간 연결됨"; ui.connection.className = "status-chip online"; };
  sse.onerror = () => { ui.connection.textContent = "재연결 중"; ui.connection.className = "status-chip offline"; };
  sse.onmessage = (message) => {
    const event = JSON.parse(message.data);
    addTimelineEvent(event);
    if (event.event_type === "voice.transcribed" && event.payload?.transcript) {
      ui["transcript-text"].textContent = event.payload.transcript;
    }
    if (event.action_id === currentActionId && event.event_type === "action.progress") {
      ui["action-progress"].value = Math.max(0, Math.min(100, Number(event.payload.percent || 0)));
    }
    if (["action.status_changed", "execution.completed", "execution.failed", "safety.stop", "safety.emergency_stop", "device.state_changed"].includes(event.event_type)) refreshState();
  };
}

async function initialize() {
  try {
    const [ready, devices, capabilities, audit] = await Promise.all([
      api("/ready"), api("/api/v1/devices"), api("/api/v1/capabilities"), api("/api/v1/audit/events?limit=20")
    ]);
    ui.connection.textContent = ready.status === "ready" ? "준비됨" : "준비 확인 필요";
    ui.connection.className = `status-chip ${ready.status === "ready" ? "online" : "offline"}`;
    for (const device of devices.items || devices) {
      const option = document.createElement("option"); option.value = device.device_id || device.id; option.textContent = option.value;
      ui["device-select"].append(option);
    }
    const defaultDevice = (devices.items || devices).find((device) => device.enabled && device.adapter_type === "simulator")
      || (devices.items || devices).find((device) => device.enabled);
    if (defaultDevice) ui["device-select"].value = defaultDevice.device_id || defaultDevice.id;
    for (const capability of capabilities.items || capabilities) {
      const item = document.createElement("li");
      item.textContent = `${capability.id || capability.capability_id} · ${capability.risk_level || capability.riskLevel}`;
      item.className = (capability.risk_level || capability.riskLevel) === "MOTION" ? "risk-motion" : "risk-read";
      ui["capability-list"].append(item);
    }
    for (const event of (audit.items || audit).slice().reverse()) addTimelineEvent(event);
    await refreshState();
    connectEvents();
  } catch (error) { showError(error); ui.connection.textContent = "연결 실패"; ui.connection.className = "status-chip offline"; }
}

ui["device-select"].addEventListener("change", refreshState);
initialize();
