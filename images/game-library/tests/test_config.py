import pytest

from gamelib.config import Settings


def test_defaults_and_parsing():
    s = Settings.from_env({"GAMELIB_READ_TOKENS": "a, b", "GAMELIB_INGEST_TOKENS": "xbox-ta+xbox-microsoft=t1,steam-wishlist=t2"})
    assert (s.db_path, s.port, s.max_body_bytes) == ("/data/library.sqlite", 8080, 2097152)
    assert s.read_tokens == {"a", "b"} and s.admin_tokens == frozenset()
    assert s.ingest_tokens == {"xbox-ta": {"t1"}, "xbox-microsoft": {"t1"}, "steam-wishlist": {"t2"}}
    assert set(s.sources) == {"manual", "steam", "steam-wishlist", "xbox-ta", "xbox-microsoft", "xbox-wishlist"}


@pytest.mark.parametrize("env", [{"GAMELIB_SOURCES": "nope"}, {"GAMELIB_INGEST_TOKENS": "nope=t"},
                                 {"GAMELIB_INGEST_TOKENS": "xbox-ta"}])
def test_startup_errors(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)


@pytest.mark.parametrize("raw", ["=t-secret", " =t-secret", ",=t-secret", "+=t-secret", " + =t-secret",
                                 "steam-wishlist=t2,=t-secret"])
def test_ingest_token_entry_without_a_source_is_a_startup_error(raw):
    with pytest.raises(ValueError, match="GAMELIB_INGEST_TOKENS") as e:
        Settings.from_env({"GAMELIB_INGEST_TOKENS": raw})
    assert "t-secret" not in str(e.value)


@pytest.mark.parametrize("raw, position", [
    ("SECRETTOK", 1), ("steam SECRETTOK", 1), ("steam:SECRETTOK", 1), ("SECRETTOK=steam", 1),
    ("steam=t1,SECRETTOK", 2), ("steam=t1,steam+SECRETTOK=t3", 2),
])
def test_ingest_token_errors_name_the_entry_by_position_only(raw, position):
    with pytest.raises(ValueError, match="GAMELIB_INGEST_TOKENS") as e:
        Settings.from_env({"GAMELIB_INGEST_TOKENS": raw})
    assert "SECRETTOK" not in str(e.value)
    assert f"entry {position}" in str(e.value)
