"""The warning for a container that was started without limits."""

from __future__ import annotations

from pathlib import Path

import pytest
from browserfleet_worker.environments.container_limits import missing_limits


@pytest.mark.parametrize(
    ("memory", "processes", "expected"),
    [
        ("max\n", "max\n", ["memory", "process"]),
        ("max\n", "512\n", ["memory"]),
        ("2147483648\n", "max\n", ["process"]),
        ("2147483648\n", "512\n", []),
        (None, None, []),  # a host, or cgroup v1: nothing can be told
    ],
)
def test_a_limit_is_missed_only_where_the_container_says_max(
    tmp_path: Path, memory: str | None, processes: str | None, expected: list[str]
) -> None:
    for name, text in (("memory.max", memory), ("pids.max", processes)):
        if text is not None:
            (tmp_path / name).write_text(text, encoding="utf-8")

    assert missing_limits(tmp_path) == expected
