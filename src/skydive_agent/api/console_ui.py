"""Zero-build HTML5 Live Console (`/console` and `/phone`) for Android Phone & Windows/Desktop control.

Connects directly to `/v1/session` WebSocket:
  - Live Phone / Windows / macOS screen mirror (`/v1/device/screenshot.jpg`) with SVG ink & touch-ripple overlay
  - One-click target switching (`Android Phone (ADB)` / `Windows` / `macOS` / `Auto`) + ADB device picker
  - Hold to record locally, release to submit one 16 kHz voice message
  - `Esc` instant stop, direct click-to-tap on the phone mirror, and live transcript / action feed
"""
from __future__ import annotations

CONSOLE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MiniSkydive · Phone & Desktop Live Console</title>
<style>
  :root {
    --bg: #0b0f19;
    --panel: #131a2a;
    --border: #243049;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --green: #34d399;
    --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    background: var(--bg); color: var(--text); height: 100vh; display: flex; flex-direction: column;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 10px 18px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15px; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; font-size: 12px; font-weight: 600; background: #1e293b; border: 1px solid var(--border);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--green); }
  .dot.working { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
  .dot.paused { background: var(--muted); }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  select, input, button {
    background: #1a2336; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 6px 11px; font-size: 13px; outline: none;
  }
  button { cursor: pointer; font-weight: 600; transition: 0.15s; }
  button:hover { border-color: var(--accent); }
  button.primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
  button.danger { background: #dc2626; border-color: #f87171; color: #fff; }
  #micBtn { touch-action: none; user-select: none; -webkit-user-select: none; }
  button.mic-on { background: #059669; border-color: #34d399; color: #fff; }
  main { flex: 1; display: grid; grid-template-columns: 1fr 360px; min-height: 0; }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
  .stage {
    position: relative; display: flex; align-items: center; justify-content: center;
    padding: 16px; overflow: hidden; background: radial-gradient(circle at center, #131c2e 0%, #090d16 100%);
  }
  .screen-wrap {
    position: relative; max-width: 100%; max-height: 100%; display: flex;
    border-radius: 14px; overflow: hidden; border: 1px solid var(--border);
    box-shadow: 0 18px 50px rgba(0,0,0,0.55);
  }
  #screenImg {
    display: block; max-width: 100%; max-height: calc(100vh - 145px);
    width: auto; height: auto; user-select: none;
  }
  #inkSvg {
    position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none;
  }
  #captionBox {
    position: absolute; bottom: 18px; left: 50%; transform: translateX(-50%);
    background: rgba(15, 23, 42, 0.88); backdrop-filter: blur(10px);
    border: 1px solid rgba(56, 189, 248, 0.45); border-radius: 12px;
    padding: 8px 16px; font-size: 14px; max-width: 82%; text-align: center;
    display: none; pointer-events: none;
  }
  .sidebar {
    background: var(--panel); border-left: 1px solid var(--border);
    display: flex; flex-direction: column; min-height: 0;
  }
  .log { flex: 1; overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 8px; font-size: 13px; }
  .msg { padding: 8px 10px; border-radius: 9px; background: #1a2336; border: 1px solid #243049; line-height: 1.45; word-break: break-word; }
  .msg.user { border-color: #0284c7; background: #0c243d; }
  .msg.say { border-color: #059669; background: #092622; }
  .msg .meta { font-size: 11px; color: var(--muted); margin-bottom: 2px; }
  footer {
    display: flex; gap: 8px; padding: 10px 12px; border-top: 1px solid var(--border); background: #0f1624;
  }
  footer input { flex: 1; padding: 9px 12px; font-size: 14px; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>🪂 MiniSkydive Console</span>
    <span class="badge"><span id="statusDot" class="dot"></span><span id="statusText">CONNECTING</span></span>
  </div>
  <div class="controls">
    <label style="font-size:12px;color:var(--muted)">Target:</label>
    <select id="targetSelect">
      <option value="auto">Auto (Host Desktop)</option>
      <option value="android">📱 Android Phone (ADB)</option>
      <option value="windows">🪟 Windows Desktop</option>
      <option value="macos">🍎 macOS Desktop</option>
    </select>
    <select id="serialSelect" title="ADB Device Serial">
      <option value="">Auto ADB Device</option>
    </select>
    <button id="refreshDevBtn" title="Refresh ADB devices">↻</button>
    <button id="micBtn" title="Hold up to 20 seconds. Release to send, Esc to cancel.">🎙 Hold to talk</button>
    <button id="stopBtn" class="danger" style="display:none">■ Stop (Esc)</button>
  </div>
</header>
<main>
  <div class="stage">
    <div class="screen-wrap" id="screenWrap">
      <img id="screenImg" alt="Device Live Screen" src="/v1/device/screenshot.jpg" />
      <svg id="inkSvg" viewBox="0 0 1000 1000" preserveAspectRatio="none"></svg>
      <div id="captionBox"></div>
    </div>
  </div>
  <aside class="sidebar">
    <div class="log" id="logBox"></div>
    <footer>
      <input id="promptInput" placeholder="Speak or type command (Esc to interrupt)..." autocomplete="off" />
      <button id="sendBtn" class="primary">Send</button>
    </footer>
  </aside>
</main>
<script>
const PALETTE = {
  coral:"#FF685C", amber:"#FFB547", gold:"#F5C451", sky:"#38BDF8", cyan:"#22D3EE",
  mint:"#34D399", emerald:"#10B981", green:"#22C55E", rose:"#F472B6", pink:"#EC4899",
  red:"#EF4444", violet:"#A78BFA", purple:"#9333EA", blue:"#3B82F6", orange:"#FB923C",
  yellow:"#FACC15", white:"#F8FAFC", ink:"#162235", black:"#111827", gray:"#94A3B8"
};
const logBox = document.getElementById("logBox");
const statusDot = document.getElementById("statusDot");
const statusText = document.getElementById("statusText");
const stopBtn = document.getElementById("stopBtn");
const micBtn = document.getElementById("micBtn");
const targetSelect = document.getElementById("targetSelect");
const serialSelect = document.getElementById("serialSelect");
const screenImg = document.getElementById("screenImg");
const inkSvg = document.getElementById("inkSvg");
const captionBox = document.getElementById("captionBox");

let ws = null;
let recording = null;
let captionTimer = null;

function addLog(role, text) {
  if (!text) return;
  const d = document.createElement("div");
  d.className = "msg " + role;
  const t = new Date().toLocaleTimeString();
  d.innerHTML = `<div class="meta">${t} · ${role.toUpperCase()}</div><div></div>`;
  d.lastChild.textContent = text;
  logBox.appendChild(d);
  logBox.scrollTop = logBox.scrollHeight;
}

async function loadDeviceInfo() {
  try {
    const r = await fetch("/v1/device?scan_adb=1");
    const d = await r.json();
    targetSelect.value = d.configured_target || "auto";
    const curSerial = d.adb_serial || "";
    serialSelect.innerHTML = '<option value="">Auto ADB Device</option>';
    for (const dev of (d.adb_devices || [])) {
      const opt = document.createElement("option");
      opt.value = dev.serial;
      opt.textContent = `${dev.serial} (${dev.state})`;
      if (dev.serial === curSerial) opt.selected = true;
      serialSelect.appendChild(opt);
    }
    serialSelect.style.display = (d.resolved_target === "android" || targetSelect.value === "android") ? "" : "none";
  } catch (e) {}
}

async function updateDeviceTarget() {
  const body = { device_target: targetSelect.value, adb_serial: serialSelect.value };
  await fetch("/v1/device", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) });
  await loadDeviceInfo();
  refreshScreen();
  if (ws) ws.close();
}

targetSelect.addEventListener("change", updateDeviceTarget);
serialSelect.addEventListener("change", updateDeviceTarget);
document.getElementById("refreshDevBtn").addEventListener("click", loadDeviceInfo);

let refreshInFlight = false;
function refreshScreen() {
  if (refreshInFlight) return;
  refreshInFlight = true;
  const next = new Image();
  next.onload = () => { screenImg.src = next.src; refreshInFlight = false; };
  next.onerror = () => { refreshInFlight = false; };
  next.src = "/v1/device/screenshot.jpg?t=" + Date.now();
}
setInterval(refreshScreen, 450);

function showCaption(text, ttlMs = 6000) {
  if (!text) return;
  captionBox.textContent = text;
  captionBox.style.display = "block";
  clearTimeout(captionTimer);
  captionTimer = setTimeout(() => { captionBox.style.display = "none"; }, Math.min(20000, Math.max(2000, ttlMs)));
}

function drawInk(data) {
  const shape = (data.shape || "").toLowerCase();
  if (shape === "clear") { inkSvg.innerHTML = ""; captionBox.style.display = "none"; return; }
  const p = data.params || {};
  const ttl = Math.min(20000, Math.max(2500, data.ttl_ms || 10000));
  if (shape === "caption") { showCaption(p.text, ttl); return; }
  const col = (data.color && data.color.startsWith("#")) ? data.color : (PALETTE[(data.color || "").toLowerCase()] || "#FF685C");
  const fw = p.frame_w || 1280, fh = p.frame_h || 832;
  let el = null;
  if (shape === "label") {
    const nx = (p.nx != null ? p.nx : (p.x || 0) / fw) * 1000;
    const ny = (p.ny != null ? p.ny : (p.y || 0) / fh) * 1000;
    el = document.createElementNS("http://www.w3.org/2000/svg", "text");
    el.setAttribute("x", nx); el.setAttribute("y", ny);
    el.setAttribute("fill", col); el.setAttribute("font-size", "26"); el.setAttribute("font-weight", "bold");
    el.textContent = p.text || "";
  } else {
    const rawPts = (p.norm_points && p.norm_points.length)
      ? p.norm_points.map(pt => [pt[0] * 1000, pt[1] * 1000])
      : (p.points || []).map(pt => [pt[0] / fw * 1000, pt[1] / fh * 1000]);
    if (rawPts.length >= 2) {
      el = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
      el.setAttribute("points", rawPts.map(pt => `${pt[0].toFixed(1)},${pt[1].toFixed(1)}`).join(" "));
      el.setAttribute("fill", "none");
      el.setAttribute("stroke", col);
      el.setAttribute("stroke-width", Math.max(3, (p.width || 6) * 1.4));
      el.setAttribute("stroke-linecap", "round");
      el.setAttribute("stroke-linejoin", "round");
      if (shape === "marker") el.setAttribute("stroke-opacity", "0.48");
    }
  }
  if (el) {
    el.style.transition = "opacity 1.5s ease";
    inkSvg.appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 1550); }, ttl);
  }
}

function showRipple(nx, ny) {
  const c = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  c.setAttribute("cx", nx * 1000); c.setAttribute("cy", ny * 1000); c.setAttribute("r", "22");
  c.setAttribute("fill", "none"); c.setAttribute("stroke", "#22D3EE"); c.setAttribute("stroke-width", "5");
  c.style.transition = "all 0.45s ease-out";
  inkSvg.appendChild(c);
  requestAnimationFrame(() => { c.setAttribute("r", "44"); c.style.opacity = "0"; });
  setTimeout(() => c.remove(), 480);
}

function connectWS() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/v1/session`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    ws.send(JSON.stringify({
      type: "session.create",
      data: { client: "MiniSkydive-WebConsole/0.1", live: false, mode: "drive", modes: ["drive", "dry-run"], drive_consent: true }
    }));
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== "string") return;
    const msg = JSON.parse(ev.data);
    const t = msg.type, d = msg.data || {};
    if (t === "computer.label.updated") {
      const lbl = d.detail || d.label || "Listening";
      statusText.textContent = lbl.toUpperCase();
      const working = ["working", "action", "thinking"].includes(lbl.toLowerCase());
      statusDot.className = "dot" + (working ? " working" : (lbl.toLowerCase() === "paused" ? " paused" : ""));
      stopBtn.style.display = working ? "" : "none";
    } else if (t === "ink.draw") {
      drawInk(d);
    } else if (t === "touch.ripple") {
      showRipple(d.nx || 0.5, d.ny || 0.5);
      setTimeout(refreshScreen, 160);
    } else if (t === "say") {
      showCaption(d.text, 7000);
      addLog("say", d.text);
    } else if (t === "input.speech.final" || t === "asr.final") {
      addLog("user", d.text);
    } else if (t === "task.updated" && d.summary) {
      refreshScreen();
    } else if (t === "error") {
      addLog("error", `${d.code || "ERR"}: ${d.message || ""}`);
    }
  };
  ws.onclose = () => {
    endRecording(false);
    statusText.textContent = "RECONNECTING";
    setTimeout(connectWS, 1200);
  };
}

function sendPrompt() {
  const inp = document.getElementById("promptInput");
  const txt = inp.value.trim();
  if (!txt || !ws || ws.readyState !== 1) return;
  endRecording(false);
  addLog("user", txt);
  ws.send(JSON.stringify({ type: "input.text.append", data: { text: txt } }));
  inp.value = "";
}
document.getElementById("sendBtn").addEventListener("click", sendPrompt);
document.getElementById("promptInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendPrompt();
});

function stopNow() {
  endRecording(false);
  inkSvg.innerHTML = "";
  if (ws && ws.readyState === 1) {
    ws.send(JSON.stringify({ type: "computer.input.nack", data: { scope: "user" } }));
  }
}
stopBtn.addEventListener("click", stopNow);
window.addEventListener("keydown", (e) => { if (e.key === "Escape") stopNow(); });

function endRecording(send) {
  const held = recording;
  if (!held) return;
  recording = null;
  clearTimeout(held.timer);
  held.stream?.getTracks().forEach(track => track.stop());
  held.context?.close();
  micBtn.className = "";
  micBtn.textContent = "🎙 Hold to talk";
  if (!send || !held.length || held.socket !== ws || ws.readyState !== 1) return;
  const bytes = new Uint8Array(held.pcm.buffer, 0, held.length * 2);
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  ws.send(JSON.stringify({type: "input.audio.commit", data: {samples: btoa(binary), sample_rate: 16000}}));
}

async function beginRecording(pointer) {
  if (recording || !ws || ws.readyState !== 1) return;
  const held = {pointer, socket: ws, pcm: new Int16Array(16000 * 20), length: 0};
  recording = held;
  micBtn.textContent = "🎙 Starting…";
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, sampleRate: 16000, echoCancellation: true, noiseSuppression: true }
    });
    if (recording !== held) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    held.stream = stream;
    held.context = new (window.AudioContext || window.webkitAudioContext)({sampleRate: 16000});
    const src = held.context.createMediaStreamSource(stream);
    const proc = held.context.createScriptProcessor(512, 1, 1);
    const expire = () => {
      if (recording !== held) return;
      endRecording(false);
      addLog("error", "Recording cancelled: limit is 20 seconds.");
    };
    held.timer = setTimeout(expire, 20000);
    proc.onaudioprocess = event => {
      if (recording !== held) return;
      const input = event.inputBuffer.getChannelData(0);
      if (held.length + input.length > held.pcm.length) return expire();
      for (const sample of input) {
        const value = Math.max(-1, Math.min(1, sample));
        held.pcm[held.length++] = value < 0 ? value * 32768 : value * 32767;
      }
    };
    src.connect(proc);
    proc.connect(held.context.destination);
    micBtn.className = "mic-on";
    micBtn.textContent = "🎙 Release to send";
  } catch (err) {
    if (recording !== held) return;
    endRecording(false);
    addLog("error", "Microphone unavailable: " + err.message);
  }
}
micBtn.addEventListener("pointerdown", event => {
  if (event.button !== 0 || !event.isPrimary || recording) return;
  micBtn.setPointerCapture(event.pointerId);
  beginRecording(event.pointerId);
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
  micBtn.addEventListener(type, event => {
    if (event.pointerId === recording?.pointer) endRecording(type === "pointerup");
  });
}
micBtn.addEventListener("keydown", event => {
  if (event.code === "Space" && !event.repeat) beginRecording("keyboard");
});
micBtn.addEventListener("keyup", event => {
  if (event.code === "Space" && recording?.pointer === "keyboard") endRecording(true);
});
micBtn.addEventListener("blur", () => endRecording(false));
window.addEventListener("blur", () => endRecording(false));
window.addEventListener("pagehide", () => endRecording(false));

loadDeviceInfo();
connectWS();
</script>
</body>
</html>
"""
