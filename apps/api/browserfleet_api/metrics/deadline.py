"""A psycopg connection that gives up on a database that has stopped answering.

A network path can die without closing the connection. ``statement_timeout`` does not
help then, because it is the server that applies it, and psycopg waits for an answer
with no limit of its own.
"""

import time
from collections.abc import Generator
from typing import Any

import psycopg
from psycopg.abc import PQGen
from psycopg.waiting import Ready, Wait


class DeadlineConnection(psycopg.Connection[Any]):
    """Closes itself when one operation has waited ``answer_seconds`` for an answer."""

    answer_seconds: float

    def wait[T](self, gen: PQGen[T], interval: float = 0.1) -> T:
        return super().wait(self._bounded(gen), interval=interval)

    def _bounded[T](self, gen: PQGen[T]) -> Generator[Wait, Ready | int, T]:
        # Every operation is a generator that is told, each ``interval``, whether
        # the socket is ready. That is where the time is checked, in this thread.
        give_up_at = time.monotonic() + self.answer_seconds
        try:
            wanted = next(gen)
            while True:
                ready = yield wanted
                if not ready and time.monotonic() > give_up_at:
                    self.close()  # so that the pool drops it
                    raise psycopg.OperationalError(
                        f"the database did not answer in {self.answer_seconds:g} s"
                    )
                wanted = gen.send(ready)
        except StopIteration as done:
            return done.value
