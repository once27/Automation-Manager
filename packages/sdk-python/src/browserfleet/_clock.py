"""The one place the SDK reads the time and waits, so tests need not."""

from time import monotonic, sleep

__all__ = ["monotonic", "sleep"]
