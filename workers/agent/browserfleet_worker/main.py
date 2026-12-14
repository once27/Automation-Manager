"""Command-line entry point for the BrowserFleet worker connection agent."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import threading
from contextlib import suppress
from pathlib import Path
from types import FrameType

from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import load_config


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="browserfleet-worker")
    parser.add_argument(
        "--config", required=True, type=Path, help="provisioned worker JSON"
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    return parser


# Docker sends SIGKILL 10 seconds after SIGTERM, so leave before that.
_SHUTDOWN_DEADLINE_SECONDS = 8


class _Shutdown:
    """Turns SIGTERM and SIGINT into a clean client shutdown.

    ``signal.signal`` rather than ``loop.add_signal_handler``, which Windows
    does not have. As PID 1 in a container, an unhandled SIGTERM is ignored.
    """

    def __init__(self) -> None:
        self._requested = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: WorkerClient | None = None
        self._deadline: threading.Timer | None = None
        self._client_finished = False
        self._previous = {
            number: signal.signal(number, self._handle)
            for number in (signal.SIGTERM, signal.SIGINT)
        }

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        if self._requested:
            return
        self._requested = True
        self._deadline = threading.Timer(_SHUTDOWN_DEADLINE_SECONDS, self._force_exit)
        self._deadline.daemon = True
        self._deadline.start()
        if self._loop is not None and self._client is not None:
            with suppress(RuntimeError):  # the loop has already closed
                self._loop.call_soon_threadsafe(self._client.request_shutdown)

    def _force_exit(self) -> None:
        # Something would not stop. Non-zero only if the client was still busy.
        logging.getLogger(__name__).error("shutdown deadline passed; exiting now")
        os._exit(0 if self._client_finished else 1)

    async def run(self, client: WorkerClient) -> None:
        self._loop = asyncio.get_running_loop()
        self._client = client
        if self._requested:  # the signal arrived while starting up
            client.request_shutdown()
        await client.run()
        self._client_finished = True

    def restore(self) -> None:
        if self._deadline is not None:
            self._deadline.cancel()
        for number, handler in self._previous.items():
            # None means a handler installed outside Python, which cannot be put back.
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


async def _run(config_path: Path, shutdown: _Shutdown) -> None:
    config = load_config(config_path)
    await shutdown.run(WorkerClient(config))


def main(argv: list[str] | None = None) -> int:
    """Run until the server, SIGTERM or Ctrl+C asks the worker to stop."""

    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(levelname)s %(name)s: %(message)s",
    )
    shutdown = _Shutdown()
    try:
        asyncio.run(_run(args.config, shutdown))
    except (OSError, ValueError, RuntimeError) as error:
        logging.getLogger(__name__).error("worker stopped: %s", error)
        return 1
    finally:
        shutdown.restore()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
