"""Field names and value normalisation shared by the push path and the feed.

Every value is normalised before it is compared or stored, so the same logical value always
has the same stored form and an unchanged re-push is never a change.
"""
import re
from datetime import UTC, date, datetime

METADATA_FIELDS = (
    "name", "sorting_name", "description", "genres", "developers", "publishers", "tags",
    "features", "series", "age_ratings", "regions", "platforms", "release_date", "links",
    "critic_score", "community_score", "cover", "background", "icon",
)
STATE_FIELDS = ("completion_status", "favorite", "user_score", "notes")
# An empty value of these is stored as "publisher has none" and hosts never apply it as an erase.
NO_ERASE_FIELDS = frozenset({"description", "cover", "background", "icon"})

LIST_FIELDS = frozenset({"genres", "developers", "publishers", "tags", "features", "series",
                         "age_ratings", "regions", "platforms"})
TEXT_FIELDS = frozenset({"name", "sorting_name", "description", "completion_status", "notes"})
SCORE_FIELDS = frozenset({"critic_score", "community_score", "user_score"})
IMAGE_FIELDS = frozenset({"cover", "background", "icon"})
ALL_FIELDS = frozenset(METADATA_FIELDS) | frozenset(STATE_FIELDS)

_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_RELEASE = re.compile(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?")


def _utf16(s: str) -> bytes:
    # Big-endian UTF-16 bytes order like .NET's ordinal (UTF-16 code unit) comparison.
    return s.encode("utf-16-be", "surrogatepass")


def fold(name: str) -> str:
    """Case-insensitive key, matching .NET OrdinalIgnoreCase (per-character simple upper case).

    Python's str.upper() applies full mappings ("ß" -> "SS"); .NET keeps such characters, so a
    character whose upper case is not a single character is left as it is.
    """
    out = []
    for c in name:
        u = c.upper()
        out.append(u if len(u) == 1 else c)
    return "".join(out)


def name_sort_key(name: str) -> tuple[bytes, bytes]:
    """Case-insensitive order with an ordinal tiebreak."""
    return _utf16(fold(name)), _utf16(name)


def normalize_list(values: list[str]) -> list[str]:
    """Trim, drop empty, dedupe case-insensitively keeping the first spelling, sort."""
    seen: dict[str, str] = {}
    for v in values:
        v = v.strip()
        if v and fold(v) not in seen:
            seen[fold(v)] = v
    return sorted(seen.values(), key=name_sort_key)


def is_encodable(s: str) -> bool:
    """False for a string SQLite cannot store, e.g. one with a lone UTF-16 surrogate."""
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _text(value):
    """Empty and whitespace-only are null, so the two never differ."""
    if _blank(value):
        return None
    if isinstance(value, str) and is_encodable(value):
        return value
    raise ValueError("expected a string or null")


def _list(value):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and is_encodable(v)
                                              for v in value):
        raise ValueError("expected a list of strings")
    return normalize_list(value)


def _score(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError("expected an integer 0-100 or null")
    return value


def _image(value):
    if _blank(value):
        return None
    if (not isinstance(value, dict) or set(value) != {"sha256"}
            or not isinstance(value["sha256"], str) or not _SHA256.fullmatch(value["sha256"])):
        raise ValueError('expected {"sha256": "<64 hex>"} or null')
    return {"sha256": value["sha256"].lower()}


def _release_date(value):
    if value is None:
        return None
    m = _RELEASE.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise ValueError("expected YYYY, YYYY-MM or YYYY-MM-DD")
    year, month, day = m.group(1), m.group(2), m.group(3)
    # date() checks the year range, the month and the day of that month.
    date(int(year), int(month or 1), int(day or 1))
    return value


def _links(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("expected a list of links")
    out = []
    for link in value:
        if (not isinstance(link, dict) or set(link) != {"name", "url"}
                or not all(v is None or (isinstance(v, str) and is_encodable(v))
                           for v in link.values())):
            raise ValueError('expected links as {"name", "url"}')
        out.append({"name": link["name"], "url": link["url"]})
    return out


def _favorite(value):
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value


def normalize_value(field: str, value):
    """Return the stored form of `value` for `field`; raise ValueError if it is not valid."""
    if field in TEXT_FIELDS:
        text = _text(value)
        if field == "name" and text is None:
            raise ValueError("a game needs a name")
        return text
    if field in LIST_FIELDS:
        return _list(value)
    if field in SCORE_FIELDS:
        return _score(value)
    if field in IMAGE_FIELDS:
        return _image(value)
    if field == "release_date":
        return _release_date(value)
    if field == "links":
        return _links(value)
    if field == "favorite":
        return _favorite(value)
    raise ValueError(f"unknown field {field!r}")


MAX_GAME_KEY_LENGTH = 512
MAX_TIMESTAMP_LENGTH = 64


def parse_timestamp(text) -> datetime:
    """ISO-8601 date and time with an offset (normally `Z`) -> aware UTC, millisecond precision."""
    if not isinstance(text, str) or len(text) > MAX_TIMESTAMP_LENGTH or text[10:11] != "T":
        raise ValueError("expected an ISO-8601 UTC timestamp")
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("timestamp needs an offset, normally Z")
    try:
        return to_utc_ms(value)
    except OverflowError as e:  # e.g. 0001-01-01T00:00:00+01:00
        raise ValueError("timestamp out of range") from e


def to_utc_ms(value: datetime) -> datetime:
    """Aware UTC truncated to milliseconds; a naive datetime is taken as UTC."""
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def format_timestamp(value: datetime) -> str:
    """The contract's `YYYY-MM-DDTHH:MM:SS.fffZ`, which also sorts as text."""
    value = to_utc_ms(value)
    # Formatted by hand: strftime's %Y does not zero-pad years below 1000 on every platform.
    return (f"{value.year:04d}-{value.month:02d}-{value.day:02d}T{value.hour:02d}:"
            f"{value.minute:02d}:{value.second:02d}.{value.microsecond // 1000:03d}Z")
