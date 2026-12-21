"""The CPU and memory readings a worker sends in ``worker.heartbeat``."""

from typing import Any

# The share in use, 0 to 1.
_FIELDS = ("cpu", "memory")


def read_usage(value: Any) -> tuple[dict[str, float], bool]:
    """The usable readings, and whether everything sent for them was usable.

    Never raises: a bad reading must not cost a worker its heartbeat, or stop a
    scheduler pass. A missing reading is not a bad one, since older workers send none.
    """
    if not isinstance(value, dict):
        return {}, False
    sent: dict[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
    usage: dict[str, float] = {}
    for field in _FIELDS:
        reading = sent.get(field)
        if (
            isinstance(reading, int | float)
            and not isinstance(reading, bool)
            and 0 <= reading <= 1  # also false for NaN
        ):
            usage[field] = float(reading)
    return usage, all(field in usage for field in _FIELDS if field in sent)
