import datetime as dt
import io
import json

import pytest
from PIL import Image

from contact_photos import clients, main, vcard
from contact_photos.crop import Box

TODAY = dt.date(2026, 6, 1)
GOOD = dict(blink=0.1, smile=0.5, yaw=0, pitch=0, roll=0, lap=1000.0, light=1.0, others=0.0, offset=0.0)


def jpeg(seed, size=(800, 800)):
    image = Image.effect_noise((9, 9), 90) if seed is None else Image.new("L", (9, 9))
    if seed is not None:
        image.putdata([(seed * 7919 * (i + 3) ** 3) % 251 for i in range(81)])
    out = io.BytesIO()
    image.resize(size, Image.Resampling.BICUBIC).convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue()


HAND_SET = jpeg(99)


def face(asset, days=10, **kw):
    return {"id": "f-" + asset, "asset": asset, "taken": TODAY - dt.timedelta(days), "box": Box(300, 300, 500, 500, 800, 800), **kw}


class World:
    """Everything outside the job: library, address book, phone notifications."""

    def __init__(self, tmp_path):
        self.persons = {"p1": {"owner": "o", "name": "Ann", "birth": None}, "p2": {"owner": "o", "name": "Bob", "birth": None}}
        self.face_rows = {"p1": [face("a1")], "p2": [face("b1")]}
        self.others = {}                                # people without a contact
        self.shares, self.pictures, self.blink = {}, {}, {}
        self.cards = {uid: f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nTEL:1\r\nEND:VCARD\r\n" for uid, name in (("u1", "Ann"), ("u2", "Bob"))}
        self.writes, self.pushes, self.measured, self.events = [], [], [], []
        self.corrupt, self.conflict = None, False
        self.gone, self.ever, self.looks = set(), {}, {}
        self.covers, self.cover_error = [], None
        self.args = dict(links=[{"person": "p1", "contact": "u1"}, {"person": "p2", "contact": "u2"}], data=tmp_path,
                         photo_url="https://photos.test/photos/", push=lambda lines: self.pushes.append(lines), log=self.events.append)

    # library
    def people(self, ids):
        return {i: self.persons[i] for i in ids if i in self.persons}         # None: several owners

    def named(self, owners):
        return {i: p for i, p in {**self.persons, **self.others}.items() if p and p["owner"] in owners and p["name"]}

    def faces(self, person, owner, since, until):
        rows = [f for f in self.face_rows[person] if since <= f["taken"] <= until]
        # Bob also has faces with closed eyes, from blurred to sharp: never picked, but they show what sharp means.
        return rows + [face(f"crowd{n}") | {"taken": until} for n in range(20) if person == "p2"]

    def is_valid(self, asset, person, owner):
        return asset not in self.gone

    def identity(self, person, owner, face_ids, days=30):
        shares = self.shares if days == 30 else {**self.shares, **self.ever}
        return {f: shares.get(f, 1.0) for f in face_ids if shares.get(f, 1.0) is not None}

    # photos
    def preview(self, asset):
        if isinstance(self.pictures.get(asset), Exception):
            raise self.pictures[asset]
        return self.pictures.setdefault(asset, jpeg(len(self.pictures) + 1))

    original = preview

    def set_cover(self, person, asset):
        if self.cover_error:
            raise self.cover_error
        self.covers.append((person, asset))

    def measure(self, data, box):
        if box.width != 720:
            self.measured.append(data)
        asset = next((a for a, d in self.pictures.items() if d == data), None)
        crowd = {"blink": 0.9, "lap": 5.0 * int(asset[5:] or 0) + 5} if asset and asset.startswith("crowd") else {}
        return {"status": "ok", **GOOD, **crowd, **({"blink": self.blink[asset]} if asset in self.blink else {}), **self.looks.get(asset, {})}

    # address book
    def list(self):
        return {uid: uid for uid in self.cards}

    def get(self, href):
        return clients.Card(href, f'"{hash(self.cards[href])}"', self.cards[href])

    def put(self, card, text):
        if self.conflict:
            raise clients.Conflict("changed")
        assert card.etag == self.get(card.href).etag
        self.writes.append(card.href)
        self.cards[card.href] = self.corrupt(text) if self.corrupt and len(self.writes) == 1 else text
        return self.get(card.href).etag

    def record(self, person="p1"):
        return json.loads((self.args["data"] / "state.json").read_text())["people"][person]

    def run(self, today=TODAY, **kw):
        return main.run(db=self, immich=self, dav=self, measurer=self, today=today, **{**self.args, **kw})


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PAUSE", 0)
    return World(tmp_path)


def test_first_photos_and_one_push(world):
    assert world.run() == 0
    assert vcard.photo(world.cards["u1"]) and vcard.photo(world.cards["u2"])
    assert len(world.pushes) == 1 and len(world.pushes[0]) == 2
    assert "Ann" in world.pushes[0][0] and "https://photos.test/photos/a1" in world.pushes[0][0]


def test_second_run_changes_and_measures_nothing(world):
    world.run()
    world.writes.clear(), world.pushes.clear(), world.measured.clear()
    assert world.run() == 0
    assert (world.writes, world.pushes, world.measured) == ([], [], [])


def test_the_contact_photo_becomes_the_cover_once(world):
    world.run()
    assert world.covers == [("p1", "a1"), ("p2", "b1")]
    world.run()                                         # a cover picked by hand since then stays
    assert len(world.covers) == 2
    world.gone.add("a1")
    world.face_rows["p1"] = [face("a2", days=60)]
    world.run()
    assert world.covers[2:] == [("p1", "a2")]


def test_photos_from_before_covers_were_set_become_covers_too(world):
    world.run()
    path = world.args["data"] / "state.json"
    state = json.loads(path.read_text())
    for record in state["people"].values():
        del record["cover"]
    path.write_text(json.dumps(state))
    world.covers.clear(), world.writes.clear()
    assert world.run() == 0
    assert world.covers == [("p1", "a1"), ("p2", "b1")] and world.writes == []


def test_a_photo_set_by_hand_stays_and_the_cover_is_picked_apart(world):
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    assert world.run() == 0
    assert vcard.photo(world.cards["u1"]) == HAND_SET and world.writes == ["u2"]
    assert world.covers == [("p1", "a1"), ("p2", "b1")]


def test_a_photo_removed_from_the_contact_is_no_cover_either(world):
    world.run()
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.face_rows["p1"].append(face("a2", days=12))
    world.run()
    assert world.covers[2:] == [("p1", "a2")]


def without_contact(world, *faces, person="p3", name="Cy", owner="o"):
    world.others[person] = {"owner": owner, "name": name, "birth": None}
    world.face_rows[person] = list(faces)


def test_named_people_without_a_contact_get_a_cover(world):
    without_contact(world, face("c1"))
    without_contact(world, face("d1"), person="p4", name="")
    without_contact(world, face("e1"), person="p5", owner="someone else")
    assert world.run() == 0
    assert world.covers == [("p1", "a1"), ("p2", "b1"), ("p3", "c1")]
    assert world.writes == ["u1", "u2"] and len(world.pushes[0]) == 2
    assert world.run() == 0
    assert len(world.covers) == 3


def test_a_cover_follows_the_same_rules_as_a_contact_photo(world):
    without_contact(world, face("c1", days=10))
    world.blink["c1"] = 0.3                             # a little worse
    world.run()
    world.face_rows["p3"].append(face("c2", days=-20))
    world.run(today=TODAY + dt.timedelta(29))
    assert ("p3", "c2") not in world.covers             # changed too recently
    world.run(today=TODAY + dt.timedelta(30))
    assert world.covers[-1] == ("p3", "c2")


def test_an_old_photo_is_used_for_a_cover_when_there_is_no_recent_one(world):
    without_contact(world, face("c1", days=2000), face("c2", days=2400))
    world.run()
    assert world.covers[-1] == ("p3", "c1")
    world.measured.clear()
    assert world.run() == 0
    assert len(world.covers) == 3 and world.measured == []
    world.face_rows["p3"].append(face("c3", days=-1))
    world.run(today=TODAY + dt.timedelta(1))            # a recent one takes over
    assert world.covers[-1] == ("p3", "c3")


def test_an_old_photo_never_goes_on_a_contact(world):
    world.face_rows["p1"] = [face("a1", days=2000)]
    world.run()
    assert vcard.photo(world.cards["u1"]) is None and world.writes == ["u2"]
    assert ("p1", "a1") in world.covers


def test_old_photos_that_will_not_do_are_measured_once(world):
    without_contact(world, face("c1", days=2000))
    world.blink["c1"] = 0.9
    world.run()
    world.measured.clear()
    assert world.run() == 0
    assert world.measured == [] and len(world.covers) == 2


def test_a_cover_that_left_the_library_is_replaced(world):
    without_contact(world, face("c1", days=2000), face("c2", days=2400))
    world.run()
    world.gone.add("c1")
    world.face_rows["p3"] = [face("c2", days=2400)]
    world.run()
    assert world.covers[-1] == ("p3", "c2")


def test_a_new_way_of_measuring_keeps_the_covers(world):
    without_contact(world, face("c1"), face("c2", days=2000))
    world.run()
    assert world.run(version=2) == 0
    assert len(world.covers) == 3 and world.record("p3")["cover_photo"]["asset"] == "c1"


def test_an_old_photo_with_little_around_it_is_compared_with_all_photos(world):
    without_contact(world, face("c1", days=2000), face("c2", days=2100), face("c3", days=2200))
    world.shares = {"f-c1": None, "f-c2": None, "f-c3": 0.5}
    world.ever = {"f-c1": 0.4, "f-c2": 0.9, "f-c3": 0.9}
    world.run()
    assert world.covers[-1] == ("p3", "c2")


def test_a_contact_photo_needs_similar_ones_from_the_same_time(world):
    world.shares, world.ever = {"f-a1": None}, {"f-a1": 0.9}
    world.run()
    assert vcard.photo(world.cards["u1"]) is None and ("p1", "a1") in world.covers


def test_a_cover_may_be_less_good_than_a_contact_photo(world):
    world.looks["a1"] = {"smile": 0, "light": 0}        # quality 0.72
    without_contact(world, face("c1"))
    world.looks["c1"] = {"smile": 0, "light": 0, "yaw": 20}     # quality 0.64
    world.run()
    assert vcard.photo(world.cards["u1"]) is None and world.covers == [("p1", "a1"), ("p2", "b1")]


def test_someone_else_is_no_cover(world):
    without_contact(world, face("c1"), face("c2", days=11))
    world.shares = {"f-c1": 0.5}
    world.run()
    assert world.covers[-1] == ("p3", "c2")


def test_people_without_a_contact_do_not_change_what_sharp_means_for_contacts(world):
    world.run()
    before = [line for line in world.events if "quality" in line and "Ann" in line]
    fresh = World(world.args["data"] / "other")
    fresh.args["data"].mkdir()
    without_contact(fresh, *(face(f"crowd{n}") for n in range(90, 120)))
    fresh.run()
    assert [line for line in fresh.events if "quality" in line and "Ann" in line] == before != []


def test_only_one_person_without_a_contact(world):
    world.run()                                         # shows what sharp means
    world.covers.clear(), world.writes.clear()
    without_contact(world, face("c1"))
    without_contact(world, face("d1"), person="p4", name="Di")
    assert world.run(only=["p3"]) == 0
    assert world.covers == [("p3", "c1")] and world.writes == []
    with pytest.raises(SystemExit):
        world.run(only=["nobody"])


def test_preview_leaves_people_without_a_contact_alone(world):
    without_contact(world, face("c1"))
    world.run(write=False)
    assert world.covers == [] and world.pictures.keys() >= {"a1", "b1"} and "c1" not in world.pictures


def test_when_the_job_photo_reaches_the_contact_it_becomes_the_cover(world):
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.run()
    world.face_rows["p1"] = [face("a2", days=-366)]
    world.run(today=TODAY + dt.timedelta(366))
    assert world.covers[-1] == ("p1", "a2") and world.record()["cover_photo"] is None


def test_preview_sets_no_cover(world):
    world.run(write=False)
    assert world.covers == []


@pytest.mark.parametrize("status", [None, 403, 500])
def test_a_failed_cover_is_reported_and_tried_again(world, status):
    world.cover_error = clients.HttpError("PATCH /people/p1", status)
    assert world.run() == 1
    assert world.writes == ["u1", "u2"] and len(world.pushes[0]) == 2 and world.covers == []
    world.cover_error = None
    assert world.run() == 0
    assert world.covers == [("p1", "a1"), ("p2", "b1")] and len(world.writes) == 2


def test_a_photo_immich_refuses_as_cover_is_not_offered_again(world):
    world.cover_error = clients.HttpError("PATCH /people/p1", 400)
    assert world.run() == 0
    assert any("Ann" in line and "cover" in line for line in world.events)
    world.cover_error = None
    assert world.run() == 0
    assert world.covers == []


def test_no_cover_when_the_card_was_not_written(world):
    world.conflict = True
    world.run()
    assert world.covers == []


def test_preview_writes_no_card_and_remembers_no_choice(world):
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    before = dict(world.cards)
    assert world.run(write=False) == 0
    assert world.cards == before and world.pushes == []
    assert any("https://photos.test/photos/a1" in line for line in world.events)
    assert world.run() == 0
    assert world.writes == ["u2"]


def test_unknown_photo_is_kept_as_set_by_hand(world):
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.run()
    assert vcard.photo(world.cards["u1"]) == HAND_SET
    world.face_rows["p1"] = [face("a2", days=-366)]
    world.run(today=TODAY + dt.timedelta(365))
    assert vcard.photo(world.cards["u1"]) == HAND_SET
    world.run(today=TODAY + dt.timedelta(366))
    assert vcard.photo(world.cards["u1"]) != HAND_SET


def test_adopt_replaces_an_unknown_photo_even_after_it_was_kept(world):
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.run()
    world.run(adopt=True)
    assert vcard.photo(world.cards["u1"]) != HAND_SET


def test_photo_recompressed_by_the_phone_is_still_ours(world):
    world.run()
    out = io.BytesIO()
    Image.open(io.BytesIO(vcard.photo(world.cards["u1"]))).resize((640, 640)).save(out, "JPEG", quality=60)
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], out.getvalue())
    world.face_rows["p1"] = [face("a3", days=-370)]
    world.run(today=TODAY + dt.timedelta(371))
    assert "a3" in world.pushes[-1][0]


def test_replaced_by_hand_then_expired_never_returns_the_rejected_photo(world):
    world.run()
    ours = vcard.photo(world.cards["u1"])
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.run()
    late = TODAY + dt.timedelta(400)
    world.pictures["copy"] = world.pictures["a1"]
    world.face_rows["p1"] = [face("a1", days=-399), face("copy", days=-399)]
    world.run(today=late)
    assert vcard.photo(world.cards["u1"]) == HAND_SET != ours


def test_removed_by_hand_gets_another_photo(world):
    world.face_rows["p1"] = [face("a1", days=5), face("a2", days=6)]
    world.run()
    first = vcard.photo(world.cards["u1"])
    world.cards["u1"] = world.cards["u2"].replace("u2", "u1").split("PHOTO")[0] + "END:VCARD\r\n"
    world.run()
    assert vcard.photo(world.cards["u1"]) not in (None, first)


def test_someone_else_in_the_photo_is_skipped(world):
    world.face_rows["p1"] = [face("a1", days=5), face("a2", days=6), face("a3", days=7)]
    world.shares = {"f-a1": 0.59, "f-a2": None}
    world.run()
    assert "a3" in world.pushes[0][0]


def test_relabelled_photo_is_replaced(world):
    world.run()
    world.gone.add("a1")
    world.face_rows["p1"] = [face("a2", days=60)]
    world.run()
    assert "a2" in world.pushes[-1][0]


def test_unusable_file_falls_back_to_the_next_photo(world):
    world.face_rows["p1"] = [face("a1", days=5), face("a2", days=6)]
    world.pictures["a1"] = b"not a picture"
    world.run()
    assert "a2" in world.pushes[0][0]


def test_raw_original_falls_back_to_the_preview(world):
    world.original = lambda asset: b"raw sensor data"
    assert world.run() == 0
    assert vcard.photo(world.cards["u1"])


@pytest.mark.parametrize("break_it", [lambda w: w.persons.pop("p1"), lambda w: w.cards.pop("u1"),
                                      lambda w: w.pictures.update(a1=clients.HttpError("GET /x", None))])
def test_one_problem_does_not_stop_the_others(world, break_it):
    break_it(world)
    assert world.run() == 1
    assert vcard.photo(world.cards["u2"]) and len(world.pushes) == 1


def test_a_card_changed_meanwhile_is_left_for_next_week(world):
    world.conflict = True
    before = dict(world.cards)
    assert world.run() == 0
    assert world.cards == before and world.pushes == []
    world.conflict = False
    world.run()
    assert len(world.writes) == 2


def lose_photo(text):
    return vcard.set_photo(text, HAND_SET)


def other_number(text):
    return text.replace("TEL:1", "TEL:2")


@pytest.mark.parametrize("corrupt,named", [(other_number, "TEL"), (lose_photo, "PHOTO")])
def test_failed_read_back_restores_the_card(world, corrupt, named):
    world.corrupt = corrupt
    before = world.cards["u1"]
    assert world.run() == 1
    assert world.cards["u1"] == before
    assert any(f"stored {named} differently; the card was restored" in line for line in world.events)
    assert len(world.pushes[0]) == 1 and "Bob" in world.pushes[0][0]


@pytest.mark.parametrize("error", [clients.HttpError("PUT /u1", 500), clients.HttpError("PUT /u1", None), clients.Conflict("changed")])
def test_a_failed_restore_says_so_and_names_the_backup(world, error):
    world.corrupt, put = other_number, world.put

    def fail_second(card, text):
        if world.writes == ["u1"]:
            world.writes.append("failed restore")
            raise error
        return put(card, text)
    world.put = fail_second
    assert world.run() == 1
    line = next(line for line in world.events if "NOT restored" in line)
    assert "TEL" in line and "/cards/u1/" in line


def test_a_restore_that_does_not_take_is_noticed(world):
    world.corrupt, put = other_number, world.put
    world.put = lambda card, text: put(card, other_number(text))
    assert world.run() == 1
    assert any("NOT restored" in line for line in world.events)


def test_an_edit_on_the_phone_right_after_the_write_is_not_undone(world):
    put = world.put

    def edited(card, text):
        etag = put(card, text)
        if len(world.writes) == 1:
            world.cards[card.href] = other_number(world.cards[card.href])
        return etag
    world.put = edited
    assert world.run() == 1
    assert "TEL:2" in world.cards["u1"]


@pytest.mark.parametrize("stored", [True, False])
def test_a_lost_reply_is_settled_by_reading_the_card(world, stored):
    world.run(write=False)                                  # as in a real rollout: everyone's faces are measured first
    put = world.put

    def lost(card, text):
        if stored or world.writes:
            put(card, text)
        world.writes.append("lost")
        raise clients.HttpError("PUT /x", None)
    world.put = lost
    assert world.run(only=["p1"]) == (0 if stored else 1)
    assert (vcard.photo(world.cards["u1"]) is not None) == stored
    assert bool(world.pushes) == stored


def test_an_interrupted_write_is_checked_by_the_next_run(world):
    world.run(write=False)
    get = world.get
    world.corrupt = other_number
    world.get = lambda href: get(href) if not world.writes else (_ for _ in ()).throw(clients.HttpError("GET /x", None))
    assert world.run(only=["p1"]) == 1
    world.get, world.corrupt = get, None
    assert world.run(only=["p1"]) == 1
    line = next(line for line in world.events if "interrupted" in line)
    assert "TEL" in line and "/cards/u1/" in line
    assert world.run(only=["p1"]) == 0                      # said once; it may as well have been an edit on the phone
    assert world.record()["photo"]["manual"] is False


def test_backup_comes_before_the_first_write(world):
    seen = []
    put = world.put
    world.put = lambda card, text: (seen.append([p.read_bytes().decode() for p in world.args["data"].glob("cards/*/*.vcf")]), put(card, text))
    before = world.cards["u1"]
    world.run()
    assert before in seen[0]


def test_a_crash_after_the_write_does_not_make_the_photo_manual(world, monkeypatch):
    save = main.State.save

    def crash_after_write(state):
        if world.writes:
            raise KeyboardInterrupt
        save(state)
    monkeypatch.setattr(main.State, "save", crash_after_write)
    with pytest.raises(KeyboardInterrupt):
        world.run()
    monkeypatch.setattr(main.State, "save", save)
    assert world.run() == 0
    photo = world.record()["photo"]
    assert (photo["manual"], photo["asset"]) == (False, "a1")


def test_a_crash_then_a_photo_set_by_hand_rejects_ours(world, monkeypatch):
    save = main.State.save
    monkeypatch.setattr(main.State, "save", lambda state: (_ for _ in ()).throw(KeyboardInterrupt) if world.writes else save(state))
    with pytest.raises(KeyboardInterrupt):
        world.run()
    monkeypatch.setattr(main.State, "save", save)
    world.cards["u1"] = vcard.set_photo(world.cards["u1"], HAND_SET)
    world.run()
    assert world.record()["photo"]["manual"] is True
    assert [r["asset"] for r in world.record()["rejected"]] == ["a1"]


def test_only_one_run_at_a_time(world):
    people, seen = world.people, []

    def second_run_meanwhile(ids):
        if not seen:
            seen.append(1)
            with pytest.raises(SystemExit):
                world.run(write=False)
        return people(ids)
    world.people = second_run_meanwhile
    assert world.run() == 0 and seen


def test_a_link_to_another_contact_starts_over_without_rejecting(world):
    world.run()
    world.cards["u3"] = world.cards["u2"].replace("UID:u2", "UID:u3").split("PHOTO")[0] + "END:VCARD\r\n"
    world.run(links=[{"person": "p1", "contact": "u3"}])
    assert world.record()["rejected"] == [] and "a1" in world.pushes[-1][0]


@pytest.mark.parametrize("code,stops", [(404, False), (500, False), (401, True), (403, True), (None, True)])
def test_one_photo_that_cannot_be_downloaded(world, code, stops):
    world.face_rows["p1"] = [face("a1", days=5), face("a2", days=6)]
    world.pictures["a1"] = clients.HttpError("GET /x", code)
    assert world.run() == (1 if stops else 0)
    assert (vcard.photo(world.cards["u1"]) is None) == stops


def test_five_failed_downloads_in_a_row_are_a_problem(world):
    world.face_rows["p1"] = [face(f"a{n}") for n in range(6)]
    world.pictures.update({f"a{n}": clients.HttpError("GET /x", 500) for n in range(5)})
    assert world.run() == 1


def test_a_photo_that_breaks_the_measuring_is_skipped(world):
    world.face_rows["p1"] = [face("a1", days=5), face("a2", days=6)]
    measure = world.measure
    world.measure = lambda data, box: 1 / 0 if data == world.pictures.get("a1") else measure(data, box)
    assert world.run() == 0
    assert "a2" in world.pushes[0][0]
    assert world.record()["faces"]["f-a1"]["status"] == "ZeroDivisionError"


def test_new_face_ids_for_the_same_photos_change_nothing(world):
    world.run()
    world.writes.clear()
    world.face_rows["p1"] = [{**face("a1"), "id": "f-again"}]
    assert world.run() == 0
    assert world.writes == []


def test_new_measurements_do_not_replace_photos_by_themselves(world):
    world.run()
    world.writes.clear(), world.measured.clear()
    assert world.run(version=2, today=TODAY + dt.timedelta(40)) == 0
    assert world.measured and world.writes == []
    world.face_rows["p1"] = [face("a2", days=-41)]              # the current one is no longer among the measured faces
    assert world.run(version=3, today=TODAY + dt.timedelta(41)) == 0
    assert world.writes == []


def test_photos_that_cannot_be_used_do_not_block_the_rest_for_ever(world):
    world.face_rows["p1"] = [face(f"a{n}", days=n) for n in range(1, 13)]
    original = world.original
    world.original = world.preview = lambda asset: original(asset) if asset in ("a12", "b1") or asset.startswith("crowd") else b"broken"
    world.run()
    assert vcard.photo(world.cards["u1"]) is None
    assert any("10 photos could not be used" in line for line in world.events)
    world.run()
    assert "a12" in world.pushes[-1][0]


def test_measuring_is_spread_over_runs(world, monkeypatch):
    monkeypatch.setattr(main, "MEASURE_PER_RUN", 2)
    world.face_rows["p1"] = [face(f"a{n}") for n in range(5)]
    counts = []
    for _ in range(3):
        world.run(only=["p1"])
        counts.append(len(world.record()["faces"]))
    assert counts == [2, 4, 5]


def test_a_better_photo_waits_for_the_gap(world):
    world.blink["a1"] = 0.35
    world.run()
    world.face_rows["p1"].append(face("a2", days=1))
    world.run(today=TODAY + dt.timedelta(29))
    assert world.record()["photo"]["asset"] == "a1"
    world.run(today=TODAY + dt.timedelta(30))
    assert world.record()["photo"]["asset"] == "a2"


def test_identity_limit(world):
    world.shares = {"f-a1": 0.6}
    world.run()
    assert "a1" in world.pushes[0][0]


def test_unexpected_errors_fail_the_run_without_their_text(world):
    world.identity = lambda *args: (_ for _ in ()).throw(RuntimeError("TEL:5551234"))
    assert world.run() == 1
    text = "\n".join(world.events)
    assert "RuntimeError at test_main.py:" in text and "5551234" not in text


def test_a_failed_push_fails_the_run_but_keeps_the_photos(world):
    world.args["push"] = lambda lines: (_ for _ in ()).throw(clients.HttpError("POST /notify/x", 500))
    assert world.run() == 1
    assert world.record()["photo"]["asset"] == "a1"


def test_a_person_with_several_owners_is_a_problem(world):
    world.persons["p1"] = None
    assert world.run() == 1
    assert world.writes == ["u2"]


def test_only_one_person(world):
    world.run(only=["p2"])
    assert world.writes == ["u2"]
    with pytest.raises(SystemExit):
        world.run(only=["unknown"])


@pytest.mark.parametrize("links", [[], [{"person": "p1"}], [{"person": "p1", "contact": "u1"}, {"person": "p2", "contact": "u1"}],
                                   [{"person": "p1", "contact": "u1"}, {"person": "p1", "contact": "u2"}]])
def test_bad_links_are_refused_before_anything_runs(world, links):
    with pytest.raises(SystemExit):
        world.run(links=links)
    assert world.writes == []
