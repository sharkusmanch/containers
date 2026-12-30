"""The rendition warm-up: a thread that keeps a memo (blobs.py) for every rendition a host profile
will ask for, so that requests seldom have to render.

Needed: for each host profile, for each slot whose spec asks for a rendition, every distinct
master the records hold in that slot (one query per slot). A pass runs at start-up, every
`INTERVAL` seconds, and `DEBOUNCE` seconds after a nudge (a push that accepted an image op),
never sooner than `SPACING` seconds after the previous pass ended.
It renders one pair at a time through the request path, so it holds at most one of the two
decode slots and its memos are exactly the ones a request would write. After each pair that
took a full decode (a rendition or a failed render, memoised or not) it rests as long as that
took, so it uses at most half of the pod's one CPU.
A pair that already has a memo file is skipped without reading it. It never answers a request.

It also cleans the rendition cache (`BlobStore.clean_cache`) at start-up, before its first
pass, and then after a pass at most once every `CLEAN_INTERVAL` seconds, keeping the entries
of the slot specs configured now.
"""
import logging
import threading
import time

from .blobs import (
    SLOTS,
    DECODED,
    BlobStore,
    MasterMissing,
    Unavailable,
    configured_spec_hashes,
    is_sha256,
    rendition_spec,
    spec_hash,
)

INTERVAL = 600.0
DEBOUNCE = 5.0
SPACING = 60.0  # from the end of one pass to the start of the next, nudged or not
CLEAN_INTERVAL = 3600.0
# A pass's counts: by the outcome `BlobStore.ensure` returns.
_COUNTED = {None: "memoised", "rendition": "rendered", "master_fits": "fits",
            "master_not_renderable": "not_renderable", "master_failed": "failed"}

log = logging.getLogger(__name__)


def needed_pairs(store, profiles: dict) -> list[tuple[str, dict]]:
    """(master sha, slot spec) for every rendition the profiles will ask for, once each."""
    specs: dict[str, dict[str, dict]] = {}  # slot -> spec hash -> spec
    for profile in profiles.values():
        for slot in sorted(SLOTS):
            wanted = rendition_spec(profile, slot)
            if wanted is not None:
                specs.setdefault(slot, {})[spec_hash(wanted[0])] = wanted[0]
    pairs: dict[tuple[str, str], dict] = {}
    for slot, by_hash in sorted(specs.items()):
        for sha in store.image_shas(slot):
            if is_sha256(sha):
                for key, spec in by_hash.items():
                    pairs[(sha, key)] = spec
    return [(sha, spec) for (sha, _), spec in sorted(pairs.items())]


class Warmup(threading.Thread):
    """Passes at start-up, every `interval` seconds and `debounce` seconds after a nudge, at
    least `spacing` seconds apart. A failed pass is logged and the next one runs as planned."""

    def __init__(self, store, blobs: BlobStore, profiles: dict, interval: float | None = None,
                 debounce: float | None = None, spacing: float | None = None,
                 clean_interval: float | None = None):
        super().__init__(name="rendition-warmup", daemon=True)
        self._store = store
        self._blobs = blobs
        self._profiles = profiles
        self._interval = INTERVAL if interval is None else interval
        self._debounce = DEBOUNCE if debounce is None else debounce
        self._spacing = SPACING if spacing is None else spacing
        self._clean_interval = CLEAN_INTERVAL if clean_interval is None else clean_interval
        self._last_clean: float | None = None  # monotonic time of the last cleanup that ran
        self._stopping = threading.Event()
        self._nudged = threading.Event()
        self._wake = threading.Event()  # set by either of the two above
        self.passes = 0  # passes run, failed ones included
        self.last_pass: dict | None = None  # the latest finished pass, for /metrics
        self.deleted = {"stale": 0, "partial": 0}  # cache files the cleanup deleted, for /metrics

    def nudge(self) -> None:
        """Ask for a pass soon. Cheap: it only sets two events."""
        self._nudged.set()
        self._wake.set()

    def stop(self) -> None:
        """Return once the thread has ended: it stops between two pairs."""
        self._stopping.set()
        self._wake.set()
        self.join()

    def _clean(self) -> dict[str, int] | None:
        """Clean the rendition cache; the counts, or None if it failed (logged)."""
        try:
            counts = self._blobs.clean_cache(configured_spec_hashes(self._profiles))
        except Exception:
            log.exception("rendition cache cleanup failed")
            return None
        self._last_clean = time.monotonic()
        for kind in self.deleted:
            self.deleted[kind] += counts[kind]
        return counts

    def run(self) -> None:
        counts = self._clean()
        if counts is not None:
            log.info("rendition cache cleanup: %d stale files, %d partial writes and %d empty "
                     "directories deleted", counts["stale"], counts["partial"], counts["dirs"])
        due = earliest = time.monotonic()
        while True:
            self._wake.wait(max(0.0, due - time.monotonic()))
            self._wake.clear()
            if self._stopping.is_set():
                return
            if self._nudged.is_set():
                # Let a burst of pushes settle into one pass, and keep passes apart.
                start = max(time.monotonic() + self._debounce, earliest)
                if self._stopping.wait(max(0.0, start - time.monotonic())):
                    return
            elif time.monotonic() < due:
                continue
            self._nudged.clear()
            try:
                self.run_pass()
            except Exception:
                log.exception("rendition warm-up pass failed")
            finally:
                self.passes += 1
            ended = time.monotonic()
            earliest = ended + self._spacing
            due = ended + max(self._interval, self._spacing)

    def run_pass(self) -> dict[str, int]:
        """One pass over the needed pairs; its counts by outcome."""
        began = time.monotonic()
        counts = dict.fromkeys(("needed", *_COUNTED.values(), "transient", "missing"), 0)
        pairs = needed_pairs(self._store, self._profiles)
        counts["needed"] = len(pairs)
        first_error = first_missing = None
        for sha, spec in pairs:
            if self._stopping.is_set():
                break
            began_pair = time.monotonic()
            try:
                outcome = self._blobs.ensure(sha, spec)
            except MasterMissing:
                # Not pending: no request can be answered either (the API needs the file), and
                # retrying cannot help until the file comes back.
                counts["missing"] += 1
                if first_missing is None:
                    first_missing = sha
                    log.warning("rendition warm-up: master %s is in the records but its file "
                                "is gone", sha)
                continue
            except Exception as e:  # Unavailable, or anything unforeseen: next pass tries again
                counts["transient"] += 1
                if first_error is None:
                    first_error = e
                    log.warning("rendition warm-up: %s: %s", sha,
                                e if isinstance(e, Unavailable) else repr(e))
                decoded = isinstance(e, Unavailable) and e.rendered
            else:
                counts[_COUNTED[outcome]] += 1
                decoded = outcome in DECODED
            # After a full decode, rest as long as the pair took, memoised or not (a full cache
            # volume must not turn it into a flat-out loop). A fits or not-renderable check reads
            # only the header; a memo, a missing file or an unreadable master cost no decode.
            if decoded and self._stopping.wait(time.monotonic() - began_pair):
                break
        cleaned = None
        if not self._stopping.is_set() and (
                self._last_clean is None
                or time.monotonic() - self._last_clean >= self._clean_interval):
            cleaned = self._clean()
        cleanup = ("no cache cleanup" if cleaned is None
                   else f"{cleaned['stale'] + cleaned['partial']} cache files deleted")
        memoised = sum(counts[name] for name in _COUNTED.values())
        self.last_pass = {"time": time.time(), "needed": counts["needed"],
                          "rendered": counts["rendered"], "failed": counts["failed"],
                          "pending": counts["needed"] - memoised - counts["missing"],
                          "missing": counts["missing"]}
        log.info("rendition warm-up: %d needed, %d already memoised, %d rendered, %d master "
                 "(%d fit, %d not renderable), %d failed, %d transient errors, %d missing "
                 "masters, %s, %.1f s%s",
                 counts["needed"], counts["memoised"], counts["rendered"],
                 counts["fits"] + counts["not_renderable"], counts["fits"],
                 counts["not_renderable"], counts["failed"], counts["transient"],
                 counts["missing"], cleanup,
                 time.monotonic() - began, " (stopped)" if self._stopping.is_set() else "")
        return counts
