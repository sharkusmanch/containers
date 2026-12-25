"""Read and replace the photo of one vCard, leaving every other line exactly as it was."""
import base64
import binascii
import re
from collections import Counter

# Describe the old photo, so they are wrong once it is replaced.
STALE = {"X-IMAGEHASH", "X-IMAGETYPE"}
# May differ without the contact having changed.
IGNORED = STALE | {"PHOTO", "REV", "PRODID"}


def _lines(card):
    """[(text as stored, unfolded text)] for each property."""
    groups = []
    for raw in card.replace("\r\n", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and groups:
            groups[-1].append(raw)
        elif raw:
            groups.append([raw])
    out = [("\r\n".join(g), g[0] + "".join(part[1:] for part in g[1:])) for g in groups]
    names = [_name(full) for _, full in out]
    if names.count("BEGIN") != 1 or names.count("END") != 1 or names[0] != "BEGIN" or names[-1] != "END":
        raise ValueError("not a single vCard")
    return out


def _split(line):
    """(group and name, parameters, value). A colon inside quotes does not end the parameters."""
    match = re.match(r'((?:[^":]|"[^"]*")*):(.*)', line, re.S)
    head, content = match.groups() if match else (line, "")
    name, *params = re.findall(r'(?:[^";]|"[^"]*")+', head) or [""]
    return name.upper(), params, content


def _name(line):
    return _split(line)[0].rpartition(".")[2]


def value(card, name):
    """The first value of a property, or None."""
    return next((_split(full)[2] for _, full in _lines(card) if _name(full) == name), None)


def photo(card):
    """The photo's bytes; None without a photo; b"" when there is one that cannot be read."""
    content = value(card, "PHOTO")
    if content is None:
        return None
    if content.lower().startswith("data:"):
        content = content.partition(",")[2]
    try:
        return base64.b64decode(re.sub(r"\s", "", content), validate=True)
    except (binascii.Error, ValueError):
        return b""


def _fold(line):
    return "\r\n ".join([line[:75]] + [line[i:i + 74] for i in range(75, len(line), 74)])


def set_photo(card, jpeg):
    lines = _lines(card)
    head = "PHOTO:data:image/jpeg;base64," if value(card, "VERSION") == "4.0" else "PHOTO;ENCODING=b;TYPE=JPEG:"
    kept = [raw for raw, full in lines[:-1] if _name(full) not in STALE | {"PHOTO"}]
    return "\r\n".join([*kept, _fold(head + base64.b64encode(jpeg).decode()), lines[-1][0], ""])


def _normal(line):
    """A form that is equal for spellings a server may exchange, such as TYPE=A,B and type=b;type=a."""
    name, params, content = _split(line)
    pairs = set()
    for param in params:
        key, sep, values = param.partition("=")
        key, values = (key, values) if sep else ("TYPE", key)
        pairs |= {(key.upper(), v.strip('"').upper()) for v in values.split(",")}
    return name, frozenset(pairs), content


def other_changes(before, after):
    """Names of properties that differ apart from the photo. Names only: values are private."""
    a, b = (Counter(_normal(full) for _, full in _lines(card) if _name(full) not in IGNORED) for card in (before, after))
    return sorted({key[0].rpartition(".")[2] for key in (a - b) + (b - a)})
