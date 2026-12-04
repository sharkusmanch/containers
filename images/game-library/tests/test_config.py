import pytest

from gamelib.config import Settings


def test_defaults_and_parsing():
    s = Settings.from_env({"GAMELIB_READ_TOKENS": "a, b", "GAMELIB_INGEST_TOKENS": "xbox-ta+xbox-microsoft=t1,steam-wishlist=t2"})
    assert (s.db_path, s.port, s.max_body_bytes) == ("/data/library.sqlite", 8080, 16777216)
    assert s.read_tokens == {"a", "b"} and s.admin_tokens == frozenset()
    assert s.ingest_tokens == {"xbox-ta": {"t1"}, "xbox-microsoft": {"t1"}, "steam-wishlist": {"t2"}}
    assert set(s.sources) == {"manual", "steam", "steam-wishlist", "xbox-ta", "xbox-microsoft", "xbox-wishlist"}


@pytest.mark.parametrize("env", [{"GAMELIB_SOURCES": "nope"}, {"GAMELIB_INGEST_TOKENS": "nope=t"},
                                 {"GAMELIB_INGEST_TOKENS": "xbox-ta"}])
def test_startup_errors(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)
