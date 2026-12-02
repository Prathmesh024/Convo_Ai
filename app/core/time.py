"""
Time helpers.

Section 11 / Rule 1: every timestamp column is ``TIMESTAMP WITHOUT TIME ZONE``
holding UTC, so the application works with *naive* UTC datetimes exclusively.
All code must call :func:`utcnow` instead of touching ``datetime`` directly, so
the convention lives in exactly one place.
"""

from datetime import datetime


def utcnow() -> datetime:
    """Current time as a naive UTC datetime (Section 11 / Rule 1).

    ``datetime.utcnow()`` is deprecated from Python 3.12 but remains the value
    the spec mandates; it is isolated here so it can be swapped in one line.
    """
    return datetime.utcnow()


def to_epoch_seconds(value: datetime) -> int:
    """Convert a naive-UTC datetime to Unix epoch seconds."""
    return int((value - datetime(1970, 1, 1)).total_seconds())
