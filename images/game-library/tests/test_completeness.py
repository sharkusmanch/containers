import pytest
from gamelib.completeness import check, InvalidSnapshot
from gamelib.sources import REGISTRY

E = lambda *keys: [{"key": k, "title": k, "kind": "game", "fields": {}} for k in keys]
CH = lambda lic, orders: [{"name": "licences", "exhausted": lic}, {"name": "orders", "exhausted": orders}]

def test_count():
    assert check(REGISTRY["xbox-ta"], {"proof": "count", "expected": 2}, E("a", "b")).complete
    assert not check(REGISTRY["xbox-ta"], {"proof": "count", "expected": 3}, E("a", "b")).complete

def test_ten_wishlisted_nine_delivered_is_incomplete_ten_with_an_id_only_entry_is_complete():
    nine = E(*map(str, range(9)))
    assert not check(REGISTRY["steam-wishlist"], {"proof": "ids", "expected": 10}, nine).complete
    ten = nine + [{"key": "9", "title": "", "kind": "game", "fields": {"appid": 9}}]
    assert check(REGISTRY["steam-wishlist"], {"proof": "ids", "expected": 10}, ten).complete

@pytest.mark.parametrize("chains, inputs, accounted, ok", [
    (CH(True, True), 5, 5, True), (CH(True, False), 5, 5, False), (CH(False, True), 5, 5, False),
    (CH(True, True), 5, 4, False), ([{"name": "licences", "exhausted": True}], 5, 5, False)])
def test_pagination(chains, inputs, accounted, ok):
    proof = {"proof": "pagination", "chains": chains, "inputs": inputs, "accounted": accounted}
    assert check(REGISTRY["xbox-microsoft"], proof, E("P1")).complete is ok

@pytest.mark.parametrize("proof", [None, {}, {"proof": "none"}, {"proof": "count", "expected": 1}])
def test_missing_or_wrong_proof_is_incomplete_not_invalid(proof):
    assert not check(REGISTRY["xbox-microsoft"], proof, E("P1")).complete

def test_duplicate_or_bad_keys_are_invalid():
    for bad in (E("a", "a"), [{"key": "", "title": "x", "kind": "game", "fields": {}}],
                [{"key": 7, "title": "x", "kind": "game", "fields": {}}], [{"key": "a", "title": "x"}]):
        with pytest.raises(InvalidSnapshot):
            check(REGISTRY["xbox-ta"], {"proof": "count", "expected": len(bad)}, bad)
