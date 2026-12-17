"""Falling snow with depth: small flakes drift behind the person, larger ones
pass in front, and a few close to the lens are out of focus."""

from __future__ import annotations

import math
from functools import cache

import cv2
import numpy as np

from air import Air

# Per kind: how many at full amount, radius and fall speed (as shares of the
# picture height, speed per second), opacity, share that falls in front.
KINDS = {
    "far": (520, (0.0010, 0.0023), (0.050, 0.105), (0.45, 0.85), 0.0),
    "mid": (230, (0.0024, 0.0066), (0.10, 0.20), (0.6, 0.95), 0.28),
    "crystal": (26, (0.0095, 0.0200), (0.12, 0.21), (0.75, 1.0), 0.4),
    "near": (18, (0.018, 0.050), (0.26, 0.44), (0.22, 0.46), 1.0),
}
# Room above and beside the picture where flakes wait to drift in.
MARGIN = 0.08
# Seconds for the snowfall to set in or stop.
SETTLE = 1.6
# White flakes do not show on a white wall, so whatever is brighter than this
# behind the person is toned down to a cool winter light (B, G, R slopes).
KNEE = 135.0
SLOPES = (0.62, 0.48, 0.36)


@cache
def _crystals() -> tuple[tuple[np.ndarray, ...], ...]:
    """Three six-armed snow crystals as alpha pictures, each at three sizes."""
    size, scale = 96, 4
    center = size * scale / 2.0
    found = []
    # Each design: where along the arm the branches sit and how long they are.
    for branches, plate in ((((0.42, 0.26), (0.66, 0.20)), 0.16),
                            (((0.34, 0.20), (0.54, 0.27), (0.76, 0.15)), 0.10),
                            (((0.58, 0.32),), 0.26)):
        image = np.zeros((size * scale, size * scale), np.uint8)

        def line(start, end, thickness):
            points = [tuple(int(round(center + value * center * 0.92)) for value in point) for point in (start, end)]
            cv2.line(image, points[0], points[1], 255, max(1, round(thickness * scale)), cv2.LINE_AA)

        corners = []
        for arm in range(6):
            angle = arm * math.pi / 3.0
            along = np.array([math.cos(angle), math.sin(angle)])
            line((0.0, 0.0), along, 5.0)
            corners.append(center + along * plate * center)
            for at, length in branches:
                for side in (-1, 1):
                    turn = angle + side * math.pi / 3.0
                    tip = along * at + np.array([math.cos(turn), math.sin(turn)]) * length
                    line(along * at, tip, 4.0)
        cv2.fillPoly(image, [np.round(corners).astype(np.int32)], 255, cv2.LINE_AA)
        # A faint glow holds the thin arms together at small sizes.
        glow = cv2.GaussianBlur(image, (0, 0), 5.0 * scale)
        image = cv2.max(image, cv2.convertScaleAbs(glow, alpha=0.75))
        found.append(tuple(cv2.resize(image, (side, side), interpolation=cv2.INTER_AREA)
                           for side in (size, size // 2, size // 4)))
    return tuple(found)


@cache
def _blob() -> np.ndarray:
    """A flake too close to be in focus."""
    size = 96
    grid = (np.arange(size, dtype=np.float32) + 0.5) / size * 2.0 - 1.0
    radius = np.sqrt(grid[:, None] ** 2 + grid[None, :] ** 2)
    fade = np.clip(1.0 - radius, 0.0, 1.0)
    return np.round(255.0 * fade * fade * (3.0 - 2.0 * fade)).astype(np.uint8)


@cache
def _winter() -> np.ndarray:
    """How much light to take away at each brightness, as a lookup table."""
    value = np.arange(256, dtype=np.float32)
    toned = [np.where(value > KNEE, KNEE + (value - KNEE) * slope, value) for slope in SLOPES]
    share = 1.0 - np.stack(toned, axis=1) / np.maximum(value, 1.0)[:, None]
    return np.round(255.0 * share).astype(np.uint8).reshape(1, 256, 3)


class Snow:
    def __init__(self, width: int, height: int, seed: int | None = None):
        self.width = width
        self.height = height
        rng = np.random.default_rng(seed)
        self.span = width / height + 2.0 * MARGIN
        columns: dict[str, list[np.ndarray]] = {name: [] for name in
                                               ("radius", "speed", "opacity", "front", "rank")}
        self.slices: dict[str, slice] = {}
        total = 0
        for kind, (count, radius, speed, opacity, front) in KINDS.items():
            # Nearer flakes are both larger and faster.
            depth = rng.random(count)
            columns["radius"].append(radius[0] + (radius[1] - radius[0]) * depth)
            columns["speed"].append(speed[0] + (speed[1] - speed[0]) * depth)
            columns["opacity"].append(rng.uniform(*opacity, count))
            columns["front"].append(rng.random(count) < front)
            # Order in which flakes join as the amount rises.
            columns["rank"].append(np.arange(count, dtype=np.float64) / count)
            self.slices[kind] = slice(total, total + count)
            total += count
        self.radius, self.speed, self.opacity, self.front, self.rank = \
            (np.concatenate(columns[name]) for name in ("radius", "speed", "opacity", "front", "rank"))
        self.share = np.concatenate([np.full(spec[0], 1.0 / spec[0]) for spec in KINDS.values()])
        self.x = rng.random(total) * self.span
        self.y = rng.random(total) * (1.0 + 2.0 * MARGIN)
        self.phase = rng.random(total) * 2.0 * np.pi
        self.sway = rng.uniform(0.5, 1.3, total)
        self.spin = rng.uniform(-0.9, 0.9, total)
        self.tumble = rng.uniform(0.6, 1.7, total)
        self.level = 0.0
        self.time = 0.0
        self.drift = 0.0
        self.air = Air(width / height, MARGIN)
        # How fast each flake is being blown about; large ones take longer.
        self.blown = np.zeros((total, 2), np.float32)
        self.lightness = (4.0 + 8.0 * np.exp(-self.radius / 0.008))[:, None].astype(np.float32)

    @property
    def busy(self) -> bool:
        return self.level > 0.002

    def update(self, amount: float, wind: float, dt: float, push: np.ndarray | None = None) -> None:
        """Advance by `dt` seconds. `amount` is 0..1, `wind` -1 (left) .. 1 (right),
        `push` how people move (see `air.Motion`), if that should stir the flakes."""
        step = dt / SETTLE
        self.level += max(-step, min(step, amount - self.level))
        self.time += dt
        t = self.time
        # Gusts: slow waves that never line up the same way twice.
        gust = 0.55 * math.sin(t * 0.31) + 0.3 * math.sin(t * 0.73 + 1.3) + 0.15 * math.sin(t * 1.61 + 4.0)
        target = wind * 1.5 + gust * (0.14 + 0.5 * abs(wind))
        self.drift += (target - self.drift) * min(1.0, dt * 1.5)
        sway = np.cos(self.phase + t * self.sway * 1.9) * 0.28
        self.x = (self.x + (self.drift + sway) * self.speed * dt) % self.span
        self.y += self.speed * (1.0 + 0.12 * np.sin(self.phase * 3.0 + t * self.sway)) * dt
        self.air.update(push, dt)
        if self.air.busy or self.blown.any():
            self.blown += (self.air.at(self.x, self.y) - self.blown) * np.minimum(1.0, dt * self.lightness)
            if not self.air.busy and float(np.abs(self.blown).max()) < 0.004:
                self.blown[:] = 0.0
            self.x = (self.x + self.blown[:, 0] * dt) % self.span
            self.y = np.maximum(self.y + self.blown[:, 1] * dt, 0.0)
        landed = self.y > 1.0 + 2.0 * MARGIN
        if landed.any():
            self.y[landed] -= 1.0 + 2.0 * MARGIN
            # A new place each time, so no pattern repeats.
            self.x[landed] = (self.x[landed] + self.phase[landed] * 1.7) % self.span

    def draw(self, frame: np.ndarray, front: bool, person: np.ndarray | None = None,
             only_behind: bool = False) -> np.ndarray:
        """Draw the flakes in front of the person, or those behind (`person` is
        the 0..1 outline, at any size; without it nobody is spared). With
        `only_behind` the front ones fall behind too, except those close to the
        lens, which are left out: out of focus behind somebody looks wrong.

        Only pixels under a flake are touched, so the cost hardly depends on
        the picture size; toning down a bright wall is the exception."""
        if not self.busy or (front and only_behind):
            return frame
        if front:
            person = None
        elif person is not None:
            if person.shape != frame.shape[:2]:
                person = cv2.resize(person, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
            frame = self._winter_light(frame, person)
        frame = np.ascontiguousarray(frame)
        weight = np.clip((self.level - self.rank) / self.share, 0.0, 1.0) * self.opacity
        shown = weight > 0.01
        if only_behind:
            shown[self.slices["near"]] = False
        else:
            shown &= self.front == front
        x = (self.x - MARGIN) * self.height
        y = (self.y - MARGIN) * self.height
        radius = self.radius * self.height

        def of(kind: str) -> np.ndarray:
            return np.flatnonzero(shown[self.slices[kind]]) + self.slices[kind].start

        for kind in ("far", "mid"):
            index = of(kind)
            self._dots(frame, x[index], y[index], radius[index], weight[index], person)
        for index in of("crystal"):
            turn = self.phase[index] + self.time * self.spin[index]
            # Seen more or less from the side while it tumbles.
            face = math.cos(self.phase[index] * 2.0 + self.time * self.tumble[index])
            self._stamp(frame, _crystals()[index % 3], x[index], y[index], radius[index], turn,
                        0.62 + 0.38 * abs(face), weight[index], person)
        for index in of("near"):
            self._stamp(frame, (_blob(),), x[index], y[index], radius[index], 0.0, 1.0, weight[index], person)
        return frame

    def _winter_light(self, frame: np.ndarray, person: np.ndarray) -> np.ndarray:
        """Tone down whatever is bright behind the person."""
        small = (self.width // 6, self.height // 6)
        light = cv2.cvtColor(cv2.resize(frame, small, interpolation=cv2.INTER_NEAREST), cv2.COLOR_BGR2GRAY)
        light = cv2.GaussianBlur(light, (0, 0), max(0.8, small[1] * 0.012))
        dim = cv2.LUT(cv2.cvtColor(light, cv2.COLOR_GRAY2BGR), _winter())
        strength = 255.0 * min(1.0, self.level * 4.0)
        behind = cv2.resize(person, small, interpolation=cv2.INTER_LINEAR)
        behind = cv2.subtract(round(strength), cv2.convertScaleAbs(behind, alpha=strength))
        dim = cv2.multiply(dim, cv2.cvtColor(behind, cv2.COLOR_GRAY2BGR), scale=1.0 / 255.0)
        if dim.max() < 3:
            return frame
        keep = cv2.resize(cv2.bitwise_not(dim), (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        return cv2.multiply(frame, keep, scale=1.0 / 255.0)

    def _dots(self, frame, x, y, radius, weight, person) -> None:
        """Round soft flakes, placed between pixels so that slow ones glide."""
        # Similar sizes together, so small flakes do not pay for large ones.
        order = np.argsort(radius)
        for index in np.array_split(order, 5):
            if len(index) == 0:
                continue
            size = np.maximum(radius[index], 0.8).astype(np.float32)
            reach = int(math.ceil(float(size[-1]) * 1.5))
            offsets = np.arange(-reach, reach + 1, dtype=np.int32)
            columns = np.floor(x[index]).astype(np.int32)[:, None] + offsets
            rows = np.floor(y[index]).astype(np.int32)[:, None] + offsets
            across = (columns + 0.5 - x[index][:, None]).astype(np.float32) / size[:, None]
            down = (rows + 0.5 - y[index][:, None]).astype(np.float32) / size[:, None]
            # Whatever lies outside the picture is as good as far away.
            across[(columns < 0) | (columns >= self.width)] = 9.0
            down[(rows < 0) | (rows >= self.height)] = 9.0
            distance = (down * down)[:, :, None] + (across * across)[:, None, :]
            near = np.flatnonzero(distance < 2.2)
            at = ((rows * self.width)[:, :, None] + columns[:, None, :]).reshape(-1)[near]
            distance = distance.reshape(-1)[near]
            value = np.exp(-distance * (0.55 + 0.45 * distance))
            value *= np.repeat(weight[index].astype(np.float32), len(offsets) ** 2)[near]
            if person is not None:
                value *= 1.0 - person.reshape(-1)[at]
            pixels = frame.reshape(-1, 3)
            below = pixels[at].astype(np.float32)
            pixels[at] = (below + (255.0 - below) * value[:, None]).astype(np.uint8)

    def _stamp(self, frame, levels, x, y, radius, angle, squash, weight, person) -> None:
        reach = int(math.ceil(radius)) + 1
        x0, y0 = max(0, int(x) - reach), max(0, int(y) - reach)
        x1, y1 = min(self.width, int(x) + reach + 2), min(self.height, int(y) + reach + 2)
        if x1 <= x0 or y1 <= y0:
            return
        image = levels[0]
        for smaller in levels[1:]:
            if smaller.shape[0] >= radius * 2.0:
                image = smaller
        scale = radius * 2.0 / image.shape[0]
        half = image.shape[0] / 2.0
        cos, sin = math.cos(angle) * scale, math.sin(angle) * scale
        # Turn the crystal, then squash the result from top to bottom.
        matrix = np.array([[cos, -sin, x - x0 - (cos - sin) * half],
                           [sin * squash, cos * squash, y - y0 - (sin + cos) * half * squash]])
        alpha = cv2.warpAffine(image, matrix, (x1 - x0, y1 - y0), flags=cv2.INTER_LINEAR).astype(np.float32)
        alpha *= float(weight) / 255.0
        if person is not None:
            alpha *= 1.0 - person[y0:y1, x0:x1]
        roi = frame[y0:y1, x0:x1]
        # Towards white, like every other flake.
        cv2.blendLinear(roi, np.full_like(roi, 255), 1.0 - alpha, alpha, dst=roi)
