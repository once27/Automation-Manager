"""The background lease sweep must outlive a failed pass."""

import asyncio
from contextlib import suppress

import pytest
from browserfleet_api import main


def test_lease_sweep_continues_after_a_failed_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0

    async def run() -> None:
        swept_again = asyncio.Event()
        loop = asyncio.get_running_loop()

        def sweep() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("database briefly unavailable")
            loop.call_soon_threadsafe(swept_again.set)

        task = asyncio.create_task(main.run_lease_sweep(sweep, interval_seconds=0.01))
        try:
            await asyncio.wait_for(swept_again.wait(), timeout=5)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError, ConnectionError):
                await task

    asyncio.run(run())

    assert calls >= 2
    assert "lease sweep failed" in caplog.text
