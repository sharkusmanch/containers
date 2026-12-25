"""Keep contacts' photos good and current, picked from Immich."""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

from . import clients, crop, rules, vcard

MEASURE_PER_RUN = 250       # per person; the rest follows in later runs
IDENTITY_BATCH = 40
SAME_PERSON = 0.6
MAX_RENDERS = 10
PAUSE = 3                   # seconds before reading a card again after a failure
NO_ACCESS = (None, 401, 403)    # no answer, or refused: no other photo will do better


class Problem(Exception):
    """Something the owner should hear about. The text is safe to log."""


class Unusable(Exception):
    """This photo will not do, now or later."""


@contextlib.contextmanager
def only_run(folder):
    """A second run, such as a preview by hand during the weekly one, would save an older state over the first."""
    with open(Path(folder) / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("another run is active")
        yield


class State:
    """Measurements, choices and refusals, in one JSON file."""

    def __init__(self, folder, version):
        self._path = Path(folder) / "state.json"
        self.data = json.loads(self._path.read_text()) if self._path.exists() else {"measure": version, "people": {}}
        if self.data["measure"] != version:
            for record in self.data["people"].values():
                record["faces"], record["unusable"] = {}, []
                if record["photo"] and not record["photo"]["manual"]:
                    record["photo"]["measure"] = None
            self.data["measure"] = version

    def person(self, person_id):
        return self.data["people"].setdefault(person_id, {
            "contact": None, "faces": {}, "photo": None, "pending": None, "rejected": [], "unusable": [], "cover": None})

    def save(self):
        fresh = self._path.with_suffix(".new")
        with open(fresh, "w") as file:
            json.dump(self.data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(fresh, self._path)


def _print(data):
    """How a photo is recognised later: exactly, or by its looks once a phone has recompressed it."""
    looks = crop.fingerprint(data)
    return {"sha": hashlib.sha256(data).hexdigest(), "looks": looks and looks.hex()}


def _same(a, b):
    if a is None or b is None:                          # no photo at all
        return a is b
    return a["sha"] == b["sha"] or crop.same_picture(*(p["looks"] and bytes.fromhex(p["looks"]) for p in (a, b)))


def _by_hand(mark, today):
    return {"manual": True, "changed": today.isoformat(), "print": mark}


def recognise(record, contact, on_card, today, adopt):
    """Bring the record in line with the photo now on the contact, which a person may have changed.

    Returns the backup of a write that was cut off before it could be checked, or None.
    """
    mark, unchecked = None if on_card is None else _print(on_card), None
    pending, record["pending"] = record["pending"], None
    if record["contact"] not in (None, contact):        # LINKS now points to another card, about which nothing is known
        pending = record["photo"] = None
    record["contact"] = contact
    if pending and _same(pending["print"], mark):
        record["photo"], unchecked = pending, pending["backup"]
    elif pending and not _same(pending["before"], mark):    # it was written, and then removed or replaced by hand
        record["photo"] = pending
    photo = record["photo"]
    if photo and not _same(photo["print"], mark):
        if not photo["manual"]:                         # removed or replaced by hand: never offer it again
            record["rejected"].append({"asset": photo["asset"], "print": photo["print"]})
        photo = None
    if mark and photo is None:
        photo = _by_hand(mark, today)
    if photo and photo["manual"] and adopt:
        photo = None
    record["photo"] = photo
    return unchecked


def measure_new(record, faces, immich, measurer, name, log):
    """Measure faces not seen before, and forget those that are gone or too old."""
    known = record["faces"]
    record["faces"] = {f["id"]: known[f["id"]] for f in faces if f["id"] in known}
    failed = in_a_row = 0
    for face in [f for f in faces if f["id"] not in known][:MEASURE_PER_RUN]:
        try:
            data = immich.preview(face["asset"])
        except clients.HttpError as error:
            failed, in_a_row, last = failed + 1, in_a_row + 1, error
            if error.status in NO_ACCESS or in_a_row == 5:
                raise Problem(f"photos cannot be downloaded; last: {last}") from None
            continue
        in_a_row = 0
        try:
            record["faces"][face["id"]] = measurer.measure(data, face["box"])
        except Exception as error:                      # one odd file must not hide the rest
            record["faces"][face["id"]] = {"status": type(error).__name__}
    if failed:
        log(f"{name}: {failed} photos could not be downloaded; last: {last}")


def render(face, immich, measurer):
    """The contact picture from the original, or from the preview when the original cannot be used."""
    for load in (immich.original, immich.preview):
        data = load(face["asset"])
        try:
            jpeg, box = crop.contact_jpeg(data, box=face["box"])
            why = measurer.measure(jpeg, box)["status"]         # is the face really where it should be?
        except Exception as error:                      # any file a camera or phone ever wrote
            why = type(error).__name__
        if why == "ok":
            return jpeg
    raise Unusable(why)


def choose(record, faces, person_id, person, everyone, db, immich, measurer, today, log):
    """(candidate, jpeg, reason), or (None, None, why the contact stays as it is)."""
    limit = rules.age_limit(person["birth"], today)
    measured = {k: m for k, m in record["faces"].items() if m["status"] == "ok"}
    ref = rules.reference(list(measured.values()), everyone)
    by_id = {f["id"]: f for f in faces}
    record["unusable"] = sorted(set(record["unusable"]) & {f["asset"] for f in faces})
    refused = {r["asset"] for r in record["rejected"]} | set(record["unusable"])
    candidates = [rules.Candidate(k, by_id[k]["asset"], by_id[k]["taken"], rules.quality(m, ref))
                  for k, m in measured.items() if rules.passes(m, ref) and by_id[k]["asset"] not in refused]
    photo, current = record["photo"], None
    if photo:
        changed = dt.date.fromisoformat(photo["changed"])
        if photo["manual"]:
            current = rules.Current(None, None, None, changed, manual=True)
        else:
            numbers = measured.get(photo["face"]) or photo["measure"]
            current = rules.Current(photo["asset"], dt.date.fromisoformat(photo["taken"]), rules.quality(numbers, ref) if numbers and ref else None,
                                    changed, valid=db.is_valid(photo["asset"], person_id, person["owner"]))
    checked, renders = set(), 0
    while renders < MAX_RENDERS:
        pick = rules.decide(current, candidates, today, limit)
        if pick is None:
            break
        if pick.face_id not in checked:                 # is it this person? Ask only for photos that could be used
            batch = [c.face_id for c in rules.ranked(candidates, today, limit) if c.face_id not in checked][:IDENTITY_BATCH]
            checked |= set(batch)
            shares = db.identity(person_id, person["owner"], batch)
            candidates = [c for c in candidates if c.face_id not in batch or shares.get(c.face_id, 0) >= SAME_PERSON]
            continue
        renders += 1
        try:
            jpeg = render(by_id[pick.face_id], immich, measurer)
            if any(_same(r["print"], _print(jpeg)) for r in record["rejected"]):
                raise Unusable("looks like a photo that was replaced by hand")
            return pick, jpeg, _reason(current, limit, today)
        except Unusable as error:
            why = error
            record["unusable"].append(pick.asset_id)
        except clients.HttpError as error:
            if error.status in NO_ACCESS:
                raise
            why = error
        log(f"{person['name']}: skipped {pick.asset_id}: {why}")
        candidates = [c for c in candidates if c.asset_id != pick.asset_id]
    if renders == MAX_RENDERS:
        return None, None, f"{renders} photos could not be used; the next run tries others"
    usable = len(rules.ranked(candidates, today, limit))
    if current and current.manual:
        return None, None, f"photo set by hand on {current.changed}, kept for {limit} days"
    kept = f"photo from {current.taken}" if current else "no change"
    return None, None, f"{kept}; {len(faces)} large faces in {limit} days, {usable} good enough"


def _reason(current, limit, today):
    if current is None:
        return "first pick"
    if current.manual:
        return f"the photo set by hand is over {limit} days old"
    if not current.valid:
        return "the old photo was removed or relabelled in Immich"
    if (today - current.taken).days > limit:
        return f"the old photo was {(today - current.taken).days} days old"
    return f"better than the one from {current.taken}"


def _again(step, *args):
    """Up to three tries, for a server that is briefly away."""
    for _ in range(2):
        try:
            return step(*args)
        except clients.HttpError as error:
            if error.status is not None and error.status < 500:
                raise
        time.sleep(PAUSE)
    return step(*args)


def set_cover(record, person_id, name, immich, log):
    """Make the contact's photo the cover in Immich too. Once per photo: a cover picked by hand after that stays."""
    photo = record["photo"]
    if not photo or photo["manual"] or record.get("cover") == photo["asset"]:
        return
    try:
        immich.set_cover(person_id, photo["asset"])
    except clients.HttpError as error:
        if error.status != 400:
            raise
        log(f"{name}: Immich does not take {photo['asset']} as the cover")     # gone or relabelled since; asking again will not help
    record["cover"] = photo["asset"]


def save_card(card, folder, today):
    folder.mkdir(parents=True, exist_ok=True)
    backup = folder / f"{today}-{time.time_ns()}.vcf"
    backup.write_bytes(card.text.encode())
    return backup


def replace_photo(dav, card, jpeg, backup):
    """Write the photo, read the card back, and undo the change if anything else moved."""
    etag = lost = None
    try:
        etag = dav.put(card, vcard.set_photo(card.text, jpeg))
    except clients.HttpError as error:
        if error.status is not None and error.status < 500:
            raise                                       # refused, so nothing was written
        lost = error                                    # written or not? The card will tell
    stored = _again(dav.get, card.href)
    if lost and stored.etag == card.etag:
        raise lost
    wrong = _differences(card.text, stored.text, jpeg)
    if not wrong:
        return
    what = ", ".join(wrong)
    if not etag or stored.etag != etag:                 # someone else's edit may be in there: do not undo it
        raise Problem(f"{what} changed while the photo was written, NOT restored: compare with {backup}")
    try:
        dav.put(stored, card.text)
        left = _differences(card.text, _again(dav.get, card.href).text, vcard.photo(card.text))
    except (clients.HttpError, clients.Conflict):
        left = wrong
    raise Problem(f"the server stored {what} differently; the card was " + (f"NOT restored: compare with {backup}" if left else "restored"))


def _differences(before, after, photo):
    return vcard.other_changes(before, after) + ([] if vcard.photo(after) == photo else ["PHOTO"])


def _check_links(links, only):
    good = isinstance(links, list) and links and all(isinstance(link, dict) and link.get("person") and link.get("contact") for link in links)
    if not good or any(len({link[key] for link in links}) != len(links) for key in ("person", "contact")):
        sys.exit("LINKS must be a list of {person, contact}, each used once")
    if set(only or ()) - {link["person"] for link in links}:
        sys.exit("--only names a person who is not in LINKS")
    return [link for link in links if not only or link["person"] in only]


def run(*, db, immich, dav, measurer, links, data, photo_url, push, today, log=print, write=True, adopt=False, only=None, version=1):
    links = _check_links(links, only)
    with only_run(data):
        return _run(db, immich, dav, measurer, links, Path(data), photo_url, push, today, log, write, adopt, State(data, version))


def _run(db, immich, dav, measurer, links, data, photo_url, push, today, log, write, adopt, state):
    people, cards = db.people([link["person"] for link in links]), dav.list()
    problems, news, ready = 0, [], []

    def guarded(name, step, *args):
        nonlocal problems
        try:
            return step(*args)
        except clients.Conflict:
            log(f"{name}: the contact changed during the run; next run tries again")
        except (Problem, clients.HttpError) as error:
            problems += 1
            log(f"{name}: PROBLEM: {error}")
        except Exception as error:                      # the message may hold contact details; the place is enough
            problems += 1
            at = traceback.extract_tb(error.__traceback__)[-1]
            log(f"{name}: PROBLEM: {type(error).__name__} at {Path(at.filename).name}:{at.lineno}")

    def prepare(link):
        person, href = people.get(link["person"]), cards.get(link["contact"])
        if person is None:
            raise Problem("several Immich accounts share this person" if link["person"] in people
                          else "this person is no longer in Immich (merged or deleted?): update LINKS")
        if href is None:
            raise Problem(f"{'several contacts have' if link['contact'] in cards else 'no contact has'} the UID in LINKS")
        since = today - dt.timedelta(rules.age_limit(person["birth"], today))
        faces = db.faces(link["person"], person["owner"], since, today)
        measure_new(state.person(link["person"]), faces, immich, measurer, person["name"], log)
        state.save()
        ready.append((link, person, href, faces))

    def refresh(link, person, href, faces):
        record = state.person(link["person"])
        if not write:                                   # judge as if every contact may change, and remember nothing
            record = json.loads(json.dumps(record))
        card = dav.get(href)
        unchecked = recognise(record, link["contact"], vcard.photo(card.text), today, adopt or not write)
        if unchecked and write:
            state.save()
            moved = vcard.other_changes(Path(unchecked).read_bytes().decode(), card.text)
            if moved:
                raise Problem(f"an earlier write was interrupted, and {', '.join(moved)} differs since: compare with {unchecked}")
        everyone = [m for other in state.data["people"].values() for m in other["faces"].values() if m["status"] == "ok"]
        pick, jpeg, reason = choose(record, faces, link["person"], person, everyone, db, immich, measurer, today, log)
        if pick is None:
            log(f"{person['name']}: {reason}")
        else:
            log(f"{person['name']}: {photo_url}{pick.asset_id} taken {pick.taken}, quality {pick.quality:.2f}, {len(jpeg) // 1000} KB: {reason}")
        if not write:
            return
        if pick:
            backup = save_card(card, data / "cards" / re.sub(r"[^\w-]", "_", link["contact"]), today)
            on_card = vcard.photo(card.text)
            record["pending"] = {"before": None if on_card is None else _print(on_card), "backup": str(backup), "manual": False, "asset": pick.asset_id, "face": pick.face_id, "taken": pick.taken.isoformat(),
                                 "changed": today.isoformat(), "print": _print(jpeg), "measure": record["faces"][pick.face_id]}
            state.save()
            replace_photo(dav, card, jpeg, backup)
            record["photo"], record["pending"] = record["pending"], None
            news.append(f"**{person['name']}**: [photo from {pick.taken:%-d %b %Y}]({photo_url}{pick.asset_id}), {reason}")
        state.save()
        set_cover(record, link["person"], person["name"], immich, log)
        state.save()

    for link in links:
        guarded((people.get(link["person"]) or {}).get("name") or link["person"], prepare, link)
    for item in ready:
        guarded(item[1]["name"], refresh, *item)
    if news:
        guarded("notification", push, news)
    log(f"{len(news)} changed, {problems} problems")
    return 1 if problems else 0


def main():
    parser = argparse.ArgumentParser(prog="contact_photos", description=__doc__)
    parser.add_argument("command", choices=["preview", "run"], help="preview: show what a first run would pick, write nothing to contacts")
    parser.add_argument("--only", action="append", metavar="PERSON_ID", help="limit to this person; may be repeated")
    parser.add_argument("--adopt", action="store_true", help="also replace photos this job did not set")
    args = parser.parse_args()
    from . import db, measure                           # need the database driver and the face model's libraries

    env = os.environ
    library = db.Library(host=env["DB_HOST"], port=env.get("DB_PORT", "5432"), dbname=env["DB_NAME"], user=env["DB_USER"], password=env["DB_PASSWORD"])
    return run(
        db=library, immich=clients.Immich(env["IMMICH_API_URL"], env["IMMICH_API_KEY"]),
        dav=clients.Dav(env["DAV_URL"], env["DAV_USER"], env["DAV_PASSWORD"]), measurer=measure.Measurer(env["MODEL_PATH"]),
        links=json.loads(env["LINKS"]), data=env["DATA_DIR"], photo_url=env["PHOTO_URL"],
        push=lambda lines: clients.notify(env["APPRISE_URL"], "Contact photos updated", lines),
        today=dt.date.today(), write=args.command == "run", adopt=args.adopt, only=args.only, version=measure.VERSION,
        log=lambda line: print(line, flush=True))
