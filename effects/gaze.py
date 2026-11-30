"""Eye contact: slide the irises to where they sit when looking at the lens.

The correction only moves what is inside the eye opening. With the head turned
to a side screen the irises have to sit off-centre to meet the lens, so the
target follows how far the head is turned. It lets go when the eyes close or
when the head or the gaze is too far away: an iris dragged that far would look
painted on.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from landmarks import LEFT_EYE, RIGHT_EYE, Face
from warp import WarpField

# Per eye: name, outer corner, inner corner, iris centre, iris rim, eyelid
# ring and blink blendshape. "Right" is the subject's right, the image left.
EYES = (
    ("right", 33, 133, 468, (469, 470, 471, 472), RIGHT_EYE, "eyeBlinkRight"),
    ("left", 263, 362, 473, (474, 475, 476, 477), LEFT_EYE, "eyeBlinkLeft"),
)
IRIS_POINTS = 478
# Where the iris sits when looking at the lens, until it has been calibrated:
# (towards the subject's left, below the line through the eye corners), in eye
# widths from the middle of the eye. An iris rests above that line and a
# little towards the outer corner; faces differ, so calibrating is better.
DEFAULT_TARGETS = {"right": (-0.04, -0.085), "left": (0.04, -0.085)}
# How far the iris may be moved, in iris radii.
MAX_SHIFT = 0.7
# Gaze further than this from the camera (in eye widths) is left alone …
NEAR = 0.32
# … and the correction has faded out completely by here.
FAR = 0.48
BLINK_OPEN = 0.3
BLINK_SHUT = 0.6
# How far the head may be turned (see `turn_of`) from where it was calibrated:
# about 30 degrees with the correction at full strength, none left at about
# 40. Beyond that the eye is too foreshortened to move its iris believably.
# Well before that the iris would have to travel further than `MAX_SHIFT`
# allows, so the eyes are turned towards the lens without quite reaching it.
TURN_OK = 0.8
TURN_OFF = 1.2
# How far an iris travels, in eye widths, per unit of `turn` (see `turn_of`):
# an eyeball of 12 mm radius behind an eye opening about 28 mm wide, and a
# `turn` of about 1.45 times the tangent of the head's angle.
TURN_GAIN = 0.43 / 1.45
# A head turning faster than this (in `turn` per second) blurs the eyes and
# the landmarks with them; the correction waits until it has settled.
STEADY = 0.7
MOVING = 1.6
SMOOTH_SECONDS = 0.09
CALIBRATE_SECONDS = 0.5


def _fade(value: float, full: float, none: float) -> float:
    """1 at `full`, 0 at `none`, linear in between."""
    return float(np.clip((value - none) / (full - none), 0.0, 1.0))


class EyeContact:
    def __init__(self, calibration: Path | None = None):
        self.path = calibration
        self.targets: dict[str, tuple[float, float]] = {}
        # How far the head was turned when the targets were measured.
        self.turn = 0.0
        self.last_turn: float | None = None
        self.shift: dict[str, np.ndarray] = {}
        self.request: str | None = None
        self.samples: dict[str, list[np.ndarray]] = {}
        self.collecting = 0.0
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            return
        for line in text.splitlines():
            name, _, value = line.partition("=")
            if name == "turn":
                try:
                    self.turn = float(np.clip(float(value), -0.5, 0.5))
                except ValueError:
                    pass
                continue
            try:
                x, y = (float(part) for part in value.split(","))
            except ValueError:
                continue
            if name in ("right", "left") and abs(x) < 0.5 and abs(y) < 0.5:
                self.targets[name] = (x, y)

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.write_text(
                "".join(f"{name}={x:.4f},{y:.4f}\n" for name, (x, y) in sorted(self.targets.items()))
                + f"turn={self.turn:.4f}\n",
                encoding="utf-8")
        except OSError:
            pass

    def reset(self) -> None:
        self.shift.clear()
        self.last_turn = None

    def calibrate_on_change(self, request: str) -> None:
        """Start measuring when the control center asks for it (a new value)."""
        if self.request is not None and request != self.request and request:
            self.samples = {"right": [], "left": [], "turn": []}
            self.collecting = CALIBRATE_SECONDS
        self.request = request

    @staticmethod
    def turn_of(face: Face) -> float:
        """How far the head is turned: 0 facing the lens, positive when the
        nose points to the image right. Roughly 1.45 times the tangent of the angle."""
        pts = face.pts
        nose = (pts[1] - (pts[234] + pts[454]) / 2.0) @ face.right
        return float(2.0 * nose / (face.width or 1.0))

    @staticmethod
    def gaze(face: Face, outer: int, inner: int, iris: int) -> tuple[np.ndarray, float]:
        """The iris position in the eye's frame (eye widths), and the eye width."""
        pts = face.pts
        width = float(np.linalg.norm(pts[inner] - pts[outer])) or 1.0
        offset = pts[iris] - (pts[outer] + pts[inner]) / 2.0
        return np.array([offset @ face.right, offset @ face.down], np.float32) / width, width

    def apply(self, field: WarpField, face: Face, strength: float, dt: float) -> None:
        pts = face.pts
        if len(pts) < IRIS_POINTS:
            return
        blend = 1.0 if dt <= 0.0 else float(1.0 - np.exp(-dt / SMOOTH_SECONDS))

        turn = self.turn_of(face)
        turned = _fade(abs(turn - self.turn), TURN_OK, TURN_OFF)
        if self.last_turn is not None and dt > 0.0:
            turned *= _fade(abs(turn - self.last_turn) / dt, STEADY, MOVING)
        self.last_turn = turn
        if self.collecting > 0.0:
            self.collecting -= dt
            self.samples["turn"].append(np.float32(turn))
            for name, outer, inner, iris, _, _, blink in EYES:
                if face.shape(blink) < BLINK_OPEN:
                    self.samples[name].append(self.gaze(face, outer, inner, iris)[0])
            if self.collecting <= 0.0:
                for name in ("right", "left"):
                    if len(self.samples[name]) >= 3:
                        x, y = np.mean(self.samples[name], axis=0)
                        self.targets[name] = (float(x), float(y))
                self.turn = float(np.mean(self.samples["turn"]))
                self._save()

        for name, outer, inner, iris, rim, ring, blink in EYES:
            gaze, width = self.gaze(face, outer, inner, iris)
            radius = float(np.mean(np.linalg.norm(pts[list(rim)] - pts[iris], axis=1)))
            target = np.array(self.targets.get(name, DEFAULT_TARGETS[name]), np.float32)
            # A head turned to one side needs the eyes turned back to the lens.
            target[0] -= TURN_GAIN * (turn - self.turn)
            wanted = target - gaze
            away = float(np.linalg.norm(wanted))
            gate = (_fade(away, NEAR, FAR) * _fade(face.shape(blink), BLINK_OPEN, BLINK_SHUT)
                    * turned * float(np.clip(strength, 0.0, 1.0)))
            wanted = wanted * width * gate
            limit = MAX_SHIFT * radius
            length = float(np.linalg.norm(wanted))
            if length > limit > 0.0:
                wanted *= limit / length
            # Smoothed in eye widths so it does not depend on the distance to the camera.
            previous = self.shift.get(name)
            shift = wanted / width if previous is None else previous + (wanted / width - previous) * blend
            self.shift[name] = shift
            move = (face.right * shift[0] + face.down * shift[1]) * width
            if float(np.linalg.norm(move)) < 0.15 or radius < 2.0:
                continue
            source = pts[iris]
            field.push_within(source, source + move, radius * 1.05, pts[ring])
