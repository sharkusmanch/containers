"""Cut a contact picture out of a photo, and tell whether two pictures are the same."""
import io
from dataclasses import dataclass

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()

SIZE = 720
MAX_BYTES = 200_000
MIN_SIDE = 360          # a smaller cut-out would be visibly enlarged
# Mean difference, of 255, between two pictures shrunk to 16 x 16 greys. Recompressed or resized copies stay below 1, with other
# colours below 3; different photos start around 40.
SAME = 4


@dataclass(frozen=True)
class Box:
    """A face, and the size of the picture its coordinates refer to."""
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    height: float

    def scaled(self, width, height):
        sx, sy = width / self.width, height / self.height
        if abs(sx / sy - 1) > 0.03:
            raise ValueError("the photo has another shape than the one the face was found in")
        return Box(self.x1 * sx, self.y1 * sy, self.x2 * sx, self.y2 * sy, width, height)

    @property
    def face(self):
        return max(self.x2 - self.x1, self.y2 - self.y1)


def square(box):
    """(left, top, side): twice the face, which sits slightly above the centre; moved, not squashed, to fit."""
    side = min(box.face * 2.0, box.width, box.height)
    x = (box.x1 + box.x2) / 2 - side / 2
    y = (box.y1 + box.y2) / 2 + box.face * 0.05 - side / 2
    return int(max(0, min(x, box.width - side))), int(max(0, min(y, box.height - side))), int(side)


def contact_jpeg(data, box):
    """(jpeg, the face's box in it) from an original or preview file."""
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    profile = image.info.get("icc_profile") if image.mode in ("RGB", "RGBA") else None
    box = box.scaled(*image.size)
    left, top, side = square(box)
    if side < MIN_SIDE:
        raise ValueError("the face is too small in this file")
    image = image.crop((left, top, left + side, top + side)).convert("RGB").resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    image.info.clear()                          # no location, camera or comment may reach the contact
    for quality in range(90, 9, -10):
        out = io.BytesIO()
        image.save(out, "JPEG", quality=quality, optimize=True, **({"icc_profile": profile} if profile else {}))
        if out.tell() <= MAX_BYTES:
            break
    k = SIZE / side
    return out.getvalue(), Box((box.x1 - left) * k, (box.y1 - top) * k, (box.x2 - left) * k, (box.y2 - top) * k, SIZE, SIZE)


def fingerprint(data):
    """256 bytes that say what a picture looks like, or None for something that is not a picture."""
    try:
        return ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("L").resize((16, 16), Image.Resampling.LANCZOS).tobytes()
    except Exception:                           # whatever a phone stored: unreadable means unknown
        return None


def same_picture(a, b):
    return a is not None and b is not None and sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a) <= SAME
