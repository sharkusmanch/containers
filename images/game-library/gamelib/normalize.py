"""Title normalisation (pure, no I/O); ported from wsync.match.norm."""

from __future__ import annotations

import re
import unicodedata

QUOTES = {  # typographic quotes and their ASCII forms (also used for IGDB search text)
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "´": "'", "`": "'", "ʼ": "'", "′": "'",
    "“": '"', "”": '"', "„": '"',
}
TRADEMARKS = "™®©"  # dropped from titles (also from IGDB search text)


def norm(title: str) -> str:
    s = title
    for ch, rep in QUOTES.items():
        s = s.replace(ch, rep)
    # Drop these before NFKD, which would otherwise turn the trademark sign into "TM".
    s = re.sub(f"[{TRADEMARKS}]", "", s).lower()
    # Delta is a Greek letter, not a combining mark, so NFKD would keep it.
    s = s.replace("Δ", " delta ").replace("δ", " delta ")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("&", " and ").replace("'", "")
    s = re.sub(r"[\W_]+", " ", s)
    return s.strip()
