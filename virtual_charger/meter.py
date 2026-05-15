"""Energy meter — integrates instantaneous power into Wh over time.

We simulate a real meter: it integrates whatever instantaneous power the
charger reports every tick, and exposes a sample shaped for OCPP
MeterValues. The "sample" includes Wh (energy), W (active power), V, A,
and SoC of the connected EV (if any).
"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class MeterSample:
    """A snapshot of meter readings at a moment in time."""

    timestamp: float            # epoch seconds
    energy_wh: float            # cumulative Wh delivered in current transaction
    power_w: float              # instantaneous active power, W
    voltage_v: float            # line voltage, V
    current_a: float            # line current, A
    soc_percent: float | None   # connected EV SoC, if known


class EnergyMeter:
    """Single-connector energy meter.

    The charger calls `update(power_w)` on every control tick (every
    second, say), and `sample(...)` whenever it needs a MeterValues
    reading. Energy is integrated using the elapsed wall time between
    updates, which is robust to variable tick intervals.
    """

    def __init__(self, voltage_v: float, phases: int) -> None:
        if voltage_v <= 0:
            raise ValueError("voltage_v must be > 0")
        if not 1 <= phases <= 3:
            raise ValueError("phases must be 1, 2, or 3")
        self._voltage_v = voltage_v
        self._phases = phases
        self._energy_wh: float = 0.0
        self._instant_power_w: float = 0.0
        self._last_update: float | None = None

    @property
    def energy_wh(self) -> float:
        return self._energy_wh

    @property
    def instant_power_w(self) -> float:
        return self._instant_power_w

    @property
    def voltage_v(self) -> float:
        return self._voltage_v

    @property
    def current_a(self) -> float:
        # P = V * I * phases (approximate — ignores power factor)
        if self._voltage_v <= 0 or self._phases <= 0:
            return 0.0
        return self._instant_power_w / (self._voltage_v * self._phases)

    def reset_session(self) -> None:
        """Zero the integrator at the start of a new transaction."""
        self._energy_wh = 0.0
        self._instant_power_w = 0.0
        self._last_update = None

    def update(self, power_w: float, *, now: float | None = None) -> None:
        """Integrate `power_w` over the time since the last update.

        `now` is an injection point for testing.
        """
        if power_w < 0:
            power_w = 0.0
        ts = now if now is not None else time.monotonic()
        if self._last_update is not None:
            dt = ts - self._last_update
            if dt > 0:
                # Use the *previous* power for the integral over the elapsed
                # interval — trapezoidal would be more accurate, but the
                # time slices are small (~1s) so left-endpoint is fine.
                self._energy_wh += (self._instant_power_w * dt) / 3600.0
        self._instant_power_w = power_w
        self._last_update = ts

    def sample(self, soc_percent: float | None = None) -> MeterSample:
        return MeterSample(
            timestamp=time.time(),
            energy_wh=self._energy_wh,
            power_w=self._instant_power_w,
            voltage_v=self._voltage_v,
            current_a=self.current_a,
            soc_percent=soc_percent,
        )
