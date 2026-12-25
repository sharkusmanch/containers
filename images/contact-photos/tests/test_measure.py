"""The real face model on a real photo: NASA's public-domain portrait of Eileen Collins, shipped with scikit-image."""
import io
import os

import pytest
from PIL import Image

pytest.importorskip("mediapipe")
from skimage import data  # noqa: E402

from contact_photos import crop, rules  # noqa: E402
from contact_photos.crop import Box  # noqa: E402
from contact_photos.measure import Measurer  # noqa: E402

FACE = (175, 70, 275, 190)


@pytest.fixture(scope="module")
def measurer():
    return Measurer(os.environ["MODEL_PATH"])


def photo(turn=0):
    out = io.BytesIO()
    Image.fromarray(data.astronaut()).resize((1536, 1536)).rotate(turn).save(out, "JPEG", quality=95)
    return out.getvalue()


def test_a_smiling_portrait(measurer):
    got = measurer.measure(photo(), Box(*FACE, 512, 512))
    assert got["status"] == "ok"
    assert got["blink"] < 0.4 and got["smile"] > 0.3 and got["others"] == 0
    assert abs(got["yaw"]) < 25 and abs(got["pitch"]) < 20
    assert set(got) - {"status"} >= {"blink", "smile", "yaw", "pitch", "roll", "lap", "light", "others", "offset"}
    assert 0 <= rules.quality(got, rules.Reference(2.0, 6.0, 0.5)) <= 1


def test_the_finished_contact_picture_still_shows_the_face(measurer):
    jpeg, box = crop.contact_jpeg(photo(), Box(*FACE, 512, 512))
    assert measurer.measure(jpeg, box)["status"] == "ok"


def test_a_tilted_head(measurer):
    level = measurer.measure(photo(), Box(*FACE, 512, 512))["roll"]
    x, y = (FACE[0] + FACE[2]) / 2 - 256, (FACE[1] + FACE[3]) / 2 - 256      # turned 20 degrees about the centre
    cx, cy = x * 0.9397 + y * 0.3420 + 256, -x * 0.3420 + y * 0.9397 + 256
    tilted = measurer.measure(photo(20), Box(cx - 55, cy - 60, cx + 55, cy + 60, 512, 512))
    assert tilted["status"] == "ok" and abs(abs(tilted["roll"] - level) - 20) < 6


def test_what_is_not_usable(measurer):
    assert measurer.measure(b"no picture", Box(*FACE, 512, 512)) == {"status": "unreadable"}
    assert measurer.measure(photo(), Box(*FACE, 512, 900)) == {"status": "another shape"}
    assert measurer.measure(photo(), Box(20, 300, 90, 380, 512, 512))["status"] in ("no face found", "another face found")
