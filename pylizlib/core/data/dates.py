"""Ordering helpers for timestamps."""

from datetime import datetime, timedelta


def chronological_key(value: datetime) -> timedelta:
    """Normalize an instant for ordering without modifying the persisted timestamp.

    Args:
        value (datetime): Timestamp. Naive values use local time, with UTC as the fallback for dates
            outside the platform's local conversion range.

    Returns:
        timedelta: Instant relative to datetime.min in UTC, which can be negative for early dates.
    """
    offset = value.utcoffset()
    if offset is None:
        try:
            offset = value.astimezone().utcoffset()
        except (OSError, OverflowError, ValueError):
            pass
    return value.replace(tzinfo=None) - datetime.min - (offset or timedelta())
