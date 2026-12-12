"""The clock, injectable so tests can move time, and the time formats files use."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    """Now, as an aware UTC datetime."""
    return datetime.now(UTC)


def utc_text(moment: datetime) -> str:
    """UTC ISO 8601 with milliseconds and ``Z``, as files store times."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_utc_text(value: Any) -> datetime | None:
    """The aware time a file stored, or None if *value* is not one."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo is not None else None


def zone(name: str | None) -> ZoneInfo:
    """The zone named, or UTC when the name is missing or unknown."""
    try:
        return ZoneInfo(name or "UTC")
    except ZoneInfoNotFoundError, ValueError:
        return ZoneInfo("UTC")


def local_text(moment: datetime, time_zone: ZoneInfo) -> str:
    """Local ISO 8601 with its offset, to the second."""
    return moment.astimezone(time_zone).isoformat(timespec="seconds")
