"""Face swap: redraw the face in view with the identity from a photo.

The model runs in a helper process (`swap_server.py`) under the optional
neural runtime; this module aligns the face for it, pastes the result back and
keeps the worker running when the runtime is missing, still loading or fails.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from landmarks import FACE_OVAL, Face
from neural import Helper, photo_landmarks

SOURCE = 112
TARGET = 128
# Where the eyes, nose tip and mouth corners sit in the 112 pixel face crop the
# identity model was trained on; the swap model uses the same, 8 pixels right.
TEMPLATE = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                     [41.5493, 92.3655], [70.7299, 92.2041]], np.float32)
MODELS = ("inswapper_128.onnx", "w600k_r50.onnx")


def five_points(pts: np.ndarray) -> np.ndarray:
    """Eye centres, nose tip and mouth corners, image left first."""
    if len(pts) >= 478:
        eyes = (pts[468], pts[473])
    else:
        eyes = ((pts[33] + pts[133]) / 2.0, (pts[263] + pts[362]) / 2.0)
    return np.stack([eyes[0], eyes[1], pts[1], pts[61], pts[291]]).astype(np.float32)


def alignment(pts: np.ndarray, size: int) -> np.ndarray | None:
    """The 2x3 matrix that maps the frame onto the model's face crop."""
    template = TEMPLATE.copy()
    if size == TARGET:
        template[:, 0] += 8.0
    matrix, _ = cv2.estimateAffinePartial2D(five_points(pts), template, method=cv2.LMEDS)
    return matrix


def paste(frame: np.ndarray, swapped: np.ndarray, matrix: np.ndarray, pts: np.ndarray) -> None:
    """Blend the swapped crop back over the face, in place."""
    height, width = frame.shape[:2]
    # The face outline in crop space, pulled in a little and feathered, so the
    # seam falls on skin; the crop's own border never shows.
    outline = pts[FACE_OVAL] @ matrix[:, :2].T + matrix[:, 2]
    mask = np.zeros((TARGET, TARGET), np.float32)
    cv2.fillPoly(mask, [np.round(outline * 16.0).astype(np.int32)], 1.0, lineType=cv2.LINE_AA, shift=4)
    border = np.zeros((TARGET, TARGET), np.float32)
    border[6:-6, 6:-6] = 1.0
    mask = cv2.erode(np.minimum(mask, border), np.ones((7, 7), np.uint8))
    mask = cv2.GaussianBlur(mask, (15, 15), 0)

    inverse = cv2.invertAffineTransform(matrix)
    corners = np.array([[0, 0], [TARGET, 0], [TARGET, TARGET], [0, TARGET]], np.float32) @ inverse[:, :2].T \
        + inverse[:, 2]
    x0, y0 = np.maximum(np.floor(corners.min(axis=0)).astype(int), 0)
    x1 = min(width, int(np.ceil(corners[:, 0].max())) + 1)
    y1 = min(height, int(np.ceil(corners[:, 1].max())) + 1)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return
    inverse = inverse.copy()
    inverse[:, 2] -= (x0, y0)
    size = (x1 - x0, y1 - y0)
    face = cv2.warpAffine(swapped, inverse, size, flags=cv2.INTER_LINEAR)
    alpha = cv2.warpAffine(mask, inverse, size, flags=cv2.INTER_LINEAR)[..., None]
    region = frame[y0:y1, x0:x1]
    region[:] = (face * alpha + region * (1.0 - alpha)).astype(np.uint8)


class FaceSwap:
    """States: `off`, `missing` (no runtime), `loading`, `no-photo`, `ready`, `failed`."""

    def __init__(self, neural_dir: Path | None, landmark_model: Path | None = None):
        self.dir = neural_dir
        self.landmark_model = landmark_model
        self.helper = Helper(neural_dir, "swap_server.py", [str(neural_dir / "models")] if neural_dir else [])
        self.failed = False
        self.source_path = ""
        self.source_sent = False
        self.state = "off"

    @property
    def installed(self) -> bool:
        return (self.dir is not None and self.helper.python.is_file()
                and all((self.dir / "models" / name).is_file() for name in MODELS))

    def close(self) -> None:
        self.helper.close()
        self.source_sent = False

    def _source_crop(self, path: str) -> np.ndarray | None:
        """The identity photo's face, aligned for the identity model (RGB)."""
        image = cv2.imread(path, cv2.IMREAD_COLOR)
        if image is None:
            return None
        pts = photo_landmarks(image, self.landmark_model)
        if pts is None:
            return None
        matrix = alignment(pts, SOURCE)
        if matrix is None:
            return None
        crop = cv2.warpAffine(image, matrix, (SOURCE, SOURCE), flags=cv2.INTER_AREA)
        return np.ascontiguousarray(crop[:, :, ::-1])

    def _fail(self) -> None:
        self.close()
        self.failed = True
        self.state = "failed"

    def apply(self, frame: np.ndarray, face: Face | None, enabled: bool, source: str) -> None:
        """Swap the face in `frame` in place when everything needed is there."""
        if not enabled:
            if self.helper.running:
                self.close()
            self.failed = False
            self.state = "off"
            return
        if not self.installed:
            self.state = "missing"
            return
        if self.failed:
            self.state = "failed"
            return
        if not self.helper.running:
            self.source_sent = False
            self.helper.start()
        if self.helper.died:
            self._fail()
            return
        if not self.helper.loaded.is_set():
            self.state = "loading"
            return
        if source != self.source_path or not self.source_sent:
            self.source_path = source
            crop = self._source_crop(source) if source else None
            self.source_sent = crop is not None and self.helper.ask(b"S", crop.tobytes()) is not None
        if not self.source_sent:
            self.state = "no-photo"
            return
        self.state = "ready"
        if face is None:
            return
        matrix = alignment(face.pts, TARGET)
        if matrix is None:
            return
        crop = cv2.warpAffine(frame, matrix, (TARGET, TARGET), flags=cv2.INTER_AREA)
        reply = self.helper.ask(b"F", np.ascontiguousarray(crop[:, :, ::-1]).tobytes(), TARGET * TARGET * 3)
        if reply is None:
            self._fail()
            return
        swapped = np.frombuffer(reply, np.uint8).reshape(TARGET, TARGET, 3)[:, :, ::-1]
        paste(frame, swapped, matrix, face.pts)
