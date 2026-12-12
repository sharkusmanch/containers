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


@pytest.mark.parametrize("expected", ["2", 2.0, True, None, [2], {"n": 2}])
def test_an_expected_count_that_is_not_an_int_is_incomplete_not_invalid(expected):
    v = check(REGISTRY["xbox-ta"], {"proof": "count", "expected": expected}, E("a", "b"))
    assert (v.complete, v.reason) == (False, "expected count missing")


def test_a_missing_expected_count_is_incomplete():
    v = check(REGISTRY["steam-wishlist"], {"proof": "ids"}, E("a"))
    assert (v.complete, v.reason) == (False, "expected count missing")


@pytest.mark.parametrize("chains", [None, "licences", {"name": "licences", "exhausted": True},
                                    [None, "x", 3], []])
def test_chains_that_are_not_a_list_of_objects_prove_nothing(chains):
    proof = {"proof": "pagination", "chains": chains, "inputs": 5, "accounted": 5}
    v = check(REGISTRY["xbox-microsoft"], proof, E("P1"))
    assert (v.complete, v.reason) == (False, "chain 'licences' not exhausted")


@pytest.mark.parametrize("flag", ["true", 1, "yes", None])
def test_a_chain_is_exhausted_only_when_the_flag_is_literally_true(flag):
    proof = {"proof": "pagination", "chains": CH(flag, True), "inputs": 5, "accounted": 5}
    assert not check(REGISTRY["xbox-microsoft"], proof, E("P1")).complete


def test_non_object_items_in_chains_are_skipped_and_extra_chains_are_ignored():
    chains = ["junk", None] + CH(True, True) + [{"name": "extra", "exhausted": False}]
    proof = {"proof": "pagination", "chains": chains, "inputs": 5, "accounted": 5}
    assert check(REGISTRY["xbox-microsoft"], proof, E("P1")).complete


def test_when_a_chain_name_repeats_the_last_entry_counts():
    last_false = CH(True, True) + [{"name": "licences", "exhausted": False}]
    last_true = [{"name": "licences", "exhausted": False}] + CH(True, True)
    base = {"proof": "pagination", "inputs": 5, "accounted": 5}
    assert not check(REGISTRY["xbox-microsoft"], dict(base, chains=last_false), E("P1")).complete
    assert check(REGISTRY["xbox-microsoft"], dict(base, chains=last_true), E("P1")).complete


@pytest.mark.parametrize("inputs, accounted", [(True, True), ("5", "5"), (5.0, 5.0), (None, None), (5, None)])
def test_inputs_and_accounted_must_both_be_ints(inputs, accounted):
    proof = {"proof": "pagination", "chains": CH(True, True), "inputs": inputs, "accounted": accounted}
    v = check(REGISTRY["xbox-microsoft"], proof, E("P1"))
    assert (v.complete, v.reason) == (False, "inputs not all accounted for")
