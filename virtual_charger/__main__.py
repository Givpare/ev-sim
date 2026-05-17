"""CLI entrypoint: `python -m virtual_charger ...`

Single-charger mode (default):
    python -m virtual_charger --cp-id CP001 --cpms-url wss://...

Multi-charger mode (CSMS_API_URL set):
    CSMS_API_URL=http://admin-backend:8000 python -m virtual_charger
    → fetches all chargers from the CSMS REST API and runs one
      VirtualCharger per charger, each on its own car-API port.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from dataclasses import replace

import aiohttp

from . import logs as _logs
from .charger import connect_and_run
from .config import ChargerConfig, parse_args


def _configure_logging(level: str, log_dir: str | None = None) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )
    _logs.install(
        level=getattr(logging, level.upper(), logging.INFO),
        service="charger",
        log_dir=log_dir or None,
    )


async def _fetch_chargers(api_url: str) -> list[dict]:
    """GET {api_url}/api/chargepoints — no auth required (internal call)."""
    url = f"{api_url.rstrip('/')}/api/chargepoints"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            return await resp.json()


def _config_from_csms(row: dict, base: ChargerConfig, port: int) -> ChargerConfig:
    """Build a ChargerConfig from a CSMS charger row, inheriting power/OCPP settings."""
    connectors = row.get("connectors") or []
    connector_count = len([c for c in connectors if c.get("connector_id", 0) > 0])
    if connector_count == 0:
        connector_count = base.connector_count

    return replace(
        base,
        charge_point_id=row["charge_box_id"],
        vendor=row.get("charge_point_vendor") or base.vendor,
        model=row.get("charge_point_model") or base.model,
        serial_number=row.get("charge_point_serial_number") or "",
        charge_box_serial_number=row.get("charge_box_serial_number") or "",
        firmware_version=row.get("fw_version") or base.firmware_version,
        meter_type=row.get("meter_type") or "",
        meter_serial_number=row.get("meter_serial_number") or "",
        iccid=row.get("iccid") or "",
        imsi=row.get("imsi") or "",
        description=row.get("description") or "",
        connector_count=connector_count,
        car_api_port=port,
    )


async def _run_all(configs: list[ChargerConfig], stop: asyncio.Event) -> int:
    """Run every charger concurrently; return when all exit OR stop is set."""
    log = logging.getLogger("virtual_charger.multi")
    log.info("starting %d charger(s): %s",
             len(configs), [c.charge_point_id for c in configs])

    # Registry exposed at /v1/chargers on the first charger's HTTP server.
    # Other services (admin-backend) use this to discover all running chargers.
    registry: list[dict] = [
        {"charge_point_id": cfg.charge_point_id, "port": cfg.car_api_port}
        for cfg in configs
    ]

    async def _one(cfg: ChargerConfig, idx: int) -> None:
        # Only the first charger gets the registry injected (port 9000).
        reg = registry if idx == 0 else None
        while not stop.is_set():
            try:
                await connect_and_run(cfg, charger_registry=reg)
            except Exception as exc:
                log.warning("[%s] crashed: %s — restarting in 10s", cfg.charge_point_id, exc)
                for _ in range(10):
                    if stop.is_set():
                        return
                    await asyncio.sleep(1)

    tasks = [
        asyncio.create_task(_one(cfg, i), name=cfg.charge_point_id)
        for i, cfg in enumerate(configs)
    ]
    waiter = asyncio.create_task(stop.wait(), name="stop-waiter")

    try:
        done, _ = await asyncio.wait({waiter, *tasks}, return_when=asyncio.FIRST_COMPLETED)
        if waiter in done:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return 0
        return 0
    finally:
        for t in [waiter, *tasks]:
            if not t.done():
                t.cancel()


async def main_async() -> int:
    base_cfg = parse_args(sys.argv[1:])
    _configure_logging(base_cfg.log_level, getattr(base_cfg, "log_dir", None))
    log = logging.getLogger("virtual_charger")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _signal() -> None:
        log.info("shutdown signal received")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal)
        except NotImplementedError:
            pass

    csms_api_url = os.environ.get("CSMS_API_URL", "").strip()

    if csms_api_url:
        # ── Multi-charger mode ────────────────────────────────────────────
        log.info("multi-charger mode: fetching charger list from %s", csms_api_url)
        try:
            rows = await _fetch_chargers(csms_api_url)
        except Exception as exc:
            log.error("could not fetch charger list: %s — falling back to single-charger mode", exc)
            rows = []

        if rows:
            base_port = int(os.environ.get("CAR_API_PORT", "9000"))
            configs = [_config_from_csms(row, base_cfg, base_port + i) for i, row in enumerate(rows)]
            return await _run_all(configs, stop)
        else:
            log.warning("no chargers returned by CSMS — running single-charger mode")

    # ── Single-charger mode (original behaviour) ──────────────────────────
    runner = asyncio.create_task(connect_and_run(base_cfg), name="charger")
    waiter = asyncio.create_task(stop.wait(), name="stop-waiter")

    try:
        done, _ = await asyncio.wait({runner, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if waiter in done:
            runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):
                pass
            return 0
        exc = runner.exception()
        if exc:
            log.error("charger exited: %s", exc)
            return 1
        return 0
    finally:
        for t in (runner, waiter):
            if not t.done():
                t.cancel()


def main() -> None:
    try:
        sys.exit(asyncio.run(main_async()))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
