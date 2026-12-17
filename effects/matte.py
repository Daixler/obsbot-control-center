"""Turns the segmenter's rough guess into a clean outline of the person.

The model is unsure about things close to a person (a chair, a shelf, a lamp
on the wall) and marks them as a bit of both. Used as it is, such a mask lets
the room shine through a replaced background like a ghost.
"""

from __future__ import annotations

import cv2
import numpy as np

# The outline is worked out at this width, whatever the output size is.
WIDTH = 640
# Below the first value is room, above the second is person.
ROOM, PERSON = 0.52, 0.74
# Anything smaller than this share of the picture is not a person, nor a hand
# held up with the arm out of view; holes smaller than this are mistakes.
SPECK = 0.006
HOLE = 0.002
# Contrast (squared) an edge in the picture needs before the outline follows it.
SMOOTH = 250.0
# Part of OpenCV's contrib build, which MediaPipe brings along.
EDGES = hasattr(cv2, "ximgproc")


def _ramp(mask: np.ndarray, low: float, high: float) -> np.ndarray:
    return np.clip((mask - low) * (1.0 / (high - low)), 0.0, 1.0)


def _small_parts(found: np.ndarray, share: float) -> np.ndarray:
    """Where `found` consists of pieces smaller than `share` of the picture."""
    _, labels, stats, _ = cv2.connectedComponentsWithStats(found.astype(np.uint8), connectivity=4)
    small = stats[:, cv2.CC_STAT_AREA] < share * found.size
    small[0] = False
    return small[labels]


class Matte:
    def __init__(self, width: int, height: int):
        wide = min(width, WIDTH)
        self.size = (wide, round(wide * height / width))
        self.reset()

    def reset(self) -> None:
        self.last: np.ndarray | None = None
        # How sure the model is of the person as a whole.
        self.sure = 1.0

    def refine(self, guess: np.ndarray, frame: np.ndarray) -> np.ndarray:
        """The 0..1 outline for `frame` from the model's `guess`."""
        mask = cv2.resize(guess.squeeze(), self.size, interpolation=cv2.INTER_LINEAR)
        # Calm the flicker of small changes, but follow real movement at once,
        # or the room shows in the place somebody just left.
        if self.last is not None:
            change = cv2.absdiff(mask, self.last)
            mask = self.last + (mask - self.last) * np.clip(0.04 + 2.0 * change, 0.18, 1.0)
        self.last = mask

        scale = self.size[0] / WIDTH
        if EDGES:
            # Let the edge settle where the picture has one.
            guide = cv2.resize(frame, self.size, interpolation=cv2.INTER_AREA)
            mask = cv2.ximgproc.guidedFilter(guide, mask, max(4, round(8 * scale)), SMOOTH, None, -1, 0.5)

        # In poor light the model may be unsure of the whole person; then
        # what counts is how sure it is compared with the rest of them.
        likely = mask[::4, ::4]
        likely = likely[likely > 0.25]
        sure = float(np.median(likely)) if likely.size > 60 else 1.0
        self.sure += (min(1.0, max(0.45, sure)) - self.sure) * 0.15
        room, person = ROOM * self.sure, PERSON * self.sure

        specks = _small_parts(mask > room, SPECK)
        if specks.any():
            mask[specks] = 0.0
        holes = _small_parts(mask < person, HOLE)
        if holes.any():
            mask[holes] = 1.0
        return cv2.GaussianBlur(_ramp(mask, room, person).astype(np.float32), (0, 0), max(0.6, 1.0 * scale))
