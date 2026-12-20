import pytest

from mirror.config import Config

SPEC = "apollo:publish+state+read=aaa,ally-x20:state+read=bbb"


def test_tokens_parse():
    c = Config.from_env({"MIRROR_TOKENS": SPEC})
    assert set(c.tokens) == {"aaa", "bbb"}
    assert c.tokens["aaa"].host == "apollo"
    assert c.tokens["aaa"].scopes == frozenset({"publish", "state", "read"})
    assert c.tokens["bbb"].scopes == frozenset({"state", "read"})
    assert c.roles == {"apollo": "publisher", "ally-x20": "subscriber"}


@pytest.mark.parametrize("spec", ["apollo:read", "apollo:bogus=aaa", "apollo=aaa", ":read=aaa",
                                  "apollo:read=", "a:read=x,b:read=x", ""])
def test_bad_token_spec_rejected(spec):
    with pytest.raises(ValueError):
        Config.from_env({"MIRROR_TOKENS": spec})


def test_missing_tokens_rejected():
    with pytest.raises(ValueError):
        Config.from_env({})


def test_profiles_default_empty():
    assert Config.from_env({"MIRROR_TOKENS": SPEC}).profiles == {}


def test_profiles_json():
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_PROFILES": '{"ally-x20": {"cover": 300}}'})
    assert c.profiles == {"ally-x20": {"cover": 300}}
    with pytest.raises(ValueError):
        Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_PROFILES": "[1]"})


def test_local_tags_default():
    assert Config.from_env({"MIRROR_TOKENS": SPEC}).local_tags == [
        "[EMT] *", "[UPS] *", "[PA] *", "[DH] *", "[Ludusavi] *", "[GGDeals] *",
        "Undesired *", "Aspect ratio: *", "Missing Trailer", "Missing Game Music", "Audit: *"]


def test_local_tags_override_and_paths():
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_LOCAL_TAGS": '["X *"]'})
    assert c.local_tags == ["X *"]
    assert (str(c.db_path), str(c.blob_dir), str(c.cache_dir), c.port) == (
        "/data/mirror.sqlite", "/data/blobs", "/cache", 8080)
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_PORT": "9000", "MIRROR_DB": "/x/d.sqlite"})
    assert c.port == 9000 and str(c.db_path) == "/x/d.sqlite"
    with pytest.raises(ValueError):
        Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_LOCAL_TAGS": '"x"'})
