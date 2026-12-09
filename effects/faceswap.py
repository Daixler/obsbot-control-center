"""Face swap: redraw the face in view with the identity from a photo.

The model runs in a helper process (`swap_server.py`) under the optional
neural runtime; this module aligns the face for it, pastes the result back and
keeps the worker running when the runtime is missing, still loading or fails.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from landmarks import FACE_OVAL, Face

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


def venv_python(venv: Path) -> Path:
    """The interpreter of a virtual environment."""
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


class FaceSwap:
    """States: `off`, `missing` (no runtime), `loading`, `no-photo`, `ready`, `failed`.

    The model runs on a thread of its own. A frame waits a moment for its swap;
    on a slow graphics card it does not arrive in time, and the newest swapped
    face there is gets pasted on instead. It is stored in the model's aligned
    crop, so it still follows the head at the full frame rate, and only the
    expression trails behind.
    """

    # How long a frame waits for its own swap before an older one is shown.
    BUDGET_S = 0.045
    # Pause after a swap that missed the budget, as a multiple of its duration.
    REST = float(os.environ.get("OBSBOT_SWAP_REST", "1.5"))

    def __init__(self, neural_dir: Path | None, landmark_model: Path | None = None):
        self.dir = neural_dir
        self.landmark_model = landmark_model
        self.process: subprocess.Popen | None = None
        self.loaded = threading.Event()
        self.failed = False
        self.source_path = ""
        self.source_sent = False
        self.state = "off"
        # Shared with the model thread, guarded by `lock`.
        self.lock = threading.Condition()
        self.job: np.ndarray | None = None
        self.busy = False
        self.broken = False
        self.finished = 0
        self.result: np.ndarray | None = None

    @property
    def installed(self) -> bool:
        return (self.dir is not None and venv_python(self.dir / "venv").is_file()
                and all((self.dir / "models" / name).is_file() for name in MODELS))

    def _environment(self) -> dict[str, str]:
        env = dict(os.environ)
        try:
            for line in (self.dir / "env").read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip():
                    env[key.strip()] = value.strip()
        except OSError:
            pass
        return env

    def _start(self) -> None:
        server = Path(__file__).with_name("swap_server.py")
        self.loaded.clear()
        self.source_sent = False
        process = subprocess.Popen(
            [str(venv_python(self.dir / "venv")), str(server), str(self.dir / "models")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, env=self._environment())
        with self.lock:
            self.process = process
            self.job = None
            self.busy = False
            self.broken = False
            self.result = None
        threading.Thread(target=self._serve, args=(process,), daemon=True).start()

    def _serve(self, process: subprocess.Popen) -> None:
        """The model thread: swap whichever crop is waiting, until closed."""
        if process.stdout.read(1) != b"R":
            return
        self.loaded.set()
        while True:
            with self.lock:
                while self.job is None and self.process is process:
                    self.lock.wait(0.5)
                if self.process is not process:
                    return
                crop, self.job = self.job, None
                self.busy = True
            began = time.monotonic()
            reply = self._ask(process, b"F", crop, TARGET * TARGET * 3)
            took = time.monotonic() - began
            if took > self.BUDGET_S:
                # A graphics card this slow shares its power with the processor,
                # so swapping without a break would starve the rest of the picture.
                time.sleep(took * self.REST)
            with self.lock:
                self.busy = False
                if reply is None:
                    self.broken = True
                else:
                    self.result = np.frombuffer(reply, np.uint8).reshape(TARGET, TARGET, 3)[:, :, ::-1]
                    self.finished += 1
                self.lock.notify_all()
            if reply is None:
                return

    def close(self) -> None:
        with self.lock:
            process, self.process = self.process, None
            self.job = None
            self.result = None
            self.lock.notify_all()
        if process is not None:
            try:
                process.stdin.close()
                process.terminate()
            except OSError:
                pass
        self.loaded.clear()
        self.source_sent = False

    @staticmethod
    def _read(process: subprocess.Popen, count: int) -> bytes | None:
        data = bytearray()
        while len(data) < count:
            chunk = process.stdout.read(count - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)

    def _ask(self, process: subprocess.Popen, op: bytes, pixels: np.ndarray, reply: int) -> bytes | None:
        try:
            process.stdin.write(op + pixels.tobytes())
            process.stdin.flush()
            if self._read(process, 1) != b"K":
                return None
            return self._read(process, reply) if reply else b""
        except (OSError, ValueError):
            return None

    def _send_source(self, crop: np.ndarray) -> bool:
        """Give the model a new identity, between two swaps."""
        with self.lock:
            self.job = None
            while self.busy:
                self.lock.wait(0.5)
            # Faces swapped so far wear the old identity.
            self.result = None
            return self.process is not None and self._ask(self.process, b"S", crop, 0) is not None

    def _source_crop(self, path: str) -> np.ndarray | None:
        """The identity photo's face, aligned for the identity model (RGB)."""
        image = cv2.imread(path, cv2.IMREAD_COLOR)
        if image is None or self.landmark_model is None:
            return None
        import mediapipe as mp
        options = mp.tasks.vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=str(self.landmark_model)), num_faces=1)
        with mp.tasks.vision.FaceLandmarker.create_from_options(options) as detector:
            found = detector.detect(mp.Image(
                image_format=mp.ImageFormat.SRGB,
                data=np.ascontiguousarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))))
        if not found.face_landmarks:
            return None
        scale = np.array([image.shape[1], image.shape[0]], np.float32)
        pts = np.array([(p.x, p.y) for p in found.face_landmarks[0]], np.float32) * scale
        matrix = alignment(pts, SOURCE)
        if matrix is None:
            return None
        crop = cv2.warpAffine(image, matrix, (SOURCE, SOURCE), flags=cv2.INTER_AREA)
        return np.ascontiguousarray(crop[:, :, ::-1])

    def apply(self, frame: np.ndarray, face: Face | None, enabled: bool, source: str) -> None:
        """Swap the face in `frame` in place when everything needed is there."""
        if not enabled:
            if self.process is not None:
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
        if self.process is None:
            self._start()
        if self.process.poll() is not None or self.broken:
            self.close()
            self.failed = True
            self.state = "failed"
            return
        if not self.loaded.is_set():
            self.state = "loading"
            return
        if source != self.source_path or not self.source_sent:
            self.source_path = source
            crop = self._source_crop(source) if source else None
            self.source_sent = crop is not None and self._send_source(crop)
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
        with self.lock:
            if not self.busy and self.job is None:
                # The model is free: hand it this frame and give it a moment.
                self.job = np.ascontiguousarray(crop[:, :, ::-1])
                self.lock.notify_all()
                before = self.finished
                deadline = time.monotonic() + self.BUDGET_S
                while self.finished == before and not self.broken:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        break
                    self.lock.wait(remaining)
            swapped = self.result
        if swapped is not None:
            paste(frame, swapped, matrix, face.pts)
