"""CLI entrypoint: `python -m virtual_car ...`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from . import logs as _logs
from .car import CarConfig, VirtualCar, install_signal_handlers


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def parse(argv: list[str]) -> CarConfig:
    p = argparse.ArgumentParser(prog="virtual_car", description="Virtual EV that plugs into a virtual charger")
    p.add_argument("--charger-url", default=_env("CHARGER_URL", "http://localhost:9000"))
    p.add_argument("--id-tag", default=_env("ID_TAG", "RFID001"))
    p.add_argument("--connector", type=int, default=_env_int("CONNECTOR", 1), dest="connector_id")
    p.add_argument("--battery-kwh", type=float, default=_env_float("BATTERY_KWH", 60.0))
    p.add_argument("--start-soc", type=float, default=_env_float("START_SOC", 25.0))
    p.add_argument("--target-soc", type=float, default=_env_float("TARGET_SOC", 95.0))
    p.add_argument("--max-ac-kw", type=float, default=_env_float("MAX_AC_KW", 11.0))
    p.add_argument("--max-dc-kw", type=float, default=_env_float("MAX_DC_KW", 50.0))
    p.add_argument("--poll-interval", type=float, default=_env_float("POLL_INTERVAL_S", 1.0), dest="poll_interval_s")
    p.add_argument("--log-level", default=_env("LOG_LEVEL", "INFO"))
    p.add_argument("--dashboard-host", default=_env("DASHBOARD_HOST", "127.0.0.1"),
                   help='Web UI host (set "" to disable).')
    p.add_argument("--dashboard-port", type=int, default=_env_int("DASHBOARD_PORT", 9100))
    p.add_argument("--log-dir", default=_env("LOG_DIR", "./logs"),
                   help='Directory for daily JSONL log archives (set "" to disable).')
    p.add_argument("--known-chargers", default=_env("KNOWN_CHARGERS", ""),
                   help='Comma-separated list of charger base URLs for dashboard dropdown.')
    p.add_argument("--default-charger", default=_env("DEFAULT_CHARGER", ""),
                   help='Charger URL to start linked to (overrides --charger-url at boot).')
    ns = p.parse_args(argv)
    if ns.default_charger:
        ns.charger_url = ns.default_charger
    # default_charger isn't a CarConfig field — strip before passing.
    kwargs = {k: v for k, v in vars(ns).items() if k != "default_charger"}
    return CarConfig(**kwargs)


def _configure_logging(level: str, log_dir: str | None = None) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )
    _logs.install(
        level=getattr(logging, level.upper(), logging.INFO),
        service="car",
        log_dir=log_dir or None,
    )


async def main_async() -> int:
    cfg = parse(sys.argv[1:])
    _configure_logging(cfg.log_level, getattr(cfg, "log_dir", None))
    car = VirtualCar(cfg)
    install_signal_handlers(car)
    return await car.run()


def main() -> None:
    try:
        sys.exit(asyncio.run(main_async()))
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
