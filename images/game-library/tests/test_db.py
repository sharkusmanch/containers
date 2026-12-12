from gamelib.db import connect, migrate
from gamelib.sources import REGISTRY, ensure_sources

def test_migrate_is_idempotent_and_survives_reopen(tmp_path):
    p = str(tmp_path / "t.sqlite")
    c = connect(p); migrate(c); migrate(c); ensure_sources(c, REGISTRY); ensure_sources(c, REGISTRY)
    assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "3"
    c.close()
    again = connect(p)
    try:
        rows = again.execute("SELECT id, list, expected_interval_s FROM source ORDER BY id").fetchall()
    finally:
        again.close()
    assert [tuple(r) for r in rows] == [
        ("manual", "library", 0), ("steam", "library", 86400),
        ("steam-wishlist", "wishlist", 900), ("xbox-microsoft", "library", 86400),
        ("xbox-ta", "library", 0), ("xbox-wishlist", "wishlist", 900)]

def test_registry_proofs():
    assert REGISTRY["xbox-microsoft"].proof == "pagination"
    assert REGISTRY["xbox-microsoft"].required_chains == ("licences", "orders")
    assert REGISTRY["steam-wishlist"].proof == "ids" and REGISTRY["xbox-ta"].proof == "count"
