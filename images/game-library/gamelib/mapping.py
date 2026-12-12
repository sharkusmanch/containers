"""Map one delivered source entry to its title, kind and copies. Pure; no I/O."""
import re
from dataclasses import dataclass

_TA_PLATFORMS = {"xbox-series-x-s": "xbox-series"}
_OWNED = {"Owned", "Loaned out", "Looking to trade/sell"}
_SUBSCRIPTION = {"EA Play", "Ubisoft+", "Renting"}
_QUIET_UNCONFIRMED = {"Ordered", "Trial"}
_TA_FORMATS = {
    "Disc": ("disc",),
    "Digital": ("digital",),
    "Disc-to-Digital": ("disc-to-digital",),
    "Disc & Digital": ("disc", "digital"),
}
_MS_GENS = {"ConsoleGen8": "xbox-one", "ConsoleGen9": "xbox-series"}
_WISHLIST_SOURCES = {"xbox-wishlist", "steam-wishlist"}
_KNOWN_SOURCES = frozenset({"xbox-ta", "xbox-microsoft", "steam"} | _WISHLIST_SOURCES)


class InvalidEntry(ValueError):
    """A field the mapping reads has the wrong JSON type."""


def _str(fields: dict, name: str) -> str | None:
    value = fields.get(name)
    if value is not None and not isinstance(value, str):
        raise InvalidEntry(f"fields.{name} must be a string or null")
    return value


def _strs(fields: dict, name: str) -> list[str]:
    value = fields.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise InvalidEntry(f"fields.{name} must be a list of strings or null")
    return value


@dataclass(frozen=True)
class Copy:
    format: str
    status: str
    status_detail: str | None
    storefront: str | None
    platforms: tuple[str, ...]
    platform_families: tuple[str, ...]
    platform_basis: str
    evidence: str | None
    acquired_at: str | None


@dataclass(frozen=True)
class Mapped:
    title: str
    kind: str | None  # None: not delivered; ingest keeps the stored kind, or "game" on first sight
    copies: tuple[Copy, ...]
    unmapped_label: str | None


def _ta_status(label: str, platforms: tuple[str, ...]) -> tuple[str, str | None]:
    if label in _OWNED:
        return "owned", None
    if label == "Games with Gold":
        return ("owned" if "xbox-360" in platforms else "subscription"), None
    if "game pass" in label.lower() or label in _SUBSCRIPTION:
        return "subscription", None
    if label == "No longer have":
        return "no_longer_have", None
    return "unconfirmed", (None if not label or label in _QUIET_UNCONFIRMED else label)


def _ta_slug(token: str) -> str:
    """The producer's slug rule, so TA's display name and its slug map alike."""
    return re.sub(r"[^a-z0-9]+", "-", token.strip().lower()).strip("-")


def _map_ta(fields: dict) -> tuple[tuple[Copy, ...], str | None]:
    raw = [s for s in (_ta_slug(p) for p in (_str(fields, "platform") or "").split(",")) if s]
    platforms = tuple(_TA_PLATFORMS.get(p, p) for p in raw)
    families = []
    for p in platforms:
        fam = "xbox" if p.startswith("xbox-") else "pc" if p == "windows" else None
        if fam and fam not in families:
            families.append(fam)
    label = (_str(fields, "ownership") or "").strip()
    status, unmapped = _ta_status(label, platforms)
    formats = _TA_FORMATS.get((_str(fields, "media") or "").strip(), ("unknown",))
    copies = tuple(
        Copy(f, status, label, "retail" if f == "disc" else "microsoft-store",
             platforms, tuple(families), "observed", None, None)
        for f in formats
    )
    return copies, unmapped


def _map_microsoft(fields: dict) -> tuple[Copy, ...]:
    plats = _strs(fields, "platforms")
    platforms = [_MS_GENS[g] for g in _strs(fields, "gens") if g in _MS_GENS]
    _str(fields, "game_key")  # not mapped, but a wrong type is a producer bug
    if "PC" in plats:
        platforms.append("windows")
    families = tuple(f for name, f in (("Xbox", "xbox"), ("PC", "pc")) if name in plats)
    evidence = _str(fields, "evidence")
    status = "owned" if evidence in ("paid", "claim") else "unconfirmed"
    return (Copy("digital", status, None, "microsoft-store", tuple(platforms), families,
                 "licensed", evidence, _str(fields, "acquired")),)


def map_entry(source_id: str, entry: dict) -> Mapped:
    if source_id not in _KNOWN_SOURCES:
        raise KeyError(source_id)
    title = (entry.get("title") or "").strip() and entry["title"]
    kind = entry.get("kind").lower() if (entry.get("kind") or "").strip() else None
    fields = entry.get("fields") or {}
    copies: tuple[Copy, ...] = ()
    unmapped = None
    if source_id == "xbox-ta":
        copies, unmapped = _map_ta(fields)
    elif source_id == "xbox-microsoft":
        copies = _map_microsoft(fields)
    elif source_id == "steam":
        if not re.fullmatch(r"[1-9][0-9]*", entry["key"]):
            raise InvalidEntry("Steam entry key must be a positive decimal app ID")
        copies = (Copy("digital", "owned", None, "steam", ("windows",), ("pc",), "licensed", None, None),)
    return Mapped(title, kind, copies, unmapped)
