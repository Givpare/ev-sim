"""Connector state machine + per-connector power model.

Models a single physical charging connector following the OCPP 1.6
StatusNotification status enumeration:

    Available -> Preparing -> Charging -> SuspendedEV / SuspendedEVSE
              -> Finishing -> Available
              -> Faulted (from any state)
              -> Unavailable (admin disable)

The state machine is deliberately permissive about "weird" transitions
because real hardware experiences them (e.g. a car unplugged mid-charge
goes Charging -> Finishing -> Available without a clean Stop).

Power model (relevant for 120kW dual-gun CCS2):
- `desired_power_kw()` is what the connector would *like* to deliver
  given the car's ceiling, any charging profile cap, and per-connector
  hardware ceiling. The station-level allocator (in charger.py) then
  scales down across all active connectors when total demand exceeds
  the station cap.
- `current_delivery_kw` is the actual allocated power, written by the
  station allocator on every control tick; the meter integrates this.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable

from .meter import EnergyMeter

logger = logging.getLogger(__name__)


class ConnectorStatus(str, Enum):
    AVAILABLE = "Available"
    PREPARING = "Preparing"
    CHARGING = "Charging"
    SUSPENDED_EV = "SuspendedEV"
    SUSPENDED_EVSE = "SuspendedEVSE"
    FINISHING = "Finishing"
    RESERVED = "Reserved"
    UNAVAILABLE = "Unavailable"
    FAULTED = "Faulted"


# Callback invoked whenever connector status changes - the charger uses
# this to send StatusNotification to the CPMS.
StatusCallback = Callable[[int, ConnectorStatus, str | None], Awaitable[None]]


@dataclass
class CarPresence:
    """What we know about a car currently plugged into this connector."""

    id_tag: str | None = None
    max_ac_kw: float = 0.0
    max_dc_kw: float = 0.0
    requested_kw: float = 0.0   # set by car each status poll; 0 = pause
    soc_percent: float | None = None


@dataclass
class Connector:
    connector_id: int
    max_power_kw: float                    # per-connector hardware ceiling
    meter: EnergyMeter
    is_dc: bool = True                     # CCS2 / CHAdeMO -> DC
    connector_type: str = "CCS2"
    status: ConnectorStatus = ConnectorStatus.AVAILABLE
    on_status_change: StatusCallback | None = None

    transaction_id: int | None = None
    car: CarPresence | None = None

    # Soft-cap from a charging profile (kW). None = no cap.
    profile_limit_kw: float | None = None

    # Set by the station allocator each tick. The meter integrates this.
    current_delivery_kw: float = 0.0

    error_code: str = "NoError"
    last_status_info: str | None = None

    # ---- transitions -----------------------------------------------------

    async def _set(self, new: ConnectorStatus, info: str | None = None) -> None:
        if new == self.status:
            return
        prev = self.status
        self.status = new
        self.last_status_info = info
        logger.info(
            "connector %d (%s): %s -> %s (%s)",
            self.connector_id,
            self.connector_type,
            prev.value,
            new.value,
            info or "",
        )
        if self.on_status_change is not None:
            try:
                await self.on_status_change(self.connector_id, new, info)
            except Exception:  # pragma: no cover - defensive
                logger.exception("status callback raised")

    async def plug_in(self, car: CarPresence) -> None:
        """Car cable connected. Move to Preparing."""
        if self.status not in (
            ConnectorStatus.AVAILABLE,
            ConnectorStatus.RESERVED,
            ConnectorStatus.PREPARING,
        ):
            raise StateError(
                f"cannot plug in while connector is {self.status.value}"
            )
        self.car = car
        await self._set(ConnectorStatus.PREPARING, "EV connected")

    async def start_charging(self, transaction_id: int) -> None:
        if self.status not in (
            ConnectorStatus.PREPARING,
            ConnectorStatus.SUSPENDED_EV,
            ConnectorStatus.SUSPENDED_EVSE,
        ):
            raise StateError(f"cannot start charging from {self.status.value}")
        if self.car is None:
            raise StateError("no car plugged in")
        self.transaction_id = transaction_id
        self.meter.reset_session()
        await self._set(ConnectorStatus.CHARGING, "Charging started")

    async def suspend(self, *, by_ev: bool, info: str | None = None) -> None:
        target = ConnectorStatus.SUSPENDED_EV if by_ev else ConnectorStatus.SUSPENDED_EVSE
        await self._set(target, info)

    async def resume(self) -> None:
        if self.status not in (ConnectorStatus.SUSPENDED_EV, ConnectorStatus.SUSPENDED_EVSE):
            return
        await self._set(ConnectorStatus.CHARGING, "Resumed")

    async def finish(self, info: str | None = None) -> None:
        if self.status == ConnectorStatus.AVAILABLE:
            return
        await self._set(ConnectorStatus.FINISHING, info)

    async def unplug(self) -> None:
        self.car = None
        self.transaction_id = None
        self.current_delivery_kw = 0.0
        await self._set(ConnectorStatus.AVAILABLE, "EV disconnected")

    async def fault(self, error_code: str, info: str | None = None) -> None:
        self.error_code = error_code
        await self._set(ConnectorStatus.FAULTED, info)

    async def clear_fault(self) -> None:
        self.error_code = "NoError"
        await self._set(ConnectorStatus.AVAILABLE, "Fault cleared")

    # ---- power negotiation ----------------------------------------------

    def car_ceiling_kw(self) -> float:
        """Car's own max for this connector type (DC vs AC)."""
        if self.car is None:
            return 0.0
        return self.car.max_dc_kw if self.is_dc else self.car.max_ac_kw

    def desired_power_kw(self) -> float:
        """Power this connector wants to deliver if station capacity allows.

        Bounded by, in order of restrictiveness:
          - per-connector hardware ceiling (`max_power_kw`)
          - smart-charging profile soft cap (`profile_limit_kw`)
          - car's max for this connector type (DC ceiling for CCS2)
          - car's instantaneous request (`requested_kw`) - lets the car
            taper near full SoC, or pause to 0 (-> SuspendedEV)

        The station-level allocator in `charger._control_loop` then
        scales these down across active connectors when their sum
        exceeds the station cap.
        """
        if self.status != ConnectorStatus.CHARGING:
            return 0.0
        if self.car is None:
            return 0.0
        cap = self.max_power_kw
        if self.profile_limit_kw is not None:
            cap = min(cap, self.profile_limit_kw)
        car_max = self.car_ceiling_kw()
        if car_max <= 0:
            # Car has no ceiling for this connector type -> can't accept
            # power on this gun (e.g. AC-only car plugged into a DC gun).
            return 0.0
        cap = min(cap, car_max)
        if self.car.requested_kw > 0:
            cap = min(cap, self.car.requested_kw)
        else:
            cap = 0.0
        return max(cap, 0.0)

    # Backward-compat shim for code that still calls the old name.
    def deliverable_power_kw(self) -> float:
        return self.current_delivery_kw


class StateError(RuntimeError):
    """Illegal connector transition for current state."""
