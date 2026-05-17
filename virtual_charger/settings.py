"""Persistent runtime settings — overlay on top of `ChargerConfig` defaults.

At startup: load `<data_dir>/settings.json` if it exists and apply over
the defaults from env/CLI. When the user edits settings via the
dashboard, write the JSON back to disk and signal the charger to
reconnect with the new OCPP URL / CP ID.

Only a curated subset of fields is user-editable — things like the
TCP bind host/port stay fixed because changing them would lose the
dashboard connection.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# Fields the user may change at runtime via the dashboard. Everything
# else stays as configured at container start.
EDITABLE_FIELDS: tuple[str, ...] = (
    "cpms_url",
    "charge_point_id",
    "vendor",
    "model",
    "serial_number",
    "firmware_version",
    "connector_count",
    "connector_type",
    "max_power_kw",
    "station_max_kw",
    "voltage",
    "meter_interval_s",
    "heartbeat_interval_s",
    "accept_any_id_tag",
)


def load(path: Path) -> dict[str, Any]:
    """Read settings JSON. Returns {} if missing or unreadable."""
    if not path.is_file():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            logger.warning("settings file %s is not a JSON object; ignoring", path)
            return {}
        # Drop unknown / non-editable keys so a stale file can't reach
        # internal fields.
        return {k: v for k, v in data.items() if k in EDITABLE_FIELDS}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("could not read settings %s: %s", path, exc)
        return {}


def save(path: Path, values: dict[str, Any]) -> None:
    """Atomic write of editable fields to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    clean = {k: v for k, v in values.items() if k in EDITABLE_FIELDS}
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


def apply(cfg: Any, overrides: dict[str, Any]) -> list[str]:
    """Mutate `cfg` in-place with `overrides`. Returns the list of fields
    actually changed."""
    changed: list[str] = []
    for k, v in overrides.items():
        if k not in EDITABLE_FIELDS:
            continue
        if not hasattr(cfg, k):
            continue
        current = getattr(cfg, k)
        if current == v:
            continue
        try:
            setattr(cfg, k, v)
            changed.append(k)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not apply %s=%r: %s", k, v, exc)
    return changed


def validate_partial(overrides: dict[str, Any]) -> list[str]:
    """Light validation of editable fields. Returns list of error messages."""
    errs: list[str] = []
    if "cpms_url" in overrides:
        v = overrides["cpms_url"]
        if not isinstance(v, str) or not v.startswith(("ws://", "wss://")):
            errs.append("cpms_url must start with ws:// or wss://")
    if "charge_point_id" in overrides:
        v = overrides["charge_point_id"]
        if not isinstance(v, str) or not v.strip():
            errs.append("charge_point_id cannot be empty")
        elif "/" in v or " " in v:
            errs.append("charge_point_id cannot contain '/' or whitespace")
    if "model" in overrides:
        v = overrides["model"]
        if not isinstance(v, str) or len(v) > 20:
            errs.append("model must be ≤ 20 chars (OCPP 1.6 limit)")
    for k in ("connector_count",):
        if k in overrides and not isinstance(overrides[k], int):
            errs.append(f"{k} must be an integer")
        elif k in overrides and overrides[k] < 1:
            errs.append(f"{k} must be ≥ 1")
    for k in ("max_power_kw", "station_max_kw", "voltage"):
        if k in overrides and not isinstance(overrides[k], (int, float)):
            errs.append(f"{k} must be a number")
        elif k in overrides and overrides[k] <= 0:
            errs.append(f"{k} must be > 0")
    for k in ("meter_interval_s", "heartbeat_interval_s"):
        if k in overrides and (not isinstance(overrides[k], int) or overrides[k] < 1):
            errs.append(f"{k} must be a positive integer")
    if "connector_type" in overrides:
        if overrides["connector_type"] not in ("CCS2", "Type2", "CHAdeMO"):
            errs.append("connector_type must be CCS2 / Type2 / CHAdeMO")
    if "accept_any_id_tag" in overrides and not isinstance(overrides["accept_any_id_tag"], bool):
        errs.append("accept_any_id_tag must be a boolean")
    return errs
