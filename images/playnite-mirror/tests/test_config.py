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


def test_revert_is_a_reserved_host():
    # `revert` writes as this host: a token for it would blur who changed what.
    with pytest.raises(ValueError, match="reserved"):
        Config.from_env({"MIRROR_TOKENS": "apollo:read=aaa,revert:state+read=bbb"})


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
        "[EMT] *", "[UPS] *", "[PA] *", "[DH] *", "[Ludusavi] *", "[GGDeals] *", "[HLTB] *",
        "[SS] *", "[SSV] *", "Undesired *", "Aspect ratio: *", "No Media: *", "Missing Trailer",
        "Missing Microtrailer", "Missing Game Music", "Audit: *"]


def test_local_tags_override_and_paths():
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_LOCAL_TAGS": '["X *"]'})
    assert c.local_tags == ["X *"]
    assert (str(c.db_path), str(c.blob_dir), str(c.cache_dir), c.port) == (
        "/data/mirror.sqlite", "/data/blobs", "/cache", 8080)
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_PORT": "9000", "MIRROR_DB": "/x/d.sqlite"})
    assert c.port == 9000 and str(c.db_path) == "/x/d.sqlite"
    with pytest.raises(ValueError):
        Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_LOCAL_TAGS": '"x"'})


def test_operation_defaults():
    c = Config.from_env({"MIRROR_TOKENS": SPEC})
    assert c.keyed_plugins == [
        "cb91dfc9-b977-43bf-8e70-55f46e410fab", "aebe8b7c-6dc3-4a66-af31-e7375c6b5e9e",
        "00000002-dbd1-46c6-b5d0-b1ba559d10e4", "7e4fbb5e-2ae3-48d4-8ba0-6b30e7a4e287",
        "402674cd-4af6-4886-b6ec-0e695bfa0688", "96e8c4bc-ec5c-4c8b-87e7-18ee5a690626",
        "c2f038e5-8b92-4877-91f1-da9094155fc5", "85dd7072-2f20-4e76-a007-41035e390724",
        "e3c26a3d-d695-4cb7-a769-5ff7612c7edd", "9700aa21-447d-41b4-a989-acd38f407d9f"]
    assert (c.local_features, c.local_categories, c.key_allowlist) == ([], [], None)
    assert (c.brake_games_per_hour, c.brake_games_per_push) == (50, 200)


def test_operation_overrides():
    c = Config.from_env({"MIRROR_TOKENS": SPEC, "MIRROR_KEYED_PLUGINS": '["AB"]',
                         "MIRROR_LOCAL_FEATURES": '["F *"]',
                         "MIRROR_LOCAL_CATEGORIES": '["C"]', "MIRROR_KEY_ALLOWLIST": "[]"})
    assert (c.keyed_plugins, c.local_features, c.local_categories, c.key_allowlist) == (
        ["ab"], ["F *"], ["C"], [])
    for name in ("MIRROR_KEYED_PLUGINS", "MIRROR_LOCAL_FEATURES", "MIRROR_LOCAL_CATEGORIES",
                 "MIRROR_KEY_ALLOWLIST"):
        with pytest.raises(ValueError):
            Config.from_env({"MIRROR_TOKENS": SPEC, name: "[1]"})
