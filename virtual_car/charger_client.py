"""HTTP/WS client for the virtual charger's cable API.

Mirrors endpoints in `virtual_charger/car_link.py`:
    plug, authorize, start, stop, unplug, update, status, stream

Uses httpx for HTTP and websockets for the streaming endpoint.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urlparse, urlunparse

import httpx
import websockets

logger = logging.getLogger(__name__)


class ChargerClientError(RuntimeError):
    """Raised when the cable API returns an error response."""


def _http_to_ws(url: str) -> str:
    parsed = urlparse(url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


class ChargerClient:
    """Async client for the cable API."""

    def __init__(self, base_url: str, *, timeout_s: float = 30.0) -> None:
        self._base = base_url.rstrip("/")
        # Bypass user's HTTP_PROXY/SOCKS env: this is always a local connection.
        self._client = httpx.AsyncClient(
            base_url=self._base,
            timeout=timeout_s,
            trust_env=False,
            mounts={},
            proxy=None,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "ChargerClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def _post(self, path: str, body: dict) -> dict:
        try:
            resp = await self._client.post(path, json=body)
        except httpx.HTTPError as exc:
            raise ChargerClientError(
                f"POST {path} failed: {type(exc).__name__}: {exc!s}"
            ) from exc
        if resp.status_code >= 400:
            raise ChargerClientError(
                f"POST {path} -> {resp.status_code}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise ChargerClientError(f"POST {path} returned non-JSON body") from exc

    async def _get(self, path: str) -> dict:
        try:
            resp = await self._client.get(path)
        except httpx.HTTPError as exc:
            raise ChargerClientError(
                f"GET {path} failed: {type(exc).__name__}: {exc!s}"
            ) from exc
        if resp.status_code >= 400:
            raise ChargerClientError(
                f"GET {path} -> {resp.status_code}: {resp.text[:200]}"
            )
        try:
            return resp.json()
        except json.JSONDecodeError as exc:
            raise ChargerClientError(f"GET {path} returned non-JSON body") from exc

    async def plug(self, connector_id: int, *, max_ac_kw: float, max_dc_kw: float) -> dict:
        return await self._post("/v1/plug", {
            "connector_id": connector_id,
            "max_ac_kw": max_ac_kw,
            "max_dc_kw": max_dc_kw,
        })

    async def authorize(self, connector_id: int, id_tag: str) -> dict:
        return await self._post("/v1/authorize", {"connector_id": connector_id, "id_tag": id_tag})

    async def start(self, connector_id: int, id_tag: str) -> dict:
        return await self._post("/v1/start", {"connector_id": connector_id, "id_tag": id_tag})

    async def stop(self, connector_id: int, *, reason: str | None = None) -> dict:
        body: dict = {"connector_id": connector_id}
        if reason is not None:
            body["reason"] = reason
        return await self._post("/v1/stop", body)

    async def unplug(self, connector_id: int) -> dict:
        return await self._post("/v1/unplug", {"connector_id": connector_id})

    async def update(self, connector_id: int, *, soc_percent: float | None, requested_kw: float) -> dict:
        return await self._post("/v1/update", {
            "connector_id": connector_id,
            "soc_percent": soc_percent,
            "requested_kw": requested_kw,
        })

    async def status(self, connector_id: int) -> dict:
        return await self._get(f"/v1/status/{connector_id}")

    @asynccontextmanager
    async def stream(self, connector_id: int) -> AsyncIterator["StatusStream"]:
        ws_url = f"{_http_to_ws(self._base)}/v1/stream/{connector_id}"
        try:
            async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
                yield StatusStream(ws)
        except OSError as exc:
            raise ChargerClientError(f"stream connect failed: {exc}") from exc


class StatusStream:
    """Iterates JSON snapshots from the cable API stream."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws

    async def __aiter__(self) -> AsyncIterator[dict]:
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    logger.warning("stream payload was not JSON: %r", raw[:120])
                    continue
        except websockets.ConnectionClosed:
            return
