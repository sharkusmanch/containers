"""Contract v0.9.0 section 3: `match_state` on /v1/games summaries and the detail's `game` object."""
from contextlib import closing

from gamelib import review
from gamelib.db import connect
from test_api_match import NOW, R, game, load, path, provisional, resolve, ta, wl  # noqa: F401 (path: fixture)


def states(client, gid, **params):
    """match_state of one game from the unfiltered list, a filtered list and the detail."""
    found = []
    for p in ({}, {"list": "library,wishlist"}):
        games = client.get("/v1/games", params={**p, **params, "limit": 500}, headers=R).json()["games"]
        found.append(next(g["match_state"] for g in games if g["id"] == gid))
    found.append(client.get(f"/v1/games/{gid}", headers=R).json()["game"]["match_state"])
    return found


def test_each_resolution_state_is_reported_on_both_list_paths_and_the_detail(client, path):
    load(path, xbox_ta=[ta("r", "Resolved Game"), ta("p", "Pending Game"), ta("n", "Review Game"),
                        ta("l", "Local Game"), ta("k", "Kept Game")],
         steam_wishlist=[wl("9", "Kept Game")])
    igdb = game(path, 1, "Resolved Game")
    resolve(path, "xbox-ta", "r", igdb)
    resolve(path, "xbox-ta", "n", None, state="needs_review")
    resolve(path, "xbox-ta", "l", None, state="local")
    with closing(connect(path)) as c:
        kept = review.keep_local(c, "xbox-ta", "k", NOW)["game"]["id"]
        review.pin_game(c, "steam-wishlist", "9", kept, NOW)  # another entry pinned onto the kept game
    assert states(client, igdb) == ["resolved"] * 3
    assert states(client, provisional(path, "xbox-ta", "p")) == ["pending"] * 3
    assert states(client, provisional(path, "xbox-ta", "n")) == ["needs_review"] * 3
    assert states(client, provisional(path, "xbox-ta", "l")) == ["local"] * 3
    assert states(client, kept) == ["local_pinned"] * 3


def test_a_local_game_held_only_through_another_entrys_pin_is_local_pinned(client, path):
    load(path, xbox_ta=[ta("k", "Kept Game")], steam_wishlist=[wl("9", "Kept Game")])
    with closing(connect(path)) as c:
        kept = review.keep_local(c, "xbox-ta", "k", NOW)["game"]["id"]
        review.pin_game(c, "steam-wishlist", "9", kept, NOW)
        c.execute("UPDATE resolution SET pinned = 0 WHERE source_id = 'xbox-ta'")  # only the other pin remains
        c.commit()
    assert states(client, kept) == ["local_pinned"] * 3
