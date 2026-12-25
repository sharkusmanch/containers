"""Measure one face in a photo: eyes, smile, direction, sharpness, light. Numbers only; judging them is up to rules.py."""
import math

import cv2
import mediapipe as mp
import numpy as np

from .crop import square

VERSION = 1             # raise it when a number changes meaning: stored measurements are then taken again


def _clamp(value):
    return max(0.0, min(1.0, value))


def _area(b):
    return (b[2] - b[0]) * (b[3] - b[1])


def _overlap(a, b):
    both = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return both / (_area(a) + _area(b) - both)


class Measurer:
    def __init__(self, model):
        vision = mp.tasks.vision
        self._landmarker = vision.FaceLandmarker.create_from_options(vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=model), running_mode=vision.RunningMode.IMAGE, num_faces=4,
            min_face_detection_confidence=0.3, output_face_blendshapes=True, output_facial_transformation_matrixes=True))

    def measure(self, data, box):
        """{"status": "ok", ...numbers}, or only a status that says why there are none."""
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return {"status": "unreadable"}
        height, width = image.shape[:2]
        try:
            box = box.scaled(width, height)
        except ValueError:
            return {"status": "another shape"}
        left, top, side = square(box)
        if side < box.face * 1.25:
            return {"status": "face too tight"}
        crop = image[top:top + side, left:left + side].copy()
        want = (box.x1 - left, box.y1 - top, box.x2 - left, box.y2 - top)
        seen = crop if side >= 640 else cv2.resize(crop, (640, 640), interpolation=cv2.INTER_LINEAR)
        found = self._landmarker.detect(mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(seen, cv2.COLOR_BGR2RGB)))
        if not found.face_landmarks:
            return {"status": "no face found"}
        faces = [(min(p.x for p in marks) * side, min(p.y for p in marks) * side, max(p.x for p in marks) * side, max(p.y for p in marks) * side)
                 for marks in found.face_landmarks]
        this = max(range(len(faces)), key=lambda i: _overlap(faces[i], want))
        if _overlap(faces[this], want) < 0.35:
            return {"status": "another face found"}
        shape = {c.category_name: c.score for c in found.face_blendshapes[this]}
        turn = np.array(found.facial_transformation_matrixes[this])[:3, :3]
        turn = turn / np.linalg.norm(turn, axis=0)
        x1, y1, x2, y2 = (int(max(0, v)) for v in want)
        face = crop[y1:y2, x1:x2]
        shrink = min(face.shape[:2]) >= 256
        grey = cv2.cvtColor(cv2.resize(face, (256, 256), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_LINEAR), cv2.COLOR_BGR2GRAY)
        clipped = float(((grey < 8) | (grey > 247)).mean())
        numbers = {
            "blink": max(shape["eyeBlinkLeft"], shape["eyeBlinkRight"]),
            "smile": (shape["mouthSmileLeft"] + shape["mouthSmileRight"]) / 2,
            "yaw": math.degrees(math.atan2(turn[0, 2], turn[2, 2])),
            "pitch": math.degrees(math.asin(max(-1, min(1, -turn[1, 2])))),
            "roll": math.degrees(math.atan2(turn[1, 0], turn[0, 0])),
            "lap": cv2.Laplacian(cv2.GaussianBlur(grey, (3, 3), 0), cv2.CV_64F).var(),
            "light": _clamp(1 - abs(grey.mean() - 135) / 95) * _clamp(1 - clipped * 4),
            "others": max((_area(b) for i, b in enumerate(faces) if i != this), default=0) / _area(faces[this]),
            "offset": max(abs((want[0] + want[2]) / 2 - side / 2), abs((want[1] + want[3]) / 2 - side / 2)) / side,
        }
        return {"status": "ok", **{k: round(float(v), 4) for k, v in numbers.items()}}
