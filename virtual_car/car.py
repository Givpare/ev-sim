"""Virtual EV — operated as a client app via the dashboard buttons.

Lifecycle is now event-driven instead of one auto-flow:

    Idle  --(plug)-->  Plugged  --(authorize)-->  Authorized
                                                       |
                                                     start
                                                       v
    Idle  <--(unplug)-- Finishing  <--(stop)--  Charging  (poll loop)

The car exposes action methods (`plug`, `authorize`, `start`, `stop`,
`unplug`) that the dashboard's HTTP endpoints dispatch to. While
connected, a background poll loop pulls charger status, integrates
delivered power into the battery, and pushes EV-side state (SoC,
requested kW) back to the charger.

The user opens http://127.0.0.1:9100/ and clicks through the flow,
just like a real EV companion app driving the cable / wall-box.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .battery import Battery
from .charger_client import ChargerClient, ChargerClientError
from .dashboard import CarDashboard

logger = logging.getLogger(__name__)


@dataclass
class CarConfig:
    charger_url: str = "http://localhost:9000"
    id_tag: str = "RFID001"
    connector_id: int = 1

    battery_kwh: float = 60.0
    start_soc: float = 25.0
    target_soc: float = 95.0
    max_ac_kw: float = 11.0
    max_dc_kw: float = 50.0

    poll_interval_s: float = 1.0
    log_level: str = "INFO"
    log_dir: str = "./logs"  # set to "" to disable on-disk archive

    # Dashboard server (HTTP + WS). Always-on now — it's the UI.
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 9100

    # When True, dashboard's "Stop on target" toggle is on by default.
    auto_stop_on_target: bool = True

    # When True, car automatically cycles: plug→authorize→start→wait→stop→unplug→pause→repeat
    auto_cycle: bool = False
    cycle_pause_s: float = 30.0

    def validate(self) -> None:
        if self.battery_kwh <= 0:
            raise ValueError("battery_kwh must be > 0")
        if not 0 <= self.start_soc <= 100:
            raise ValueError("start_soc must be 0..100")
        if not 0 < self.target_soc <= 100:
            raise ValueError("target_soc must be in (0, 100]")
        if self.max_ac_kw < 0 or self.max_dc_kw < 0:
            raise ValueError("max_*_kw must be >= 0")
        if self.poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be > 0")
        if self.connector_id < 1:
            raise ValueError("connector_id must be >= 1")


class _Phase:
    IDLE = "idle"            # not plugged in
    PLUGGED = "plugged"      # cable connected, not yet authorized
    AUTHORIZED = "authorized"  # tag accepted, ready to start
    CHARGING = "charging"    # transaction active
    FINISHING = "finishing"  # stop sent, cleaning up
    FAULT = "fault"          # error state


class CarActionError(RuntimeError):
    """Raised when a user-initiated action is illegal in the current phase."""


class VirtualCar:
    """Event-driven virtual EV. Dashboard buttons drive the lifecycle."""

    def __init__(self, cfg: CarConfig) -> None:
        cfg.validate()
        self.cfg = cfg
        self.battery = Battery(
            capacity_kwh=cfg.battery_kwh,
            soc_percent=cfg.start_soc,
            max_ac_kw=cfg.max_ac_kw,
            max_dc_kw=cfg.max_dc_kw,
        )
        self._stop = asyncio.Event()
        self._client: ChargerClient | None = None
        self._phase: str = _Phase.IDLE
        self._transaction_id: int | None = None
        self._last_status: str = "Available"
        self._last_id_tag: str = cfg.id_tag
        self._target_soc: float = cfg.target_soc
        self._auto_stop_on_target: bool = cfg.auto_stop_on_target
        self._auto_cycling: bool = cfg.auto_cycle
        self._poll_task: asyncio.Task[None] | None = None
        self._last_print_at: float = 0.0
        self._ema_power_kw: float = 0.0
        self._action_lock = asyncio.Lock()  # serialize button-driven actions
        self.dashboard = CarDashboard(actions=self)
        self._refresh_dashboard(state_text="Idle — ready to plug in", auto_cycle=self._auto_cycling)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> int:
        """Bring up the dashboard and stay running until Ctrl-C.

        Unlike the old `run()`, this does NOT auto-plug or auto-start.
        The user drives the lifecycle by clicking buttons in the UI.
        """
        self._client = ChargerClient(self.cfg.charger_url)
        try:
            try:
                await self.dashboard.serve(self.cfg.dashboard_host, self.cfg.dashboard_port)
            except OSError as exc:
                logger.error("car dashboard could not bind %s:%s — %s",
                             self.cfg.dashboard_host, self.cfg.dashboard_port, exc)
                return 2
            logger.info("virtual car ready — open http://%s:%s/ to operate",
                        self.cfg.dashboard_host, self.cfg.dashboard_port)
            if self.cfg.auto_cycle:
                logger.info("auto-cycle enabled — will loop automatically")
                asyncio.create_task(self._auto_cycle_loop(), name="auto-cycle")
            await self._stop.wait()
            return 0
        finally:
            # Best-effort cleanup of any active session.
            try:
                if self._phase in (_Phase.CHARGING, _Phase.AUTHORIZED, _Phase.PLUGGED, _Phase.FINISHING):
                    await self._safe_stop_and_unplug("Shutdown")
            finally:
                if self._client is not None:
                    await self._client.aclose()
                try:
                    await self.dashboard.cleanup()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # User-initiated actions (called by dashboard HTTP endpoints)
    # ------------------------------------------------------------------

    @property
    def phase(self) -> str:
        return self._phase

    async def plug(self) -> dict[str, Any]:
        async with self._action_lock:
            if self._phase != _Phase.IDLE:
                raise CarActionError(f"cannot plug in while {self._phase}")
            assert self._client is not None
            try:
                resp = await self._client.plug(
                    self.cfg.connector_id,
                    max_ac_kw=self.cfg.max_ac_kw,
                    max_dc_kw=self.cfg.max_dc_kw,
                )
            except ChargerClientError as exc:
                self._refresh_dashboard(state_text=f"Plug-in failed: {exc}")
                raise CarActionError(str(exc)) from exc
            if not resp.get("ok"):
                msg = resp.get("error") or "plug rejected"
                self._refresh_dashboard(state_text=f"Plug-in rejected: {msg}")
                raise CarActionError(msg)
            self._phase = _Phase.PLUGGED
            self._last_status = resp.get("status") or "Preparing"
            self._refresh_dashboard(
                connected=True,
                status=self._last_status,
                state_text="Cable connected · waiting for authorization",
            )
            return {"ok": True, "phase": self._phase, "status": self._last_status}

    async def authorize(self, id_tag: str | None = None) -> dict[str, Any]:
        async with self._action_lock:
            if self._phase not in (_Phase.PLUGGED, _Phase.AUTHORIZED):
                raise CarActionError(f"cannot authorize while {self._phase}")
            assert self._client is not None
            tag = (id_tag or self.cfg.id_tag).strip()
            if not tag:
                raise CarActionError("id_tag is empty")
            try:
                resp = await self._client.authorize(self.cfg.connector_id, tag)
            except ChargerClientError as exc:
                self._refresh_dashboard(state_text=f"Authorize failed: {exc}")
                raise CarActionError(str(exc)) from exc
            if not resp.get("ok"):
                status = resp.get("authorization_status") or "Invalid"
                self._refresh_dashboard(state_text=f"ID Tag {tag} not authorized ({status})")
                raise CarActionError(f"not authorized: {status}")
            self._phase = _Phase.AUTHORIZED
            self._last_id_tag = tag
            self._refresh_dashboard(
                id_tag=tag,
                state_text="ID Tag authorized · ready to start charging",
            )
            return {"ok": True, "phase": self._phase, "id_tag": tag}

    async def start(self) -> dict[str, Any]:
        async with self._action_lock:
            if self._phase != _Phase.AUTHORIZED:
                raise CarActionError(f"cannot start while {self._phase}")
            assert self._client is not None
            try:
                resp = await self._client.start(self.cfg.connector_id, self._last_id_tag)
            except ChargerClientError as exc:
                self._refresh_dashboard(state_text=f"Start failed: {exc}")
                raise CarActionError(str(exc)) from exc
            if not resp.get("ok"):
                msg = resp.get("error") or "start rejected"
                self._refresh_dashboard(state_text=f"Start rejected: {msg}")
                raise CarActionError(msg)
            self._transaction_id = resp.get("transaction_id")
            self._last_status = resp.get("status") or "Charging"
            self._phase = _Phase.CHARGING
            self.battery.reset_tick()
            self._refresh_dashboard(
                transaction_id=self._transaction_id,
                status=self._last_status,
                state_text="Charging session active",
            )
            # Spawn the background poll loop now.
            self._poll_task = asyncio.create_task(self._poll_loop(), name="car-poll")
            return {"ok": True, "phase": self._phase, "transaction_id": self._transaction_id}

    async def stop_charging(self, reason: str | None = None) -> dict[str, Any]:
        async with self._action_lock:
            if self._phase not in (_Phase.CHARGING,):
                raise CarActionError(f"cannot stop while {self._phase}")
            assert self._client is not None
            try:
                await self._client.stop(self.cfg.connector_id, reason=reason or "Local")
            except ChargerClientError as exc:
                self._refresh_dashboard(state_text=f"Stop failed: {exc}")
                raise CarActionError(str(exc)) from exc
            self._phase = _Phase.FINISHING
            self._transaction_id = None
            self._refresh_dashboard(
                transaction_id=None,
                status="Finishing",
                state_text="Transaction stopped · ready to unplug",
                eta_s=None,
                power_kw=0.0,
            )
            # Stop the poll loop; we'll go back to plugged-not-charging
            # until the user unplugs.
            if self._poll_task is not None and not self._poll_task.done():
                self._poll_task.cancel()
            self._phase = _Phase.PLUGGED
            return {"ok": True, "phase": self._phase}

    async def unplug(self) -> dict[str, Any]:
        async with self._action_lock:
            if self._phase == _Phase.IDLE:
                raise CarActionError("already unplugged")
            if self._phase == _Phase.CHARGING:
                # Implicit stop first.
                try:
                    assert self._client is not None
                    await self._client.stop(self.cfg.connector_id, reason="EVDisconnected")
                except ChargerClientError as exc:
                    logger.warning("implicit stop failed during unplug: %s", exc)
                if self._poll_task is not None and not self._poll_task.done():
                    self._poll_task.cancel()
            assert self._client is not None
            try:
                await self._client.unplug(self.cfg.connector_id)
            except ChargerClientError as exc:
                self._refresh_dashboard(state_text=f"Unplug failed: {exc}")
                raise CarActionError(str(exc)) from exc
            self._phase = _Phase.IDLE
            self._transaction_id = None
            self._refresh_dashboard(
                connected=False,
                status="Idle",
                transaction_id=None,
                state_text="Unplugged",
                power_kw=0.0,
                voltage_v=0.0,
                current_a=0.0,
                eta_s=None,
            )
            return {"ok": True, "phase": self._phase}

    async def set_target_soc(self, target: float) -> dict[str, Any]:
        if not 0 < target <= 100:
            raise CarActionError("target must be in (0, 100]")
        self._target_soc = float(target)
        self._refresh_dashboard(target_soc=self._target_soc)
        return {"ok": True, "target_soc": self._target_soc}

    async def set_auto_stop(self, enabled: bool) -> dict[str, Any]:
        self._auto_stop_on_target = bool(enabled)
        self._refresh_dashboard(auto_stop_on_target=self._auto_stop_on_target)
        return {"ok": True, "auto_stop_on_target": self._auto_stop_on_target}

    async def set_auto_cycle(self, enabled: bool) -> dict[str, Any]:
        self._auto_cycling = bool(enabled)
        self._refresh_dashboard(auto_cycle=self._auto_cycling)
        if enabled and not any(t.get_name() == "auto-cycle" for t in asyncio.all_tasks()):
            asyncio.create_task(self._auto_cycle_loop(), name="auto-cycle")
        return {"ok": True, "auto_cycle": self._auto_cycling}

    # ------------------------------------------------------------------
    # Background poll loop
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        cid = self.cfg.connector_id
        try:
            while not self._stop.is_set() and self._phase == _Phase.CHARGING:
                await asyncio.sleep(self.cfg.poll_interval_s)
                if self._phase != _Phase.CHARGING:
                    break
                assert self._client is not None
                try:
                    snap = await self._client.status(cid)
                except ChargerClientError as exc:
                    logger.warning("status poll failed: %s", exc)
                    continue

                self._last_status = snap.get("status") or self._last_status

                # Operator (CPMS) stopped us out-of-band.
                if self._transaction_id is not None and snap.get("transaction_id") is None:
                    logger.info("transaction ended remotely (status=%s)", self._last_status)
                    self._transaction_id = None
                    self._phase = _Phase.PLUGGED
                    self._refresh_dashboard(
                        transaction_id=None,
                        state_text="Stopped remotely by operator",
                        eta_s=None,
                        power_kw=0.0,
                    )
                    return

                delivered_kw = float(snap.get("delivering_kw") or 0.0)
                self.battery.integrate(delivered_kw)

                requested_kw = self._desired_kw(delivered_kw)
                try:
                    await self._client.update(
                        cid,
                        soc_percent=self.battery.soc_percent,
                        requested_kw=requested_kw,
                    )
                except ChargerClientError as exc:
                    logger.warning("update failed: %s", exc)

                self._ema_power_kw = 0.8 * self._ema_power_kw + 0.2 * delivered_kw
                eta_s = self._estimate_eta_s()
                self._refresh_dashboard(
                    status=self._last_status,
                    state_text=self._state_text_for(self._last_status),
                    soc_percent=self.battery.soc_percent,
                    power_kw=delivered_kw,
                    voltage_v=float(snap.get("voltage_v") or 0.0),
                    current_a=float(snap.get("current_a") or 0.0),
                    delivered_kwh=(snap.get("energy_wh") or 0.0) / 1000.0,
                    eta_s=eta_s,
                    transaction_id=snap.get("transaction_id") or self._transaction_id,
                )

                self._maybe_print(delivered_kw, requested_kw, snap)

                if (self._auto_stop_on_target
                        and (self.battery.soc_percent >= self._target_soc or self.battery.is_full)):
                    logger.info("target SoC %.1f%% reached — auto-stop", self.battery.soc_percent)
                    self._refresh_dashboard(state_text="Target SoC reached · auto-stopping")
                    # Release the action lock by issuing stop as a task so
                    # we don't deadlock on the lock we're outside of.
                    asyncio.create_task(self._auto_stop_from_loop())
                    return
        except asyncio.CancelledError:
            pass

    async def _auto_stop_from_loop(self) -> None:
        try:
            await self.stop_charging(reason="Local")
        except CarActionError:
            pass

    async def _auto_cycle_loop(self) -> None:
        """Automatically cycle: plug→authorize→start→(wait for target)→unplug→pause→repeat."""
        await asyncio.sleep(3)  # let the charger finish boot
        try:
            while not self._stop.is_set() and self._auto_cycling:
                # Reset battery to start_soc
                self.battery = Battery(
                    capacity_kwh=self.cfg.battery_kwh,
                    soc_percent=self.cfg.start_soc,
                    max_ac_kw=self.cfg.max_ac_kw,
                    max_dc_kw=self.cfg.max_dc_kw,
                )
                self._target_soc = self.cfg.target_soc
                self._auto_stop_on_target = True
                self._refresh_dashboard(
                    soc_percent=self.battery.soc_percent,
                    state_text=f"Auto-cycle: starting new session (SoC {self.cfg.start_soc:.0f}%→{self.cfg.target_soc:.0f}%)",
                )

                # Plug
                try:
                    await self.plug()
                except CarActionError as exc:
                    logger.warning("auto-cycle plug failed: %s — retrying in 10s", exc)
                    await asyncio.sleep(10)
                    continue

                # Authorize
                await asyncio.sleep(1.5)
                try:
                    await self.authorize()
                except CarActionError as exc:
                    logger.warning("auto-cycle authorize failed: %s", exc)
                    await self._safe_stop_and_unplug("AutoCycle")
                    await asyncio.sleep(10)
                    continue

                # Start
                await asyncio.sleep(1.0)
                try:
                    await self.start()
                except CarActionError as exc:
                    logger.warning("auto-cycle start failed: %s", exc)
                    await self._safe_stop_and_unplug("AutoCycle")
                    await asyncio.sleep(10)
                    continue

                # Wait for charging to finish (auto-stop or remote stop)
                while not self._stop.is_set() and self._phase == _Phase.CHARGING:
                    await asyncio.sleep(1)

                if self._stop.is_set():
                    break

                # Unplug
                await asyncio.sleep(2)
                if self._phase != _Phase.IDLE:
                    try:
                        await self.unplug()
                    except CarActionError:
                        pass

                # Pause between cycles
                pause = int(self.cfg.cycle_pause_s)
                logger.info("auto-cycle: session complete — pausing %ds", pause)
                self._refresh_dashboard(
                    state_text=f"Auto-cycle: pausing {pause}s before next session",
                )
                for _ in range(pause):
                    if self._stop.is_set():
                        break
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _desired_kw(self, just_delivered_kw: float) -> float:
        offered = max(self.battery.max_ac_kw, self.battery.max_dc_kw)
        is_dc = self.battery.max_dc_kw >= self.battery.max_ac_kw and self.battery.max_dc_kw > 0
        accept = self.battery.acceptance_kw(offered, dc=is_dc)
        if just_delivered_kw == 0:
            return accept
        return 0.7 * just_delivered_kw + 0.3 * accept

    def _estimate_eta_s(self) -> float | None:
        if self._ema_power_kw <= 0.1:
            return None
        remaining_pct = max(0.0, self._target_soc - self.battery.soc_percent)
        remaining_kwh = self.cfg.battery_kwh * (remaining_pct / 100.0)
        return (remaining_kwh / self._ema_power_kw) * 3600.0

    def _state_text_for(self, status: str | None) -> str:
        return {
            "Charging": "Power flowing · battery accepting charge",
            "SuspendedEV": "Paused — EV temporarily not accepting",
            "SuspendedEVSE": "Paused — station holding power",
            "Finishing": "Wrapping up session",
            "Preparing": "Cable connected · waiting to start",
            "Available": "Idle",
        }.get(status or "", "—")

    def _maybe_print(self, delivered_kw: float, requested_kw: float, snap: dict[str, Any]) -> None:
        now = time.monotonic()
        if now - self._last_print_at < 5.0:
            return
        self._last_print_at = now
        logger.info(
            "[%s] SoC=%.1f%% delivering=%.2f kW requested=%.2f kW energy=%.2f kWh",
            self._last_status, self.battery.soc_percent, delivered_kw, requested_kw,
            (snap.get("energy_wh") or 0.0) / 1000.0,
        )

    def _refresh_dashboard(self, **overrides: Any) -> None:
        snap: dict[str, Any] = {
            "phase": self._phase,
            "connected": self._phase != _Phase.IDLE,
            "soc_percent": self.battery.soc_percent,
            "battery_kwh": self.cfg.battery_kwh,
            "target_soc": self._target_soc,
            "id_tag": self._last_id_tag,
            "connector_id": self.cfg.connector_id,
            "charger_url": self.cfg.charger_url,
            "status": self._last_status if self._phase != _Phase.IDLE else "Idle",
            "transaction_id": self._transaction_id,
            "auto_stop_on_target": self._auto_stop_on_target,
            "max_ac_kw": self.cfg.max_ac_kw,
            "max_dc_kw": self.cfg.max_dc_kw,
        }
        snap.update(overrides)
        self.dashboard.update(**snap)

    async def _safe_stop_and_unplug(self, reason: str) -> None:
        try:
            if self._phase == _Phase.CHARGING:
                await self.stop_charging(reason=reason)
        except CarActionError:
            pass
        try:
            if self._phase in (_Phase.PLUGGED, _Phase.AUTHORIZED, _Phase.FINISHING):
                await self.unplug()
        except CarActionError:
            pass


def install_signal_handlers(car: VirtualCar) -> None:
    import signal
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, car.stop)
        except NotImplementedError:
            pass
