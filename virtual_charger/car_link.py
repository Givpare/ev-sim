"""Local "cable" API the virtual car connects to.

In a real station, the car talks to the charger over the physical
cable using PWM (AC) or PLC + ISO 15118 (DC fast). We abstract that
away with a small HTTP API + a status-stream WebSocket.

Endpoints:
    POST   /v1/plug              { connector_id, max_ac_kw, max_dc_kw }
    POST   /v1/authorize         { connector_id, id_tag }
    POST   /v1/start             { connector_id, id_tag }
    POST   /v1/stop              { connector_id, reason? }
    POST   /v1/unplug            { connector_id }
    POST   /v1/update            { connector_id, soc_percent, requested_kw }
    GET    /v1/status/{cid}      → JSON snapshot
    WS     /v1/stream/{cid}      → JSON snapshot every second

The handlers delegate to a `Charger` instance via a simple protocol —
see `ChargerLink` below — so this module stays pure aiohttp and can
be tested in isolation.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Awaitable, Callable, Protocol

from aiohttp import WSMsgType, web

from .dashboard import DASHBOARD_HTML
from . import logs as _logs_mod

logger = logging.getLogger(__name__)

# --- protocol the charger must implement -----------------------------------


class ChargerLink(Protocol):
    """Subset of charger functionality the cable API needs."""

    async def car_plug(self, connector_id: int, *, max_ac_kw: float, max_dc_kw: float) -> dict[str, Any]: ...
    async def car_authorize(self, connector_id: int, id_tag: str) -> dict[str, Any]: ...
    async def car_start(self, connector_id: int, id_tag: str) -> dict[str, Any]: ...
    async def car_stop(self, connector_id: int, reason: str | None) -> dict[str, Any]: ...
    async def car_unplug(self, connector_id: int) -> dict[str, Any]: ...
    async def car_update(self, connector_id: int, *, soc_percent: float | None, requested_kw: float) -> dict[str, Any]: ...
    def status_snapshot(self, connector_id: int) -> dict[str, Any]: ...
    def station_info(self) -> dict[str, Any]: ...


# --- request helpers -------------------------------------------------------


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _read_json(request: web.Request) -> dict[str, Any]:
    if request.content_length and request.content_length > 0:
        try:
            return await request.json()
        except json.JSONDecodeError as exc:
            raise web.HTTPBadRequest(reason=f"invalid json: {exc.msg}") from exc
    return {}


def _require_int(body: dict[str, Any], key: str) -> int:
    if key not in body:
        raise web.HTTPBadRequest(reason=f"missing field: {key}")
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise web.HTTPBadRequest(reason=f"{key} must be an integer")
    return value


def _require_str(body: dict[str, Any], key: str) -> str:
    if key not in body or not isinstance(body[key], str) or not body[key]:
        raise web.HTTPBadRequest(reason=f"missing or empty: {key}")
    return body[key]


def _opt_float(body: dict[str, Any], key: str, default: float = 0.0) -> float:
    value = body.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise web.HTTPBadRequest(reason=f"{key} must be a number")
    return float(value)


# --- handlers --------------------------------------------------------------


def _make_handlers(link: ChargerLink) -> dict[str, Callable[[web.Request], Awaitable[web.StreamResponse]]]:

    async def plug(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        ac = _opt_float(body, "max_ac_kw", 0.0)
        dc = _opt_float(body, "max_dc_kw", 0.0)
        result = await link.car_plug(cid, max_ac_kw=ac, max_dc_kw=dc)
        return web.json_response(result)

    async def authorize(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        tag = _require_str(body, "id_tag")
        result = await link.car_authorize(cid, tag)
        return web.json_response(result)

    async def start(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        tag = _require_str(body, "id_tag")
        result = await link.car_start(cid, tag)
        return web.json_response(result)

    async def stop(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        reason = body.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise web.HTTPBadRequest(reason="reason must be string")
        result = await link.car_stop(cid, reason)
        return web.json_response(result)

    async def unplug(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        result = await link.car_unplug(cid)
        return web.json_response(result)

    async def update(request: web.Request) -> web.Response:
        body = await _read_json(request)
        cid = _require_int(body, "connector_id")
        soc_raw = body.get("soc_percent")
        if soc_raw is not None and not isinstance(soc_raw, (int, float)):
            raise web.HTTPBadRequest(reason="soc_percent must be a number or null")
        soc = float(soc_raw) if soc_raw is not None else None
        req_kw = _opt_float(body, "requested_kw", 0.0)
        result = await link.car_update(cid, soc_percent=soc, requested_kw=req_kw)
        return web.json_response(result)

    async def status(request: web.Request) -> web.Response:
        try:
            cid = int(request.match_info["cid"])
        except (KeyError, ValueError):
            return _json_error(400, "invalid connector id")
        try:
            return web.json_response(link.status_snapshot(cid))
        except KeyError:
            return _json_error(404, "no such connector")

    async def station(request: web.Request) -> web.Response:
        return web.json_response(link.station_info())

    async def dashboard(request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    async def stream(request: web.Request) -> web.StreamResponse:
        try:
            cid = int(request.match_info["cid"])
        except (KeyError, ValueError):
            return _json_error(400, "invalid connector id")
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(request)
        try:
            while not ws.closed:
                try:
                    snapshot = link.status_snapshot(cid)
                except KeyError:
                    try:
                        await ws.send_json({"error": "no such connector"})
                    except Exception:
                        pass
                    break
                try:
                    await ws.send_json(snapshot)
                except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                    break
                except Exception as exc:  # noqa: BLE001
                    if exc.__class__.__name__ in (
                        "ClientConnectionResetError", "ConnectionResetError"
                    ):
                        break
                    logger.warning("charger stream send failed: %s: %s", type(exc).__name__, exc)
                    break
                await asyncio.sleep(1.0)
        finally:
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        return ws

    return {
        "plug": plug,
        "authorize": authorize,
        "start": start,
        "stop": stop,
        "unplug": unplug,
        "update": update,
        "status": status,
        "stream": stream,
        "station": station,
        "dashboard": dashboard,
    }


def build_app(link: ChargerLink, charger_registry: list[dict] | None = None) -> web.Application:
    app = web.Application()
    h = _make_handlers(link)
    app.router.add_post("/v1/plug", h["plug"])
    app.router.add_post("/v1/authorize", h["authorize"])
    app.router.add_post("/v1/start", h["start"])
    app.router.add_post("/v1/stop", h["stop"])
    app.router.add_post("/v1/unplug", h["unplug"])
    app.router.add_post("/v1/update", h["update"])
    app.router.add_get("/v1/status/{cid}", h["status"])
    app.router.add_get("/v1/stream/{cid}", h["stream"])
    app.router.add_get("/v1/station", h["station"])
    app.router.add_get("/", h["dashboard"])
    app.router.add_get("/dashboard", h["dashboard"])
    if charger_registry is not None:
        _registry = charger_registry

        async def chargers_list(request: web.Request) -> web.Response:
            return web.json_response(_registry)

        app.router.add_get("/v1/chargers", chargers_list)
    # Backend log viewer — uses the global LogBuffer installed by the
    # service's __main__. If nothing installed it yet, install() returns
    # a fresh empty buffer so the page still renders.
    _logs_mod.register_routes(
        app, _logs_mod.install(), service_name="EV Charger", base_path=""
    )
    return app


async def serve(
    link: ChargerLink,
    host: str,
    port: int,
    charger_registry: list[dict] | None = None,
) -> web.AppRunner:
    """Start the cable API and return the runner so callers can `cleanup()`."""
    app = build_app(link, charger_registry=charger_registry)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    logger.info("cable API listening on http://%s:%s", host, port)
    return runner
