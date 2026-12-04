import pytest
from gamelib.normalize import norm

@pytest.mark.parametrize("raw, want", [
    ("Assassin’s Creed® IV: Black Flag™", "assassins creed iv black flag"),
    ("Pokémon Red", "pokemon red"),
    ("ŌKAMI HD", "okami hd"),
    ("Ratchet & Clank", "ratchet and clank"),
    ("  The   Witcher 3 — Wild_Hunt ", "the witcher 3 wild hunt"),
    ("", ""), ("   ", ""),
])
def test_norm(raw, want):
    assert norm(raw) == want
