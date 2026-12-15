"""Stop handlers shared by the scheduler and publisher processes."""

import signal
import sys
from collections.abc import Callable
from contextlib import suppress
from types import FrameType


def install_stop_handlers(on_stop: Callable[[], None]) -> Callable[[], None]:
    """Call ``on_stop`` on SIGTERM and Ctrl+C. Returns a function that undoes it.

    As PID 1 in a container an unhandled SIGTERM is ignored, so the handler is
    always installed. ``on_stop`` runs in the main thread between bytecodes.
    """

    def handle(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        on_stop()

    numbers = [signal.SIGTERM, signal.SIGINT]
    if sys.platform == "win32":  # Ctrl+Break
        numbers.append(signal.SIGBREAK)
    previous = {number: signal.signal(number, handle) for number in numbers}

    def restore() -> None:
        for number, handler in previous.items():
            with suppress(TypeError, ValueError):
                signal.signal(number, signal.SIG_DFL if handler is None else handler)

    return restore
