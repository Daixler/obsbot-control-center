"""Shared plumbing for the effects that run a model on the GPU.

Those models need PyTorch, which the effects worker's own environment does not
have, so each one runs in a helper process under the optional neural runtime
and is talked to over its stdin and stdout. A helper writes `b"R"` once its
models are loaded and answers every request with `b"K"` plus the reply.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import cv2
import numpy as np


def venv_python(venv: Path) -> Path:
    """The interpreter of a virtual environment."""
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


class Helper:
    """One model server process."""

    def __init__(self, neural_dir: Path | None, script: str, arguments: list[str]):
        self.dir = neural_dir
        self.script = Path(__file__).with_name(script)
        self.arguments = arguments
        self.process: subprocess.Popen | None = None
        self.loaded = threading.Event()

    @property
    def python(self) -> Path | None:
        return None if self.dir is None else venv_python(self.dir / "venv")

    def _environment(self) -> dict[str, str]:
        """The worker's environment plus what the setup script found the GPU needs."""
        env = dict(os.environ)
        try:
            for line in (self.dir / "env").read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip():
                    env[key.strip()] = value.strip()
        except OSError:
            pass
        return env

    @property
    def running(self) -> bool:
        return self.process is not None

    @property
    def died(self) -> bool:
        return self.process is not None and self.process.poll() is not None

    def start(self) -> None:
        self.loaded.clear()
        self.process = subprocess.Popen(
            [str(self.python), str(self.script), *self.arguments],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, env=self._environment())
        process = self.process

        def wait_until_loaded() -> None:
            if process.stdout.read(1) == b"R":
                self.loaded.set()

        threading.Thread(target=wait_until_loaded, daemon=True).start()

    def close(self) -> None:
        process, self.process = self.process, None
        if process is not None:
            try:
                process.stdin.close()
                process.terminate()
            except OSError:
                pass
        self.loaded.clear()

    def ask(self, op: bytes, payload: bytes = b"", reply: int = 0) -> bytes | None:
        """Send one request; the reply bytes, or `None` when the helper is gone."""
        process = self.process
        if process is None:
            return None
        try:
            process.stdin.write(op + payload)
            process.stdin.flush()
            if _read(process.stdout, 1) != b"K":
                return None
            return _read(process.stdout, reply) if reply else b""
        except (OSError, ValueError):
            return None


def _read(stream, count: int) -> bytes | None:
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def photo_person(image: np.ndarray, segmenter_model: Path) -> np.ndarray | None:
    """How much each pixel of a still BGR image belongs to a person, 0 to 1."""
    if not segmenter_model.is_file():
        return None
    import mediapipe as mp
    options = mp.tasks.vision.ImageSegmenterOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(segmenter_model)),
        output_confidence_masks=True, output_category_mask=False)
    with mp.tasks.vision.ImageSegmenter.create_from_options(options) as segmenter:
        found = segmenter.segment(mp.Image(
            image_format=mp.ImageFormat.SRGB,
            data=np.ascontiguousarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))))
    if not found.confidence_masks:
        return None
    mask = found.confidence_masks[0].numpy_view()
    return cv2.resize(mask, (image.shape[1], image.shape[0]), interpolation=cv2.INTER_LINEAR)


def photo_landmarks(image: np.ndarray, landmark_model: Path | None) -> np.ndarray | None:
    """Pixel landmarks of the one face in a still BGR image, if there is one."""
    if landmark_model is None:
        return None
    import mediapipe as mp
    options = mp.tasks.vision.FaceLandmarkerOptions(
        base_options=mp.tasks.BaseOptions(model_asset_path=str(landmark_model)), num_faces=1)
    with mp.tasks.vision.FaceLandmarker.create_from_options(options) as detector:
        found = detector.detect(mp.Image(
            image_format=mp.ImageFormat.SRGB,
            data=np.ascontiguousarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))))
    if not found.face_landmarks:
        return None
    scale = np.array([image.shape[1], image.shape[0]], np.float32)
    return np.array([(p.x, p.y) for p in found.face_landmarks[0]], np.float32) * scale
