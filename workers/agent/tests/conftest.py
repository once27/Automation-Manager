# pyright: reportPrivateUsage=false
"""Logging is set up per process: put it back after a test that ran a program."""

import logging
import sys
import threading
from collections.abc import Iterator

import pytest
from browserfleet_worker import debug_switches, structured_logs


def _remove_handlers(root: logging.Logger) -> list[logging.Handler]:
    """All but pytest's: such as the command's, the API's from a test of its own in
    this process, or the viewer program's, which writes to a closed stream."""
    found = [
        handler
        for handler in root.handlers
        if not type(handler).__module__.startswith("_pytest.")
    ]
    for handler in found:
        root.removeHandler(handler)
    return found


@pytest.fixture(autouse=True)
def logging_as_before(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Without this, the command run by one test leaves its handler, level, worker
    and credential to the tests after it."""
    # The command removes the first two from the environment. A test must not inherit
    # them, or a format, from the shell that runs it either.
    for name in ("DEBUG", "DEBUGP", structured_logs.FORMAT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(structured_logs, "_worker_id", None)
    monkeypatch.setattr(structured_logs, "_credential_forms", ())
    monkeypatch.setattr(debug_switches, "_removed", [])
    root, websockets = logging.getLogger(), logging.getLogger("websockets")
    levels = root.level, websockets.level
    hooks = sys.excepthook, threading.excepthook
    others = _remove_handlers(root)
    yield
    _remove_handlers(root)
    for handler in others:
        root.addHandler(handler)
    root.setLevel(levels[0])
    websockets.setLevel(levels[1])
    sys.excepthook, threading.excepthook = hooks
