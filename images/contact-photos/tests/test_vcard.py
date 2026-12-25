import base64
import time

import pytest

from contact_photos import vcard

JPEG = b"\xff\xd8\xff" + bytes(range(256)) * 3
OTHER = b"\xff\xd8\xff" + b"other" * 50


def b64(data):
    return base64.b64encode(data).decode()


def fold(line):
    return "\r\n ".join([line[:75]] + [line[i:i + 74] for i in range(75, len(line), 74)])


def card(*lines, eol="\r\n"):
    text = "\r\n".join(["BEGIN:VCARD", "VERSION:3.0", "UID:u-1", "FN:Test Person", *lines, "END:VCARD", ""])
    return text.replace("\r\n", eol)


PHOTOS = {
    "folded": fold("PHOTO;ENCODING=b;TYPE=JPEG:" + b64(JPEG)),
    "unfolded": "PHOTO;ENCODING=b;TYPE=JPEG:" + b64(JPEG),
    "apple crop": fold("PHOTO;ENCODING=b;TYPE=JPEG;X-ABCROP-RECTANGLE=ABClipRect_1&0&0&9&9&a/b+c==:" + b64(JPEG)),
    "data uri": fold("PHOTO:data:image/jpeg;base64," + b64(JPEG)),
    "grouped": fold("item1.PHOTO;ENCODING=b;TYPE=JPEG:" + b64(JPEG)),
    "lower case": fold("photo;encoding=B;type=jpeg:" + b64(JPEG)),
}


@pytest.mark.parametrize("name", PHOTOS)
@pytest.mark.parametrize("eol", ["\r\n", "\n"])
def test_read_and_replace(name, eol):
    before = card("TEL;TYPE=CELL:1", PHOTOS[name], "NOTE:after", eol=eol)
    assert vcard.photo(before) == JPEG
    after = vcard.set_photo(before, OTHER)
    assert vcard.photo(after) == OTHER
    assert after.upper().count("PHOTO") == 1
    assert vcard.other_changes(before, after) == []


def test_no_photo():
    before = card("TEL:1")
    assert vcard.photo(before) is None
    after = vcard.set_photo(before, JPEG)
    assert vcard.photo(after) == JPEG
    assert after.endswith("END:VCARD\r\n")
    assert vcard.other_changes(before, after) == []


@pytest.mark.parametrize("line", ["PHOTO;VALUE=uri:http://example.test/p.jpg", "PHOTO;ENCODING=b:@@@", "PHOTO:"])
def test_a_photo_that_cannot_be_read_is_not_the_same_as_none(line):
    assert vcard.photo(card(line)) == b""


def test_lines_are_folded_at_75_octets():
    assert max(len(line.encode()) for line in vcard.set_photo(card(), JPEG).split("\r\n")) <= 75


def test_other_lines_stay_byte_for_byte():
    note = "NOTE:" + "x" * 66 + "\r\n \U0001f389 caf\u00e9 PHOTO:not a photo\r\n  two spaces"
    after = vcard.set_photo(card(note, "item1.TEL:1", "item1.X-ABLabel:PHOTO"), JPEG)
    assert note + "\r\nitem1.TEL:1\r\nitem1.X-ABLabel:PHOTO\r\n" in after


def test_stale_apple_fields_are_dropped():
    after = vcard.set_photo(card("X-IMAGEHASH:abc", "X-IMAGETYPE:PHOTO", "X-SHARED-PHOTO-DISPLAY-PREF:x"), JPEG)
    assert "X-IMAGEHASH" not in after and "X-IMAGETYPE" not in after
    assert "X-SHARED-PHOTO-DISPLAY-PREF:x" in after


def test_vcard_4_uses_a_data_uri():
    before = card().replace("VERSION:3.0", "VERSION:4.0")
    after = vcard.set_photo(before, JPEG)
    assert "PHOTO:data:image/jpeg;base64," in after and vcard.photo(after) == JPEG


def test_other_changes_names_the_property_only():
    before = card("TEL;TYPE=CELL:5551234", "EMAIL:a@example.test")
    assert vcard.other_changes(before, card("TEL;TYPE=CELL:5559999", "EMAIL:a@example.test")) == ["TEL"]
    assert vcard.other_changes(before, card("TEL;TYPE=CELL:5551234")) == ["EMAIL"]
    assert vcard.other_changes(before, card("TEL;TYPE=CELL:5551234", "EMAIL:a@example.test", "NOTE:n")) == ["NOTE"]


@pytest.mark.parametrize("line", ["item1.TEL;TYPE=HOME:1", "item2.TEL;TYPE=CELL:1", "item1.TEL;TYPE=CELL,pref:1", "item1.TEL:1"])
def test_labels_and_groups_count_as_changes(line):
    assert vcard.other_changes(card("item1.TEL;TYPE=CELL:1"), card(line)) == ["TEL"]


def test_case_of_a_value_and_the_version_count_as_changes():
    assert vcard.other_changes(card("NOTE:Call Bob"), card("NOTE:call bob")) == ["NOTE"]
    assert vcard.other_changes(card(), card().replace("VERSION:3.0", "VERSION:4.0")) == ["VERSION"]


def test_only_the_photo_and_its_description_are_dropped():
    lines = [f"X-{name}:1" for name in ("ABSHOWAS", "ABADR", "ACTIVITY-ALERT", "SOCIALPROFILE", "ADDRESSING-GRAMMAR")]
    assert all(line in vcard.set_photo(card(*lines, "REV:1", "PRODID:p"), JPEG) for line in [*lines, "REV:1", "PRODID:p"])


def test_server_rewrites_are_not_changes():
    before = card("TEL;type=CELL;type=VOICE;type=pref:1", "REV:2026-01-01T00:00:00Z", "X-ABShowAs:COMPANY")
    after = card("X-ABSHOWAS:COMPANY", "TEL;TYPE=CELL,VOICE,pref:1", "REV:2026-02-02T00:00:00Z", eol="\n")
    assert vcard.other_changes(before, after) == []


def test_uid_and_name():
    text = card()
    assert (vcard.value(text, "UID"), vcard.value(text, "FN"), vcard.value(text, "BDAY")) == ("u-1", "Test Person", None)


def test_refuses_text_that_is_not_one_card():
    for text in ("", "BEGIN:VCARD\r\n", card() + card()):
        with pytest.raises(ValueError):
            vcard.set_photo(text, JPEG)


def test_a_large_photo_is_quick():
    started = time.monotonic()
    before = vcard.set_photo(card(), bytes(400_000))
    assert vcard.other_changes(before, vcard.set_photo(before, JPEG)) == []
    assert time.monotonic() - started < 1
