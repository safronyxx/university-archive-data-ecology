"""Shared date and time helpers."""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> datetime:
    """Return the current UTC time without microseconds."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_iso_date(value: str | None, fallback: datetime) -> datetime:
    """Parse an ISO date value, returning the supplied fallback if invalid."""
    if not value:
        return fallback
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    except ValueError:
        return fallback
