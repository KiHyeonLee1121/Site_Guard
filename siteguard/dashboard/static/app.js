"use strict";

const $ = id => document.getElementById(id);
const canvas = $("overlay"), ctx = canvas.getContext("2d"), image = $("frame");
const colors = {1: "#7ce0af", 2: "#f5c26d", 3: "#fb8784"};
const unavailable = "—";
const sourceNames = {mock: "모의 입력", video: "저장 영상", camera: "실시간 카메라"};
const trackStates = {IDLE: "대기", OBSERVING: "관찰", DWELLING: "체류", CLEARING: "해제 확인", WARNING: "주의", CRITICAL: "핵심 경고"};
const connectionStates = {online: "연결됨", offline: "연결 끊김", connecting: "연결 중", mock: "모의 장치",
  disabled: "사용 안 함", queued: "전송 대기", waiting_for_gateway: "수신 노트북 연결 대기"};
let status = {}, roi = {revision: 0, zones: []}, draft = null, draftRevision, selected = null, dragging = -1;
const openPolygons = new Set();
const maxVertices = 64;
let roiLoaded = false, roiSaving = false, pointerPreview = null;
const roiButtons = [...document.querySelectorAll("[data-editor-roi]")];
const navigation = [...document.querySelectorAll(".nav a")];
const trends = {
  fps: {samples: [], minimumRange: 1},
  latency: {samples: [], minimumRange: 60},
  temperature: {samples: [], minimumRange: 2}
};
let statusAvailable = false, controlPending = false, statusVersion = 0;
let streamOpen = false, streamReady = false, retryStreamAt = 0, streamTimeout;
let lastEvents = null, controlError = "", eventRequest = 0, eventTimer;
const kstFormatter = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'
});
function eventTime(value) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? kstFormatter.format(date) : unavailable;
}
function eventCategory(event) {
  const roi = /^roi[123]$/.test(event.category || '') ? event.category.slice(-1) : undefined;
  if (event.kind === 'pir_clear') return 'PIR 센서 감지 안 됨';
  if (event.kind === 'pir_motion') return 'PIR 센서 감지됨 · ROI 확인 중';
  if ([1, 2, 3].includes(Number(roi))) {
    const prefix = event.pir === true ? 'PIR 감지됨' : event.pir === false ? 'PIR 미감지·촬영 유지 중'
      : event.pir === null ? 'PIR 확인 중' : '기존 기록';
    return `${prefix} · ROI ${roi} 침범`;
  }
  return {pir_idle: 'PIR 센서 감지 안 됨', pir_detected: 'PIR 센서 감지됨'}[event.category] || '장치·상세 기록';
}

async function get(path, options) {
  const response = await fetch(path, {cache: "no-store", ...options});
  if (response.ok) return response.json();
  const payload = await response.json().catch(() => null);
  throw new Error(payload?.error || `HTTP ${response.status}`);
}
function text(id, value) {
  const node = $(id), next = String(value);
  if (node.textContent !== next) node.textContent = next;
}
function indicator(id, value, tone = "neutral") {
  text(id, value);
  $(id).dataset.tone = tone;
}
function measure(value, suffix, digits = 0) {
  return Number.isFinite(value) ? `${Number(value.toFixed(digits))}${suffix}` : unavailable;
}
function updateNavigation() {
  const current = navigation.find(link => link.hash === location.hash) || navigation[0];
  navigation.forEach(link => {
    if (link === current) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}
window.addEventListener("hashchange", updateNavigation);
updateNavigation();

function drawTrend(name, value) {
  const {samples, minimumRange} = trends[name];
  const chart = $(`${name}-trend`);
  const pen = chart.getContext("2d");
  const {width, height} = chart;
  pen.clearRect(0, 0, width, height);
  if (!Number.isFinite(value)) {
    samples.length = 0;
    return;
  }
  samples.push(value);
  if (samples.length > 24) samples.shift();
  const low = Math.min(...samples), high = Math.max(...samples);
  const range = Math.max(minimumRange, high - low);
  const middle = (low + high) / 2;
  const step = (width - 12) / Math.max(7, samples.length - 1);
  const points = samples.map((sample, index) => [
    width - 6 - step * (samples.length - 1 - index),
    height / 2 - (sample - middle) * (height - 20) / range
  ]);
  const [startX, startY] = points[0], [endX, endY] = points[points.length - 1];
  const palette = getComputedStyle(chart);
  pen.beginPath();
  pen.moveTo(startX, startY);
  points.slice(1).forEach(([x, y]) => pen.lineTo(x, y));
  pen.strokeStyle = palette.getPropertyValue("--trend").trim();
  pen.lineWidth = 2.5;
  pen.lineJoin = "round";
  pen.stroke();
  pen.lineTo(endX, height);
  pen.lineTo(startX, height);
  pen.closePath();
  pen.fillStyle = palette.getPropertyValue("--trend-fill").trim();
  pen.fill();
  pen.beginPath();
  pen.arc(endX, endY, 3.4, 0, Math.PI * 2);
  pen.fillStyle = pen.strokeStyle;
  pen.fill();
}
function showUsage(id, value) {
  const meter = $(id);
  meter.hidden = !Number.isFinite(value);
  if (!meter.hidden) meter.value = Math.max(0, Math.min(100, value));
}
function memoryAmount(bytes) {
  if (!Number.isFinite(bytes)) return unavailable;
  return bytes >= 1024 ** 3 ? measure(bytes / 1024 ** 3, " GiB", 1) : measure(bytes / 1024 ** 2, " MiB");
}
function uptime(sec) {
  if (!Number.isFinite(sec)) return unavailable;
  const minutes = Math.max(0, Math.floor(sec / 60));
  const hours = Math.floor(minutes / 60);
  if (hours >= 24) return `${Math.floor(hours / 24)}일 ${hours % 24}시간`;
  if (hours) return `${hours}시간 ${minutes % 60}분`;
  return minutes ? `${minutes}분` : `${Math.floor(Math.max(sec, 0))}초`;
}
function rows(id, labels) {
  const target = $(id);
  target.replaceChildren(...labels.map(([label, value]) => {
    const div = document.createElement("div"), dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = label; dd.textContent = value;
    div.append(dt, dd);
    return div;
  }));
}
function table(id, records, blank, cols) {
  const tableRows = records.length ? records : [[blank]];
  $(id).replaceChildren(...tableRows.map(record => {
    const row = document.createElement("tr");
    record.forEach(value => {
      const cell = document.createElement("td");
      if (!records.length) cell.colSpan = cols;
      if (value instanceof HTMLElement) cell.append(value);
      else cell.textContent = value;
      row.append(cell);
    });
    return row;
  }));
}
function draw() {
  const {width: w, height: h} = canvas;
  ctx.clearRect(0, 0, w, h);
  const weight = Math.max(2, w / 280);
  for (const zone of (draft || roi.zones)) {
    if (!zone.points.length) continue;
    const open = openPolygons.has(zone.level);
    ctx.beginPath();
    zone.points.forEach(([x, y], i) => i ? ctx.lineTo(x * w, y * h) : ctx.moveTo(x * w, y * h));
    ctx.strokeStyle = colors[zone.level];
    ctx.fillStyle = colors[zone.level] + "24";
    ctx.lineWidth = weight;
    if (!open) {
      ctx.closePath();
      ctx.fill();
    }
    ctx.stroke();
    if (open && selected === zone && pointerPreview) {
      const [lastX, lastY] = zone.points[zone.points.length - 1];
      ctx.save();
      ctx.setLineDash([weight * 3, weight * 2]);
      ctx.beginPath();
      ctx.moveTo(lastX * w, lastY * h);
      ctx.lineTo(pointerPreview[0] * w, pointerPreview[1] * h);
      ctx.stroke();
      ctx.restore();
    }
    if (draft && selected === zone) {
      zone.points.forEach(([x, y], i) => {
        if (open && i === 0 && zone.points.length >= 3) {
          ctx.beginPath();
          ctx.arc(x * w, y * h, weight * 5.5, 0, 2 * Math.PI);
          ctx.stroke();
        }
        ctx.beginPath();
        ctx.arc(x * w, y * h, weight * 3.5, 0, 2 * Math.PI);
        ctx.fillStyle = colors[zone.level];
        ctx.fill();
        ctx.fillStyle = "#0a121b";
        ctx.font = `bold ${Math.max(9, w / 85)}px system-ui`;
        ctx.fillText(i + 1, x * w - weight * 1.4, y * h + weight * 1.6);
      });
    }
  }
  if (draft || !statusAvailable || !status.inference?.active || (!streamReady && status.source !== "mock")) return;
  for (const item of status.objects || []) {
    if (!item.visible) continue;
    const [x1, y1, x2, y2] = item.bbox;
    const color = colors[item.roi] || "#dfe9f3";
    ctx.strokeStyle = color;
    ctx.lineWidth = weight;
    ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    const fontSize = Math.max(15, w / 42);
    ctx.font = `700 ${fontSize}px system-ui`;
    const label = `${String(item.class_name).toUpperCase()} #${item.id}  ${measure(item.confidence * 100, "%")}`;
    const labelWidth = ctx.measureText(label).width + fontSize;
    const labelHeight = fontSize * 1.55;
    const labelX = Math.max(0, Math.min(x1, w - labelWidth));
    const labelY = y1 >= labelHeight ? y1 - labelHeight : Math.max(0, y1);
    ctx.fillStyle = "#0b121a";
    ctx.fillRect(labelX, labelY, labelWidth, labelHeight);
    ctx.fillStyle = color;
    ctx.fillText(label, labelX + fontSize / 2, labelY + fontSize * 1.12);
  }
}
function renderStatus(s) {
  text("mode", sourceNames[s.source] || "연결 상태 확인 중");
  const camera = s.camera || {};
  const sleeping = camera.mode === 'pir' && !camera.active;
  if (sleeping && s.running) indicator('health', camera.pir == null ? 'PIR 연결 확인 대기' : 'PIR 미감지 · 카메라 절전');
  else if (camera.state === 'holding' && s.running) indicator('health', `PIR 미감지 · ${Math.ceil(camera.shutdown_in_sec || 0)}초 후 절전`, 'warn');
  else if (s.has_image && s.running) indicator("health", "영상 입력 중", "ok");
  else if (s.source === "mock" && s.running) indicator("health", "모의 입력 중", "ok");
  else if (s.running === false) indicator("health", s.source === "video" ? "저장 영상 재생 종료" : "영상 처리 종료");
  else if (s.source === "camera") indicator("health", "카메라 연결 대기", "warn");
  else indicator("health", "영상 입력 대기");
  if (s.width && s.height && (canvas.width !== s.width || canvas.height !== s.height)) {
    canvas.width = s.width;
    canvas.height = s.height;
  }
  if (s.width && s.height) $("viewport").style.setProperty("--frame-ratio", s.width / s.height);
  text("resolution", s.width && s.height ? `${s.width} × ${s.height}` : "");
  if (sleeping) text('empty-frame-message', camera.pir == null ? 'PIR 센서 연결을 확인하는 중입니다' : 'PIR 감지 시 카메라가 켜집니다');
  else if (s.has_image && (s.running || s.source === "video")) text("empty-frame-message", "영상 연결 중");
  else if (s.source === "camera") text("empty-frame-message", "카메라 영상 없음");
  else if (s.source === "mock") text("empty-frame-message", "모의 영상 없이 추적 정보 표시");
  else text("empty-frame-message", s.running === false ? "영상 처리 종료" : "영상 입력 대기");
  renderInference(s.inference);
  renderSystem(s.system);
  const hardware = s.hardware || {};
  const level = s.output?.level;
  indicator("alert", ["감시", "주의", "핵심 경고"][level] || "확인 중", ["ok", "warn", "error"][level]);
  const queued = typeof s.queued === "number" ? s.queued : s.queued?.pending;
  const actuator = [["Arduino", connectionStates[hardware.connection] || hardware.connection || unavailable]];
  if (hardware.actuation) {
    const actuation = {calibration_required: "현장 ROI 저장 대기", paused: "일시 정지", ready: "준비됨"};
    actuator.push(["자동 경고", actuation[hardware.actuation] || unavailable]);
  }
  const led = {solid: "켜짐", blink: "점멸", off: "꺼짐"}[hardware.led_mode] || measure(hardware.brightness, "%");
  const speaker = hardware.audio_playing ? "재생 중" : hardware.audio_pending ? "재생 대기"
    : hardware.audio_fault ? "장치 오류" : hardware.audio_ready === false ? "준비 대기"
    : {on: "켜짐", off: "꺼짐"}[hardware.sound] || hardware.sound || unavailable;
  const cameraName = {active: 'PIR 감지 · 촬영 중', holding: `${Math.ceil(camera.shutdown_in_sec || 0)}초 후 절전`,
    sleeping: '절전 중', waiting_pir: 'PIR 연결 대기'}[camera.state];
  rows("devices", [...actuator, ...(cameraName ? [['카메라', cameraName]] : []), ["LED", led], ["스피커", speaker],
    ["PIR", hardware.pir == null ? "확인 대기" : hardware.pir ? "감지" : "대기"],
    ["이벤트 전송", connectionStates[s.cloud] || s.cloud || unavailable], ["미전송 이벤트", queued ?? unavailable],
    ["이벤트 저장 오류", s.storage_errors ?? unavailable]]);
  const emptyTrack = s.inference?.enabled === false ? "추론이 꺼져 있습니다" : "감지된 객체 없음";
  table("tracks", (s.inference?.active ? s.objects || [] : []).map(o => [
    `#${o.id}`, String(o.class_name).toUpperCase(), o.visible ? measure(o.confidence * 100, "%") : "누락 중",
    o.roi ? `ROI ${o.roi}` : "외부", Number.isFinite(o.dwell) ? `${o.dwell.toFixed(1)}초` : unavailable,
    trackStates[o.state] || o.state || unavailable
  ]), emptyTrack, 6);
}
function renderInference(inference = {}) {
  const toggle = $("inference-toggle");
  const enabled = inference.enabled === true;
  toggle.disabled = controlPending || typeof inference.enabled !== "boolean";
  toggle.setAttribute("aria-pressed", String(enabled));
  text("inference-toggle-label", controlPending ? "변경 중…" : enabled ? "추론 끄기" : "추론 켜기");
  if (inference.state === "stopped") indicator("inference-state", "종료");
  else if (inference.state === "error" || (enabled && inference.error)) indicator("inference-state", "추론 오류", "error");
  else if (enabled && inference.active === true) indicator("inference-state", "실행 중", "ok");
  else if (inference.enabled === false) indicator("inference-state", "꺼짐");
  else if (enabled) {
    const waiting = {starting: "시작 중", waiting_camera: "카메라 연결 대기", sleeping: 'PIR 감지 대기 · 절전'};
    indicator("inference-state", waiting[inference.state] || "입력 대기", "warn");
  }
  else indicator("inference-state", "상태 확인 불가");
  const backend = inference.backend || (typeof inference.enabled === "boolean" && status.backend);
  text("inference-backend", {onnx: "ONNX Runtime", tensorrt: "TensorRT"}[backend] || backend || unavailable);
  text("fps", inference.active ? measure(inference.fps, " FPS", 1) : unavailable);
  text("latency", inference.active ? measure(inference.latency_ms, " ms", 1) : unavailable);
}
function renderSystem(system = {}) {
  const fields = ["cpu_pct", "gpu_pct", "memory_used_bytes", "memory_total_bytes", "temperature_c", "uptime_sec"];
  text("telemetry-status", fields.some(field => Number.isFinite(system[field])) ? "" : "측정값 없음");
  text("cpu", measure(system.cpu_pct, "%"));
  text("gpu", measure(system.gpu_pct, "%"));
  const memory = [system.memory_used_bytes, system.memory_total_bytes].filter(Number.isFinite).map(memoryAmount);
  text("memory", memory.length ? memory.join(" / ") : unavailable);
  showUsage("cpu-meter", system.cpu_pct);
  showUsage("gpu-meter", system.gpu_pct);
  showUsage("memory-meter", system.memory_total_bytes > 0 ? system.memory_used_bytes / system.memory_total_bytes * 100 : NaN);
  text("temperature", measure(system.temperature_c, " °C", 1));
  text("uptime", uptime(system.uptime_sec));
}
function inferenceMessage(value) {
  text("inference-message", value || "");
  $("inference-message").hidden = !value;
}
$("inference-toggle").onclick = async () => {
  if (!statusAvailable || controlPending || typeof status.inference?.enabled !== "boolean") return;
  const enabled = !status.inference.enabled;
  controlPending = true;
  controlError = "";
  statusVersion += 1;
  renderInference(status.inference);
  inferenceMessage("");
  try {
    await get("/api/inference", {method: "PUT", headers: {"Content-Type": "application/json", "X-SiteGuard-Control": "1"},
      body: JSON.stringify({enabled})});
    statusVersion += 1;
    await refreshStatus();
  } catch (error) {
    controlError = error.message;
  } finally {
    controlPending = false;
    renderInference(statusAvailable ? status.inference : undefined);
    inferenceMessage(controlError || status.inference?.error);
  }
};
function closeStream() {
  window.clearTimeout(streamTimeout);
  streamOpen = streamReady = false;
  image.removeAttribute("src");
  image.hidden = true;
  $("empty-frame").hidden = false;
}
function streamFailure() {
  if (!streamOpen) return;
  closeStream();
  retryStreamAt = Date.now() + 3500;
  text("empty-frame-message", "영상 다시 연결 중");
  draw();
}
image.onload = () => {
  if (!streamOpen) return;
  window.clearTimeout(streamTimeout);
  streamReady = true;
  image.hidden = false;
  $("empty-frame").hidden = true;
  draw();
};
image.onerror = streamFailure;
function updateImage() {
  if (!statusAvailable || !status.has_image || (!status.running && status.source !== "video")) {
    if (streamOpen) closeStream();
    retryStreamAt = 0;
    return;
  }
  if (streamOpen || Date.now() < retryStreamAt) return;
  streamOpen = true;
  image.src = `/api/stream.mjpg?t=${Date.now()}`;
  streamTimeout = window.setTimeout(streamFailure, 8000);
}
function refreshROIInfo() {
  text("roi-info", roi.zones.map(z => `ROI ${z.level} ${z.name}`).join(" · ") || "저장된 구역 없음");
}
async function loadROI() {
  roi = await get("/api/roi");
  roiLoaded = true;
  refreshROIInfo();
  renderPolygonEditor();
}
function renderPolygonEditor() {
  const open = Boolean(selected && openPolygons.has(selected.level));
  const count = selected?.points.length ?? 0;
  roiButtons.forEach(button => { button.disabled = !roiLoaded || roiSaving; });
  $("edit").disabled = !roiLoaded || roiSaving;
  $("editor").disabled = roiSaving;
  $("finish-polygon").disabled = !open || count < 3;
  $("undo").disabled = !open || count === 0;
  $("delete").disabled = !open && count === 0;
  $("save").disabled = openPolygons.size > 0 || roiSaving;
  $("viewport").classList.toggle("drawing", open);
  $("polygon-progress").hidden = !open;
  if (open) text("polygon-progress", count < 3
    ? `ROI ${selected.level} · 꼭짓점 ${count}개 · 3개 이상 찍으세요`
    : `ROI ${selected.level} · 꼭짓점 ${count}개 · 첫 점을 눌러 닫기`);
}
function pick() {
  const level = Number($("zone-level").value);
  selected = draft.find(z => z.level === level);
  pointerPreview = null;
  if (!selected) {
    selected = {level, name: `ROI ${level}`, points: []};
    draft.push(selected);
    openPolygons.add(level);
    $("viewport").scrollIntoView({block: "nearest"});
  }
  $("zone-name").value = selected.name;
  roiButtons.forEach(button => button.setAttribute("aria-pressed", String(Number(button.dataset.editorRoi) === level)));
  const unfinished = [...openPolygons].sort().map(level => `ROI ${level}`).join(", ");
  text("roi-message", unfinished ? `${unfinished}의 모양을 닫으면 저장할 수 있습니다.`
    : `ROI ${selected.level} 편집 중`);
  renderPolygonEditor();
  draw();
}
function startEditor() {
  draft = JSON.parse(JSON.stringify(roi.zones));
  draftRevision = roi.revision;
  openPolygons.clear();
  $("editor").hidden = false;
  $("viewport").classList.add("editing");
  $("edit").setAttribute("aria-expanded", "true");
  text("edit-label", "닫기");
  pick();
}
function closeEditor() {
  draft = selected = null;
  openPolygons.clear();
  pointerPreview = null;
  roiButtons.forEach(button => button.setAttribute("aria-pressed", "false"));
  dragging = -1;
  $("editor").hidden = true;
  $("viewport").classList.remove("editing");
  $("edit").setAttribute("aria-expanded", "false");
  text("edit-label", "편집");
  text("roi-message", "");
  renderPolygonEditor();
  draw();
}
function point(event) {
  const box = canvas.getBoundingClientRect();
  return [Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)),
          Math.min(1, Math.max(0, (event.clientY - box.top) / box.height))];
}
function vertexAt(position) {
  const box = canvas.getBoundingClientRect();
  return selected.points.findIndex(([x, y]) =>
    Math.hypot((x - position[0]) * box.width, (y - position[1]) * box.height) < 12);
}
function finishPolygon() {
  if (!openPolygons.has(selected.level) || selected.points.length < 3) return;
  openPolygons.delete(selected.level);
  pick();
  if (!openPolygons.size) text("roi-message", "모양을 닫았습니다. 꼭짓점을 옮기거나 저장할 수 있습니다.");
}
$("edit").onclick = () => draft ? closeEditor() : startEditor();
roiButtons.forEach(button => {
  button.onclick = () => {
    $("zone-level").value = button.dataset.editorRoi;
    if (draft) pick();
    else startEditor();
  };
});
$("zone-level").onchange = pick;
$("zone-name").oninput = () => { selected.name = $("zone-name").value; };
$("undo").onclick = () => {
  selected.points.pop();
  pointerPreview = null;
  renderPolygonEditor();
  draw();
};
$("redraw").onclick = () => {
  openPolygons.add(selected.level);
  selected.points = [];
  pick();
  $("viewport").scrollIntoView({block: "nearest"});
};
$("finish-polygon").onclick = finishPolygon;
$("delete").onclick = () => {
  openPolygons.delete(selected.level);
  selected.points = [];
  pick();
  if (!openPolygons.size) text("roi-message", "저장하면 선택한 구역이 삭제됩니다.");
};
$("reload").onclick = async () => {
  try { await loadROI(); startEditor(); text("roi-message", "저장된 구역을 불러왔습니다."); }
  catch (error) { text("roi-message", error.message); }
};
$("save").onclick = async () => {
  if (!draft || roiSaving || openPolygons.size) return;
  roiSaving = true;
  renderPolygonEditor();
  try {
    const zones = draft.filter(z => z.points.length);
    await get("/api/roi", {method: "PUT", headers: {"Content-Type": "application/json", "X-SiteGuard-ROI": "1"},
      body: JSON.stringify({zones, revision: draftRevision})});
    await loadROI();
    closeEditor();
    text("roi-message", "ROI를 저장했습니다. 다음 추론 프레임부터 적용됩니다.");
  } catch (error) {
    const geometryErrors = {
      "Polygon edges must not intersect": "변이 서로 교차합니다. 꼭짓점을 옮겨 교차를 풀어 주세요.",
      "Adjacent edges must not overlap": "인접한 변이 겹칩니다. 꼭짓점의 위치를 바꿔 주세요.",
      "Polygon needs distinct vertices and nonzero area": "서로 다른 꼭짓점으로 면적이 있는 모양을 그려 주세요."
    };
    text("roi-message", geometryErrors[error.message] || error.message);
  } finally {
    roiSaving = false;
    renderPolygonEditor();
  }
};
canvas.onpointerdown = event => {
  if (!selected || roiSaving || event.button !== 0) return;
  if (!streamReady && status.source !== "mock") {
    text("roi-message", "영상이 연결되면 화면을 클릭할 수 있습니다.");
    return;
  }
  const position = point(event), vertex = vertexAt(position);
  if (openPolygons.has(selected.level)) {
    if (vertex === 0 && selected.points.length >= 3) {
      finishPolygon();
    } else if (vertex < 0 && selected.points.length < maxVertices) {
      selected.points.push(position);
      pointerPreview = null;
      renderPolygonEditor();
      draw();
    }
    return;
  }
  dragging = vertex;
  if (dragging >= 0) canvas.setPointerCapture(event.pointerId);
};
canvas.onpointermove = event => {
  if (!selected || roiSaving) return;
  const position = point(event);
  if (openPolygons.has(selected.level) && selected.points.length) {
    pointerPreview = selected.points.length >= 3 && vertexAt(position) === 0 ? selected.points[0] : position;
  } else if (dragging >= 0) {
    selected.points[dragging] = position;
  } else return;
  draw();
};
canvas.onpointerleave = () => {
  if (!pointerPreview) return;
  pointerPreview = null;
  draw();
};
canvas.onpointerup = canvas.onpointercancel = canvas.onlostpointercapture = () => { dragging = -1; };

async function refreshStatus() {
  const version = statusVersion;
  const next = await get("/api/status");
  if (version !== statusVersion) return;
  status = next;
  statusAvailable = true;
  renderStatus(status);
  drawTrend("fps", status.inference?.active ? status.inference.fps : null);
  drawTrend("latency", status.inference?.active ? status.inference.latency_ms : null);
  drawTrend("temperature", status.system?.temperature_c);
  inferenceMessage(controlError || status.inference?.error);
  updateImage();
  draw();
  if (!draft && (!roiLoaded || (status.roi_revision != null && status.roi_revision !== roi.revision))) {
    try { await loadROI(); draw(); }
    catch (error) { text("roi-message", error.message); }
  }
}
async function monitor() {
  const version = statusVersion;
  try { await refreshStatus(); }
  catch (error) {
    if (version === statusVersion) {
      statusAvailable = false;
      indicator("health", "서버 연결 끊김", "error");
      indicator("alert", "상태 확인 불가");
      text("mode", "서버 연결 끊김");
      text("empty-frame-message", "서버와 연결할 수 없습니다");
      renderInference();
      renderSystem();
      Object.keys(trends).forEach(name => drawTrend(name, null));
      rows("devices", []);
      table("tracks", [], "추적 정보 확인 불가", 6);
      updateImage();
      draw();
    }
  } finally {
    window.setTimeout(monitor, 1250);
  }
}
const eventNames = {warning: "1차 경고", critical: "높은 단계 경고", cleared: "경고 해제",
  lost: "객체 추적 종료", reannouncement: "재안내", review_required: "관리자 확인",
  pir_motion: "PIR 감지됨", pir_clear: "PIR 감지 안 됨", output: "장치 명령",
  roi_intrusion: '구역 진입', camera_wake: '카메라 켜짐', camera_sleep: '카메라 절전 전환',
  camera_stale: '카메라 입력 끊김', camera_recovered: '카메라 입력 복구'};
const delivery = {pending: "전송 대기", sent: "전송 완료", disabled: "사용 안 함"};
function clipLink(event) {
  if (!(event.clip_available ?? event.has_clip ?? event.clip)) return null;
  const link = document.createElement("a");
  link.className = "event-link";
  link.href = `/api/events/${encodeURIComponent(event.id)}/clip`;
  link.textContent = "영상 받기";
  link.download = "";
  return link;
}
async function showEvent(identifier) {
  const pane = $("event-detail");
  pane.dataset.eventId = identifier;
  pane.hidden = false;
  text("event-json", "이벤트 불러오는 중");
  try {
    const data = await get(`/api/events/${encodeURIComponent(identifier)}`);
    if (pane.dataset.eventId === identifier) text("event-json", JSON.stringify({
      '발생 시각 (한국 시간)': eventTime(data.utc), '이벤트 구분': eventCategory(data), ...data
    }, null, 2));
  } catch (error) {
    if (pane.dataset.eventId === identifier) text("event-json", error.message);
  }
}
$("close-event").onclick = () => {
  const pane = $("event-detail");
  delete pane.dataset.eventId;
  pane.hidden = true;
};
async function eventList() {
  window.clearTimeout(eventTimer);
  const request = ++eventRequest;
  const category = $('event-category').value;
  try {
    const result = await get('/api/events' + (category ? `?category=${encodeURIComponent(category)}` : ''));
    if (request !== eventRequest) return;
    const current = category + JSON.stringify(result.events);
    if (current === lastEvents) return;
    table("events", result.events.map(event => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "event-link";
      button.textContent = eventNames[event.kind] || event.kind;
      button.onclick = () => showEvent(event.id);
      return [eventTime(event.utc), eventCategory(event), button,
        event.track ? `#${event.track.track_id} ${String(event.track.class_name).toUpperCase()}` : unavailable,
        event.arduino_response ? event.arduino_response.ok ? "응답 확인" : "오류" : unavailable,
        delivery[event.cloud_status] || event.cloud_status || unavailable,
        clipLink(event) || (event.clip_pending ? "저장 중" : unavailable)];
    }), "이 분류에 기록된 이벤트 없음", 7);
    lastEvents = current;
  } catch (error) {
    if (request !== eventRequest) return;
    lastEvents = null;
    table("events", [], error.message, 7);
  } finally {
    if (request === eventRequest) eventTimer = window.setTimeout(eventList, 5000);
  }
}
$('event-category').onchange = () => { lastEvents = null; eventList(); };
Promise.all([loadROI().then(draw), get("/api/policy").then(p => rows("policy", [
  ["사람 체류", `${p.dwell.person}초`], ["개 체류", `${p.dwell.dog}초`], ["핵심 구역 체류", `${p.critical_dwell}초`],
  ["해제 확인", `${p.clear_sec}초`], ["재안내 간격", `${p.repeat_sec}초`],
  ["최대 재안내", `${p.max_repeats}회`], ["동일 단계 우선", p.person_first ? "사람" : "개"]
]))]).catch(error => text("roi-message", error.message));
monitor();
eventList();
