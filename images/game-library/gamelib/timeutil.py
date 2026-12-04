"""Timestamp parsing and formatting. All stored times are aware UTC."""

from __future__ import annotations

from datetime import datetime, timezone


def parse_ts(text: str) -> datetime:
    """Parse an ISO-8601 timestamp with an explicit zone into an aware UTC datetime."""
    if not isinstance(text, str):
        raise ValueError(f"timestamp must be a string, got {type(text).__name__}")
    s = text.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)  # raises ValueError on garbage
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"timestamp has no time zone: {text!r}")
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError as e:
        raise ValueError(f"timestamp out of range: {text!r}") from e


def fmt_ts(dt: datetime) -> str:
    """Fixed-width UTC text, so stored strings sort like the times they name."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
