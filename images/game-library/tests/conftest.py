import pytest

from gamelib.db import connect, migrate
from gamelib.sources import REGISTRY, ensure_sources
from gamelib.timeutil import parse_ts


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "t.sqlite"))
    migrate(c)
    ensure_sources(c, REGISTRY)
    yield c
    c.close()


@pytest.fixture
def T():
    return parse_ts


@pytest.fixture
def snap():
    def make(generation, entries, *, attempt_at=None, completeness=None, force=False):
        if completeness is None:
            completeness = {"proof": "count", "expected": len(entries)}
        return {"generation": generation, "attempt_at": attempt_at or generation,
                "completeness": completeness, "force": force, "entries": entries}
    return make


# --- API fixtures -----------------------------------------------------------
from gamelib.api import create_app  # noqa: E402
from gamelib.config import Settings  # noqa: E402


@pytest.fixture
def clock_state():
    return {"now": parse_ts("2026-12-03T10:00:00Z")}


@pytest.fixture
def set_now(clock_state):
    def set_(ts):
        clock_state["now"] = parse_ts(ts)
    return set_


@pytest.fixture
def client(tmp_path, clock_state):
    from fastapi.testclient import TestClient
    settings = Settings(
        db_path=str(tmp_path / "api.sqlite"),
        read_tokens=frozenset({"read-tok"}), admin_tokens=frozenset({"admin-tok"}),
        ingest_tokens={"xbox-ta": frozenset({"xbox-tok"}), "xbox-microsoft": frozenset({"xbox-tok"}),
                       "xbox-wishlist": frozenset({"feeds-tok"}), "steam-wishlist": frozenset({"feeds-tok"}),
                       "steam": frozenset({"steam-tok"})},
        sources=tuple(REGISTRY), max_body_bytes=100_000, port=8080)
    with TestClient(create_app(settings, clock=lambda: clock_state["now"])) as c:
        yield c


@pytest.fixture
def READ():
    return {"Authorization": "Bearer read-tok"}


@pytest.fixture
def ADMIN():
    return {"Authorization": "Bearer admin-tok"}


@pytest.fixture
def XBOX():
    return {"Authorization": "Bearer xbox-tok"}


@pytest.fixture
def FEEDS():
    return {"Authorization": "Bearer feeds-tok"}
