import io

import numpy as np
import pytest
from PIL import Image, ImageDraw

from contact_photos import crop
from contact_photos.crop import Box

# How a camera stores an upright picture for each EXIF orientation value.
STORE = {1: None, 2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180, 4: Image.Transpose.FLIP_TOP_BOTTOM,
         5: Image.Transpose.TRANSPOSE, 6: Image.Transpose.ROTATE_90, 7: Image.Transpose.TRANSVERSE, 8: Image.Transpose.ROTATE_270}


def picture(size=(1600, 1200), face=(1000, 300, 1300, 700)):
    im = Image.new("RGB", size, (20, 60, 160))
    d = ImageDraw.Draw(im)
    d.rectangle(face, fill=(220, 180, 150))
    d.rectangle((face[0], face[1], face[0] + 60, face[1] + 60), fill=(250, 20, 20))      # its top left corner
    return im


def encode(im, fmt="JPEG", **kw):
    out = io.BytesIO()
    im.save(out, fmt, **kw)
    return out.getvalue()


def pixels(jpeg):
    return np.asarray(Image.open(io.BytesIO(jpeg)).convert("RGB")).astype(int)


# The same face, in the smaller picture the face detector saw.
BOX = Box(500, 150, 650, 350, 800, 600)


@pytest.mark.parametrize("orientation", STORE)
@pytest.mark.parametrize("fmt", ["JPEG", "HEIF"])
def test_every_orientation_gives_the_same_crop(orientation, fmt):
    upright = picture()
    stored = upright.transpose(STORE[orientation]) if STORE[orientation] is not None else upright
    exif = Image.Exif()
    exif[0x0112] = orientation
    got, face = crop.contact_jpeg(encode(stored, fmt, exif=exif.tobytes(), quality=95), BOX)
    want, _ = crop.contact_jpeg(encode(upright, quality=95), BOX)
    assert np.abs(pixels(got) - pixels(want)).mean() < 4
    corner = pixels(got)[int(face.y1) + 20, int(face.x1) + 20]
    assert corner[0] > 200 and corner[1] < 90


@pytest.mark.parametrize("box", [(0, 0, 300, 400), (1300, 0, 1600, 400), (0, 800, 300, 1200), (1300, 800, 1600, 1200), (650, 400, 950, 800)])
def test_square_stays_in_the_picture_and_holds_the_face(box):
    left, top, side = crop.square(Box(*box, 1600, 1200))
    assert left >= 0 and top >= 0 and left + side <= 1600 and top + side <= 1200
    assert side == 800
    assert left <= box[0] and top <= box[1] and left + side >= box[2] and top + side >= box[3]


def test_square_never_exceeds_a_small_picture():
    assert crop.square(Box(100, 50, 500, 550, 600, 600)) == (0, 0, 600)


def test_size_and_weight_limits():
    noise = Image.fromarray(np.random.default_rng(1).integers(0, 255, (1500, 1500, 3), dtype=np.uint8))
    jpeg, _ = crop.contact_jpeg(encode(noise, quality=95), Box(500, 500, 1000, 1000, 1500, 1500))
    assert Image.open(io.BytesIO(jpeg)).size == (720, 720)
    assert len(jpeg) <= 200_000


def test_no_metadata_but_the_colour_profile():
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    data = encode(picture(), exif=exif.tobytes(), comment=b"SecretComment", icc_profile=b"profile-bytes")
    jpeg, _ = crop.contact_jpeg(data, BOX)
    assert b"Secret" not in jpeg and b"Exif" not in jpeg
    assert Image.open(io.BytesIO(jpeg)).info["icc_profile"] == b"profile-bytes"


def test_refuses_a_different_shape_and_a_tiny_face():
    with pytest.raises(ValueError):
        crop.contact_jpeg(encode(picture()), Box(500, 150, 650, 350, 600, 800))
    with pytest.raises(ValueError):
        crop.contact_jpeg(encode(picture()), Box(500, 150, 540, 200, 800, 600))


def test_fingerprint_survives_recompression_and_resizing():
    rng = np.random.default_rng(2)

    def scene():
        return Image.fromarray(rng.integers(0, 255, (9, 9, 3), dtype=np.uint8)).resize((720, 720), Image.Resampling.BICUBIC)

    a, b = scene(), scene()
    first = crop.fingerprint(encode(a, quality=90))
    assert crop.same_picture(first, crop.fingerprint(encode(a, quality=60)))
    assert crop.same_picture(first, crop.fingerprint(encode(a.resize((640, 640)), quality=75)))
    assert not crop.same_picture(first, crop.fingerprint(encode(b, quality=90)))


def wall_portrait(face):
    """A face in front of a plain, slightly noisy wall: hardly any contrast to recognise it by."""
    noise = np.random.default_rng(face).normal(0, 2, (720, 720, 3))
    im = Image.fromarray((200 + noise).clip(0, 255).astype(np.uint8))
    ImageDraw.Draw(im).ellipse((180 + face, 120, 540 + face, 600), fill=(190 - face, 150, 130))
    return im


@pytest.mark.parametrize("quality", [92, 80, 70, 40])
@pytest.mark.parametrize("size", [720, 640, 320])
def test_fingerprint_on_a_plain_background(quality, size):
    im = wall_portrait(0)
    again = im.resize((size, size), Image.Resampling.LANCZOS)
    assert crop.same_picture(crop.fingerprint(encode(im, quality=90)), crop.fingerprint(encode(again, quality=quality)))


def test_fingerprint_tells_similar_portraits_and_new_crops_apart():
    first = crop.fingerprint(encode(wall_portrait(0), quality=90))
    assert not crop.same_picture(first, crop.fingerprint(encode(wall_portrait(60), quality=90)))
    assert not crop.same_picture(first, crop.fingerprint(encode(wall_portrait(0).crop((50, 50, 670, 670)), quality=90)))


def test_an_unreadable_photo_matches_nothing():
    assert crop.fingerprint(b"") is None
    assert not crop.same_picture(None, None)
