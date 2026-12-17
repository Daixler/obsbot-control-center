"""Air that people in the picture stir up, for things light enough to follow it.

`Motion` measures how the person moves from one camera frame to the next;
`Air` is a coarse flow simulation those movements push around, so a wave of
the hand leaves a draught and little whirls that die down afterwards.
Speeds are in picture heights per second.
"""

from __future__ import annotations

import math

import cv2
import numpy as np

# Size at which movement is measured, and rows of the simulated air.
MOTION_ROWS = 90
AIR_ROWS = 48
# Slower movement than this is camera noise or somebody merely breathing.
STILL = 0.07
BRISK = 0.30
# Seconds until a draught has mostly died down.
LINGER = 0.9
FASTEST = 3.0


class Motion:
    """How fast the person moves at each place of the picture."""

    def __init__(self):
        self.flow = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_ULTRAFAST)
        self.reset()

    def reset(self) -> None:
        self.before: np.ndarray | None = None
        self.outline: np.ndarray | None = None
        self.time_ms = 0

    def measure(self, frame: np.ndarray, person: np.ndarray | None, time_ms: int) -> np.ndarray | None:
        """Velocities (x, y) since the last frame, zero where nobody moves."""
        size = (round(MOTION_ROWS * frame.shape[1] / frame.shape[0]), MOTION_ROWS)
        gray = cv2.cvtColor(cv2.resize(frame, size, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        outline = None if person is None else cv2.resize(person, size, interpolation=cv2.INTER_LINEAR)
        before, was, seconds = self.before, self.outline, (time_ms - self.time_ms) / 1000.0
        self.before, self.outline, self.time_ms = gray, outline, time_ms
        if before is None or before.shape != gray.shape or not 0.0 < seconds < 0.3:
            return None
        speed = self.flow.calc(before, gray, None) / (MOTION_ROWS * seconds)
        if outline is not None:
            # Where the person is or just was. The rest is the room: when that
            # moves, the camera is turning, which stirs no air.
            body = outline if was is None else cv2.max(outline, was)
            room = speed[body < 0.1]
            if len(room) > gray.size * 0.05:
                speed -= np.median(room, axis=0)
            speed *= cv2.dilate(body, np.ones((5, 5), np.uint8))[..., None]
        length = cv2.magnitude(speed[..., 0], speed[..., 1])
        speed *= np.clip((length - STILL) / (BRISK - STILL), 0.0, 1.0)[..., None]
        return speed


class Air:
    """The air over the picture and a margin around it."""

    def __init__(self, aspect: float, margin: float):
        self.margin = margin
        self.cell = (1.0 + 2.0 * margin) / AIR_ROWS
        self.shape = (AIR_ROWS, round((aspect + 2.0 * margin) / self.cell))
        self.edge = round(margin / self.cell)
        self.speed = np.zeros((*self.shape, 2), np.float32)
        self.busy = False
        rows, columns = np.indices(self.shape, dtype=np.float32)
        self.rows, self.columns = rows, columns
        self.ky = np.fft.fftfreq(self.shape[0])[:, None]
        self.kx = np.fft.rfftfreq(self.shape[1])[None, :]
        self.k2 = self.kx ** 2 + self.ky ** 2
        self.k2[0, 0] = 1.0

    def update(self, push: np.ndarray | None, dt: float) -> None:
        """Advance by `dt` seconds, stirred by the velocities in `push`."""
        if push is not None and push.any():
            inner = (self.shape[1] - 2 * self.edge, self.shape[0] - 2 * self.edge)
            push = cv2.copyMakeBorder(cv2.resize(push, inner, interpolation=cv2.INTER_AREA),
                                      self.edge, self.edge, self.edge, self.edge, cv2.BORDER_CONSTANT, value=(0, 0))
            # A moving body takes the air next to it along.
            push = cv2.GaussianBlur(push, (0, 0), 1.6)
            grip = np.clip(cv2.magnitude(push[..., 0], push[..., 1]) / 0.25, 0.0, 1.0)
            self.speed += (push * 1.8 - self.speed) * (grip * (1.0 - math.exp(-dt * 18.0)))[..., None]
            self.busy = True
        elif not self.busy:
            return
        # The air carries its own movement along ...
        reach = dt / self.cell
        self.speed = cv2.remap(self.speed, self.columns - self.speed[..., 0] * reach,
                               self.rows - self.speed[..., 1] * reach, cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0))
        # ... and mostly flows around instead of piling up, which makes whirls.
        x, y = np.fft.rfft2(self.speed[..., 0]), np.fft.rfft2(self.speed[..., 1])
        piled = 0.6 * (self.kx * x + self.ky * y) / self.k2
        self.speed[..., 0] = np.fft.irfft2(x - piled * self.kx, self.shape)
        self.speed[..., 1] = np.fft.irfft2(y - piled * self.ky, self.shape)
        self.speed *= math.exp(-dt / LINGER)
        np.clip(self.speed, -FASTEST, FASTEST, out=self.speed)
        if float(np.abs(self.speed).max()) < 0.004:
            self.speed[:] = 0.0
            self.busy = False

    def at(self, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Velocities at places measured in picture heights from the margin's corner."""
        found = cv2.remap(self.speed, (x / self.cell - 0.5).astype(np.float32).reshape(-1, 1),
                          (y / self.cell - 0.5).astype(np.float32).reshape(-1, 1), cv2.INTER_LINEAR,
                          borderMode=cv2.BORDER_REPLICATE)
        return found.reshape(-1, 2)
