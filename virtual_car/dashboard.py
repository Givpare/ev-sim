"""Interactive web dashboard for the virtual car.

Operates the car like a real EV companion app: the user clicks
buttons in the UI which POST to action endpoints (`/api/plug`,
`/api/authorize`, `/api/start`, `/api/stop`, `/api/unplug`,
`/api/target`, `/api/auto-stop`). The car's state is streamed back
to the dashboard via WebSocket.

Routes:
    GET   /                     → cluster HTML page
    GET   /api/state            → current snapshot JSON
    WS    /api/stream           → push snapshot ~2 Hz
    POST  /api/plug             → cable in
    POST  /api/authorize        → { "id_tag": "..." }
    POST  /api/start            → start transaction
    POST  /api/stop             → { "reason": "..." } stop transaction
    POST  /api/unplug           → cable out
    POST  /api/target           → { "target_soc": <0..100> }
    POST  /api/auto-stop        → { "enabled": true|false }
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Protocol

from aiohttp import web

from . import logs as _logs_mod

logger = logging.getLogger(__name__)


class CarActions(Protocol):
    """Subset of `VirtualCar` the dashboard server invokes."""
    async def plug(self) -> dict[str, Any]: ...
    async def authorize(self, id_tag: str | None) -> dict[str, Any]: ...
    async def start(self) -> dict[str, Any]: ...
    async def stop_charging(self, reason: str | None) -> dict[str, Any]: ...
    async def unplug(self) -> dict[str, Any]: ...
    async def set_target_soc(self, target: float) -> dict[str, Any]: ...
    async def set_auto_stop(self, enabled: bool) -> dict[str, Any]: ...


CAR_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EV Companion · Virtual Car</title>
<style>
  :root {
    --bg: #07090d;
    --panel: #10141c;
    --panel-2: #161c26;
    --line: #1f2731;
    --text: #e6edf3;
    --muted: #6a7480;
    --accent: #00d4aa;
    --accent-2: #4d9fff;
    --warn: #ffb347;
    --err: #ff5d5d;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0;
    background: radial-gradient(circle at top, #11171f 0%, #07090d 60%);
    color: var(--text); font-family: 'SF Mono','Roboto Mono',Menlo,Consolas,monospace;
    min-height: 100vh; }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 24px; }
  header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 24px; }
  .badge { display: flex; align-items: center; gap: 12px; }
  .icon { width: 48px; height: 48px; border-radius: 12px;
    background: linear-gradient(135deg, var(--accent-2), var(--accent));
    display: flex; align-items: center; justify-content: center;
    color: #0a0e14; font-weight: 900; font-size: 22px; }
  h1 { margin: 0; font-size: 18px; letter-spacing: 1px; font-weight: 700; }
  .badge p { margin: 2px 0 0; color: var(--muted); font-size: 11px; }
  .conn { display: flex; align-items: center; gap: 10px; padding: 8px 16px;
    background: var(--panel-2); border: 1px solid var(--line); border-radius: 999px;
    font-size: 12px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.on { background: var(--accent); box-shadow: 0 0 12px var(--accent);
    animation: pulse 2s infinite; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

  .cluster { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
  .main-card { grid-column: span 2; background: var(--panel); border: 1px solid var(--line);
    border-radius: 18px; padding: 28px; position: relative; overflow: hidden; }
  .ring-wrap { display: flex; align-items: center; gap: 36px; flex-wrap: wrap; }
  .ring { width: 260px; height: 260px; position: relative; flex-shrink: 0; }
  .ring svg { transform: rotate(-90deg); }
  .ring .track { fill: none; stroke: var(--panel-2); stroke-width: 18; }
  .ring .arc { fill: none; stroke: url(#g); stroke-width: 18; stroke-linecap: round;
    transition: stroke-dashoffset 0.8s ease;
    filter: drop-shadow(0 0 10px rgba(0,212,170,0.4)); }
  .ring-center { position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center; }
  .ring-soc { font-size: 64px; font-weight: 800; letter-spacing: -3px; line-height: 1;
    font-variant-numeric: tabular-nums; }
  .ring-soc-unit { font-size: 18px; color: var(--muted); margin-left: 4px; }
  .ring-label { font-size: 10px; color: var(--muted); letter-spacing: 3px;
    text-transform: uppercase; margin-top: 6px; }

  .right-info { flex: 1; min-width: 240px; }
  .big-row { display: flex; justify-content: space-between; align-items: baseline;
    padding: 14px 0; border-bottom: 1px solid var(--line); }
  .big-row:last-child { border-bottom: none; }
  .big-row .l { font-size: 11px; color: var(--muted); letter-spacing: 2px; text-transform: uppercase; }
  .big-row .v { font-size: 24px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .big-row .v .u { font-size: 12px; color: var(--muted); margin-left: 4px; font-weight: 400; }

  .status-strip { display: flex; gap: 10px; align-items: center;
    padding: 14px 20px; border-radius: 12px;
    background: var(--panel-2); border: 1px solid var(--line);
    font-size: 12px; margin-top: 18px; }
  .pill { padding: 4px 10px; border-radius: 6px; font-size: 10px;
    background: var(--panel-2); color: var(--muted); letter-spacing: 1.5px; font-weight: 700; }
  .pill.idle { background: rgba(106,116,128,0.15); }
  .pill.plugged { background: rgba(255,179,71,0.15); color: var(--warn); }
  .pill.authorized { background: rgba(77,159,255,0.15); color: var(--accent-2); }
  .pill.charging { background: rgba(0,212,170,0.15); color: var(--accent); }
  .pill.finishing { background: rgba(255,179,71,0.15); color: var(--warn); }
  .pill.fault { background: rgba(255,93,93,0.15); color: var(--err); }

  /* Action panel */
  .actions { grid-column: span 2; background: var(--panel); border: 1px solid var(--line);
    border-radius: 14px; padding: 22px; }
  .actions h3 { margin: 0 0 14px; font-size: 11px; color: var(--muted);
    letter-spacing: 2px; text-transform: uppercase; }
  .btn-row { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; }
  button.btn { font-family: inherit; font-size: 12px; font-weight: 700;
    letter-spacing: 1.5px; text-transform: uppercase; cursor: pointer;
    padding: 12px 22px; border-radius: 10px; border: 1px solid var(--line);
    background: var(--panel-2); color: var(--text); transition: all 0.15s;
    min-width: 130px; }
  button.btn:hover:not(:disabled) { border-color: var(--accent); transform: translateY(-1px); }
  button.btn:disabled { opacity: 0.35; cursor: not-allowed; }
  button.btn.primary { background: linear-gradient(135deg, var(--accent-2), var(--accent));
    color: #0a0e14; border-color: transparent; }
  button.btn.primary:hover:not(:disabled) { transform: translateY(-1px);
    box-shadow: 0 4px 16px rgba(0,212,170,0.4); }
  button.btn.danger { background: rgba(255,93,93,0.12); color: var(--err); border-color: rgba(255,93,93,0.4); }
  button.btn.danger:hover:not(:disabled) { background: rgba(255,93,93,0.22); border-color: var(--err); }
  button.btn.warn { background: rgba(255,179,71,0.12); color: var(--warn); border-color: rgba(255,179,71,0.4); }

  .tag-input { display: flex; align-items: center; gap: 0; flex: 1; min-width: 240px;
    background: var(--panel-2); border: 1px solid var(--line); border-radius: 10px;
    overflow: hidden; padding: 0 14px; }
  .tag-input label { font-size: 10px; color: var(--muted); letter-spacing: 2px; margin-right: 12px; }
  .tag-input input { background: transparent; border: none; outline: none;
    color: var(--text); font: inherit; font-size: 14px; flex: 1; padding: 12px 0; }

  .settings { display: flex; gap: 18px; align-items: center; flex-wrap: wrap;
    padding: 14px 0 0; border-top: 1px solid var(--line); margin-top: 16px; }
  .set { display: flex; align-items: center; gap: 10px; font-size: 12px; }
  .set label { color: var(--muted); font-size: 11px; letter-spacing: 1.5px; text-transform: uppercase; }
  .set input[type=number] { background: var(--panel-2); border: 1px solid var(--line);
    border-radius: 6px; padding: 6px 10px; width: 80px; font: inherit; font-size: 13px;
    color: var(--text); outline: none; }
  .set input[type=number]:focus { border-color: var(--accent); }
  .switch { position: relative; width: 38px; height: 22px;
    background: var(--panel-2); border-radius: 999px; cursor: pointer; transition: background 0.2s;
    border: 1px solid var(--line); }
  .switch::after { content: ''; position: absolute; left: 2px; top: 2px;
    width: 16px; height: 16px; border-radius: 50%; background: var(--muted);
    transition: all 0.2s; }
  .switch.on { background: rgba(0,212,170,0.25); border-color: var(--accent); }
  .switch.on::after { left: 18px; background: var(--accent); }

  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
    padding: 20px 22px; }
  .card-label { font-size: 10px; color: var(--muted); letter-spacing: 2px;
    text-transform: uppercase; margin-bottom: 10px; }
  .card-value { font-size: 32px; font-weight: 700; letter-spacing: -1px;
    font-variant-numeric: tabular-nums; }
  .card-value.accent { color: var(--accent); text-shadow: 0 0 16px rgba(0,212,170,0.3); }
  .card-value .u { font-size: 12px; color: var(--muted); margin-left: 4px; font-weight: 400; }
  .card-sub { font-size: 11px; color: var(--muted); margin-top: 8px; }

  .target-bar { margin-top: 12px; height: 4px; background: var(--panel-2);
    border-radius: 999px; overflow: hidden; position: relative; }
  .target-fill { height: 100%; background: linear-gradient(90deg, var(--accent-2), var(--accent));
    transition: width 0.6s ease; }
  .target-mark { height: 4px; margin-top: 2px; position: relative; }
  .target-mark::after { content: '▲'; position: absolute; font-size: 8px; color: var(--accent);
    top: 0; transform: translateX(-50%); left: var(--mark-pos, 0%); }
  .timeline { display: flex; justify-content: space-between; font-size: 10px;
    color: var(--muted); letter-spacing: 1px; margin-top: 4px; }
  .sparkline { margin-top: 12px; height: 60px; background: var(--panel-2);
    border-radius: 10px; padding: 8px; }
  .sparkline svg { width: 100%; height: 100%; }

  .toast-host { position: fixed; bottom: 16px; right: 16px; z-index: 100;
    display: flex; flex-direction: column; gap: 8px; }
  .toast { background: var(--panel); border: 1px solid var(--line);
    border-left: 3px solid var(--accent); padding: 10px 16px;
    border-radius: 8px; font-size: 12px; min-width: 240px;
    box-shadow: 0 4px 16px rgba(0,0,0,0.4); animation: pop 0.3s; }
  .toast.err { border-left-color: var(--err); }
  .toast.warn { border-left-color: var(--warn); }
  @keyframes pop { from { transform: translateY(8px); opacity: 0; } to { transform: none; opacity: 1; } }

  footer { margin-top: 20px; text-align: center; color: var(--muted); font-size: 11px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="badge">
      <div class="icon">🚗</div>
      <div>
        <h1 id="car-name">Virtual EV Companion</h1>
        <p id="car-sub">—</p>
      </div>
    </div>
    <div class="conn">
      <span class="dot" id="conn-dot"></span>
      <span id="conn-text">WAITING FOR LINK</span>
    </div>
    <a href="/logs" target="_blank" style="margin-left:14px;padding:8px 16px;background:var(--panel-2);border:1px solid var(--line);border-radius:999px;color:var(--text);text-decoration:none;font-size:12px;display:flex;align-items:center;gap:8px">📋 Logs</a>
  </header>

  <div class="cluster">
    <div class="main-card">
      <div class="ring-wrap">
        <div class="ring">
          <svg viewBox="0 0 260 260" width="260" height="260">
            <defs>
              <linearGradient id="g" x1="0" y1="0" x2="1" y2="0">
                <stop offset="0%" stop-color="#4d9fff"/>
                <stop offset="100%" stop-color="#00d4aa"/>
              </linearGradient>
              <linearGradient id="g2" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="#00d4aa"/>
                <stop offset="100%" stop-color="#00d4aa" stop-opacity="0"/>
              </linearGradient>
            </defs>
            <circle class="track" cx="130" cy="130" r="105"/>
            <circle class="arc" cx="130" cy="130" r="105" id="ring-arc"
              stroke-dasharray="659.7" stroke-dashoffset="659.7"/>
          </svg>
          <div class="ring-center">
            <div><span class="ring-soc" id="soc-num">—</span><span class="ring-soc-unit">%</span></div>
            <div class="ring-label">STATE OF CHARGE</div>
          </div>
        </div>
        <div class="right-info">
          <div class="big-row"><span class="l">Range Estimate</span>
            <span class="v" id="range">— <span class="u">km</span></span></div>
          <div class="big-row"><span class="l">Energy in Pack</span>
            <span class="v" id="energy-pack">— <span class="u">kWh</span></span></div>
          <div class="big-row"><span class="l">Pack Capacity</span>
            <span class="v" id="cap">— <span class="u">kWh</span></span></div>
        </div>
      </div>
      <div class="status-strip">
        <span class="pill idle" id="state-pill">IDLE</span>
        <span id="state-text">—</span>
        <span style="margin-left:auto" id="tx-text">Transaction: —</span>
      </div>
    </div>

    <div class="actions">
      <h3>Charger</h3>
      <div class="btn-row">
        <label style="flex:1; min-width:240px; display:flex; flex-direction:column; gap:6px">
          <span style="font-size:10px; color:var(--muted); letter-spacing:1.5px">STATION</span>
          <select id="charger-select" style="background:var(--panel-2); border:1px solid var(--line); border-radius:8px; padding:10px 12px; color:var(--text); font:inherit; font-size:13px; outline:none">
            <option value="">— Loading available chargers…</option>
          </select>
        </label>
        <label style="display:flex; flex-direction:column; gap:6px">
          <span style="font-size:10px; color:var(--muted); letter-spacing:1.5px">CONNECTOR</span>
          <select id="connector-select" style="background:var(--panel-2); border:1px solid var(--line); border-radius:8px; padding:10px 12px; color:var(--text); font:inherit; font-size:13px; outline:none; min-width:120px">
            <option value="">—</option>
          </select>
        </label>
        <button class="btn" id="btn-link" style="align-self:end">Link</button>
        <button class="btn" id="btn-refresh-chargers" style="align-self:end; min-width:auto; padding:10px 14px">⟳</button>
      </div>
      <div style="font-size:11px; color:var(--muted); margin-top:8px" id="charger-meta">—</div>
    </div>

    <div class="actions">
      <h3>Charging Session</h3>
      <div class="btn-row">
        <button class="btn primary" id="btn-plug" disabled>Plug In</button>
        <div class="tag-input">
          <label>ID TAG</label>
          <input type="text" id="id-tag" value="RFID001" autocomplete="off">
        </div>
        <button class="btn" id="btn-auth" disabled>Authorize</button>
        <button class="btn primary" id="btn-start" disabled>Start Charging</button>
        <button class="btn danger" id="btn-stop" disabled>Stop</button>
        <button class="btn warn" id="btn-unplug" disabled>Unplug</button>
      </div>
      <div class="settings">
        <div class="set">
          <label for="target-soc-in">Target SoC</label>
          <input type="number" id="target-soc-in" min="1" max="100" step="1" value="95">
          <span style="color:var(--muted)">%</span>
          <button class="btn" id="btn-target" style="min-width:auto;padding:6px 12px">Set</button>
        </div>
        <div class="set">
          <label>Auto-stop at target</label>
          <div class="switch on" id="auto-stop"></div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-label">Charging Power</div>
      <div class="card-value accent"><span id="pw">0.0</span><span class="u"> kW</span></div>
      <div class="card-sub" id="pw-sub">Receiving 0 A @ 0 V</div>
      <div class="sparkline">
        <svg id="spark" viewBox="0 0 200 60" preserveAspectRatio="none">
          <polygon id="spark-area" fill="url(#g2)" opacity="0.25" points=""/>
          <polyline id="spark-line" fill="none" stroke="#00d4aa" stroke-width="1.6" points=""/>
        </svg>
      </div>
    </div>

    <div class="card">
      <div class="card-label">Time to Target</div>
      <div class="card-value"><span id="eta">—</span></div>
      <div class="card-sub">Target SoC <span id="target">—</span>% · Energy added <span id="added">0.00</span> kWh</div>
      <div class="target-bar"><div class="target-fill" id="target-fill" style="width:0%"></div></div>
      <div class="target-mark" id="target-mark-host"></div>
      <div class="timeline"><span>0%</span><span>50%</span><span>100%</span></div>
    </div>
  </div>

  <footer>Click <b>Plug In</b> to begin · All actions are driven by you, just like a real EV app</footer>
</div>
<div class="toast-host" id="toasts"></div>

<script>
  const $ = (id) => document.getElementById(id);
  const RING_LEN = 659.7;
  const history = [];

  function fmt(n, d=1) { return Number(n||0).toFixed(d); }
  function fmtEta(s) {
    if (s == null || !isFinite(s) || s < 0) return "—";
    if (s < 60) return Math.round(s) + "s";
    const m = Math.floor(s/60), sec = Math.round(s%60);
    if (m < 60) return m + "m " + sec + "s";
    const h = Math.floor(m/60), mm = m % 60;
    return h + "h " + mm + "m";
  }
  function toast(msg, kind) {
    const t = document.createElement("div");
    t.className = "toast " + (kind || "");
    t.textContent = msg;
    $("toasts").appendChild(t);
    setTimeout(() => t.remove(), 4000);
  }

  async function call(path, body) {
    const opts = { method: "POST", headers: {"Content-Type":"application/json"} };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const r = await fetch(path, opts);
    let data = {};
    try { data = await r.json(); } catch (_) {}
    if (!r.ok) { throw new Error(data.error || ("HTTP " + r.status)); }
    return data;
  }

  function setButtons(phase) {
    const p = phase || "idle";
    $("btn-plug").disabled    = p !== "idle";
    $("btn-auth").disabled    = !(p === "plugged" || p === "authorized");
    $("id-tag").disabled      = !(p === "plugged" || p === "authorized");
    $("btn-start").disabled   = p !== "authorized";
    $("btn-stop").disabled    = p !== "charging";
    $("btn-unplug").disabled  = (p === "idle");
  }

  function apply(s) {
    if (!s) return;
    $("car-name").textContent = "Virtual EV · " + (s.id_tag || "—");
    $("car-sub").textContent = `Connector ${s.connector_id ?? "—"} · ${s.charger_url || ""}`;

    $("soc-num").textContent = fmt(s.soc_percent, 1);
    $("ring-arc").style.strokeDashoffset =
      RING_LEN - (RING_LEN * Math.max(0, Math.min(100, s.soc_percent||0)) / 100);

    const cap = s.battery_kwh || 0;
    const energy = cap * (s.soc_percent || 0) / 100;
    $("energy-pack").innerHTML = fmt(energy, 2) + ' <span class="u">kWh</span>';
    $("cap").innerHTML = fmt(cap, 1) + ' <span class="u">kWh</span>';
    $("range").innerHTML = fmt(energy * 6.5, 0) + ' <span class="u">km</span>';

    $("pw").textContent = fmt(s.power_kw, 1);
    $("pw-sub").textContent = `Receiving ${fmt(s.current_a,1)} A @ ${fmt(s.voltage_v,0)} V`;
    history.push(s.power_kw || 0);
    while (history.length > 100) history.shift();
    const max = Math.max(1, ...history);
    const pts = history.map((v, i) =>
      `${(i / (history.length-1 || 1)) * 200},${60 - (v / max) * 56 - 2}`).join(" ");
    $("spark-line").setAttribute("points", pts);
    $("spark-area").setAttribute("points", `0,60 ${pts} 200,60`);

    const tgt = s.target_soc || 100;
    $("target").textContent = fmt(tgt, 0);
    $("added").textContent = fmt(s.delivered_kwh || 0, 2);
    $("target-fill").style.width = Math.min(100, (s.soc_percent || 0) * 100 / tgt) + "%";
    $("target-mark-host").style.setProperty("--mark-pos", Math.min(100, tgt) + "%");
    $("eta").textContent = fmtEta(s.eta_s);

    const phase = (s.phase || "idle").toLowerCase();
    const pill = $("state-pill");
    pill.className = "pill " + phase;
    pill.textContent = phase.toUpperCase();
    $("state-text").textContent = s.state_text || "—";
    $("tx-text").textContent = "Transaction: " + (s.transaction_id || "—");
    $("conn-dot").classList.toggle("on", !!s.connected);
    $("conn-text").textContent = s.connected ? "LINKED · CHARGER REACHABLE" : "READY · NOT PLUGGED";

    // Reflect server-side toggles into UI if not focused.
    if (document.activeElement !== $("target-soc-in")) $("target-soc-in").value = Math.round(tgt);
    $("auto-stop").classList.toggle("on", !!s.auto_stop_on_target);

    window._lastSnap = s;
    // Link/charger-select disabled while plugged in.
    const idle = (s.phase || "idle") === "idle";
    $("btn-link").disabled = !idle;
    $("charger-select").disabled = !idle;
    $("connector-select").disabled = !idle;
    setButtons(phase);
  }

  function openStream() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/api/stream`);
    ws.addEventListener("message", (m) => {
      try { apply(JSON.parse(m.data)); } catch (e) { console.error(e); }
    });
    ws.addEventListener("close", () => {
      $("conn-text").textContent = "RECONNECTING…";
      setTimeout(openStream, 1500);
    });
  }

  // Wire buttons
  let knownChargers = [];

  async function refreshChargers() {
    try {
      const r = await fetch("/api/discover");
      const j = await r.json();
      knownChargers = j.chargers || [];
      const sel = $("charger-select");
      sel.innerHTML = "";
      if (knownChargers.length === 0) {
        sel.innerHTML = `<option value="">No known chargers (set KNOWN_CHARGERS env)</option>`;
        return;
      }
      for (const c of knownChargers) {
        const label = c.online
          ? `${c.charge_point_id || c.url} · ${c.model || ""} (${c.station_max_kw || "?"} kW ${c.connector_type || ""})`
          : `${c.url}  ⚠ offline (${c.error || "unreachable"})`;
        const opt = document.createElement("option");
        opt.value = c.url;
        opt.textContent = label;
        opt.disabled = !c.online;
        sel.appendChild(opt);
      }
      // Preselect the charger we're currently linked to, if known.
      const currentUrl = (window._lastSnap && window._lastSnap.charger_url) || "";
      if (currentUrl && knownChargers.some(c => c.url === currentUrl)) {
        sel.value = currentUrl;
      } else if (knownChargers.find(c => c.online)) {
        sel.value = knownChargers.find(c => c.online).url;
      }
      populateConnectors();
    } catch (e) { console.error(e); }
  }

  function populateConnectors() {
    const sel = $("charger-select");
    const csel = $("connector-select");
    const meta = $("charger-meta");
    const chosen = knownChargers.find(c => c.url === sel.value);
    csel.innerHTML = "";
    if (!chosen || !chosen.online) {
      csel.innerHTML = `<option value="">—</option>`;
      meta.textContent = chosen?.error ? `Charger offline: ${chosen.error}` : "—";
      return;
    }
    for (const cid of chosen.connectors || []) {
      const o = document.createElement("option");
      o.value = String(cid);
      o.textContent = `Gun ${cid}`;
      csel.appendChild(o);
    }
    // Preselect current connector if relevant.
    if (window._lastSnap && window._lastSnap.connector_id) {
      csel.value = String(window._lastSnap.connector_id);
    }
    meta.textContent =
      `${chosen.vendor || ""} ${chosen.model || ""} · ${chosen.station_max_kw} kW ` +
      `(${chosen.connector_type}) · ${(chosen.connectors||[]).length} gun(s)`;
  }

  $("charger-select").addEventListener("change", populateConnectors);
  $("btn-refresh-chargers").addEventListener("click", refreshChargers);
  $("btn-link").addEventListener("click", async () => {
    const url = $("charger-select").value;
    const cid = parseInt($("connector-select").value, 10);
    if (!url || !cid) { toast("Pick a charger and connector first", "warn"); return; }
    try {
      await call("/api/set-charger", { charger_url: url, connector_id: cid });
      toast(`Linked to ${url} gun ${cid}`);
    } catch (e) { toast(e.message, "err"); }
  });

  // Refresh chargers on load + every 10s while idle.
  refreshChargers();
  setInterval(() => { if (!window._lastSnap || window._lastSnap.phase === "idle") refreshChargers(); }, 10000);

  $("btn-plug").addEventListener("click", async () => {
    try { await call("/api/plug"); toast("Cable connected"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-auth").addEventListener("click", async () => {
    try {
      const tag = $("id-tag").value.trim();
      await call("/api/authorize", { id_tag: tag });
      toast("ID Tag authorized");
    } catch (e) { toast(e.message, "err"); }
  });
  $("btn-start").addEventListener("click", async () => {
    try { await call("/api/start"); toast("Charging started"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-stop").addEventListener("click", async () => {
    try { await call("/api/stop", { reason: "Local" }); toast("Charging stopped"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-unplug").addEventListener("click", async () => {
    try { await call("/api/unplug"); toast("Unplugged"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-target").addEventListener("click", async () => {
    try {
      const t = parseFloat($("target-soc-in").value);
      await call("/api/target", { target_soc: t });
      toast(`Target SoC set to ${t}%`);
    } catch (e) { toast(e.message, "err"); }
  });
  $("auto-stop").addEventListener("click", async () => {
    const newVal = !$("auto-stop").classList.contains("on");
    try {
      await call("/api/auto-stop", { enabled: newVal });
      toast(`Auto-stop ${newVal ? "enabled" : "disabled"}`);
    } catch (e) { toast(e.message, "err"); }
  });

  // Initial pull
  fetch("/api/state").then(r => r.json()).then(apply).catch(()=>{});
  openStream();
</script>
</body>
</html>
"""


def _err(status: int, msg: str) -> web.Response:
    return web.json_response({"error": msg}, status=status)


async def _json_body(request: web.Request) -> dict[str, Any]:
    if request.content_length and request.content_length > 0:
        try:
            return await request.json()
        except json.JSONDecodeError as exc:
            raise web.HTTPBadRequest(reason=f"invalid json: {exc.msg}") from exc
    return {}


class CarDashboard:
    """In-process dashboard server for the virtual car.

    Holds a reference to the car so action endpoints can dispatch into
    its state machine.
    """

    def __init__(self, actions: CarActions | None = None) -> None:
        self._actions = actions
        self._latest: dict[str, Any] = {
            "connected": False,
            "phase": "idle",
            "status": "Idle",
            "state_text": "Initializing",
            "soc_percent": 0.0,
            "power_kw": 0.0,
            "voltage_v": 0.0,
            "current_a": 0.0,
            "battery_kwh": 0.0,
            "target_soc": 100.0,
            "delivered_kwh": 0.0,
            "eta_s": None,
            "transaction_id": None,
            "id_tag": None,
            "connector_id": None,
            "charger_url": None,
            "auto_stop_on_target": True,
        }
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._runner: web.AppRunner | None = None

    def update(self, **fields: Any) -> None:
        self._latest.update(fields)
        snap = dict(self._latest)
        for q in list(self._subs):
            try:
                q.put_nowait(snap)
            except asyncio.QueueFull:
                pass

    def snapshot(self) -> dict[str, Any]:
        return dict(self._latest)

    # --------- HTTP handlers ----------

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(text=CAR_HTML, content_type="text/html")

    async def _state(self, request: web.Request) -> web.Response:
        return web.json_response(self.snapshot())

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(request)
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=8)
        self._subs.add(q)
        try:
            await ws.send_json(self.snapshot())
            while not ws.closed:
                snap = await q.get()
                try:
                    await ws.send_json(snap)
                except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                    break
                except Exception as exc:  # noqa: BLE001
                    # aiohttp's ClientConnectionResetError and friends —
                    # client disconnected mid-send. Don't spam logs.
                    if exc.__class__.__name__ in (
                        "ClientConnectionResetError", "ConnectionResetError"
                    ):
                        break
                    logger.warning("car stream send failed: %s: %s", type(exc).__name__, exc)
                    break
        finally:
            self._subs.discard(q)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        return ws

    # ---- action endpoints (proxy into the car) ----

    def _require_actions(self) -> CarActions:
        if self._actions is None:
            raise web.HTTPServiceUnavailable(reason="no car actions wired up")
        return self._actions

    async def _act(self, request: web.Request, name: str) -> web.Response:
        from .car import CarActionError  # local import to avoid cycle
        actions = self._require_actions()
        body = await _json_body(request)
        try:
            if name == "plug":
                result = await actions.plug()
            elif name == "authorize":
                result = await actions.authorize(body.get("id_tag"))
            elif name == "start":
                result = await actions.start()
            elif name == "stop":
                reason = body.get("reason")
                if reason is not None and not isinstance(reason, str):
                    return _err(400, "reason must be string")
                result = await actions.stop_charging(reason)
            elif name == "unplug":
                result = await actions.unplug()
            elif name == "target":
                target = body.get("target_soc")
                if not isinstance(target, (int, float)):
                    return _err(400, "target_soc must be a number")
                result = await actions.set_target_soc(float(target))
            elif name == "auto-stop":
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    return _err(400, "enabled must be a boolean")
                result = await actions.set_auto_stop(enabled)
            elif name == "set-charger":
                url = body.get("charger_url")
                cid = body.get("connector_id")
                if not isinstance(url, str):
                    return _err(400, "charger_url must be string")
                if not isinstance(cid, int):
                    return _err(400, "connector_id must be int")
                result = await actions.set_charger(url, cid)
            else:
                return _err(404, "unknown action")
        except CarActionError as exc:
            return _err(409, str(exc))
        return web.json_response(result)

    async def _discover(self, request: web.Request) -> web.Response:
        """Probe each KNOWN_CHARGERS URL for its /v1/station info."""
        import os
        import httpx
        urls_raw = os.environ.get("KNOWN_CHARGERS", "").strip()
        if not urls_raw:
            return web.json_response({"chargers": []})
        urls = [u.strip().rstrip("/") for u in urls_raw.split(",") if u.strip()]
        out: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=2.0, trust_env=False, mounts={}, proxy=None) as c:
            for u in urls:
                try:
                    r = await c.get(f"{u}/v1/station")
                    if r.status_code == 200:
                        info = r.json()
                        out.append({
                            "url": u,
                            "online": True,
                            "charge_point_id": info.get("charge_point_id"),
                            "vendor": info.get("vendor"),
                            "model": info.get("model"),
                            "connector_type": info.get("connector_type"),
                            "connectors": info.get("connectors", []),
                            "max_power_kw": info.get("max_power_kw"),
                            "station_max_kw": info.get("station_max_kw"),
                        })
                    else:
                        out.append({"url": u, "online": False, "error": f"HTTP {r.status_code}"})
                except Exception as exc:  # noqa: BLE001
                    out.append({"url": u, "online": False, "error": f"{type(exc).__name__}"})
        return web.json_response({"chargers": out})

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/api/state", self._state)
        app.router.add_get("/api/stream", self._stream)
        for name in ("plug", "authorize", "start", "stop", "unplug", "target", "auto-stop", "set-charger"):
            app.router.add_post(f"/api/{name}",
                                lambda req, n=name: self._act(req, n))
        app.router.add_get("/api/discover", self._discover)
        # Backend log viewer.
        _logs_mod.register_routes(
            app, _logs_mod.install(), service_name="EV Car", base_path=""
        )
        return app

    async def serve(self, host: str, port: int) -> None:
        app = self._build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host=host, port=port)
        await site.start()
        logger.info("car dashboard listening on http://%s:%s", host, port)

    async def cleanup(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
