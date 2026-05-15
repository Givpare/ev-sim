"""Dual-gun smoke test (button-driven cars).

Spins up the 120 kW CCS2 dual-gun charger and two virtual cars.
Each car's dashboard is driven via its action HTTP endpoints — the
test acts like two human drivers tapping plug → authorize → start.
The station-level allocator should split the 120 kW between them.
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
log = logging.getLogger("smoke-dual")

_TX = {"n": 100}

class FakeCsms(Cp):  # type: ignore[misc]
    @on(Action.boot_notification)
    async def b(self, **_): return call_result.BootNotification(current_time="2026-05-13T00:00:00Z", interval=10, status=RegistrationStatus.accepted)
    @on(Action.heartbeat)
    async def h(self, **_): return call_result.Heartbeat(current_time="2026-05-13T00:00:00Z")
    @on(Action.status_notification)
    async def s(self, **_): return call_result.StatusNotification()
    @on(Action.authorize)
    async def a(self, **_): return call_result.Authorize(id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.start_transaction)
    async def st(self, **_):
        _TX["n"] += 1
        return call_result.StartTransaction(transaction_id=_TX["n"],
            id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.stop_transaction)
    async def sp(self, **_): return call_result.StopTransaction(id_tag_info={"status": AuthorizationStatus.accepted})
    @on(Action.meter_values)
    async def m(self, **_): return call_result.MeterValues()


async def _csms_handler(ws):
    cp_id = (ws.request.path if hasattr(ws,"request") else ws.path).rstrip("/").split("/")[-1]
    cp = FakeCsms(cp_id, ws)
    try: await cp.start()
    except websockets.ConnectionClosed: pass


async def _drive(label: str, base: str, id_tag: str) -> dict:
    async with httpx.AsyncClient(base_url=base, timeout=10,
                                  trust_env=False, mounts={}, proxy=None) as c:
        for path, body in [("/api/plug", None),
                           ("/api/authorize", {"id_tag": id_tag}),
                           ("/api/target", {"target_soc": 70.0}),
                           ("/api/start", None)]:
            r = await c.post(path, json=(body or {}))
            r.raise_for_status()
        log.info("[%s] charging…", label)
        for _ in range(120):
            await asyncio.sleep(0.5)
            s = (await c.get("/api/state")).json()
            if s.get("phase") != "charging":
                break
        await c.post("/api/unplug")
        s = (await c.get("/api/state")).json()
        return s


async def main() -> int:
    server = await websockets.serve(_csms_handler, "localhost", 9221, subprotocols=["ocpp1.6"])
    log.info("fake CSMS listening on ws://localhost:9221/ocpp")

    cfg = ChargerConfig(
        cpms_url="ws://localhost:9221/ocpp",
        charge_point_id="CP-DUAL-1",
        car_api_port=9011,
        meter_interval_s=2,
        heartbeat_interval_s=5,
    )
    charger_task = asyncio.create_task(connect_and_run(cfg), name="charger")
    await asyncio.sleep(2)

    def _car_cfg(connector: int, port: int) -> CarConfig:
        return CarConfig(
            charger_url="http://localhost:9011",
            id_tag=f"DEMO-USER-{connector}",
            connector_id=connector,
            battery_kwh=0.05, start_soc=20.0, target_soc=70.0,
            max_ac_kw=0.0, max_dc_kw=120.0, poll_interval_s=0.5,
            dashboard_host="127.0.0.1", dashboard_port=port,
        )
    car1 = VirtualCar(_car_cfg(1, 9111))
    car2 = VirtualCar(_car_cfg(2, 9112))
    t1 = asyncio.create_task(car1.run(), name="car1")
    t2 = asyncio.create_task(car2.run(), name="car2")
    await asyncio.sleep(1.5)

    # Stagger by 1s so we see one alone first, then sharing.
    s1_task = asyncio.create_task(_drive("car1", "http://127.0.0.1:9111", "DEMO-USER-1"))
    await asyncio.sleep(1.0)
    s2_task = asyncio.create_task(_drive("car2", "http://127.0.0.1:9112", "DEMO-USER-2"))
    s1, s2 = await asyncio.wait_for(asyncio.gather(s1_task, s2_task), timeout=60)
    log.info("car1 final SoC=%.2f%%", s1.get("soc_percent"))
    log.info("car2 final SoC=%.2f%%", s2.get("soc_percent"))

    car1.stop(); car2.stop()
    await asyncio.gather(t1, t2, return_exceptions=True)
    charger_task.cancel()
    try: await charger_task
    except (asyncio.CancelledError, Exception): pass
    server.close()
    await server.wait_closed()

    if (s1.get("soc_percent",0) <= 21) or (s2.get("soc_percent",0) <= 21):
        log.error("at least one car barely charged")
        return 1
    log.info("smoke-dual PASSED — car1 %.2f%%, car2 %.2f%%",
             s1.get("soc_percent"), s2.get("soc_percent"))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
