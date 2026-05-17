"""Virtual OCPP 1.6J charge point.

Uses mobilityhouse `ocpp` library:
  * `ocpp.v16.ChargePoint` for the OCPP base class
  * `ocpp.v16.call` for outbound request payloads
  * `ocpp.v16.call_result` for response payloads we return

The class is split into three concerns:

  1. OCPP message exchange (boot, heartbeat, MeterValues, …)
  2. Inbound message handlers (`@on(Action.x)`)
  3. Cable API delegate methods (`car_*`) called by the local HTTP API
     when the virtual car drives the simulator

The control loop runs once per second and computes deliverable power
per connector, integrates it through the meter, and reports MeterValues
on a configurable cadence.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
from typing import Any

import websockets
from ocpp.routing import on
from ocpp.v16 import ChargePoint as Cp
from ocpp.v16 import call, call_result
from ocpp.v16.enums import (
    Action,
    AuthorizationStatus,
    AvailabilityStatus,
    AvailabilityType,
    CancelReservationStatus,
    ChargePointErrorCode,
    ChargePointStatus,
    ChargingProfileStatus,
    ClearChargingProfileStatus,
    ConfigurationStatus,
    DataTransferStatus,
    MessageTrigger,
    RegistrationStatus,
    RemoteStartStopStatus,
    Reason,
    ReservationStatus,
    ResetStatus,
    ResetType,
    TriggerMessageStatus,
    UnlockStatus,
)

from . import car_link
from .config import ChargerConfig
from .connector import CarPresence, Connector, ConnectorStatus, StateError
from .meter import EnergyMeter

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    """OCPP timestamps are ISO 8601 UTC with a Z suffix."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Maps our internal ConnectorStatus → OCPP enum. They line up by name
# but going through a dict makes the boundary explicit.
_OCPP_STATUS = {
    ConnectorStatus.AVAILABLE: ChargePointStatus.available,
    ConnectorStatus.PREPARING: ChargePointStatus.preparing,
    ConnectorStatus.CHARGING: ChargePointStatus.charging,
    ConnectorStatus.SUSPENDED_EV: ChargePointStatus.suspended_ev,
    ConnectorStatus.SUSPENDED_EVSE: ChargePointStatus.suspended_evse,
    ConnectorStatus.FINISHING: ChargePointStatus.finishing,
    ConnectorStatus.RESERVED: ChargePointStatus.reserved,
    ConnectorStatus.UNAVAILABLE: ChargePointStatus.unavailable,
    ConnectorStatus.FAULTED: ChargePointStatus.faulted,
}


# Minimal in-memory authorization list. Real CPs cache the result of an
# Authorize call from the CPMS — we keep it simple: anything goes locally
# unless an explicit blocklist is set.
_LOCAL_BLOCKLIST: set[str] = set()


class VirtualCharger(Cp):
    """OCPP 1.6 charge-point simulator.

    Construction does not connect to anything — call `run()` to start.
    """

    def __init__(self, cfg: ChargerConfig, connection: Any) -> None:
        super().__init__(cfg.charge_point_id, connection)
        self.cfg = cfg
        self._stop_event = asyncio.Event()
        self._connectors: dict[int, Connector] = {}
        self._next_transaction_id: int = 1
        # Strong refs to fire-and-forget background tasks (status notifs etc.)
        # so they aren't garbage-collected before they run.
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._configuration: dict[str, str] = {
            "HeartbeatInterval": str(cfg.heartbeat_interval_s),
            "MeterValueSampleInterval": str(cfg.meter_interval_s),
            "MeterValuesSampledData": "Energy.Active.Import.Register,Power.Active.Import,Voltage,Current.Import,SoC",
            "NumberOfConnectors": str(cfg.connector_count),
            "AuthorizeRemoteTxRequests": "true",
            "AllowOfflineTxForUnknownId": "false",
            "ConnectionTimeOut": "60",
            "ResetRetries": "1",
            "StopTransactionOnEVSideDisconnect": "true",
            "StopTransactionOnInvalidId": "true",
            "TransactionMessageAttempts": "3",
            "TransactionMessageRetryInterval": "60",
            "UnlockConnectorOnEVSideDisconnect": "true",
        }
        # connector 0 represents "the whole station" in OCPP and has no
        # meter; we only model real connectors.
        for cid in range(1, cfg.connector_count + 1):
            self._connectors[cid] = Connector(
                connector_id=cid,
                max_power_kw=cfg.max_power_kw,
                meter=EnergyMeter(cfg.voltage, cfg.phases),
                is_dc=cfg.is_dc(),
                connector_type=cfg.connector_type,
                on_status_change=self._send_status_notification,
            )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Drive the full charger lifecycle. Returns when stop() is set."""
        # The OCPP receive loop must be running BEFORE we make any call(),
        # otherwise self.call() will hang forever waiting for a reply
        # that nothing is reading off the WebSocket.
        rx_task = asyncio.create_task(self.start(), name="ocpp-rx-loop")
        try:
            await self._send_boot_notification()
            # Initial StatusNotification for the station (connector 0)
            # and each real connector.
            await self._send_status_notification(0, ConnectorStatus.AVAILABLE, None)
            for c in self._connectors.values():
                await self._send_status_notification(c.connector_id, c.status, None)

            tasks = [
                rx_task,
                asyncio.create_task(self._heartbeat_loop(), name="heartbeat"),
                asyncio.create_task(self._control_loop(), name="control"),
                asyncio.create_task(self._meter_values_loop(), name="meter-values"),
            ]
            try:
                await self._stop_event.wait()
            finally:
                for t in tasks:
                    t.cancel()
                for t in tasks:
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        pass
        except Exception:
            rx_task.cancel()
            raise

    def stop(self) -> None:
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Outbound OCPP messages
    # ------------------------------------------------------------------

    async def _send_boot_notification(self) -> None:
        req = call.BootNotification(
            charge_point_model=self.cfg.model,
            charge_point_vendor=self.cfg.vendor,
            charge_point_serial_number=self.cfg.serial_number,
            firmware_version=self.cfg.firmware_version,
        )
        try:
            resp = await self.call(req)
        except Exception:
            logger.exception("BootNotification failed; will exit")
            self.stop()
            return

        if resp.status == RegistrationStatus.accepted:
            self.cfg.heartbeat_interval_s = int(resp.interval) or self.cfg.heartbeat_interval_s
            self._configuration["HeartbeatInterval"] = str(self.cfg.heartbeat_interval_s)
            logger.info("CPMS accepted boot; heartbeat interval = %ss", self.cfg.heartbeat_interval_s)
        else:
            logger.warning("CPMS returned %s for BootNotification; will retry", resp.status)
            await asyncio.sleep(min(self.cfg.heartbeat_interval_s, 30))
            await self._send_boot_notification()

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(self.cfg.heartbeat_interval_s)
                if self._stop_event.is_set():
                    return
                try:
                    await self.call(call.Heartbeat())
                except Exception:
                    logger.exception("Heartbeat failed; CPMS link may be unhealthy")
        except asyncio.CancelledError:
            pass

    async def _send_status_notification(
        self,
        connector_id: int,
        status: ConnectorStatus,
        info: str | None,
    ) -> None:
        """Fire-and-forget StatusNotification.

        Connector state machine awaits this callback during plug/start/stop
        flows that are themselves serving an HTTP request from the car.
        We must NOT make the cable API wait on a CPMS round-trip — real
        chargers don't either: the physical state changes immediately,
        and the OCPP message rides along behind it.
        """
        req = call.StatusNotification(
            connector_id=connector_id,
            error_code=ChargePointErrorCode.no_error,
            status=_OCPP_STATUS[status],
            timestamp=_now_iso(),
            info=info or "",
        )

        async def _send() -> None:
            try:
                await self.call(req)
            except Exception:
                logger.exception("StatusNotification failed (connector=%s)", connector_id)

        # Don't await — fire-and-forget. Keep a reference to the task on
        # the instance so it isn't garbage-collected mid-flight.
        task = asyncio.create_task(_send(), name=f"status-notif-{connector_id}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _send_meter_values(self, connector: Connector) -> None:
        if connector.transaction_id is None:
            return
        sample = connector.meter.sample(
            soc_percent=connector.car.soc_percent if connector.car else None
        )
        sampled_value: list[dict[str, Any]] = [
            {
                "value": f"{sample.energy_wh:.2f}",
                "context": "Sample.Periodic",
                "format": "Raw",
                "measurand": "Energy.Active.Import.Register",
                "unit": "Wh",
            },
            {
                "value": f"{sample.power_w:.2f}",
                "context": "Sample.Periodic",
                "format": "Raw",
                "measurand": "Power.Active.Import",
                "unit": "W",
            },
            {
                "value": f"{sample.voltage_v:.1f}",
                "context": "Sample.Periodic",
                "format": "Raw",
                "measurand": "Voltage",
                "unit": "V",
            },
            {
                "value": f"{sample.current_a:.2f}",
                "context": "Sample.Periodic",
                "format": "Raw",
                "measurand": "Current.Import",
                "unit": "A",
            },
        ]
        if sample.soc_percent is not None:
            sampled_value.append(
                {
                    "value": f"{sample.soc_percent:.1f}",
                    "context": "Sample.Periodic",
                    "format": "Raw",
                    "measurand": "SoC",
                    "unit": "Percent",
                }
            )

        req = call.MeterValues(
            connector_id=connector.connector_id,
            transaction_id=connector.transaction_id,
            meter_value=[
                {
                    "timestamp": _now_iso(),
                    "sampled_value": sampled_value,
                }
            ],
        )
        try:
            await self.call(req)
        except Exception:
            logger.exception("MeterValues failed (connector=%s)", connector.connector_id)

    async def _send_authorize(self, id_tag: str) -> AuthorizationStatus:
        # Dev escape hatch: skip the OCPP round-trip entirely and accept
        # any id_tag locally. Use this when the CPMS doesn't yet have
        # the simulator's id_tag in its allowlist.
        if self.cfg.accept_any_id_tag:
            if id_tag in _LOCAL_BLOCKLIST:
                return AuthorizationStatus.blocked
            logger.info("accept_any_id_tag=true; accepting %r locally without OCPP Authorize", id_tag)
            return AuthorizationStatus.accepted
        try:
            resp = await self.call(call.Authorize(id_tag=id_tag))
            status = resp.id_tag_info.get("status") if isinstance(resp.id_tag_info, dict) else getattr(resp.id_tag_info, "status", None)
            return AuthorizationStatus(status) if status else AuthorizationStatus.invalid
        except Exception:
            logger.exception("Authorize failed; falling back to local list")
            if id_tag in _LOCAL_BLOCKLIST:
                return AuthorizationStatus.blocked
            return AuthorizationStatus.accepted

    async def _send_start_transaction(self, connector_id: int, id_tag: str, meter_start_wh: int) -> int | None:
        try:
            resp = await self.call(call.StartTransaction(
                connector_id=connector_id,
                id_tag=id_tag,
                meter_start=meter_start_wh,
                timestamp=_now_iso(),
            ))
        except Exception:
            logger.exception("StartTransaction failed")
            # Fall back to a locally-allocated id so the simulator keeps
            # working even if the CPMS is briefly unavailable.
            tx_id = self._next_transaction_id
            self._next_transaction_id += 1
            return tx_id

        # The library returns ints for transaction_id; normalise.
        try:
            return int(resp.transaction_id)
        except (TypeError, ValueError):
            return None

    async def _send_stop_transaction(
        self,
        connector: Connector,
        id_tag: str | None,
        reason: str | None,
    ) -> None:
        if connector.transaction_id is None:
            return
        try:
            await self.call(call.StopTransaction(
                meter_stop=int(connector.meter.energy_wh),
                timestamp=_now_iso(),
                transaction_id=connector.transaction_id,
                id_tag=id_tag,
                reason=reason or Reason.local,
            ))
        except Exception:
            logger.exception("StopTransaction failed (connector=%s)", connector.connector_id)

    # ------------------------------------------------------------------
    # Inbound OCPP handlers (CPMS → CP)
    # ------------------------------------------------------------------

    @on(Action.remote_start_transaction)
    async def on_remote_start(
        self,
        id_tag: str,
        connector_id: int | None = None,
        charging_profile: dict[str, Any] | None = None,
        **_: Any,
    ) -> call_result.RemoteStartTransaction:
        cid = connector_id or self._first_available_connector_id()
        if cid is None or cid not in self._connectors:
            return call_result.RemoteStartTransaction(status=RemoteStartStopStatus.rejected)

        connector = self._connectors[cid]
        if connector.status not in (ConnectorStatus.PREPARING, ConnectorStatus.AVAILABLE):
            return call_result.RemoteStartTransaction(status=RemoteStartStopStatus.rejected)

        # Stash the profile limit, if any.
        if charging_profile:
            connector.profile_limit_kw = self._extract_profile_limit_kw(charging_profile)

        # Schedule the actual start; OCPP wants us to ack immediately.
        asyncio.create_task(self._remote_start_followup(cid, id_tag))
        return call_result.RemoteStartTransaction(status=RemoteStartStopStatus.accepted)

    async def _remote_start_followup(self, connector_id: int, id_tag: str) -> None:
        connector = self._connectors[connector_id]
        if connector.car is None:
            # No car plugged in. Wait briefly — operator may be remote-starting
            # in advance of the user plugging in. We give them 60s.
            for _ in range(60):
                await asyncio.sleep(1)
                if connector.car is not None:
                    break
            else:
                logger.info("remote start timed out — no EV plugged in connector %d", connector_id)
                return

        try:
            await self._begin_transaction(connector, id_tag, source="remote")
        except StateError as exc:
            logger.warning("remote start could not begin transaction: %s", exc)

    @on(Action.remote_stop_transaction)
    async def on_remote_stop(self, transaction_id: int, **_: Any) -> call_result.RemoteStopTransaction:
        for connector in self._connectors.values():
            if connector.transaction_id == transaction_id:
                asyncio.create_task(
                    self._end_transaction(connector, id_tag=None, reason=Reason.remote)
                )
                return call_result.RemoteStopTransaction(status=RemoteStartStopStatus.accepted)
        return call_result.RemoteStopTransaction(status=RemoteStartStopStatus.rejected)

    @on(Action.reset)
    async def on_reset(self, type: str, **_: Any) -> call_result.Reset:  # noqa: A002 — OCPP keyword
        async def _do_reset() -> None:
            # End all active transactions, then re-boot.
            for connector in list(self._connectors.values()):
                if connector.transaction_id is not None:
                    await self._end_transaction(connector, id_tag=None, reason=Reason.hard_reset)
            self.stop()

        asyncio.create_task(_do_reset())
        return call_result.Reset(status=ResetStatus.accepted)

    @on(Action.change_configuration)
    async def on_change_configuration(self, key: str, value: str, **_: Any) -> call_result.ChangeConfiguration:
        if key not in self._configuration:
            return call_result.ChangeConfiguration(status=ConfigurationStatus.not_supported)
        # Respect the most operationally important keys; everything else
        # is accepted but treated as informational.
        self._configuration[key] = value
        if key == "HeartbeatInterval":
            try:
                self.cfg.heartbeat_interval_s = max(1, int(value))
            except ValueError:
                return call_result.ChangeConfiguration(status=ConfigurationStatus.rejected)
        elif key == "MeterValueSampleInterval":
            try:
                self.cfg.meter_interval_s = max(1, int(value))
            except ValueError:
                return call_result.ChangeConfiguration(status=ConfigurationStatus.rejected)
        return call_result.ChangeConfiguration(status=ConfigurationStatus.accepted)

    @on(Action.get_configuration)
    async def on_get_configuration(self, key: list[str] | None = None, **_: Any) -> call_result.GetConfiguration:
        if not key:
            items = list(self._configuration.items())
            unknown: list[str] = []
        else:
            items = [(k, self._configuration[k]) for k in key if k in self._configuration]
            unknown = [k for k in key if k not in self._configuration]
        return call_result.GetConfiguration(
            configuration_key=[
                {"key": k, "readonly": False, "value": v} for k, v in items
            ],
            unknown_key=unknown,
        )

    @on(Action.unlock_connector)
    async def on_unlock_connector(self, connector_id: int, **_: Any) -> call_result.UnlockConnector:
        connector = self._connectors.get(connector_id)
        if connector is None:
            return call_result.UnlockConnector(status=UnlockStatus.not_supported)
        # Force-unplug. End transaction first if any.
        async def _do_unlock() -> None:
            if connector.transaction_id is not None:
                await self._end_transaction(connector, id_tag=None, reason=Reason.unlock_command)
            await connector.unplug()
        asyncio.create_task(_do_unlock())
        return call_result.UnlockConnector(status=UnlockStatus.unlocked)

    @on(Action.trigger_message)
    async def on_trigger_message(
        self,
        requested_message: str,
        connector_id: int | None = None,
        **_: Any,
    ) -> call_result.TriggerMessage:
        try:
            trig = MessageTrigger(requested_message)
        except ValueError:
            return call_result.TriggerMessage(status=TriggerMessageStatus.not_implemented)

        async def _do_trigger() -> None:
            if trig == MessageTrigger.boot_notification:
                await self._send_boot_notification()
            elif trig == MessageTrigger.heartbeat:
                try:
                    await self.call(call.Heartbeat())
                except Exception:
                    logger.exception("triggered heartbeat failed")
            elif trig == MessageTrigger.status_notification:
                if connector_id is None:
                    for c in self._connectors.values():
                        await self._send_status_notification(c.connector_id, c.status, None)
                elif connector_id in self._connectors:
                    c = self._connectors[connector_id]
                    await self._send_status_notification(c.connector_id, c.status, None)
            elif trig == MessageTrigger.meter_values:
                if connector_id is None:
                    for c in self._connectors.values():
                        await self._send_meter_values(c)
                elif connector_id in self._connectors:
                    await self._send_meter_values(self._connectors[connector_id])

        asyncio.create_task(_do_trigger())
        return call_result.TriggerMessage(status=TriggerMessageStatus.accepted)

    @on(Action.change_availability)
    async def on_change_availability(
        self,
        connector_id: int,
        type: str,  # noqa: A002
        **_: Any,
    ) -> call_result.ChangeAvailability:
        if connector_id == 0:
            # apply to all connectors
            target = AvailabilityType(type)
            async def _apply_all() -> None:
                for c in self._connectors.values():
                    if target == AvailabilityType.inoperative:
                        await c._set(ConnectorStatus.UNAVAILABLE, "Admin disabled")
                    else:
                        if c.status == ConnectorStatus.UNAVAILABLE:
                            await c._set(ConnectorStatus.AVAILABLE, "Admin enabled")
            asyncio.create_task(_apply_all())
            return call_result.ChangeAvailability(status=AvailabilityStatus.accepted)
        if connector_id not in self._connectors:
            return call_result.ChangeAvailability(status=AvailabilityStatus.rejected)
        connector = self._connectors[connector_id]
        target = AvailabilityType(type)
        async def _apply() -> None:
            if target == AvailabilityType.inoperative:
                if connector.transaction_id is not None:
                    return  # scheduled; will apply when transaction ends
                await connector._set(ConnectorStatus.UNAVAILABLE, "Admin disabled")
            else:
                if connector.status == ConnectorStatus.UNAVAILABLE:
                    await connector._set(ConnectorStatus.AVAILABLE, "Admin enabled")
        asyncio.create_task(_apply())
        if connector.transaction_id is not None and target == AvailabilityType.inoperative:
            return call_result.ChangeAvailability(status=AvailabilityStatus.scheduled)
        return call_result.ChangeAvailability(status=AvailabilityStatus.accepted)

    @on(Action.set_charging_profile)
    async def on_set_charging_profile(
        self,
        connector_id: int,
        cs_charging_profiles: dict[str, Any],
        **_: Any,
    ) -> call_result.SetChargingProfile:
        if connector_id != 0 and connector_id not in self._connectors:
            return call_result.SetChargingProfile(status=ChargingProfileStatus.rejected)
        limit_kw = self._extract_profile_limit_kw(cs_charging_profiles)
        if connector_id == 0:
            for c in self._connectors.values():
                c.profile_limit_kw = limit_kw
        else:
            self._connectors[connector_id].profile_limit_kw = limit_kw
        return call_result.SetChargingProfile(status=ChargingProfileStatus.accepted)

    @on(Action.clear_charging_profile)
    async def on_clear_charging_profile(self, **_: Any) -> call_result.ClearChargingProfile:
        for c in self._connectors.values():
            c.profile_limit_kw = None
        return call_result.ClearChargingProfile(status=ClearChargingProfileStatus.accepted)

    @on(Action.reserve_now)
    async def on_reserve_now(self, **_: Any) -> call_result.ReserveNow:
        # Reservations are explicitly out of scope.
        return call_result.ReserveNow(status=ReservationStatus.rejected)

    @on(Action.cancel_reservation)
    async def on_cancel_reservation(self, **_: Any) -> call_result.CancelReservation:
        return call_result.CancelReservation(status=CancelReservationStatus.rejected)

    @on(Action.data_transfer)
    async def on_data_transfer(self, vendor_id: str, **_: Any) -> call_result.DataTransfer:
        # Unknown vendor → rejected per spec.
        return call_result.DataTransfer(status=DataTransferStatus.unknown_vendor_id)

    # ------------------------------------------------------------------
    # Cable API delegate methods (called from car_link.py)
    # ------------------------------------------------------------------

    async def car_plug(self, connector_id: int, *, max_ac_kw: float, max_dc_kw: float) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        car = CarPresence(max_ac_kw=max_ac_kw, max_dc_kw=max_dc_kw)
        try:
            await connector.plug_in(car)
        except StateError as exc:
            return {"ok": False, "error": str(exc), "status": connector.status.value}
        return {"ok": True, "status": connector.status.value}

    async def car_authorize(self, connector_id: int, id_tag: str) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        if connector.car is None:
            return {"ok": False, "error": "no EV plugged in"}
        connector.car.id_tag = id_tag
        status = await self._send_authorize(id_tag)
        return {
            "ok": status == AuthorizationStatus.accepted,
            "authorization_status": status.value,
        }

    async def car_start(self, connector_id: int, id_tag: str) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        if connector.car is None:
            return {"ok": False, "error": "no EV plugged in"}
        try:
            await self._begin_transaction(connector, id_tag, source="car")
        except StateError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "transaction_id": connector.transaction_id, "status": connector.status.value}

    async def car_stop(self, connector_id: int, reason: str | None) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        if connector.transaction_id is None:
            return {"ok": False, "error": "no active transaction"}
        await self._end_transaction(connector, id_tag=connector.car.id_tag if connector.car else None, reason=reason or Reason.local)
        return {"ok": True}

    async def car_unplug(self, connector_id: int) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        if connector.transaction_id is not None:
            # EV side disconnect — stop with the right reason.
            await self._end_transaction(connector, id_tag=None, reason=Reason.ev_disconnected)
        await connector.unplug()
        return {"ok": True, "status": connector.status.value}

    async def car_update(
        self,
        connector_id: int,
        *,
        soc_percent: float | None,
        requested_kw: float,
    ) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        if connector.car is None:
            return {"ok": False, "error": "no EV plugged in"}
        connector.car.soc_percent = soc_percent
        connector.car.requested_kw = max(0.0, requested_kw)
        # If the car has ramped its request to zero while charging, that's
        # a SuspendedEV condition — pause the connector but keep the
        # transaction open.
        if connector.status == ConnectorStatus.CHARGING and requested_kw <= 0.0:
            await connector.suspend(by_ev=True, info="EV requested 0 kW")
        elif connector.status == ConnectorStatus.SUSPENDED_EV and requested_kw > 0.0:
            await connector.resume()
        return {"ok": True, "delivering_kw": connector.deliverable_power_kw()}

    def station_info(self) -> dict[str, Any]:
        """Static metadata about this station for the dashboard."""
        return {
            "charge_point_id": self.cfg.charge_point_id,
            "vendor": self.cfg.vendor,
            "model": self.cfg.model,
            "firmware_version": self.cfg.firmware_version,
            "cpms_url": self.cfg.cpms_url,
            "connector_count": self.cfg.connector_count,
            "connector_type": self.cfg.connector_type,
            "connectors": sorted(self._connectors.keys()),
            "max_power_kw": self.cfg.max_power_kw,
            "station_max_kw": self.cfg.station_max_kw,
            "voltage": self.cfg.voltage,
            "phases": self.cfg.phases,
            "ocpp_version": "1.6J",
        }

    def status_snapshot(self, connector_id: int) -> dict[str, Any]:
        connector = self._require_connector(connector_id)
        sample = connector.meter.sample(
            soc_percent=connector.car.soc_percent if connector.car else None,
        )
        return {
            "connector_id": connector_id,
            "status": connector.status.value,
            "transaction_id": connector.transaction_id,
            "delivering_kw": connector.deliverable_power_kw(),
            "energy_wh": sample.energy_wh,
            "power_w": sample.power_w,
            "voltage_v": sample.voltage_v,
            "current_a": sample.current_a,
            "soc_percent": sample.soc_percent,
            "id_tag": connector.car.id_tag if connector.car else None,
            "profile_limit_kw": connector.profile_limit_kw,
            "error_code": connector.error_code,
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_connector(self, connector_id: int) -> Connector:
        if connector_id not in self._connectors:
            raise KeyError(connector_id)
        return self._connectors[connector_id]

    def _first_available_connector_id(self) -> int | None:
        for cid, c in self._connectors.items():
            if c.status in (ConnectorStatus.AVAILABLE, ConnectorStatus.PREPARING):
                return cid
        return None

    @staticmethod
    def _extract_profile_limit_kw(profile: dict[str, Any]) -> float | None:
        """Pull the first period's limit from a charging profile."""
        try:
            schedule = profile.get("chargingSchedule") or profile.get("charging_schedule")
            if not schedule:
                return None
            unit = (schedule.get("chargingRateUnit") or schedule.get("charging_rate_unit") or "W").upper()
            periods = schedule.get("chargingSchedulePeriod") or schedule.get("charging_schedule_period") or []
            if not periods:
                return None
            limit = float(periods[0].get("limit", 0.0))
            return limit if unit == "W" else limit  # treat A as kW upper bound only loosely
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    async def _begin_transaction(self, connector: Connector, id_tag: str, *, source: str) -> None:
        if connector.car is None:
            raise StateError("no EV plugged in")
        if connector.transaction_id is not None:
            raise StateError("transaction already active")

        # Authorize first if we haven't already this session.
        if connector.car.id_tag != id_tag or source == "remote":
            status = await self._send_authorize(id_tag)
            if status != AuthorizationStatus.accepted:
                logger.info("authorize denied for %s on connector %d (%s)", id_tag, connector.connector_id, status)
                return
            connector.car.id_tag = id_tag

        meter_start = int(connector.meter.energy_wh)
        tx_id = await self._send_start_transaction(connector.connector_id, id_tag, meter_start)
        if tx_id is None:
            logger.warning("CPMS did not return a transaction id; allocating local id")
            tx_id = self._next_transaction_id
            self._next_transaction_id += 1
        await connector.start_charging(tx_id)
        # Send an initial MeterValues so the CPMS sees us live immediately.
        await self._send_meter_values(connector)

    async def _end_transaction(
        self,
        connector: Connector,
        *,
        id_tag: str | None,
        reason: str,
    ) -> None:
        if connector.transaction_id is None:
            return
        await self._send_stop_transaction(connector, id_tag, reason)
        await connector.finish("Transaction stopped")
        # The car may still be plugged in; we go to Available only after unplug.
        connector.transaction_id = None
        # If the EV disconnected, finishing → available immediately.
        if reason in (Reason.ev_disconnected, Reason.unlock_command):
            await connector.unplug()

    async def _meter_values_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                await asyncio.sleep(self.cfg.meter_interval_s)
                if self._stop_event.is_set():
                    return
                for connector in self._connectors.values():
                    if connector.transaction_id is not None:
                        await self._send_meter_values(connector)
        except asyncio.CancelledError:
            pass

    async def _control_loop(self) -> None:
        """1 Hz physics tick.

        On each tick:
          1. Idle connectors zero out the meter integrator.
          2. Active connectors report their *desired* power.
          3. The station-level allocator scales those demands down
             proportionally if their sum exceeds `station_max_kw` --
             this models real dual-gun load balancing where two cars
             plugged into a 120 kW station might each only get 60 kW.
          4. The allocated value gets a small random jitter (so the
             meter doesn't look like a perfect step on dashboards) and
             is fed into the per-connector meter as integrated energy.
        """
        try:
            tick = 1.0
            while not self._stop_event.is_set():
                await asyncio.sleep(tick)
                if self._stop_event.is_set():
                    return
                self._allocate_station_power_and_integrate()
        except asyncio.CancelledError:
            pass

    def _allocate_station_power_and_integrate(self) -> None:
        """Distribute station_max_kw across active connectors, then tick meters."""
        # Step 1: collect demands from connectors that are actively charging.
        demands: dict[int, float] = {}
        for cid, c in self._connectors.items():
            if c.status == ConnectorStatus.CHARGING:
                demands[cid] = c.desired_power_kw()

        # Step 2: allocate against station-level cap.
        station_cap = self.cfg.station_max_kw
        total_demand = sum(demands.values())
        allocations: dict[int, float] = {}
        if total_demand <= station_cap or total_demand == 0:
            allocations = dict(demands)
        else:
            # Proportional fair-share. A more sophisticated allocator
            # could give the EV that needs less its full demand and
            # split the residual among heavier draws, but proportional
            # is what most real DC stations actually do.
            scale = station_cap / total_demand
            allocations = {cid: d * scale for cid, d in demands.items()}

        # Step 3: write back + integrate. Idle connectors get 0.
        for cid, c in self._connectors.items():
            allocated_kw = allocations.get(cid, 0.0)
            if c.status not in (
                ConnectorStatus.CHARGING,
                ConnectorStatus.SUSPENDED_EV,
                ConnectorStatus.SUSPENDED_EVSE,
            ):
                c.current_delivery_kw = 0.0
                c.meter.update(0.0)
                continue
            # Add 5%% jitter on the allocated power for realism.
            noise = random.uniform(-0.05, 0.05) * allocated_kw
            noisy_kw = max(0.0, allocated_kw + noise)
            c.current_delivery_kw = noisy_kw
            c.meter.update(noisy_kw * 1000.0)


# --- top-level runner ------------------------------------------------------


class ChargerSupervisor:
    """Holds a long-running cable API, plus a respawnable OCPP session.

    The cable API binds once (so the dashboard URL doesn't change when
    you edit settings). The OCPP session — the WebSocket to the CPMS,
    the VirtualCharger instance, and all its tasks — can be torn down
    and recreated by calling `reconnect()`. The dashboard's settings
    panel uses this to apply CPMS URL / CP ID changes without
    restarting the container.
    """

    def __init__(self, cfg: ChargerConfig) -> None:
        self.cfg = cfg
        self._cable_runner = None
        self._session_task: asyncio.Task[None] | None = None
        self._current_cp: VirtualCharger | None = None
        self._stop = asyncio.Event()
        self._supervisor_ref: Any = None  # back-reference set by car_link

    # ----- public API used by car_link settings endpoint --------------

    def status(self) -> dict[str, Any]:
        ws_alive = self._current_cp is not None and not self._stop.is_set()
        return {
            "ocpp_connected": ws_alive,
            "ws_url": self.cfg.ws_url(),
            "settings": {
                "cpms_url": self.cfg.cpms_url,
                "charge_point_id": self.cfg.charge_point_id,
                "vendor": self.cfg.vendor,
                "model": self.cfg.model,
                "serial_number": self.cfg.serial_number,
                "firmware_version": self.cfg.firmware_version,
                "connector_count": self.cfg.connector_count,
                "connector_type": self.cfg.connector_type,
                "max_power_kw": self.cfg.max_power_kw,
                "station_max_kw": self.cfg.station_max_kw,
                "voltage": self.cfg.voltage,
                "meter_interval_s": self.cfg.meter_interval_s,
                "heartbeat_interval_s": self.cfg.heartbeat_interval_s,
                "accept_any_id_tag": self.cfg.accept_any_id_tag,
            },
        }

    async def reconnect(self) -> None:
        """Tear down the current OCPP session and start a fresh one
        using the latest `self.cfg`."""
        logger.info("reconnect requested — restarting OCPP session")
        if self._session_task is not None and not self._session_task.done():
            if self._current_cp is not None:
                self._current_cp.stop()
            self._session_task.cancel()
            try:
                await self._session_task
            except (asyncio.CancelledError, Exception):
                pass
        self._session_task = asyncio.create_task(
            self._run_session(), name="ocpp-session"
        )

    # ----- delegate methods so car_link sees a "ChargerLink" ---------

    async def car_plug(self, *args, **kwargs):
        return await self._require_cp().car_plug(*args, **kwargs)

    async def car_authorize(self, *args, **kwargs):
        return await self._require_cp().car_authorize(*args, **kwargs)

    async def car_start(self, *args, **kwargs):
        return await self._require_cp().car_start(*args, **kwargs)

    async def car_stop(self, *args, **kwargs):
        return await self._require_cp().car_stop(*args, **kwargs)

    async def car_unplug(self, *args, **kwargs):
        return await self._require_cp().car_unplug(*args, **kwargs)

    async def car_update(self, *args, **kwargs):
        return await self._require_cp().car_update(*args, **kwargs)

    def status_snapshot(self, *args, **kwargs):
        cp = self._current_cp
        if cp is None:
            # Render a synthetic snapshot so dashboard doesn't 500.
            cid = args[0] if args else kwargs.get("connector_id")
            return {
                "connector_id": cid, "status": "Unavailable",
                "transaction_id": None, "delivering_kw": 0.0,
                "energy_wh": 0.0, "power_w": 0.0, "voltage_v": self.cfg.voltage,
                "current_a": 0.0, "soc_percent": None,
                "id_tag": None, "profile_limit_kw": None,
                "error_code": "OCPP disconnected",
            }
        return cp.status_snapshot(*args, **kwargs)

    def station_info(self):
        cp = self._current_cp
        if cp is None:
            return {
                "charge_point_id": self.cfg.charge_point_id,
                "vendor": self.cfg.vendor, "model": self.cfg.model,
                "firmware_version": self.cfg.firmware_version,
                "cpms_url": self.cfg.cpms_url,
                "connector_count": self.cfg.connector_count,
                "connector_type": self.cfg.connector_type,
                "connectors": list(range(1, self.cfg.connector_count + 1)),
                "max_power_kw": self.cfg.max_power_kw,
                "station_max_kw": self.cfg.station_max_kw,
                "voltage": self.cfg.voltage, "phases": self.cfg.phases,
                "ocpp_version": "1.6J",
                "ocpp_connected": False,
            }
        info = cp.station_info()
        info["ocpp_connected"] = True
        return info

    # ----- internals -------------------------------------------------

    def _require_cp(self) -> VirtualCharger:
        if self._current_cp is None:
            raise RuntimeError("OCPP session not running — set CPMS URL in /settings")
        return self._current_cp

    async def _run_session(self) -> None:
        """One OCPP session: connect, run until stop, retry on error."""
        backoff = 2.0
        while not self._stop.is_set():
            url = self.cfg.ws_url()
            logger.info("connecting OCPP to %s as %s", url, self.cfg.charge_point_id)
            try:
                async with websockets.connect(
                    url,
                    subprotocols=["ocpp1.6"],
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=10,
                ) as ws:
                    cp = VirtualCharger(self.cfg, ws)
                    self._current_cp = cp
                    backoff = 2.0  # reset on successful connect
                    try:
                        await cp.run()
                    finally:
                        self._current_cp = None
                # Normal exit (stop_event set) — leave the loop.
                if self._stop.is_set():
                    return
            except asyncio.CancelledError:
                logger.info("OCPP session cancelled")
                self._current_cp = None
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("OCPP session error: %s — retrying in %.1fs",
                               exc, backoff)
                self._current_cp = None
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    raise
                backoff = min(backoff * 2, 60.0)

    async def run(self) -> None:
        """Bring up cable API + OCPP session. Returns when stop()ed."""
        self._cable_runner = await car_link.serve(
            self, host=self.cfg.car_api_host, port=self.cfg.car_api_port
        )
        # car_link picks the supervisor up via supervisor=, see below.
        try:
            self._session_task = asyncio.create_task(
                self._run_session(), name="ocpp-session"
            )
            await self._stop.wait()
        finally:
            self._stop.set()
            if self._session_task is not None and not self._session_task.done():
                self._session_task.cancel()
                try:
                    await self._session_task
                except (asyncio.CancelledError, Exception):
                    pass
            if self._cable_runner is not None:
                await self._cable_runner.cleanup()

    def stop(self) -> None:
        self._stop.set()


async def connect_and_run(cfg: ChargerConfig) -> None:
    """Run a charger supervisor until cancelled."""
    sup = ChargerSupervisor(cfg)
    await sup.run()
