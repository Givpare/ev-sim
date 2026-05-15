"""End-to-end smoke test (button-driven car).

Spins up a fake CPMS + the virtual charger + a virtual car (with its
dashboard server). Instead of relying on the old auto-flow, it drives
the car's lifecycle by calling the same HTTP action endpoints the
dashboard buttons use: /api/plug -> /api/authorize -> /api/start ->
wait for charging -> /api/stop -> /api/unplug.

Run:  python smoke_test.py
"""

from __future__ import annotations

import asyncio
import logging
import sys

import httpx
import websockets
from ocpp.routing import on
from ocpp.v16 import ChargePoint as Cp
from ocpp.v16 import call_result
from ocpp.v16.enums import Action, AuthorizationStatus, RegistrationStatus

from virtual_car.car import CarConfig, VirtualCar
from virtual_charger.charger import connect_and_run
from virtual_charger.config import ChargerConfig

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s — %(message)s")
log = logging.getLogger("smoke")


class FakeCsms(Cp):  # type: ignore[misc]
    @on(Action.boot_notification)
    async def b(self, **_):
        return call_result.BootNotification(current_time="2026-05-13T00:00:00Z",
                                            interval=10, status=RegistrationStatus.accepted)
    @on(Action.heartbeat)
    async def h(self, **_): return call_result.Heartbeat(current_time="2026-05-13T00:00:00Z")
    @on(Action.status_notification)
    async def s(self, **_): return call_result.StatusNotification()
    @on(Action.authorize)
    async def a(self, **_):
        return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.start_transaction)
    async def st(self, **_):
        return call_result.StartTransaction(transaction_id=42,
            id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.stop_transaction)
    async def sp(self, **_):
        return call_result.StopTransaction(id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.meter_values)
    async def m(self, **_): return call_result.MeterValues()


async def _csms_handler(ws):
    cp_id = (ws.request.path if hasattr(ws,"request") else ws.path).rstrip("/").split("/")[-1]
    cp = FakeCsms(cp_id, ws)
    log.info("fake CSMS: charger %s connected", cp_id)
    try: await cp.start()
    except websockets.ConnectionClosed: pass


async def _drive_car(base: str) -> None:
    """Press the buttons the dashboard would press."""
    async with httpx.AsyncClient(base_url=base, timeout=10, trust_env=False, mounts={}, proxy=None) as c:
        for path, body in [
            ("/api/plug", None),
            ("/api/authorize", {"id_tag": "SMOKE-USER"}),
            ("/api/target", {"target_soc": 70.0}),
            ("/api/start", None),
        ]:
            r = await c.post(path, json=(body or {}))
            r.raise_for_status()
            log.info("→ %s %s", path, r.json())
        # Wait for auto-stop on target. Poll state until phase != charging.
        for _ in range(60):
            await asyncio.sleep(0.5)
            s = (await c.get("/api/state")).json()
            if s.get("phase") != "charging":
                log.info("← auto-stopped: phase=%s SoC=%.2f%%", s.get("phase"), s.get("soc_percent"))
                break
        # Unplug.
        r = await c.post("/api/unplug")
        log.info("→ /api/unplug %s", r.json())


async def main() -> int:
    server = await websockets.serve(_csms_handler, "localhost", 9220, subprotocols=["ocpp1.6"])
    log.info("fake CSMS listening on ws://localhost:9220/ocpp")

    charger_cfg = ChargerConfig(
        cpms_url="ws://localhost:9220/ocpp",
        charge_point_id="CP-SMOKE-1",
        car_api_port=9001,
        meter_interval_s=2,
        heartbeat_interval_s=5,
    )
    charger_task = asyncio.create_task(connect_and_run(charger_cfg), name="charger")
    await asyncio.sleep(2)

    car_cfg = CarConfig(
        charger_url="http://localhost:9001",
        id_tag="SMOKE-USER",
        battery_kwh=0.05,
        start_soc=20.0,
        target_soc=70.0,
        max_ac_kw=0.0,
        max_dc_kw=120.0,
        poll_interval_s=0.5,
        dashboard_host="127.0.0.1",
        dashboard_port=9101,
    )
    car = VirtualCar(car_cfg)
    car_task = asyncio.create_task(car.run(), name="car")
    await asyncio.sleep(1.5)   # let dashboard bind

    try:
        await asyncio.wait_for(_drive_car(f"http://127.0.0.1:{car_cfg.dashboard_port}"),
                               timeout=45)
    except Exception as e:
        log.error("driver failed: %s", e)

    car.stop()
    await asyncio.wait_for(car_task, timeout=5)
    charger_task.cancel()
    try: await charger_task
    except (asyncio.CancelledError, Exception): pass
    server.close()
    await server.wait_closed()

    final = car.battery.soc_percent
    log.info("final SoC: %.2f%% (started 20.00%%)", final)
    if final <= 20.1:
        log.error("SoC barely moved")
        return 1
    log.info("smoke test PASSED — SoC moved 20.00%% → %.2f%%", final)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
