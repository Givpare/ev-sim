"""In-memory log buffer + optional daily file persistence + live `/logs` page.

Drop-in for any aiohttp service. Capabilities:

* In-memory ring buffer of the last N records (default 2000)
* Optional daily JSONL persistence at `<log_dir>/<service>-YYYY-MM-DD.jsonl`
  so you can keep history beyond the ring buffer
* `/logs` HTML page streams new records over WebSocket
* `/api/logs` supports query params: `from`, `to` (ISO), `level`, `logger`,
  `q` (free text), and reads back across both the buffer and on-disk
  daily files when needed
* `/api/logs/export` returns the filtered set as JSON, CSV or plain
  text with a `Content-Disposition: attachment` header
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Iterable

from aiohttp import web


# ---------------------------------------------------------------------------
# Buffer + persistence
# ---------------------------------------------------------------------------


def _record_to_entry(record: logging.LogRecord, seq: int) -> dict[str, Any]:
    return {
        "seq": seq,
        "ts": record.created,
        "iso": time.strftime("%H:%M:%S", time.localtime(record.created)),
        "iso_full": datetime.fromtimestamp(record.created, tz=timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds"),
        "date": time.strftime("%Y-%m-%d", time.localtime(record.created)),
        "level": record.levelname,
        "logger": record.name,
        "message": record.getMessage(),
    }


class LogBuffer:
    """Bounded ring buffer of structured log entries + WS fan-out.

    If `log_dir` is set, each record is also appended to a daily JSONL
    file `<service>-YYYY-MM-DD.jsonl`. Query/export endpoints will
    pull from disk when requested ranges fall outside the buffer.
    """

    def __init__(
        self,
        capacity: int = 2000,
        *,
        service: str = "service",
        log_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self._records: Deque[dict[str, Any]] = deque(maxlen=capacity)
        self._subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._counters: dict[str, int] = {
            "DEBUG": 0, "INFO": 0, "WARNING": 0, "ERROR": 0, "CRITICAL": 0,
        }
        self._seq: int = 0
        self._service = service.replace("/", "_").replace(" ", "_")
        self._log_dir: Path | None = None
        if log_dir is not None:
            self._log_dir = Path(log_dir)
            try:
                self._log_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                self._log_dir = None

    @property
    def service(self) -> str:
        return self._service

    @property
    def log_dir(self) -> Path | None:
        return self._log_dir

    def add(self, record: logging.LogRecord) -> None:
        self._seq += 1
        entry = _record_to_entry(record, self._seq)
        self._records.append(entry)
        self._counters[record.levelname] = self._counters.get(record.levelname, 0) + 1
        # Persist to today's file (best effort — don't crash on disk full).
        if self._log_dir is not None:
            try:
                path = self._log_dir / f"{self._service}-{entry['date']}.jsonl"
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
        for q in list(self._subs):
            try:
                q.put_nowait(entry)
            except asyncio.QueueFull:
                pass

    def snapshot(self) -> dict[str, Any]:
        return {
            "records": list(self._records),
            "counters": dict(self._counters),
            "capacity": self._records.maxlen,
            "service": self._service,
            "has_archive": self._log_dir is not None,
        }

    # ---- query/export helpers ------------------------------------------

    def query(
        self,
        *,
        ts_from: float | None = None,
        ts_to: float | None = None,
        min_level: str | None = None,
        logger_filter: str | None = None,
        text_filter: str | None = None,
        include_archive: bool = True,
        max_results: int = 50_000,
    ) -> list[dict[str, Any]]:
        """Return entries matching the filters, ordered by time.

        Looks at the in-memory buffer first; if `ts_from` falls before
        the oldest buffered entry, reads back from daily JSONL files.
        """
        min_lvl = _LEVELS.get((min_level or "DEBUG").upper(), 10)
        lf = (logger_filter or "").lower().strip()
        tf = (text_filter or "").lower().strip()

        def _keep(e: dict[str, Any]) -> bool:
            if ts_from is not None and e["ts"] < ts_from:
                return False
            if ts_to is not None and e["ts"] > ts_to:
                return False
            if _LEVELS.get(e["level"], 0) < min_lvl:
                return False
            if lf and lf not in e["logger"].lower():
                return False
            if tf and tf not in e["message"].lower():
                return False
            return True

        # In-memory pass first.
        in_mem = [e for e in self._records if _keep(e)]
        # Cheap exit when buffer already covers the requested range.
        oldest_in_mem = self._records[0]["ts"] if self._records else None
        if (
            not include_archive
            or self._log_dir is None
            or ts_from is None
            or (oldest_in_mem is not None and ts_from >= oldest_in_mem)
        ):
            return in_mem[:max_results]

        # Need disk fallback. Walk daily files in the requested range.
        archive: list[dict[str, Any]] = []
        seen_seqs = {e["seq"] for e in in_mem}
        for day in _date_range(ts_from, ts_to or time.time()):
            path = self._log_dir / f"{self._service}-{day}.jsonl"
            if not path.is_file():
                continue
            try:
                with path.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            e = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if e.get("seq") in seen_seqs:
                            continue
                        if _keep(e):
                            archive.append(e)
                            if len(archive) + len(in_mem) >= max_results:
                                break
            except OSError:
                continue
            if len(archive) + len(in_mem) >= max_results:
                break

        # Merge by timestamp.
        merged = archive + in_mem
        merged.sort(key=lambda e: e["ts"])
        return merged[:max_results]


_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _date_range(ts_from: float, ts_to: float) -> Iterable[str]:
    d = datetime.fromtimestamp(ts_from).date()
    end = datetime.fromtimestamp(ts_to).date()
    while d <= end:
        yield d.isoformat()
        d = d + timedelta(days=1)


# ---------------------------------------------------------------------------
# Stdlib handler glue
# ---------------------------------------------------------------------------


class BufferedLogHandler(logging.Handler):
    """Pipes records into a `LogBuffer`. Safe under threads."""

    def __init__(self, buffer: LogBuffer) -> None:
        super().__init__()
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.add(record)
        except Exception:
            self.handleError(record)


def install(
    *,
    level: int = logging.INFO,
    capacity: int = 2000,
    service: str = "service",
    log_dir: str | os.PathLike[str] | None = None,
) -> LogBuffer:
    """Install a buffered handler on the root logger and return its buffer.

    Idempotent on re-install: returns the existing buffer. Note that the
    first install wins for `service` and `log_dir`.
    """
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, BufferedLogHandler):
            return h.buffer
    buf = LogBuffer(capacity=capacity, service=service, log_dir=log_dir)
    h = BufferedLogHandler(buf)
    h.setLevel(level)
    root.addHandler(h)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    return buf


# ---------------------------------------------------------------------------
# HTTP routes
# ---------------------------------------------------------------------------


def _parse_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        # Accept "YYYY-MM-DD", "YYYY-MM-DDTHH:MM", "YYYY-MM-DDTHH:MM:SS"
        v = value.strip()
        if "T" not in v and " " not in v:
            v = v + "T00:00:00"
        elif len(v) == 16:  # YYYY-MM-DDTHH:MM
            v = v + ":00"
        return datetime.fromisoformat(v).timestamp()
    except (ValueError, OverflowError):
        return None


def _records_to_csv(records: list[dict[str, Any]]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["timestamp", "iso", "level", "logger", "message"])
    for e in records:
        w.writerow([
            f"{e['ts']:.3f}",
            e.get("iso_full") or e.get("iso", ""),
            e["level"],
            e["logger"],
            e["message"],
        ])
    return out.getvalue()


def _records_to_txt(records: list[dict[str, Any]]) -> str:
    lines = []
    for e in records:
        lines.append(
            f"{e.get('iso_full') or e['iso']}  {e['level']:<8}  {e['logger']}  —  {e['message']}"
        )
    return "\n".join(lines) + ("\n" if lines else "")


LOGS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__SERVICE__ Logs · Live</title>
<style>
  :root {
    --bg: #07090d; --panel: #10141c; --panel-2: #161c26; --line: #1f2731;
    --text: #e6edf3; --muted: #6a7480;
    --debug: #6a7480; --info: #4d9fff; --warn: #ffb347; --err: #ff5d5d;
    --accent: #00d4aa;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: 'SF Mono','Roboto Mono',Menlo,Consolas,monospace; min-height: 100vh; }
  .wrap { max-width: 1400px; margin: 0 auto; padding: 18px; }
  header { display: flex; align-items: center; gap: 18px; padding: 14px 20px;
    background: var(--panel); border: 1px solid var(--line); border-radius: 12px; margin-bottom: 16px; }
  .icon { width: 40px; height: 40px; border-radius: 9px;
    background: linear-gradient(135deg, var(--info), var(--accent));
    display: flex; align-items: center; justify-content: center; color: #0a0e14;
    font-weight: 900; font-size: 18px; }
  h1 { margin: 0; font-size: 16px; font-weight: 700; letter-spacing: 1px; }
  header p { margin: 2px 0 0; color: var(--muted); font-size: 11px; }
  .counters { display: flex; gap: 10px; margin-left: auto; }
  .ctr { padding: 6px 14px; background: var(--panel-2); border: 1px solid var(--line);
    border-radius: 8px; font-size: 11px; }
  .ctr .v { font-weight: 700; font-size: 14px; margin-left: 6px; font-variant-numeric: tabular-nums; }
  .ctr.info  { color: var(--info); }
  .ctr.warn  { color: var(--warn); }
  .ctr.err   { color: var(--err); }
  .ctr.debug { color: var(--muted); }

  .toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
    padding: 12px 16px; margin-bottom: 12px; font-size: 12px; }
  .toolbar label { color: var(--muted); letter-spacing: 1px; text-transform: uppercase; font-size: 10px; }
  .toolbar select, .toolbar input {
    background: var(--panel-2); border: 1px solid var(--line); border-radius: 6px;
    color: var(--text); padding: 6px 10px; font: inherit; outline: none;
  }
  .toolbar input[type=text] { width: 180px; }
  .toolbar input[type=datetime-local] { width: 175px; color-scheme: dark; }
  .toolbar select:focus, .toolbar input:focus { border-color: var(--accent); }
  .toolbar button { background: var(--panel-2); border: 1px solid var(--line);
    border-radius: 6px; color: var(--text); padding: 6px 14px; font: inherit; cursor: pointer;
    letter-spacing: 1px; text-transform: uppercase; font-size: 10px; font-weight: 700; }
  .toolbar button:hover { border-color: var(--accent); }
  .toolbar button.primary { background: linear-gradient(135deg, var(--info), var(--accent));
    color: #0a0e14; border-color: transparent; }
  .toolbar .pause-on { color: var(--warn); border-color: rgba(255,179,71,0.4); }
  .toolbar .spacer { flex: 1; }
  .toolbar .live { display: flex; align-items: center; gap: 6px; color: var(--accent); font-size: 11px; letter-spacing: 1.5px; }
  .toolbar .live .dot { width: 8px; height: 8px; border-radius: 50%;
    background: var(--accent); box-shadow: 0 0 10px var(--accent);
    animation: pulse 2s infinite; }
  .toolbar .live.off { color: var(--muted); }
  .toolbar .live.off .dot { background: var(--muted); box-shadow: none; animation: none; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.4; } }

  /* Two toolbars stacked: filters row and ranges/export row */
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .chip {
    background: var(--panel-2); border: 1px solid var(--line); border-radius: 999px;
    color: var(--muted); padding: 4px 12px; font-size: 11px; letter-spacing: 1px;
    cursor: pointer; user-select: none;
  }
  .chip:hover { border-color: var(--accent); color: var(--text); }
  .chip.active { background: rgba(0,212,170,0.15); color: var(--accent); border-color: rgba(0,212,170,0.4); }

  .list { background: var(--panel); border: 1px solid var(--line); border-radius: 12px;
    height: calc(100vh - 290px); overflow: hidden; display: flex; flex-direction: column; }
  .body { flex: 1; overflow-y: auto; padding: 0; }
  .body::-webkit-scrollbar { width: 8px; }
  .body::-webkit-scrollbar-thumb { background: var(--line); border-radius: 4px; }
  .row { display: grid; grid-template-columns: 80px 70px 220px 1fr; gap: 12px;
    padding: 7px 16px; font-size: 12px; border-bottom: 1px solid var(--line);
    align-items: baseline; }
  .row:hover { background: rgba(255,255,255,0.02); }
  .row .ts { color: var(--muted); font-variant-numeric: tabular-nums; }
  .row .lvl { text-align: center; padding: 1px 8px; border-radius: 4px;
    font-size: 9px; font-weight: 800; letter-spacing: 1.5px; }
  .row.debug   .lvl { background: rgba(106,116,128,0.15); color: var(--muted); }
  .row.info    .lvl { background: rgba(77,159,255,0.15); color: var(--info); }
  .row.warning .lvl { background: rgba(255,179,71,0.15); color: var(--warn); }
  .row.error   .lvl,
  .row.critical .lvl { background: rgba(255,93,93,0.15); color: var(--err); }
  .row .src { color: var(--info); font-size: 11px; opacity: 0.85; }
  .row .msg { word-break: break-word; white-space: pre-wrap; }

  footer { padding: 12px 20px; background: var(--panel-2); border-top: 1px solid var(--line);
    display: flex; justify-content: space-between; align-items: center;
    font-size: 11px; color: var(--muted); flex-wrap: wrap; gap: 10px; }
  .empty { padding: 40px; text-align: center; color: var(--muted); font-size: 13px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="icon">📡</div>
    <div>
      <h1 id="title">__SERVICE__ · Live Log</h1>
      <p id="sub">Streaming backend events — filter by time, level, logger, text · export anytime</p>
    </div>
    <div class="counters">
      <div class="ctr info">INFO<span class="v" id="c-INFO">0</span></div>
      <div class="ctr warn">WARN<span class="v" id="c-WARNING">0</span></div>
      <div class="ctr err">ERR<span class="v" id="c-ERROR">0</span></div>
      <div class="ctr debug">DBG<span class="v" id="c-DEBUG">0</span></div>
    </div>
  </header>

  <div class="toolbar">
    <label for="lvl-flt">Level</label>
    <select id="lvl-flt">
      <option value="DEBUG">≥ DEBUG (all)</option>
      <option value="INFO" selected>≥ INFO</option>
      <option value="WARNING">≥ WARNING</option>
      <option value="ERROR">≥ ERROR</option>
    </select>
    <label for="src-flt">Logger</label>
    <input type="text" id="src-flt" placeholder="filter by logger name…" autocomplete="off">
    <label for="msg-flt">Contains</label>
    <input type="text" id="msg-flt" placeholder="filter messages…" autocomplete="off">
    <button id="clear">Clear view</button>
    <button id="pause">⏸ Pause</button>
    <div class="spacer"></div>
    <div class="live" id="live"><span class="dot"></span><span id="live-text">LIVE</span></div>
  </div>

  <div class="toolbar">
    <label>Range</label>
    <div class="chips" id="chips">
      <div class="chip active" data-range="live">Live buffer</div>
      <div class="chip" data-range="hour">Last hour</div>
      <div class="chip" data-range="3h">Last 3h</div>
      <div class="chip" data-range="today">Today</div>
      <div class="chip" data-range="yesterday">Yesterday</div>
      <div class="chip" data-range="custom">Custom</div>
    </div>
    <label for="from">From</label>
    <input type="datetime-local" id="from" disabled>
    <label for="to">To</label>
    <input type="datetime-local" id="to" disabled>
    <button id="apply" class="primary">Apply</button>
    <div class="spacer"></div>
    <label>Export</label>
    <button data-fmt="json">JSON</button>
    <button data-fmt="csv">CSV</button>
    <button data-fmt="txt">TXT</button>
  </div>

  <div class="list">
    <div class="body" id="body"><div class="empty">Waiting for log records…</div></div>
    <footer>
      <span id="count">0 / 0 records</span>
      <span id="range-info">Live buffer (last 2000)</span>
      <span>Auto-scroll <span id="auto-state">on</span></span>
    </footer>
  </div>
</div>

<script>
  const $ = (id) => document.getElementById(id);
  const LEVELS = { DEBUG: 10, INFO: 20, WARNING: 30, ERROR: 40, CRITICAL: 50 };
  const body = $("body");
  let records = [];        // current view
  let paused = false;
  let autoScroll = true;
  let minLevel = "INFO";
  let srcFlt = "";
  let msgFlt = "";
  let rangeMode = "live";   // 'live' uses WS stream into buffer; others freeze
  let basePath = "__BASE__";

  body.addEventListener("scroll", () => {
    const near = body.scrollTop + body.clientHeight >= body.scrollHeight - 40;
    autoScroll = near;
    $("auto-state").textContent = autoScroll ? "on" : "paused";
  });

  function visible(rec) {
    if (LEVELS[rec.level] < LEVELS[minLevel]) return false;
    if (srcFlt && !rec.logger.toLowerCase().includes(srcFlt)) return false;
    if (msgFlt && !rec.message.toLowerCase().includes(msgFlt)) return false;
    return true;
  }
  function renderRow(rec) {
    const row = document.createElement("div");
    row.className = "row " + rec.level.toLowerCase();
    row.innerHTML = `<span class="ts">${rec.iso}</span>
      <span class="lvl">${rec.level}</span>
      <span class="src">${rec.logger}</span>
      <span class="msg"></span>`;
    row.querySelector(".msg").textContent = rec.message;
    return row;
  }
  function append(rec) {
    if (rangeMode !== "live" || paused) return updateCount();
    if (!visible(rec)) return updateCount();
    if (body.querySelector(".empty")) body.innerHTML = "";
    body.appendChild(renderRow(rec));
    while (body.childElementCount > 800) body.removeChild(body.firstElementChild);
    if (autoScroll) body.scrollTop = body.scrollHeight;
    updateCount();
  }
  function rerender() {
    body.innerHTML = "";
    if (!records.length) { body.innerHTML = '<div class="empty">No records.</div>'; updateCount(); return; }
    let shown = 0;
    for (const rec of records) {
      if (!visible(rec)) continue;
      body.appendChild(renderRow(rec));
      shown++;
    }
    if (!shown) body.innerHTML = '<div class="empty">No records match the filter.</div>';
    if (autoScroll) body.scrollTop = body.scrollHeight;
    updateCount();
  }
  function updateCount() {
    const shown = body.querySelectorAll(".row").length;
    $("count").textContent = `${shown} / ${records.length} records`;
  }
  function setCounters(c) {
    for (const k of ["DEBUG","INFO","WARNING","ERROR"]) {
      $("c-"+k).textContent = c[k] || 0;
    }
  }

  // Initial snapshot (live buffer).
  fetch(basePath + "/api/logs").then(r => r.json()).then(j => {
    setCounters(j.counters || {});
    records = (j.records || []).slice();
    rerender();
    $("range-info").textContent = `Live buffer (last ${j.capacity})`;
  });

  // WS stream — only feeds the view when rangeMode === 'live'.
  function openWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}${basePath}/api/logs/stream`);
    $("live").classList.remove("off"); $("live-text").textContent = "LIVE";
    ws.addEventListener("message", (m) => {
      try {
        const rec = JSON.parse(m.data);
        const cur = parseInt($("c-"+rec.level).textContent || "0", 10);
        $("c-"+rec.level).textContent = cur + 1;
        if (rangeMode === "live") {
          records.push(rec);
          while (records.length > 5000) records.shift();
          append(rec);
        }
      } catch (e) { console.error(e); }
    });
    ws.addEventListener("close", () => {
      $("live").classList.add("off"); $("live-text").textContent = "RECONNECTING";
      setTimeout(openWS, 1200);
    });
  }
  openWS();

  function pad(n) { return String(n).padStart(2,"0"); }
  function isoLocal(d) {
    return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function applyChip(mode) {
    rangeMode = mode;
    document.querySelectorAll(".chip").forEach(c => c.classList.toggle("active", c.dataset.range === mode));
    const fromEl = $("from"), toEl = $("to");
    fromEl.disabled = toEl.disabled = (mode !== "custom");
    const now = new Date();
    if (mode === "live") {
      $("range-info").textContent = "Live buffer";
      // Snap back to the in-memory snapshot.
      fetch(basePath + "/api/logs").then(r => r.json()).then(j => {
        setCounters(j.counters || {});
        records = (j.records || []).slice();
        rerender();
      });
    } else if (mode === "hour" || mode === "3h") {
      const hrs = mode === "hour" ? 1 : 3;
      const from = new Date(now.getTime() - hrs*3600*1000);
      fromEl.value = isoLocal(from); toEl.value = isoLocal(now);
      fetchRange();
    } else if (mode === "today") {
      const from = new Date(now); from.setHours(0,0,0,0);
      fromEl.value = isoLocal(from); toEl.value = isoLocal(now);
      fetchRange();
    } else if (mode === "yesterday") {
      const from = new Date(now); from.setDate(from.getDate()-1); from.setHours(0,0,0,0);
      const to = new Date(now); to.setDate(to.getDate()-1); to.setHours(23,59,59,0);
      fromEl.value = isoLocal(from); toEl.value = isoLocal(to);
      fetchRange();
    } else if (mode === "custom") {
      $("range-info").textContent = "Custom range — set From / To then Apply";
      // user picks dates, clicks Apply
    }
  }

  function fetchRange() {
    const f = $("from").value, t = $("to").value;
    if (!f && !t) return;
    const q = new URLSearchParams();
    if (f) q.set("from", f);
    if (t) q.set("to", t);
    q.set("level", minLevel);
    if (srcFlt) q.set("logger", srcFlt);
    if (msgFlt) q.set("q", msgFlt);
    fetch(basePath + "/api/logs?" + q.toString()).then(r => r.json()).then(j => {
      records = j.records || [];
      rerender();
      $("range-info").textContent = `${records.length} records · ${f || "—"} → ${t || "now"}`;
    });
  }

  document.querySelectorAll(".chip").forEach(c => c.addEventListener("click", () => applyChip(c.dataset.range)));
  $("apply").addEventListener("click", () => { if (rangeMode === "live") rangeMode = "custom"; fetchRange(); });
  $("lvl-flt").addEventListener("change", (e) => { minLevel = e.target.value; rangeMode === "live" ? rerender() : fetchRange(); });
  $("src-flt").addEventListener("input", (e) => { srcFlt = e.target.value.toLowerCase().trim(); rangeMode === "live" ? rerender() : fetchRange(); });
  $("msg-flt").addEventListener("input", (e) => { msgFlt = e.target.value.toLowerCase().trim(); rangeMode === "live" ? rerender() : fetchRange(); });
  $("clear").addEventListener("click", () => { records = []; rerender(); });
  $("pause").addEventListener("click", () => {
    paused = !paused;
    $("pause").textContent = paused ? "▶ Resume" : "⏸ Pause";
    $("pause").classList.toggle("pause-on", paused);
    if (!paused && rangeMode === "live") rerender();
  });

  // Export buttons
  document.querySelectorAll("[data-fmt]").forEach(b => b.addEventListener("click", () => {
    const fmt = b.dataset.fmt;
    const q = new URLSearchParams();
    q.set("format", fmt);
    const f = $("from").value, t = $("to").value;
    if (f) q.set("from", f);
    if (t) q.set("to", t);
    q.set("level", minLevel);
    if (srcFlt) q.set("logger", srcFlt);
    if (msgFlt) q.set("q", msgFlt);
    window.location.href = basePath + "/api/logs/export?" + q.toString();
  }));
</script>
</body>
</html>
"""


def register_routes(
    app: web.Application,
    buffer: LogBuffer,
    *,
    service_name: str = "Service",
    base_path: str = "",
) -> None:
    """Attach `/logs`, `/api/logs`, `/api/logs/stream`, `/api/logs/export`."""

    async def index(_request: web.Request) -> web.Response:
        html = LOGS_HTML.replace("__SERVICE__", service_name).replace("__BASE__", base_path)
        return web.Response(text=html, content_type="text/html")

    async def snapshot(request: web.Request) -> web.Response:
        q = request.rel_url.query
        # If any filter param is present, run a query instead of returning
        # the raw buffer. Live page calls this with no params on first load.
        if any(k in q for k in ("from", "to", "level", "logger", "q")):
            recs = buffer.query(
                ts_from=_parse_iso(q.get("from")),
                ts_to=_parse_iso(q.get("to")),
                min_level=q.get("level"),
                logger_filter=q.get("logger"),
                text_filter=q.get("q"),
            )
            return web.json_response({
                "records": recs,
                "counters": dict(buffer._counters),
                "capacity": buffer._records.maxlen,
                "service": buffer.service,
                "has_archive": buffer.log_dir is not None,
            })
        return web.json_response(buffer.snapshot())

    async def stream(request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(request)
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        buffer._subs.add(q)
        try:
            while not ws.closed:
                entry = await q.get()
                try:
                    await ws.send_json(entry)
                except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                    break
                except Exception as exc:  # noqa: BLE001
                    if exc.__class__.__name__ in (
                        "ClientConnectionResetError", "ConnectionResetError"
                    ):
                        break
                    break
        finally:
            buffer._subs.discard(q)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        return ws

    async def export(request: web.Request) -> web.Response:
        q = request.rel_url.query
        fmt = (q.get("format") or "json").lower()
        recs = buffer.query(
            ts_from=_parse_iso(q.get("from")),
            ts_to=_parse_iso(q.get("to")),
            min_level=q.get("level"),
            logger_filter=q.get("logger"),
            text_filter=q.get("q"),
        )
        # Pick a sensible filename including the date range.
        from_dt = q.get("from") or "all"
        to_dt = q.get("to") or "now"
        safe_from = from_dt.replace(":", "").replace(" ", "")
        safe_to = to_dt.replace(":", "").replace(" ", "")
        base = f"{buffer.service}-logs-{safe_from}_to_{safe_to}"

        if fmt == "csv":
            body = _records_to_csv(recs)
            resp = web.Response(text=body, content_type="text/csv", charset="utf-8")
            resp.headers["Content-Disposition"] = f'attachment; filename="{base}.csv"'
            return resp
        if fmt == "txt" or fmt == "text":
            body = _records_to_txt(recs)
            resp = web.Response(text=body, content_type="text/plain", charset="utf-8")
            resp.headers["Content-Disposition"] = f'attachment; filename="{base}.txt"'
            return resp
        # default: JSON
        body = json.dumps({"count": len(recs), "records": recs}, ensure_ascii=False, indent=2)
        resp = web.Response(text=body, content_type="application/json", charset="utf-8")
        resp.headers["Content-Disposition"] = f'attachment; filename="{base}.json"'
        return resp

    app.router.add_get(f"{base_path}/logs", index)
    app.router.add_get(f"{base_path}/api/logs", snapshot)
    app.router.add_get(f"{base_path}/api/logs/stream", stream)
    app.router.add_get(f"{base_path}/api/logs/export", export)
