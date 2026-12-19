"""Clock abstraction for deterministic expiry and concurrency testing."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Protocol


def ensure_utc(value: datetime) -> datetime:
    """Return a timezone-aware UTC datetime."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_iso_utc(value: datetime) -> str:
    """Serialize a datetime as fixed-precision ISO-8601 UTC text for SQLite ordering."""
    utc_dt = ensure_utc(value)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp stored in SQLite."""
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    return ensure_utc(datetime.fromisoformat(normalized))


class Clock(Protocol):
    """Time source used for reservation creation, deadlines, and expiry sweeps."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...


class SystemClock:
    """Production clock backed by UTC wall-clock time."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class ManualClock:
    """Thread-safe controllable clock for deterministic unit and expiry tests."""

    def __init__(self, initial_time: datetime | None = None) -> None:
        self._lock = threading.Lock()
        self._current = ensure_utc(
            initial_time if initial_time is not None else datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        )

    def now(self) -> datetime:
        with self._lock:
            return self._current

    def advance(self, seconds: float = 0.0, *, minutes: float = 0.0, hours: float = 0.0) -> datetime:
        with self._lock:
            self._current = self._current + timedelta(seconds=seconds, minutes=minutes, hours=hours)
            return self._current

    def set(self, new_time: datetime) -> datetime:
        with self._lock:
            self._current = ensure_utc(new_time)
            return self._current
