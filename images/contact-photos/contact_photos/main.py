"""Keep contacts' photos good and current, picked from Immich."""
import argparse
import datetime as dt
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


class Problem(Exception):
    """Something the owner should hear about. The text is safe to log."""


class State:
    """Measurements, choices and refusals, in one JSON file."""

    def __init__(self, folder, version):
        self._path = Path(folder) / "state.json"
        self.data = json.loads(self._path.read_text()) if self._path.exists() else {"measure": version, "people": {}}
        if self.data["measure"] != version:
            for record in self.data["people"].values():
                record["faces"] = {}
            self.data["measure"] = version

    def person(self, person_id):
        return self.data["people"].setdefault(person_id, {"faces": {}, "photo": None, "pending": None, "rejected": []})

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
    return {"sha": hashlib.sha256(data).hexdigest(), "looks": None if looks is None else f"{looks:x}"}


def _same(a, b):
    looks = [None if p["looks"] is None else int(p["looks"], 16) for p in (a, b)]
    return a["sha"] == b["sha"] or crop.same_picture(*looks)


def _by_hand(mark, today):
    return {"manual": True, "changed": today.isoformat(), "print": mark}


def recognise(record, on_card, today, adopt):
    """Bring the record in line with the photo now on the contact, which a person may have changed."""
    mark = None if on_card is None else _print(on_card)
    pending, record["pending"] = record["pending"], None
    if pending and mark and _same(pending["print"], mark):
        record["photo"] = pending                       # written just before an earlier run was cut off
    photo = record["photo"]
    if photo and not (mark and _same(photo["print"], mark)):
        if not photo["manual"]:                         # removed or replaced by hand: never offer it again
            record["rejected"].append({"asset": photo["asset"], "print": photo["print"]})
        photo = None
    if mark and photo is None:
        photo = _by_hand(mark, today)
    if photo and photo["manual"] and adopt:
        photo = None
    record["photo"] = photo


def measure_new(record, faces, immich, measurer, name, log):
    """Measure faces not seen before, and forget those that are gone or too old."""
    known = record["faces"]
    record["faces"] = {f["id"]: known[f["id"]] for f in faces if f["id"] in known}
    failed = in_a_row = done = 0
    for face in [f for f in faces if f["id"] not in known][:MEASURE_PER_RUN]:
        try:
            data = immich.preview(face["asset"])
        except clients.HttpError as error:
            failed, in_a_row, last = failed + 1, in_a_row + 1, error
            if in_a_row == 5:
                break
            continue
        in_a_row, done = 0, done + 1
        record["faces"][face["id"]] = measurer.measure(data, face["box"])
    if failed:
        log(f"{name}: {failed} photos could not be downloaded; last: {last}")
        if in_a_row == 5 or not done:
            raise Problem(f"photos could not be downloaded; last: {last}")


def render(face, immich, measurer):
    """The contact picture from the original, or from the preview when the original cannot be used. (jpeg or None, why not)"""
    why = ""
    for load in (immich.original, immich.preview):
        try:
            jpeg, box = crop.contact_jpeg(load(face["asset"]), box=face["box"])
        except clients.HttpError as error:
            if error.status is None:
                raise
            why = str(error)
        except Exception as error:                      # any file a camera or phone ever wrote
            why = type(error).__name__
        else:
            status = measurer.measure(jpeg, box)["status"]      # is the face really where it should be?
            if status == "ok":
                return jpeg, ""
            why = status
    return None, why


def choose(record, faces, person_id, person, everyone, db, immich, measurer, today, log):
    """(candidate, jpeg, reason), or (None, None, why the contact stays as it is)."""
    limit = rules.age_limit(person["birth"], today)
    measured = {k: m for k, m in record["faces"].items() if m["status"] == "ok"}
    ref = rules.reference(list(measured.values()), everyone)
    rejected = {r["asset"] for r in record["rejected"]}
    by_id = {f["id"]: f for f in faces}
    candidates = [rules.Candidate(k, by_id[k]["asset"], by_id[k]["taken"], rules.quality(m, ref))
                  for k, m in measured.items() if rules.passes(m, ref) and by_id[k]["asset"] not in rejected]
    photo, current = record["photo"], None
    if photo:
        changed = dt.date.fromisoformat(photo["changed"])
        if photo["manual"]:
            current = rules.Current(None, None, None, changed, manual=True)
        else:
            current = rules.Current(photo["asset"], dt.date.fromisoformat(photo["taken"]), ref and rules.quality(photo["measure"], ref),
                                    changed, valid=db.is_valid(photo["face"], person_id, person["owner"]))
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
        jpeg, why = render(by_id[pick.face_id], immich, measurer)
        if jpeg and any(_same(r["print"], _print(jpeg)) for r in record["rejected"]):
            jpeg, why = None, "looks like a photo that was replaced by hand"
        if jpeg:
            return pick, jpeg, _reason(current, limit, today)
        log(f"{person['name']}: skipped {pick.asset_id}: {why}")
        candidates = [c for c in candidates if c.asset_id != pick.asset_id]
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


def replace_photo(dav, card, jpeg, folder, today):
    """Write the photo, read the card back, and undo the change if anything else moved."""
    after = vcard.set_photo(card.text, jpeg)
    folder.mkdir(parents=True, exist_ok=True)
    backup = folder / f"{today}-{time.time_ns()}.vcf"
    backup.write_bytes(card.text.encode())
    dav.put(card, after)
    stored = dav.get(card.href)
    wrong = _differences(card.text, stored.text, jpeg)
    if wrong:
        dav.put(stored, card.text)
        left = _differences(card.text, dav.get(card.href).text, vcard.photo(card.text))
        raise Problem(f"the server stored {', '.join(wrong)} differently; the card was "
                      + (f"NOT fully restored, see {backup}" if left else "restored"))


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
    state = State(data, version)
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
            raise Problem("this person is no longer in Immich (merged or deleted?): update LINKS")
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
        recognise(record, vcard.photo(card.text), today, adopt or not write)
        everyone = [m for other in state.data["people"].values() for m in other["faces"].values() if m["status"] == "ok"]
        pick, jpeg, reason = choose(record, faces, link["person"], person, everyone, db, immich, measurer, today, log)
        if pick is None:
            log(f"{person['name']}: {reason}")
        else:
            log(f"{person['name']}: {photo_url}{pick.asset_id} taken {pick.taken}, quality {pick.quality:.2f}, {len(jpeg) // 1000} KB: {reason}")
        if not write:
            return
        if pick:
            record["pending"] = {"manual": False, "asset": pick.asset_id, "face": pick.face_id, "taken": pick.taken.isoformat(),
                                 "changed": today.isoformat(), "print": _print(jpeg), "measure": record["faces"][pick.face_id]}
            state.save()
            replace_photo(dav, card, jpeg, Path(data) / "cards" / re.sub(r"[^\w-]", "_", link["contact"]), today)
            record["photo"], record["pending"] = record["pending"], None
            news.append(f"**{person['name']}**: [photo from {pick.taken:%-d %b %Y}]({photo_url}{pick.asset_id}), {reason}")
        state.save()

    for link in links:
        guarded(people.get(link["person"], {}).get("name") or link["person"], prepare, link)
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
