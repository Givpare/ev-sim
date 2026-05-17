"""Configuration for the virtual charger.

Reads from CLI flags first, environment variables second, sensible
defaults last. Pure dataclass so tests can construct one directly
without going through argparse.

Default profile: 120 kW dual-gun CCS2 DC fast charger
(2 connectors, each rated 120 kW, station-level cap 120 kW shared
dynamically across active connectors).
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Connector physical types we model.
# CCS2 is DC fast charging via Type 2 + DC pins (the most common DC
# standard in EU/SEA EV market).
CONN_CCS2 = "CCS2"
CONN_TYPE2 = "Type2"   # AC
CONN_CHADEMO = "CHAdeMO"  # DC, less common now


@dataclass
class ChargerConfig:
    cpms_url: str = field(default_factory=lambda: _env("CPMS_URL", "ws://localhost:9220/ocpp"))
    charge_point_id: str = field(default_factory=lambda: _env("CP_ID", "CP-VIRT-001"))
    vendor: str = field(default_factory=lambda: _env("CP_VENDOR", "EVSim"))
    model: str = field(default_factory=lambda: _env("CP_MODEL", "Virt-DC-120-Dual"))
    serial_number: str = field(default_factory=lambda: _env("CP_SERIAL", "SN-EVSIM-0001"))
    firmware_version: str = field(default_factory=lambda: _env("CP_FIRMWARE", "1.0.0"))
    charge_box_serial_number: str = field(default_factory=lambda: _env("CP_CB_SERIAL", ""))
    meter_type:               str = field(default_factory=lambda: _env("CP_METER_TYPE", ""))
    meter_serial_number:      str = field(default_factory=lambda: _env("CP_METER_SERIAL", ""))
    iccid:                    str = field(default_factory=lambda: _env("CP_ICCID", ""))
    imsi:                     str = field(default_factory=lambda: _env("CP_IMSI", ""))
    description:              str = field(default_factory=lambda: _env("CP_DESCRIPTION", ""))
    temp_ambient_c:  float = field(default_factory=lambda: _env_float("CP_TEMP_AMBIENT",  28.0))
    temp_derating_c: float = field(default_factory=lambda: _env_float("CP_TEMP_DERATING", 55.0))

    # 120 kW dual-gun CCS2: two connectors, each capable of 120 kW,
    # but the station's total power is also 120 kW — so when both
    # connectors are charging simultaneously, the available power is
    # shared dynamically (see allocator in charger._control_loop).
    connector_count: int = field(default_factory=lambda: _env_int("CP_CONNECTORS", 2))
    connector_type: str = field(default_factory=lambda: _env("CP_CONN_TYPE", CONN_CCS2))
    max_power_kw: float = field(default_factory=lambda: _env_float("CP_MAX_KW", 120.0))
    station_max_kw: float = field(default_factory=lambda: _env_float("CP_STATION_MAX_KW", 120.0))

    # DC fast charging — typical pack voltage for a 400V architecture.
    voltage: float = field(default_factory=lambda: _env_float("CP_VOLTAGE", 400.0))
    phases: int = field(default_factory=lambda: _env_int("CP_PHASES", 1))  # DC = single "phase"

    meter_interval_s: int = field(default_factory=lambda: _env_int("METER_INTERVAL_S", 30))
    heartbeat_interval_s: int = field(default_factory=lambda: _env_int("HEARTBEAT_S", 60))

    car_api_host: str = field(default_factory=lambda: _env("CAR_API_HOST", "0.0.0.0"))
    car_api_port: int = field(default_factory=lambda: _env_int("CAR_API_PORT", 9000))

    # If True, skip the OCPP Authorize round-trip and accept any id_tag
    # locally. Useful when developing against a CPMS that doesn't yet
    # have the simulator's id_tag whitelisted.
    accept_any_id_tag: bool = field(
        default_factory=lambda: _env("ACCEPT_ANY_ID_TAG", "false").lower() in ("1", "true", "yes")
    )

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    log_dir: str = field(default_factory=lambda: _env("LOG_DIR", "./logs"))

    def ws_url(self) -> str:
        """Final WS URL the charger connects to.

        OCPP 1.6 convention: the charge-point ID is appended as the last
        path segment of the URL. Strip any trailing slash from the base
        so we don't end up with `//`.
        """
        base = self.cpms_url.rstrip("/")
        return f"{base}/{self.charge_point_id}"

    def is_dc(self) -> bool:
        """True if the connector type is DC (CCS2/CHAdeMO), False for AC."""
        return self.connector_type in (CONN_CCS2, CONN_CHADEMO)

    def validate(self) -> None:
        if self.connector_count < 1:
            raise ValueError("connector_count must be >= 1")
        if self.max_power_kw <= 0:
            raise ValueError("max_power_kw must be > 0")
        if self.station_max_kw <= 0:
            raise ValueError("station_max_kw must be > 0")
        if self.station_max_kw < self.max_power_kw and self.connector_count == 1:
            # Single-connector station shouldn't have a station cap
            # tighter than the connector cap — that's contradictory.
            raise ValueError("station_max_kw < max_power_kw with a single connector")
        if self.meter_interval_s < 1:
            raise ValueError("meter_interval_s must be >= 1")
        if self.heartbeat_interval_s < 1:
            raise ValueError("heartbeat_interval_s must be >= 1")
        if not 1 <= self.phases <= 3:
            raise ValueError("phases must be 1, 2, or 3")
        if not self.cpms_url.startswith(("ws://", "wss://")):
            raise ValueError("cpms_url must be a ws:// or wss:// URL")
        if self.connector_type not in (CONN_CCS2, CONN_TYPE2, CONN_CHADEMO):
            raise ValueError(f"unknown connector_type {self.connector_type!r}")


def parse_args(argv: list[str] | None = None) -> ChargerConfig:
    """Parse argv into a ChargerConfig. Env vars supply defaults."""
    defaults = ChargerConfig()
    p = argparse.ArgumentParser(prog="virtual_charger", description="OCPP 1.6J virtual charge point")
    p.add_argument("--cpms-url", default=defaults.cpms_url)
    p.add_argument("--charge-point-id", default=defaults.charge_point_id)
    p.add_argument("--vendor", default=defaults.vendor)
    p.add_argument("--model", default=defaults.model)
    p.add_argument("--serial-number", default=defaults.serial_number)
    p.add_argument("--firmware-version", default=defaults.firmware_version)
    p.add_argument("--charge-box-serial-number", default=defaults.charge_box_serial_number)
    p.add_argument("--meter-type", default=defaults.meter_type)
    p.add_argument("--meter-serial-number", default=defaults.meter_serial_number)
    p.add_argument("--iccid", default=defaults.iccid)
    p.add_argument("--imsi", default=defaults.imsi)
    p.add_argument("--description", default=defaults.description)
    p.add_argument("--temp-ambient-c", type=float, default=defaults.temp_ambient_c, dest="temp_ambient_c")
    p.add_argument("--temp-derating-c", type=float, default=defaults.temp_derating_c, dest="temp_derating_c")
    p.add_argument("--connector-count", type=int, default=defaults.connector_count)
    p.add_argument("--connector-type", default=defaults.connector_type, choices=[CONN_CCS2, CONN_TYPE2, CONN_CHADEMO])
    p.add_argument("--max-power-kw", type=float, default=defaults.max_power_kw,
                   help="Per-connector hardware ceiling, kW")
    p.add_argument("--station-max-kw", type=float, default=defaults.station_max_kw,
                   help="Total station power cap, kW (shared across active connectors)")
    p.add_argument("--voltage", type=float, default=defaults.voltage)
    p.add_argument("--phases", type=int, default=defaults.phases)
    p.add_argument("--meter-interval", type=int, dest="meter_interval_s", default=defaults.meter_interval_s)
    p.add_argument("--heartbeat-interval", type=int, dest="heartbeat_interval_s", default=defaults.heartbeat_interval_s)
    p.add_argument("--car-api-host", default=defaults.car_api_host)
    p.add_argument("--car-api-port", type=int, default=defaults.car_api_port)
    p.add_argument("--log-level", default=defaults.log_level)
    p.add_argument("--log-dir", default=defaults.log_dir,
                   help='Directory for daily JSONL log archives (set "" to disable).')
    p.add_argument("--accept-any-id-tag", action="store_true", default=defaults.accept_any_id_tag,
                   help="Bypass OCPP Authorize to the CPMS; accept any id_tag locally (DEV ONLY).")

    ns = p.parse_args(argv)
    cfg = ChargerConfig(**vars(ns))
    cfg.validate()
    return cfg
