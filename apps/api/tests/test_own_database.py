"""The per-worker databases of a parallel run are gone when the run ends."""

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, text

REPOSITORY_ROOT = Path(__file__).parents[3]
# execnet interrupts a worker that is still busy 5 seconds after it was told to end.
LONGER_THAN_A_WORKER_MAY_TAKE = 8
# The drop forces a checkpoint: over 50 seconds while the whole suite runs beside it.
DROP_SECONDS = 300


def test_a_slow_drop_still_removes_the_databases() -> None:
    """A drop waits for a running checkpoint, which can take minutes on a busy server.

    Here it waits for a lock on the database instead, which can be let go on time.
    """
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL tests")
    run_id = uuid4().hex
    name = f"{make_url(url).database}_gw0_{run_id[:8]}"
    engine = create_engine(url, isolation_level="AUTOCOMMIT")

    def count(query: str) -> int:
        with engine.connect() as connection:
            return connection.execute(text(query), {"name": name}).scalar_one()

    def exists() -> bool:
        return count("SELECT count(*) FROM pg_database WHERE datname = :name") == 1

    def drop_is_waiting() -> bool:
        return (
            count(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND starts_with(query, 'DROP DATABASE') AND strpos(query, :name) > 0"
            )
            == 1
        )

    run = subprocess.Popen(
        [
            *(sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"),
            *("-n", "1", "--testrunuid", run_id, "apps/api/tests/test_health.py"),
        ],
        cwd=REPOSITORY_ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _until(exists)
        with create_engine(url).connect() as holder:
            holder.execute(text(f"COMMENT ON DATABASE \"{name}\" IS 'held'"))
            _until(drop_is_waiting)
            time.sleep(LONGER_THAN_A_WORKER_MAY_TAKE)
        assert run.wait(DROP_SECONDS) == 0
        assert not exists()
    finally:
        if run.poll() is None:
            run.kill()
            run.wait(10)
        with engine.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        engine.dispose()


def _until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline, "the nested run did not get there"
        time.sleep(0.05)
