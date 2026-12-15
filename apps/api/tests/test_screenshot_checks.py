"""Screenshot checks must never hold up an API that is stopping."""

import asyncio
import threading
import time
from collections.abc import Callable
from uuid import uuid4

from browserfleet_api.workers.screenshots import ScreenshotChecks


def test_close_does_not_wait_for_storage_and_tells_checks_not_to_write() -> None:
    reading, storage_answers, done = (threading.Event() for _ in range(3))
    told: list[bool] = []
    started: list[int] = []

    def held(stopping: Callable[[], bool]) -> None:
        started.append(1)
        reading.set()
        storage_answers.wait(10)
        told.append(stopping())
        done.set()

    async def scenario() -> float:
        checks = ScreenshotChecks()
        for _ in range(10):  # most of them waiting for room
            checks.start(held, job_id=uuid4())
        assert await asyncio.to_thread(reading.wait, 5)
        before = time.monotonic()
        await checks.close()
        assert checks.pending == 0
        return time.monotonic() - before

    assert asyncio.run(scenario()) < 1
    storage_answers.set()
    assert done.wait(5)
    time.sleep(0.2)
    assert told and all(told)
    assert len(started) == len(told) <= 4
