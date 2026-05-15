"""Battery model for a virtual EV.

Models a lithium-ion pack with a realistic charging curve:

  * Below ~20% SoC, slight ramp-up (cells are cold/conservative)
  * 20%–80% SoC, full power accepted
  * Above 80%, taper down toward ~10% of peak as we approach 100%

The model is deliberately simple — it works in the SoC-vs-power space
without trying to model individual cells, chemistry, temperature, etc.
The tapering shape is close enough to be visually realistic for a CPMS
dashboard without committing to a specific battery vendor.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


@dataclass
class Battery:
    """A virtual battery pack.

    Args:
        capacity_kwh: pack usable capacity, kWh
        soc_percent: starting state of charge, 0..100
        max_ac_kw: AC charging ceiling, kW (0 = no AC support)
        max_dc_kw: DC fast-charging ceiling, kW (0 = no DC support)

    The pack tracks total energy in Wh under the hood; SoC% is derived
    so we don't lose precision on small power deliveries.
    """

    capacity_kwh: float
    soc_percent: float = 50.0
    max_ac_kw: float = 11.0
    max_dc_kw: float = 50.0

    # internal — energy in Wh
    _energy_wh: float = 0.0
    _last_tick: float | None = None

    def __post_init__(self) -> None:
        if self.capacity_kwh <= 0:
            raise ValueError("capacity_kwh must be > 0")
        if not 0 <= self.soc_percent <= 100:
            raise ValueError("soc_percent must be 0..100")
        if self.max_ac_kw < 0 or self.max_dc_kw < 0:
            raise ValueError("max_ac_kw and max_dc_kw must be >= 0")
        self._energy_wh = self.capacity_kwh * 1000.0 * (self.soc_percent / 100.0)
        self._last_tick = None

    # ---- accessors -------------------------------------------------------

    @property
    def energy_wh(self) -> float:
        return self._energy_wh

    @property
    def is_full(self) -> bool:
        return self.soc_percent >= 99.999

    # ---- charging dynamics ----------------------------------------------

    def acceptance_kw(self, available_kw: float, *, dc: bool = False) -> float:
        """How many kW the pack will accept right now, given an offered ceiling.

        The effective acceptance is: min(offered, ceiling, taper(SoC)).
        """
        ceiling = self.max_dc_kw if dc else self.max_ac_kw
        if ceiling <= 0:
            return 0.0
        taper = self._taper_factor()
        accept = min(available_kw, ceiling) * taper
        return max(0.0, accept)

    def _taper_factor(self) -> float:
        s = _clamp(self.soc_percent, 0.0, 100.0)
        # 0..20%: linear ramp from 0.7 -> 1.0
        # 20..80%: 1.0 (flat — full power)
        # 80..95%: linear taper 1.0 -> 0.4
        # 95..100%: linear taper 0.4 -> 0.05
        if s < 20.0:
            return 0.7 + (s / 20.0) * 0.3
        if s < 80.0:
            return 1.0
        if s < 95.0:
            return 1.0 - ((s - 80.0) / 15.0) * 0.6  # 1.0 → 0.4
        return 0.4 - ((s - 95.0) / 5.0) * 0.35       # 0.4 → 0.05

    def integrate(self, delivered_kw: float, *, now: float | None = None) -> None:
        """Integrate `delivered_kw` over the time since the last tick.

        Hard-clamps SoC to 100% — over-delivery beyond full is ignored
        (our charger should be tapering by then anyway).
        """
        ts = now if now is not None else time.monotonic()
        if self._last_tick is not None:
            dt = ts - self._last_tick
            if dt > 0 and delivered_kw > 0:
                self._energy_wh += (delivered_kw * 1000.0 * dt) / 3600.0
                cap_wh = self.capacity_kwh * 1000.0
                if self._energy_wh > cap_wh:
                    self._energy_wh = cap_wh
                self.soc_percent = (self._energy_wh / cap_wh) * 100.0
        self._last_tick = ts

    def reset_tick(self) -> None:
        """Forget the last tick — useful when pausing/resuming."""
        self._last_tick = None
