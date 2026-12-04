"""Animated photo: show a still portrait that moves like the person in view.

The model (LivePortrait) runs in a helper process (`portrait_server.py`) under
the optional neural runtime. It is slower than the camera, so it is asked from
a thread of its own: the worker keeps its frame rate and shows the newest
picture the model has finished.
"""

from __future__ import annotations

import threading
from pathlib import Path

import cv2
import numpy as np

from landmarks import Face
from neural import Helper, photo_landmarks

INPUT = 256
OUTPUT = 512
WEIGHTS = ("appearance_feature_extractor.pth", "motion_extractor.pth", "warping_module.pth",
           "spade_generator.pth", "stitching_retargeting_module.pth")
# Landmarks whose bounding box sets the face crop: cheeks, chin, brows.
CROP_POINTS = [234, 454, 152, 9, 105, 334]
# Crop size in face-box sizes and its upward shift, for the photo and for the
# live face; the values the model was trained with.
PHOTO_CROP = (2.3, 0.125)
LIVE_CROP = (2.2, 0.1)


def crop_square(pts: np.ndarray, scale: float, lift: float) -> tuple[np.ndarray, float]:
    """Top-left corner and side of the square face crop the model expects."""
    box = pts[CROP_POINTS]
    low, high = box.min(axis=0), box.max(axis=0)
    side = float(max(high - low)) * scale
    center = (low + high) / 2.0 - np.array([0.0, lift * side], np.float32)
    return center - side / 2.0, side


def take_crop(image: np.ndarray, pts: np.ndarray, scale: float, lift: float) -> np.ndarray:
    """The face crop as RGB bytes-ready pixels; outside the image is black."""
    corner, side = crop_square(pts, scale, lift)
    k = INPUT / side
    matrix = np.array([[k, 0.0, -corner[0] * k], [0.0, k, -corner[1] * k]], np.float32)
    flags = cv2.INTER_AREA if k < 1.0 else cv2.INTER_LINEAR
    crop = cv2.warpAffine(image, matrix, (INPUT, INPUT), flags=flags)
    return np.ascontiguousarray(crop[:, :, ::-1])


# The face crop should fill about this much of the frame's height.
FACE_FILL = 0.85


def fit_photo(photo: np.ndarray, pts: np.ndarray, width: int, height: int) -> tuple[np.ndarray, float, np.ndarray]:
    """The photo on a frame-sized canvas, over a blurred copy of itself.

    The whole photo is shown when the face is large enough in it; otherwise it
    is zoomed in on the face, at most until it fills the frame. Returns the
    canvas, the photo's scale on it and its top-left corner.
    """
    src_h, src_w = photo.shape[:2]
    cover = max(width / src_w, height / src_h)
    contain = min(width / src_w, height / src_h)
    filled = cv2.resize(photo, (max(width, round(src_w * cover)), max(height, round(src_h * cover))),
                        interpolation=cv2.INTER_AREA if cover < 1.0 else cv2.INTER_LINEAR)
    y, x = (filled.shape[0] - height) // 2, (filled.shape[1] - width) // 2
    small = cv2.resize(filled[y:y + height, x:x + width], (width // 8, height // 8), interpolation=cv2.INTER_AREA)
    canvas = cv2.resize(cv2.GaussianBlur(small, (0, 0), 4.0), (width, height), interpolation=cv2.INTER_LINEAR)
    canvas = (canvas * 0.55).astype(np.uint8)

    face_corner, side = crop_square(pts, *PHOTO_CROP)
    scale = float(np.clip(FACE_FILL * height / side, contain, cover))
    size = np.array([max(1, round(src_w * scale)), max(1, round(src_h * scale))])
    shown = cv2.resize(photo, tuple(int(v) for v in size),
                       interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR)
    # Centre the face, but never pull an edge of the photo into the frame
    # while there is more photo to show on that side.
    frame = np.array([width, height])
    corner = frame / 2.0 - (face_corner + side / 2.0) * scale
    corner = np.where(size >= frame, np.clip(corner, frame - size, 0), (frame - size) / 2.0)
    corner = np.round(corner).astype(int)
    low = np.maximum(-corner, 0)
    high = np.minimum(size, frame - corner)
    canvas[corner[1] + low[1]:corner[1] + high[1], corner[0] + low[0]:corner[0] + high[0]] = \
        shown[low[1]:high[1], low[0]:high[0]]
    return canvas, scale, corner.astype(np.float32)


class Stage:
    """A photo laid out for the frame, and where the model's picture goes on it."""

    def __init__(self, photo: np.ndarray, pts: np.ndarray, width: int, height: int):
        self.canvas, scale, corner = fit_photo(photo, pts, width, height)
        pts = pts * scale + corner
        self.crop = take_crop(self.canvas, pts, *PHOTO_CROP)
        corner, side = crop_square(pts, *PHOTO_CROP)
        k = side / OUTPUT
        x0, y0 = np.maximum(np.floor(corner).astype(int), 0)
        x1 = min(width, int(np.ceil(corner[0] + side)))
        y1 = min(height, int(np.ceil(corner[1] + side)))
        self.box = (x0, y0, x1, y1)
        self.size = (max(0, x1 - x0), max(0, y1 - y0))
        self.matrix = np.array([[k, 0.0, corner[0] - x0], [0.0, k, corner[1] - y0]], np.float32)
        # Fade the model's picture out towards the edge of its square, where
        # it matches the photo anyway, so no seam shows.
        margin = OUTPUT // 10
        mask = np.zeros((OUTPUT, OUTPUT), np.float32)
        mask[margin:-margin, margin:-margin] = 1.0
        mask = cv2.GaussianBlur(mask, (0, 0), margin / 2.5)
        self.alpha = cv2.warpAffine(mask, self.matrix, self.size, flags=cv2.INTER_LINEAR)[..., None] \
            if min(self.size) > 1 else None

    def compose(self, picture: np.ndarray | None) -> np.ndarray:
        """The canvas with the model's RGB `picture` in place; a fresh frame."""
        frame = self.canvas.copy()
        if picture is None or self.alpha is None:
            return frame
        x0, y0, x1, y1 = self.box
        flags = cv2.INTER_AREA if self.matrix[0, 0] < 0.6 else cv2.INTER_LINEAR
        moved = cv2.warpAffine(picture[:, :, ::-1], self.matrix, self.size, flags=flags)
        region = frame[y0:y1, x0:x1]
        region[:] = (moved * self.alpha + region * (1.0 - self.alpha)).astype(np.uint8)
        return frame


class Portrait:
    """States: `off`, `missing` (no runtime), `loading`, `no-photo`, `ready`, `failed`."""

    def __init__(self, neural_dir: Path | None, landmark_model: Path | None, width: int, height: int):
        self.dir = neural_dir
        self.landmark_model = landmark_model
        self.width = width
        self.height = height
        arguments = [str(neural_dir / "liveportrait"), str(neural_dir / "models/liveportrait")] if neural_dir else []
        self.helper = Helper(neural_dir, "portrait_server.py", arguments)
        self.failed = False
        self.state = "off"
        self.source_path: str | None = None
        self.stage: Stage | None = None
        # Shared with the thread that talks to the model.
        self.lock = threading.Condition()
        self.thread: threading.Thread | None = None
        self.generation = 0
        self.rest = ""
        self.job: np.ndarray | None = None
        self.result: tuple[int, np.ndarray] | None = None
        self.broken = False
        self.frames = 0
        # The last composed frame, reused until the model finishes another.
        self.shown: tuple[np.ndarray | None, np.ndarray] | None = None

    @property
    def installed(self) -> bool:
        return (self.dir is not None and self.helper.python.is_file()
                and (self.dir / "liveportrait/src/modules").is_dir()
                and all((self.dir / "models/liveportrait" / name).is_file() for name in WEIGHTS))

    def close(self) -> None:
        with self.lock:
            thread, self.thread = self.thread, None
            self.job = None
            self.result = None
            self.lock.notify_all()
        self.helper.close()
        if thread is not None:
            thread.join(timeout=2.0)
        self.source_path = None
        self.stage = None
        self.shown = None

    def take_frames(self) -> int:
        """How many pictures the model finished since the last call."""
        with self.lock:
            count, self.frames = self.frames, 0
        return count

    def _serve(self) -> None:
        """Feed the model the newest live crop for as long as this thread is current."""
        me = threading.current_thread()
        sent_generation = -1
        sent_rest = None
        while True:
            with self.lock:
                while self.thread is me and self.job is None:
                    self.lock.wait()
                if self.thread is not me:
                    return
                crop, self.job = self.job, None
                generation, rest, stage = self.generation, self.rest, self.stage
            ok = True
            if generation != sent_generation:
                ok = self.helper.ask(b"S", stage.crop.tobytes()) is not None
                sent_generation, sent_rest = generation, rest
            elif rest != sent_rest:
                ok = self.helper.ask(b"N") is not None
                sent_rest = rest
            reply = self.helper.ask(b"F", crop.tobytes(), OUTPUT * OUTPUT * 3) if ok else None
            with self.lock:
                if self.thread is not me:
                    return
                if reply is None:
                    self.broken = True
                    return
                self.result = (generation, np.frombuffer(reply, np.uint8).reshape(OUTPUT, OUTPUT, 3))
                self.frames += 1

    def _load(self, source: str) -> None:
        self.source_path = source
        stage = None
        photo = cv2.imread(source, cv2.IMREAD_COLOR) if source else None
        if photo is not None:
            pts = photo_landmarks(photo, self.landmark_model)
            if pts is not None:
                stage = Stage(photo, pts, self.width, self.height)
        with self.lock:
            self.stage = stage
            self.generation += 1
            self.job = None
            self.result = None
        self.shown = None

    def _show(self, picture: np.ndarray | None) -> np.ndarray:
        if self.shown is None or self.shown[0] is not picture:
            self.shown = (picture, self.stage.compose(picture))
        return self.shown[1].copy()

    def _fail(self) -> None:
        self.close()
        self.failed = True
        self.state = "failed"

    def apply(self, frame: np.ndarray, face: Face | None, enabled: bool, source: str,
              rest: str) -> np.ndarray | None:
        """The frame to show instead of the camera picture, or `None` to keep it."""
        if not enabled:
            if self.helper.running:
                self.close()
            self.failed = False
            self.broken = False
            self.state = "off"
            return None
        if not self.installed:
            self.state = "missing"
            return None
        if self.failed:
            self.state = "failed"
            return None
        if not self.helper.running:
            self.broken = False
            self.helper.start()
            self.thread = threading.Thread(target=self._serve, daemon=True)
            self.thread.start()
        if self.helper.died or self.broken:
            self._fail()
            return None
        if source != self.source_path:
            self._load(source)
        if self.stage is None:
            self.state = "loading" if not self.helper.loaded.is_set() else "no-photo"
            return None
        # From here on the photo stands in for the camera, moving or not.
        if not self.helper.loaded.is_set():
            self.state = "loading"
            return self._show(None)
        self.state = "ready"
        with self.lock:
            self.rest = rest
            if face is not None:
                self.job = take_crop(frame, face.pts, *LIVE_CROP)
                self.lock.notify_all()
            result = self.result
            current = self.generation
        picture = result[1] if result is not None and result[0] == current else None
        return self._show(picture)
