import pytest

from mirror.normalize import (
    LIST_FIELDS,
    METADATA_FIELDS,
    NO_ERASE_FIELDS,
    STATE_FIELDS,
    format_timestamp,
    normalize_list,
    normalize_value,
    parse_timestamp,
)


def test_field_sets_match_contract():
    assert METADATA_FIELDS == (
        "name", "sorting_name", "description", "genres", "developers", "publishers", "tags",
        "features", "series", "age_ratings", "regions", "platforms", "release_date", "links",
        "critic_score", "community_score", "cover", "background", "icon")
    assert STATE_FIELDS == ("completion_status", "favorite", "user_score", "notes")
    assert NO_ERASE_FIELDS == frozenset({"description", "cover", "background", "icon"})
    assert LIST_FIELDS <= set(METADATA_FIELDS)


def test_list_normalisation():
    assert normalize_value("genres", [" RPG", "rpg", "Action", ""]) == ["Action", "RPG"]
    # Case-insensitive sort, ordinal tiebreak, first spelling kept on duplicates.
    assert normalize_list(["b", "B", "a"]) == ["a", "b"]
    assert normalize_list(["Zelda", "apple", "  ", "Apple"]) == ["apple", "Zelda"]
    # null list means empty; an empty list is a real (clearing) value.
    assert normalize_value("tags", None) == []
    assert normalize_value("tags", []) == []


@pytest.mark.parametrize("field,value,expected", [
    ("name", "Hades", "Hades"),
    ("description", "", None),
    ("description", "  \n", None),
    ("notes", "", None),
    ("sorting_name", " ", None),
    ("completion_status", "", None),
    ("cover", "", None),
    ("icon", "  ", None),
    ("notes", " padded ", " padded "),
    ("notes", "line\nline", "line\nline"),
    ("completion_status", "Beaten (Different Platform)", "Beaten (Different Platform)"),
    ("release_date", "2003", "2003"),
    ("release_date", "2003-02", "2003-02"),
    ("release_date", "2004-02-29", "2004-02-29"),
    ("release_date", None, None),
    ("critic_score", 0, 0),
    ("community_score", 100, 100),
    ("user_score", None, None),
    ("favorite", False, False),
    ("cover", None, None),
    ("icon", {"sha256": "AB" * 32}, {"sha256": "ab" * 32}),
    ("links", [{"name": "Store", "url": "https://x"}, {"name": "A", "url": "https://a"}],
     [{"name": "Store", "url": "https://x"}, {"name": "A", "url": "https://a"}]),
    ("links", None, []),
])
def test_valid_values(field, value, expected):
    assert normalize_value(field, value) == expected


@pytest.mark.parametrize("field,value", [
    ("critic_score", 101), ("critic_score", -1), ("user_score", 50.5), ("user_score", True),
    ("user_score", "80"),
    ("release_date", "2003-13"), ("release_date", "2003-02-30"), ("release_date", "03"),
    ("release_date", "2003-1-01"), ("release_date", "0000"), ("release_date", 2003),
    ("cover", {}), ("cover", {"sha256": "xyz"}), ("cover", "a" * 64),
    ("cover", {"sha256": "a" * 64, "extra": 1}),
    ("favorite", None), ("favorite", 1),
    ("name", 3), ("name", None), ("name", ""), ("name", "  "), ("notes", ["x"]),
    ("genres", "RPG"), ("genres", ["RPG", 3]),
    ("links", [{"name": "x"}]), ("links", [{"name": "x", "url": 3}]), ("links", ["x"]),
    ("links", [{"name": "x", "url": "u", "extra": 1}]),
    ("hidden", True),
])
def test_invalid_values(field, value):
    with pytest.raises(ValueError):
        normalize_value(field, value)


@pytest.mark.parametrize("text,expected", [
    ("2026-12-20T10:00:00Z", "2026-12-20T10:00:00.000Z"),
    ("2026-12-20T10:00:00.1234567Z", "2026-12-20T10:00:00.123Z"),
    ("2026-12-20T12:00:00.5+02:00", "2026-12-20T10:00:00.500Z"),
    ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00.000Z"),
])
def test_timestamps(text, expected):
    assert format_timestamp(parse_timestamp(text)) == expected


@pytest.mark.parametrize("text", ["2026-12-20T10:00:00", "2026-12-20", "yesterday", None, 5,
                                  "2026-12-20 10:00:00Z", "2026-12-20T10:00:00Z" + " " * 60,
                                  "0001-01-01T00:00:00+01:00"])
def test_bad_timestamps(text):
    with pytest.raises(ValueError):
        parse_timestamp(text)


@pytest.mark.parametrize("field,value", [
    ("notes", "bad \ud800"), ("name", "\udc00"), ("genres", ["ok", "x\udfff"]),
    ("links", [{"name": "n", "url": "https://x/\ud800"}]),
])
def test_lone_surrogates_invalid(field, value):
    with pytest.raises(ValueError):
        normalize_value(field, value)
