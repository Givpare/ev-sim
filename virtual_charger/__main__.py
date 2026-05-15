"""CLI entrypoint: `python -m virtual_charger ...`."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from . import logs as _logs
from .charger import connect_and_run
from .config import parse_args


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


async def main_async() -> int:
    cfg = parse_args(sys.argv[1:])
    _configure_logging(cfg.log_level, getattr(cfg, "log_dir", None))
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
            # Windows: signal handlers can't be added to the loop.
            pass

    runner = asyncio.create_task(connect_and_run(cfg), name="charger")
    waiter = asyncio.create_task(stop.wait(), name="stop-waiter")

    try:
        done, _ = await asyncio.wait(
            {runner, waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if waiter in done:
            runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            return 0
        # runner exited on its own — propagate any exception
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
