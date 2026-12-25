"""Which photo a contact should have. Pure decisions: no files, no network."""
import datetime as dt
import math
from dataclasses import dataclass

FLOOR = 0.75            # below this a photo is never used
COVER_FLOOR = 0.65      # ... except as a cover, when there is nothing better
MARGIN = 0.08           # a photo must be this much better to replace a current one
GAP_DAYS = 30           # ... and the last change must be at least this long ago
AGE_COST = 0.15         # what a photo loses by the time it reaches the age limit
MIN_REFERENCE = 20      # fewer faces than this say little about what is sharp or smiling for one person
WEIGHTS = {"eyes": 0.28, "frontal": 0.22, "sharp": 0.22, "smile": 0.17, "light": 0.11}


@dataclass(frozen=True)
class Reference:
    """What sharp (log scale) and smiling mean for one person."""
    lo: float
    hi: float
    grin: float


@dataclass(frozen=True)
class Candidate:
    face_id: str
    asset_id: str
    taken: dt.date
    quality: float


@dataclass(frozen=True)
class Current:
    asset_id: str | None
    taken: dt.date | None
    quality: float | None       # None: not known
    changed: dt.date
    manual: bool = False        # set by hand on a phone
    valid: bool = True          # still in the library, and still labelled as this person


def _clamp(value):
    return max(0.0, min(1.0, value))


def age_limit(birth, today):
    """Days a photo stays representative: children change faster."""
    if birth is None:
        return 365
    years = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    return 90 if years < 5 else 180 if years < 18 else 365


def _percentile(values, percent):
    ordered = sorted(values)
    at = (len(ordered) - 1) * percent / 100
    low = math.floor(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def reference(own, everyone):
    """The scale for one person's faces, or everyone's when this person has too few. None without any face."""
    faces = own if len(own) >= MIN_REFERENCE else (everyone or own)
    if not faces:
        return None
    laps = [math.log(f["lap"] + 1) for f in faces]
    return Reference(_percentile(laps, 10), _percentile(laps, 85), max(_percentile([f["smile"] for f in faces], 90), 0.15))


def parts(face, ref):
    pitch = face["pitch"]                       # above 0: the camera looks down on the face
    tilt = max(0, pitch - 5) / 15 if pitch > 0 else max(0, -pitch - 10) / 25
    turn = max(0, abs(face["yaw"]) - 8) / 35 + tilt + max(0, abs(face["roll"]) - 15) / 60
    return {
        "eyes": _clamp(1 - (face["blink"] - 0.15) / 0.45),
        "frontal": _clamp(1 - turn),
        "sharp": _clamp((math.log(face["lap"] + 1) - ref.lo) / max(ref.hi - ref.lo, 1e-6)),
        "smile": _clamp(face["smile"] / ref.grin),
        "light": _clamp(face["light"]),
    }


def quality(face, ref):
    part = parts(face, ref)
    off_centre = 1 - 0.5 * _clamp((face["offset"] - 0.08) / 0.2)
    return round(sum(WEIGHTS[k] * part[k] for k in WEIGHTS) * off_centre, 4)


def passes(face, ref):
    part = parts(face, ref)
    return (part["eyes"] >= 0.5 and part["frontal"] >= 0.5 and part["sharp"] >= 0.25
            and face["others"] <= 0.25 and face["pitch"] <= 12 and face["offset"] <= 0.2)


def value(taken, score, today, limit):
    """Quality minus the cost of age, so the newer of two equal photos wins."""
    return score - AGE_COST * (today - taken).days / limit


def ranked(candidates, today, limit, floor=FLOOR):
    """Usable candidates, best first."""
    usable = [c for c in candidates if 0 <= (today - c.taken).days <= limit and c.quality >= floor]
    return sorted(usable, key=lambda c: (value(c.taken, c.quality, today, limit), c.taken, c.face_id), reverse=True)


def decide(current, candidates, today, limit, floor=FLOOR):
    """The photo to change to, or None to leave the contact alone."""
    best = next(iter(ranked(candidates, today, limit, floor)), None)
    if best is None or current is None:
        return best
    since_change = (today - current.changed).days
    if current.manual:
        return best if since_change > limit else None
    if not current.valid or (today - current.taken).days > limit:
        return best
    if best.asset_id == current.asset_id or since_change < GAP_DAYS:
        return None
    if current.quality is None:                 # measured in a way that no longer applies: nothing to compare with
        return None
    gain = value(best.taken, best.quality, today, limit) - value(current.taken, current.quality, today, limit)
    return best if gain >= MARGIN - 1e-9 else None
