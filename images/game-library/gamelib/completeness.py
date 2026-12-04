"""Decide whether a delivered snapshot is proven complete, and reject malformed ones."""
from dataclasses import dataclass

from .sources import SourceDef


class InvalidSnapshot(ValueError):
    """The entries are malformed (distinct from an unconvincing proof)."""


@dataclass(frozen=True)
class Verdict:
    complete: bool
    reason: str


def _validate(entries: list[dict]) -> None:
    seen: set[str] = set()
    for e in entries:
        key = e.get("key") if isinstance(e, dict) else None
        if not isinstance(key, str) or not key:
            raise InvalidSnapshot("entry key must be a non-empty string")
        if key in seen:
            raise InvalidSnapshot(f"duplicate key {key!r}")
        seen.add(key)
        if not isinstance(e.get("fields"), dict):
            raise InvalidSnapshot(f"entry {key!r} has no fields object")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def check(source: SourceDef, completeness: dict | None, entries: list[dict]) -> Verdict:
    _validate(entries)
    if not completeness or completeness.get("proof") in (None, "none"):
        return Verdict(False, "no proof")
    if completeness["proof"] != source.proof:
        return Verdict(False, "wrong proof")
    if source.proof in ("count", "ids"):
        expected = completeness.get("expected")
        if not _is_int(expected):
            return Verdict(False, "expected count missing")
        if expected != len(entries):
            return Verdict(False, f"expected {expected}, got {len(entries)}")
        return Verdict(True, f"{source.proof} matches")
    chains = completeness.get("chains")
    exhausted = {c.get("name"): c.get("exhausted") for c in chains if isinstance(c, dict)} \
        if isinstance(chains, list) else {}
    for name in source.required_chains:
        if exhausted.get(name) is not True:
            return Verdict(False, f"chain {name!r} not exhausted")
    inputs, accounted = completeness.get("inputs"), completeness.get("accounted")
    if not (_is_int(inputs) and _is_int(accounted)) or inputs != accounted:
        return Verdict(False, "inputs not all accounted for")
    return Verdict(True, "all chains exhausted and inputs accounted")
