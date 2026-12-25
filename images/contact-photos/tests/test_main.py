import datetime as dt
import io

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
        self.shares, self.pictures = {}, {}
        self.cards = {uid: f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nTEL:1\r\nEND:VCARD\r\n" for uid, name in (("u1", "Ann"), ("u2", "Bob"))}
        self.writes, self.pushes, self.measured, self.events = [], [], [], []
        self.corrupt = self.conflict = False
        self.gone = set()
        self.args = dict(links=[{"person": "p1", "contact": "u1"}, {"person": "p2", "contact": "u2"}], data=tmp_path,
                         photo_url="https://photos.test/photos/", push=lambda lines: self.pushes.append(lines), log=self.events.append)

    # library
    def people(self, ids):
        return {i: self.persons[i] for i in ids if i in self.persons}

    def faces(self, person, owner, since, until):
        rows = [f for f in self.face_rows[person] if since <= f["taken"] <= until]
        # Bob also has faces with closed eyes, from blurred to sharp: never picked, but they show what sharp means.
        return rows + [face(f"crowd{n}") | {"taken": until} for n in range(20) if person == "p2"]

    def is_valid(self, face_id, person, owner):
        return face_id not in self.gone

    def identity(self, person, owner, face_ids):
        return {f: self.shares.get(f, 1.0) for f in face_ids if self.shares.get(f, 1.0) is not None}

    # photos
    def preview(self, asset):
        if isinstance(self.pictures.get(asset), Exception):
            raise self.pictures[asset]
        return self.pictures.setdefault(asset, jpeg(len(self.pictures) + 1))

    original = preview

    def measure(self, data, box):
        if box.width != 720:
            self.measured.append(data)
        asset = next((a for a, d in self.pictures.items() if d == data), None)
        crowd = {"blink": 0.9, "lap": 5.0 * int(asset[5:] or 0) + 5} if asset and asset.startswith("crowd") else {}
        return {"status": "ok", **GOOD, **crowd}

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
        self.cards[card.href] = text.replace("TEL:1", "TEL:2") if self.corrupt and len(self.writes) == 1 else text

    def run(self, today=TODAY, **kw):
        return main.run(db=self, immich=self, dav=self, measurer=self, today=today, **{**self.args, **kw})


@pytest.fixture
def world(tmp_path):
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
    world.gone.add("f-a1")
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


def test_failed_read_back_restores_the_card(world):
    world.corrupt = True
    before = world.cards["u1"]
    assert world.run() == 1
    assert world.cards["u1"] == before
    assert any("TEL" in line for line in world.events)
    assert len(world.pushes[0]) == 1 and "Bob" in world.pushes[0][0]


def test_backup_comes_before_the_first_write(world):
    seen = []
    put = world.put
    world.put = lambda card, text: (seen.append([p.read_bytes().decode() for p in world.args["data"].glob("cards/*/*.vcf")]), put(card, text))
    before = world.cards["u1"]
    world.run()
    assert before in seen[0]


def test_a_crash_after_the_write_does_not_make_the_photo_manual(world, monkeypatch):
    save, calls = main.State.save, []
    monkeypatch.setattr(main.State, "save", lambda self: (calls.append(1), save(self)) if not world.writes else (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        world.run()
    monkeypatch.setattr(main.State, "save", save)
    world.run()
    world.face_rows["p1"] = [face("a2", days=-370)]
    world.run(today=TODAY + dt.timedelta(371))
    assert "a2" in world.pushes[-1][0]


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
