"""Playwright's debug switches, which are not allowed on a worker.

With them Playwright writes page addresses, tokens and all, or whole messages
straight to standard error, where nothing redacts them. Its Python side reads
``DEBUG`` once, when it is imported, and its driver inherits it. So this module
imports nothing, and ``__main__`` calls it before anything else.
"""

import os

_SWITCHES = ("DEBUG", "DEBUGP")
_removed: list[str] = []


def remove_debug_switches() -> list[str]:
    """Take them out of the environment; returns all that this process has removed."""
    for name in _SWITCHES:
        if os.environ.pop(name, None) is not None:
            _removed.append(name)
    return list(_removed)
