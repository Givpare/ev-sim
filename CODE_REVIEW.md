# /engineering:code-review — EV Sim

Self-review pass. Verified via end-to-end smoke test (`python smoke_test.py`):
**SoC moved 20.00% → 72.36% with all OCPP messages exchanged correctly and clean exit.**

## High-level

- `virtual_charger/` and `virtual_car/` are **separate, runnable packages** with no shared state — they communicate only over OCPP (charger ↔ CPMS) and a local "cable" HTTP+WS API (car ↔ charger), as the user asked.
- Single async event loop per process. No threads.
- Python 3.10+ (uses `X | Y` union syntax).

## Bugs found and fixed during review

| # | Bug | Fix |
|---|-----|-----|
| 1 | Cable API blocked on OCPP CPMS round-trip (deadlock potential, definitely > car HTTP timeout) | Made `StatusNotification` send fire-and-forget via `asyncio.create_task`; kept strong refs in `_bg_tasks` set |
| 2 | `_send_boot_notification()` was awaited BEFORE the OCPP receive loop (`self.start()`) was started → `self.call()` would deadlock waiting for a response that nothing reads off the WS | Start `self.start()` task first, then send Boot |
| 3 | httpx 0.28 picks up `HTTP_PROXY` / `ALL_PROXY` env even with `trust_env=False` if `mounts`/`proxy` aren't explicitly cleared | Pass `trust_env=False, mounts={}, proxy=None` (local-only connection) |
| 4 | Original `_post` swallowed exception type in error message | Changed to `f"... {type(exc).__name__}: {exc!s}"` |

## Concurrency / async correctness

- `_bg_tasks` set keeps strong refs to fire-and-forget tasks so they're not GC'd mid-flight.
- `_control_loop` and `_meter_values_loop` use `try/except CancelledError: pass` so the parent `run()` can cancel them cleanly on shutdown.
- `connect_and_run` uses `async with websockets.connect(...)` so the WS is closed deterministically.
- Cable API uses `aiohttp.web.AppRunner.cleanup()` in `finally` — no leaked sockets.

## OCPP 1.6 correctness

Verified during smoke test:
- `BootNotification` request sent + response respected (`interval` updates heartbeat cadence)
- `Heartbeat` cadence configurable, accepts CPMS override
- `StatusNotification` on connector state transitions
- `Authorize` round-trip before `StartTransaction`
- `StartTransaction` → `MeterValues` (every 2s in test) → `StopTransaction`
- `MeterValues` includes all standard sampled values with correct units: Wh, W, V, A, SoC%
- Inbound `RemoteStartTransaction` / `RemoteStopTransaction` / `Reset` / `UnlockConnector` / `TriggerMessage` / `ChangeConfiguration` / `GetConfiguration` / `ChangeAvailability` / `SetChargingProfile` / `ClearChargingProfile` / `ReserveNow` / `CancelReservation` / `DataTransfer` all wired

## Connector state machine

- All eight OCPP `ChargePointStatus` values represented
- `plug_in` rejects from invalid states with `StateError`
- `start_charging` requires `Preparing`/`Suspended*` (not `Charging`)
- `unplug` always sets `Available` (matches real EV-side disconnect behavior)
- `Faulted` reachable from any state; `clear_fault` returns to `Available`

## Battery model

- CC-CV-style taper (flat 20-80%, linear taper above) is realistic enough for dashboard visualisation
- AC vs DC ceiling gating
- Hard SoC clamp at 100%
- `reset_tick()` to avoid double-counting time across pause/resume

## Risk / not-yet-handled

- **No reconnect to CPMS** if the WS drops mid-session. Production should use `websockets.connect` with reconnect policy + replay queue for un-ack'd MeterValues. *Acceptable for a dev/test sim.*
- **Smart-charging profiles** only honor the first period's `limit` and treat it as kW even when the unit is `A`. *Documented as a known limitation in README.*
- **`Reset` exits the process** rather than reconnecting. A real CP would re-boot itself.
- **No persistence** — meter values, transactions, and SoC are in-memory only.

## Style / readability

- Module docstrings at top of every file explaining purpose
- Public dataclass configs (`ChargerConfig`, `CarConfig`) with `validate()` methods
- Type hints throughout
- Logger per module, no `print` calls in lib code
- No `# type: ignore` except one for the OCPP base class shim

## Verdict

**Working as designed.** End-to-end happy path verified. Reasonable default config, clean shutdown, defensive error handling. Two issues worth tracking for later: CPMS reconnect, smart-charging profile completeness.
