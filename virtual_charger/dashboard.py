"""Web dashboard for the virtual charger.

Single self-contained HTML page served by the cable API at `/` and
`/dashboard`. Styled like a real DC fast charger kiosk display (think
ABB Terra HP / Tritium Veefil) with two gun cards side by side, big
power readouts, status lights, station-level total gauge, and a
scrolling event log.

Live updates come from the existing `/v1/stream/{cid}` WebSocket and
`/v1/station` JSON endpoint exposed in `car_link.py`.
"""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EVSim Charger Console</title>
<style>
  :root {
    --bg: #0a0e14;
    --panel: #11161e;
    --panel-2: #161c26;
    --line: #1f2731;
    --text: #e6edf3;
    --muted: #6a7480;
    --accent: #00d4aa;
    --accent-2: #4d9fff;
    --warn: #ffb347;
    --err: #ff5d5d;
    --ok: #00d4aa;
    --idle: #6a7480;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: 'SF Mono', 'Roboto Mono', Menlo, Consolas, monospace; min-height: 100vh; }
  .wrap { max-width: 1400px; margin: 0 auto; padding: 24px; }
  header {
    display: flex; justify-content: space-between; align-items: center;
    padding: 18px 24px; background: linear-gradient(135deg, #0e141d 0%, #131b26 100%);
    border-radius: 12px; border: 1px solid var(--line);
    box-shadow: 0 4px 20px rgba(0,0,0,0.4);
  }
  .brand { display: flex; align-items: center; gap: 16px; }
  .brand-mark {
    width: 56px; height: 56px; border-radius: 10px;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    display: flex; align-items: center; justify-content: center;
    color: #0a0e14; font-weight: 900; font-size: 24px; letter-spacing: -0.5px;
  }
  .brand-text h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: 1px; }
  .brand-text p { margin: 2px 0 0; font-size: 12px; color: var(--muted); letter-spacing: 0.5px; }
  .station-pill {
    display: flex; align-items: center; gap: 10px;
    padding: 10px 16px; background: var(--panel-2);
    border: 1px solid var(--line); border-radius: 999px;
    font-size: 13px;
  }
  .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: var(--ok); box-shadow: 0 0 12px var(--ok);
    animation: pulse 2s infinite;
  }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

  .station-bar {
    margin: 24px 0;
    background: var(--panel); border: 1px solid var(--line);
    border-radius: 12px; padding: 20px 24px;
  }
  .station-row {
    display: flex; justify-content: space-between; align-items: baseline;
    margin-bottom: 10px;
  }
  .station-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 2px; }
  .station-num { font-size: 32px; font-weight: 700; }
  .station-num .unit { font-size: 14px; color: var(--muted); font-weight: 400; margin-left: 8px; }
  .bar { height: 10px; background: var(--panel-2); border-radius: 999px; overflow: hidden; position: relative; }
  .bar-fill {
    height: 100%; background: linear-gradient(90deg, var(--accent), var(--accent-2));
    border-radius: 999px; transition: width 0.5s ease;
    box-shadow: 0 0 8px var(--accent);
  }

  .guns { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 20px; }
  .gun {
    background: var(--panel); border: 1px solid var(--line); border-radius: 14px;
    padding: 20px 22px; position: relative; overflow: hidden;
  }
  .gun::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 3px;
    background: var(--idle); transition: background 0.3s;
  }
  .gun.charging::before { background: var(--ok); box-shadow: 0 0 12px var(--ok); }
  .gun.preparing::before, .gun.finishing::before { background: var(--warn); }
  .gun.faulted::before { background: var(--err); }
  .gun-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
  .gun-id { font-size: 11px; color: var(--muted); letter-spacing: 2px; text-transform: uppercase; }
  .gun-id .num { color: var(--text); font-size: 18px; font-weight: 700; letter-spacing: -1px; margin-left: 6px; }
  .gun-type {
    background: var(--panel-2); padding: 4px 10px; border-radius: 6px;
    font-size: 10px; letter-spacing: 1.5px; color: var(--accent-2);
  }
  .status {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 6px 14px; border-radius: 999px;
    font-size: 11px; font-weight: 600; letter-spacing: 1.5px; text-transform: uppercase;
    background: var(--panel-2); color: var(--muted);
    margin-bottom: 18px;
  }
  .status .ind { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
  .status.charging { color: var(--ok); background: rgba(0,212,170,0.1); }
  .status.charging .ind { animation: pulse 1.5s infinite; box-shadow: 0 0 8px var(--ok); }
  .status.preparing, .status.finishing { color: var(--warn); background: rgba(255,179,71,0.1); }
  .status.faulted, .status.unavailable { color: var(--err); background: rgba(255,93,93,0.1); }

  .power {
    text-align: center; padding: 16px 0 8px;
    border-top: 1px solid var(--line); border-bottom: 1px solid var(--line);
    margin-bottom: 16px;
  }
  .power-num {
    font-size: 64px; font-weight: 800; line-height: 1;
    letter-spacing: -3px; color: var(--accent);
    text-shadow: 0 0 24px rgba(0,212,170,0.3);
    font-variant-numeric: tabular-nums;
  }
  .power-num.idle { color: var(--muted); text-shadow: none; }
  .power-unit { font-size: 13px; color: var(--muted); letter-spacing: 3px; }

  .meta { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 18px; font-size: 12px; }
  .meta-item { display: flex; flex-direction: column; gap: 4px; }
  .meta-label { color: var(--muted); font-size: 10px; letter-spacing: 1.5px; text-transform: uppercase; }
  .meta-val { font-size: 16px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .meta-val.small { font-size: 13px; font-weight: 500; }
  .meta-val.dim { color: var(--muted); }

  .soc { margin-top: 16px; }
  .soc-row { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); margin-bottom: 6px; }
  .soc-bar { height: 6px; background: var(--panel-2); border-radius: 999px; overflow: hidden; }
  .soc-fill {
    height: 100%; border-radius: 999px;
    background: linear-gradient(90deg, var(--accent-2), var(--accent));
    transition: width 0.6s ease;
  }

  .log {
    margin-top: 24px; background: var(--panel); border: 1px solid var(--line);
    border-radius: 12px; padding: 16px 20px;
  }
  .log h3 { margin: 0 0 12px; font-size: 11px; color: var(--muted); letter-spacing: 2px; text-transform: uppercase; }
  .log-list { max-height: 240px; overflow-y: auto; }
  .log-list::-webkit-scrollbar { width: 6px; }
  .log-list::-webkit-scrollbar-thumb { background: var(--line); border-radius: 3px; }
  .log-row {
    display: grid; grid-template-columns: 80px 90px 60px 1fr; gap: 10px;
    padding: 6px 0; font-size: 11px; border-bottom: 1px solid var(--line);
    align-items: center;
  }
  .log-row:last-child { border-bottom: none; }
  .log-time { color: var(--muted); font-variant-numeric: tabular-nums; }
  .log-evt { color: var(--accent-2); font-weight: 600; }
  .log-c { color: var(--muted); font-size: 10px; }
  .log-msg { color: var(--text); }
  footer {
    margin-top: 20px; padding: 12px; text-align: center;
    color: var(--muted); font-size: 11px;
  }
  .empty { padding: 20px; text-align: center; color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="brand-mark">⚡</div>
      <div class="brand-text">
        <h1 id="brand-name">EVSim</h1>
        <p id="brand-sub">120 kW DC Fast Charger · CCS2 Dual Gun</p>
      </div>
    </div>
    <div class="station-pill">
      <span class="dot" id="station-dot"></span>
      <span id="station-status">ONLINE · OCPP 1.6J</span>
    </div>
    <a href="/logs" target="_blank" style="margin-left:14px;padding:10px 16px;background:var(--panel-2);border:1px solid var(--line);border-radius:999px;color:var(--text);text-decoration:none;font-size:13px;display:flex;align-items:center;gap:8px">📋 Logs</a>
  </header>

  <section class="station-bar">
    <div class="station-row">
      <span class="station-label">Station Total Power</span>
      <span class="station-num" id="station-power">0.0<span class="unit">kW / <span id="station-max">120</span> kW</span></span>
    </div>
    <div class="bar"><div class="bar-fill" id="station-fill" style="width:0%"></div></div>
  </section>

  <section class="guns" id="guns"></section>

  <section class="station-bar" style="margin-top:24px">
    <details>
      <summary style="cursor:pointer; user-select:none; display:flex; align-items:center; gap:10px">
        <span style="font-size:11px; color:var(--muted); letter-spacing:2px; text-transform:uppercase">⚙ OCPP Settings</span>
        <span style="margin-left:auto" id="ocpp-status-pill"></span>
      </summary>
      <form id="settings-form" style="margin-top:14px; display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:14px">
        <label>CPMS URL (ws:// or wss://)
          <input name="cpms_url" type="text" required>
        </label>
        <label>Charge Point ID
          <input name="charge_point_id" type="text" required>
        </label>
        <label>Vendor
          <input name="vendor" type="text">
        </label>
        <label>Model (≤ 20 chars)
          <input name="model" type="text" maxlength="20">
        </label>
        <label>Firmware version
          <input name="firmware_version" type="text">
        </label>
        <label>Serial number
          <input name="serial_number" type="text">
        </label>
        <label>Connector count
          <input name="connector_count" type="number" min="1" max="8">
        </label>
        <label>Connector type
          <select name="connector_type">
            <option value="CCS2">CCS2 (DC)</option>
            <option value="Type2">Type2 (AC)</option>
            <option value="CHAdeMO">CHAdeMO (DC)</option>
          </select>
        </label>
        <label>Per-connector max (kW)
          <input name="max_power_kw" type="number" step="0.1" min="1">
        </label>
        <label>Station total max (kW)
          <input name="station_max_kw" type="number" step="0.1" min="1">
        </label>
        <label>Voltage (V)
          <input name="voltage" type="number" step="1" min="100">
        </label>
        <label>MeterValues interval (s)
          <input name="meter_interval_s" type="number" min="1">
        </label>
        <label>Heartbeat interval (s)
          <input name="heartbeat_interval_s" type="number" min="1">
        </label>
        <label style="display:flex; align-items:center; gap:10px">
          <input name="accept_any_id_tag" type="checkbox">
          <span>Accept any id_tag (dev only)</span>
        </label>
        <div style="grid-column:1/-1; display:flex; gap:10px; align-items:center">
          <button type="submit" id="save-settings" style="background:linear-gradient(135deg, var(--accent-2), var(--accent)); color:#0a0e14; border:none; padding:12px 22px; border-radius:10px; font:inherit; font-weight:700; text-transform:uppercase; letter-spacing:1.5px; font-size:12px; cursor:pointer">Save &amp; Reconnect</button>
          <span id="save-status" style="font-size:11px; color:var(--muted)"></span>
        </div>
      </form>
    </details>
    <style>
      #settings-form label { display:flex; flex-direction:column; gap:6px; font-size:11px; color:var(--muted); letter-spacing:1px; text-transform:uppercase }
      #settings-form input, #settings-form select { background: var(--panel-2); border:1px solid var(--line); border-radius:6px; padding:8px 10px; color:var(--text); font:inherit; font-size:13px; outline:none }
      #settings-form input:focus, #settings-form select:focus { border-color: var(--accent) }
      #ocpp-status-pill { font-size:10px; padding:2px 10px; border-radius:6px; letter-spacing:1.5px; font-weight:700 }
      #ocpp-status-pill.connected { background:rgba(0,212,170,0.15); color:var(--accent) }
      #ocpp-status-pill.disconnected { background:rgba(255,93,93,0.15); color:var(--err) }
    </style>
  </section>

  <section class="log">
    <h3>Live Event Log</h3>
    <div class="log-list" id="log"><div class="empty">Waiting for events…</div></div>
  </section>

  <footer>Charge Point ID: <strong id="cp-id">—</strong> · CPMS: <span id="cp-cpms">—</span></footer>
</div>

<script>
  const $ = (id) => document.getElementById(id);
  const connectors = {};   // cid -> {el, latest}
  const logEl = $("log");
  let stationMaxKw = 120;

  function fmtKw(w) { return (w / 1000).toFixed(2); }
  function fmtNum(n, digits=1) { return Number(n||0).toFixed(digits); }
  function pad(n) { return String(n).padStart(2,'0'); }
  function timeNow() { const d = new Date(); return pad(d.getHours())+":"+pad(d.getMinutes())+":"+pad(d.getSeconds()); }

  function makeGunCard(cid, type) {
    return `
      <div class="gun" id="gun-${cid}">
        <div class="gun-head">
          <div class="gun-id">GUN<span class="num">${cid}</span></div>
          <div class="gun-type">${type || 'CCS2'}</div>
        </div>
        <div class="status" id="status-${cid}"><span class="ind"></span><span>—</span></div>
        <div class="power">
          <div class="power-num idle" id="power-${cid}">0.0</div>
          <div class="power-unit">KILOWATTS</div>
        </div>
        <div class="meta">
          <div class="meta-item"><span class="meta-label">Energy</span>
            <span class="meta-val" id="energy-${cid}">0.00 <span class="dim" style="font-size:11px">kWh</span></span></div>
          <div class="meta-item"><span class="meta-label">Voltage</span>
            <span class="meta-val" id="volt-${cid}">— V</span></div>
          <div class="meta-item"><span class="meta-label">Current</span>
            <span class="meta-val" id="curr-${cid}">— A</span></div>
          <div class="meta-item"><span class="meta-label">Transaction</span>
            <span class="meta-val small dim" id="tx-${cid}">—</span></div>
          <div class="meta-item"><span class="meta-label">RFID / ID Tag</span>
            <span class="meta-val small dim" id="tag-${cid}">—</span></div>
          <div class="meta-item"><span class="meta-label">Error</span>
            <span class="meta-val small dim" id="err-${cid}">NoError</span></div>
        </div>
        <div class="soc">
          <div class="soc-row"><span>EV State of Charge</span><span id="soc-${cid}">— %</span></div>
          <div class="soc-bar"><div class="soc-fill" id="socfill-${cid}" style="width:0%"></div></div>
        </div>
      </div>
    `;
  }

  function setStatus(cid, status) {
    const el = $("status-"+cid);
    if (!el) return;
    const text = status || "—";
    el.querySelector("span:last-child").textContent = text.toUpperCase();
    const cls = (text || "").toLowerCase();
    el.className = "status " + cls;
    const gun = $("gun-"+cid);
    if (gun) gun.className = "gun " + cls;
  }

  function applySnapshot(cid, s) {
    setStatus(cid, s.status);
    const powerEl = $("power-"+cid);
    const kw = (s.power_w || 0) / 1000;
    powerEl.textContent = fmtNum(kw, 1);
    powerEl.classList.toggle("idle", kw < 0.05);
    $("energy-"+cid).innerHTML = fmtNum((s.energy_wh||0)/1000, 2) + ' <span class="dim" style="font-size:11px">kWh</span>';
    $("volt-"+cid).textContent = fmtNum(s.voltage_v||0, 1) + " V";
    $("curr-"+cid).textContent = fmtNum(s.current_a||0, 1) + " A";
    $("tx-"+cid).textContent = s.transaction_id || "—";
    $("tag-"+cid).textContent = s.id_tag || "—";
    $("err-"+cid).textContent = s.error_code || "NoError";
    if (s.soc_percent != null) {
      $("soc-"+cid).textContent = fmtNum(s.soc_percent, 1) + " %";
      $("socfill-"+cid).style.width = Math.max(0, Math.min(100, s.soc_percent)) + "%";
    } else {
      $("soc-"+cid).textContent = "— %";
      $("socfill-"+cid).style.width = "0%";
    }
    connectors[cid].latest = s;
    redrawStationBar();
  }

  function redrawStationBar() {
    let totalKw = 0;
    for (const cid of Object.keys(connectors)) {
      totalKw += ((connectors[cid].latest?.power_w) || 0) / 1000;
    }
    $("station-power").innerHTML = fmtNum(totalKw, 1) +
      '<span class="unit">kW / <span id="station-max">'+stationMaxKw+'</span> kW</span>';
    $("station-fill").style.width = Math.min(100, (totalKw / stationMaxKw) * 100) + "%";
  }

  function pushLog(evt, cid, msg) {
    if (logEl.querySelector(".empty")) logEl.innerHTML = "";
    const row = document.createElement("div");
    row.className = "log-row";
    row.innerHTML = `<span class="log-time">${timeNow()}</span>
      <span class="log-evt">${evt}</span>
      <span class="log-c">gun ${cid ?? '—'}</span>
      <span class="log-msg">${msg || ''}</span>`;
    logEl.insertBefore(row, logEl.firstChild);
    while (logEl.childNodes.length > 60) logEl.removeChild(logEl.lastChild);
  }

  async function loadStation() {
    try {
      const r = await fetch("/v1/station");
      const j = await r.json();
      $("brand-name").textContent = (j.vendor || "EVSim") + " · " + (j.model || "");
      $("brand-sub").textContent =
        `${j.station_max_kw} kW ${j.connector_type} ${j.connector_count > 1 ? 'Multi Gun' : 'Single Gun'} · OCPP 1.6J`;
      $("cp-id").textContent = j.charge_point_id;
      $("cp-cpms").textContent = j.cpms_url;
      stationMaxKw = j.station_max_kw;
      const gunsEl = $("guns");
      gunsEl.innerHTML = "";
      for (const cid of j.connectors) {
        gunsEl.insertAdjacentHTML("beforeend", makeGunCard(cid, j.connector_type));
        connectors[cid] = { el: $("gun-"+cid), latest: null };
        openStream(cid);
      }
    } catch (e) {
      console.error("loadStation failed", e);
      setTimeout(loadStation, 2000);
    }
  }

  function openStream(cid) {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/v1/stream/${cid}`;
    let ws;
    try { ws = new WebSocket(url); } catch (e) { console.error(e); return; }
    ws.addEventListener("open", () => pushLog("STREAM", cid, "connected"));
    let lastStatus = null;
    let lastTx = null;
    ws.addEventListener("message", (m) => {
      try {
        const s = JSON.parse(m.data);
        if (s.error) { pushLog("ERROR", cid, s.error); return; }
        applySnapshot(cid, s);
        if (s.status && s.status !== lastStatus) {
          pushLog("STATE", cid, `${lastStatus || '—'} → ${s.status}`);
          lastStatus = s.status;
        }
        if (s.transaction_id && s.transaction_id !== lastTx) {
          pushLog("TX-START", cid, `id=${s.transaction_id} tag=${s.id_tag || '—'}`);
          lastTx = s.transaction_id;
        } else if (!s.transaction_id && lastTx) {
          pushLog("TX-STOP", cid, `id=${lastTx}`);
          lastTx = null;
        }
      } catch (e) { console.error(e); }
    });
    ws.addEventListener("close", () => {
      pushLog("STREAM", cid, "disconnected, retrying…");
      setTimeout(() => openStream(cid), 1500);
    });
    ws.addEventListener("error", () => ws.close());
  }

  async function loadSettings() {
    try {
      const r = await fetch("/v1/settings");
      if (!r.ok) return;
      const j = await r.json();
      const f = document.getElementById("settings-form");
      for (const [k, v] of Object.entries(j.settings || {})) {
        const el = f.elements[k];
        if (!el) continue;
        if (el.type === "checkbox") el.checked = !!v; else el.value = v ?? "";
      }
      const pill = document.getElementById("ocpp-status-pill");
      pill.className = j.ocpp_connected ? "connected" : "disconnected";
      pill.textContent = j.ocpp_connected ? "● ONLINE" : "● DISCONNECTED";
    } catch (e) { console.error(e); }
  }
  document.getElementById("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const body = {};
    for (const el of f.elements) {
      if (!el.name) continue;
      if (el.type === "checkbox") body[el.name] = el.checked;
      else if (el.type === "number") body[el.name] = el.value === "" ? null : Number(el.value);
      else body[el.name] = el.value;
      if (body[el.name] === null || body[el.name] === "") delete body[el.name];
    }
    const status = document.getElementById("save-status");
    status.textContent = "Saving…"; status.style.color = "var(--muted)";
    try {
      const r = await fetch("/v1/settings", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)});
      const j = await r.json();
      if (!r.ok) { status.textContent = "✗ " + (j.error || ("HTTP "+r.status)); status.style.color = "var(--err)"; return; }
      status.textContent = j.reconnecting
        ? `✓ Saved, reconnecting to CPMS (${j.changed.join(", ")})`
        : `✓ Saved (${j.changed.join(", ") || "no change"})`;
      status.style.color = "var(--accent)";
      setTimeout(loadSettings, 1500);
    } catch (e) {
      status.textContent = "✗ " + e.message; status.style.color = "var(--err)";
    }
  });
  loadStation();
  loadSettings();
  setInterval(loadSettings, 5000);
</script>
</body>
</html>
"""
