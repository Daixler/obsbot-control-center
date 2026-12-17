#!/usr/bin/env python3
"""Low-latency OBSBOT effects processor for a virtual camera."""

from __future__ import annotations

import argparse
import os
import struct
import subprocess
import queue
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import cv2

# MediaPipe imports `sounddevice` for its audio tasks, which opens an audio
# connection this worker never uses and closes it at exit. When the sound
# server had restarted in between, that close aborted the whole process.
sys.modules.setdefault("sounddevice", None)
import mediapipe as mp  # noqa: E402
import numpy as np

import beauty
import masks
import overlay
import stickers
from air import Motion
from enhance import AutoEnhance
from framing import AutoFrame, Keystone
from landmarks import Face, LandmarkSmoother
from matte import Matte
from lighting import Lights
from looks import Grader
from privacy import Anonymiser
from snow import Snow
from gestures import GESTURE_TRIGGERS, Gestures, Hand
from triggers import Triggers
from warp import WarpField, distort, reshape_face
from gaze import EyeContact
from faceswap import FaceSwap
from portrait import Portrait


@dataclass
class Settings:
    background: str = "off"
    background_path: str = ""
    blur: float = 0.55
    look: str = "none"
    look_strength: float = 1.0
    lut: str = ""
    lut_strength: float = 1.0
    grain: float = 0.0
    vignette: float = 0.0
    glow: float = 0.0
    smoothing: float = 0.0
    slimming: float = 0.0
    skin_tone: float = 0.0
    eye_color: str = "natural"
    eye_brighten: float = 0.0
    eye_size: float = 0.0
    nose_slim: float = 0.0
    chin_slim: float = 0.0
    eye_contact: float = 0.0
    face_swap: bool = False
    face_swap_source: str = ""
    portrait: bool = False
    portrait_source: str = ""
    portrait_body: bool = False
    lip_color: str = "none"
    lip_strength: float = 0.6
    blush: float = 0.0
    teeth: float = 0.0
    stickers: tuple[str, ...] = ()
    snow: bool = False
    snow_amount: float = 0.5
    snow_wind: float = 0.2
    # Movements in front of the camera blow the flakes about.
    snow_react: bool = False
    # No flakes in front of the person.
    snow_behind: bool = False
    distortion: str = "none"
    distortion_strength: float = 0.6
    mask: str = "none"
    mask_strength: float = 1.0
    triggers: tuple[str, ...] = ()
    anonymise: str = "off"
    anonymise_style: str = "pixel"
    anonymise_amount: float = 0.5
    storm_sensitivity: float = 0.5
    question_color: str = "blue"
    star_color: str = "gold"
    light_key: float = 0.0
    light_x: float = -0.5
    light_y: float = 0.5
    light_warmth: float = 0.0
    light_fill: float = 0.0
    light_rim: float = 0.0
    light_rim_color: str = "white"
    light_dim: float = 0.0
    auto_enhance: float = 0.0
    autoframe: float = 0.0
    autoframe_on: bool = False
    faces: int = 1
    badge: bool = False
    badge_name: str = ""
    badge_title: str = ""
    badge_company: str = ""
    # "always", or "intro": only for a while after each change of `badge_cue`.
    badge_when: str = "always"
    badge_seconds: float = 15.0
    badge_cue: str = ""
    badge_font: str = ""
    badge_bold: bool = True
    badge_caps: bool = False
    badge_size: float = 0.35
    badge_position: str = "bottom-left"
    badge_style: str = "bar"
    badge_layout: str = "stacked"
    badge_accent: str = "116,105,255"
    badge_opacity: float = 0.8
    badge_margin: float = 0.35
    logo: str = ""
    # Session settings: not part of a profile.
    mirror: bool = False
    flip: bool = False
    keystone: str = ""
    hold: str = "off"
    hold_text: str = ""
    # Changes when the eye contact calibration is asked for.
    eye_contact_calibrate: str = ""
    # Changes when the animated photo should take a new resting pose.
    portrait_rest: str = ""
    # False while the control center's window is closed.
    preview: bool = True


_UNIT_FIELDS = ("look_strength", "grain", "vignette", "glow", "smoothing", "slimming", "eye_brighten",
                "eye_size", "nose_slim", "chin_slim", "eye_contact", "lip_strength", "blush", "teeth", "distortion_strength",
                "mask_strength", "blur", "lut_strength", "anonymise_amount", "storm_sensitivity", "auto_enhance", "autoframe", "badge_size", "badge_opacity",
                "badge_margin", "snow_amount", "light_key", "light_fill", "light_rim", "light_dim")
_SIGNED_FIELDS = ("skin_tone", "snow_wind", "light_x", "light_y", "light_warmth")
_NAME_FIELDS = ("background", "background_path", "look", "eye_color", "lip_color", "distortion", "mask",
                "light_rim_color", "question_color", "star_color", "lut", "anonymise", "anonymise_style", "badge_name", "badge_title",
                "badge_company", "badge_when", "badge_cue",
                "badge_font", "badge_position", "badge_style", "badge_layout", "badge_accent",
                "logo", "keystone", "hold", "hold_text", "eye_contact_calibrate", "face_swap_source",
                "portrait_source", "portrait_rest")
_FLAG_FIELDS = ("autoframe_on", "badge", "snow", "snow_react", "snow_behind", "mirror", "flip",
                "badge_caps", "face_swap", "portrait", "portrait_body")
_LIST_FIELDS = ("stickers", "triggers")


MAX_FACES = 4


def parse_settings(text: str) -> Settings:
    """Parse `key=value` lines; unknown keys and bad values fall back to defaults."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    settings = Settings()
    for name in _UNIT_FIELDS:
        setattr(settings, name, clamp_float(values.get(name), getattr(settings, name)))
    for name in _SIGNED_FIELDS:
        setattr(settings, name, clamp_float(values.get(name), getattr(settings, name), -1.0, 1.0))
    for name in _NAME_FIELDS:
        setattr(settings, name, values.get(name, getattr(settings, name)))
    for name in _FLAG_FIELDS:
        setattr(settings, name, values.get(name, "").lower() in ("1", "true", "yes", "on"))
    settings.badge_bold = values.get("badge_bold", "true").lower() not in ("0", "false", "no", "off")
    settings.preview = values.get("preview", "true").lower() not in ("0", "false", "no", "off")
    settings.badge_seconds = clamp_float(values.get("badge_seconds"), settings.badge_seconds, 1.0, 600.0)
    try:
        settings.faces = max(1, min(MAX_FACES, int(values.get("faces", "1"))))
    except ValueError:
        settings.faces = 1
    for name in _LIST_FIELDS:
        setattr(settings, name, tuple(item.strip() for item in values.get(name, "").split(",") if item.strip()))
    return settings


def badge_design(settings: Settings) -> overlay.BadgeDesign:
    try:
        accent = tuple(max(0, min(255, int(part))) for part in settings.badge_accent.split(","))
    except ValueError:
        accent = ()
    return overlay.BadgeDesign(
        font=settings.badge_font, bold=settings.badge_bold, caps=settings.badge_caps,
        size=settings.badge_size, position=settings.badge_position, style=settings.badge_style,
        layout=settings.badge_layout, accent=accent if len(accent) == 3 else overlay.ACCENT,
        opacity=settings.badge_opacity, margin=settings.badge_margin)


class ConfigFile:
    def __init__(self, path: Path):
        self.path = path
        self.mtime_ns = -1
        self.settings = Settings()

    def refresh(self) -> Settings:
        try:
            stat = self.path.stat()
            if stat.st_mtime_ns == self.mtime_ns:
                return self.settings
            # "utf-8-sig": Windows editors like to put a byte order mark first.
            self.settings = parse_settings(self.path.read_text(encoding="utf-8-sig"))
            self.mtime_ns = stat.st_mtime_ns
        except (OSError, ValueError):
            pass
        return self.settings


def clamp_float(value: str | None, default: float, low: float = 0.0, high: float = 1.0) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default


class VisionModels:
    def __init__(self, model_dir: Path):
        self.model_dir = model_dir
        base = mp.tasks.BaseOptions
        vision = mp.tasks.vision
        self.segmenter = vision.ImageSegmenter.create_from_options(
            vision.ImageSegmenterOptions(
                base_options=base(model_asset_path=str(model_dir / "selfie_segmenter.tflite")),
                running_mode=vision.RunningMode.VIDEO,
                output_confidence_masks=True,
                output_category_mask=False,
            )
        )
        self.faces = 0
        self.landmarker = None
        self.set_faces(1)
        self.hands = None
        self.hands_missing = False

    def hand_tracker(self):
        """The hand tracker, created on first use; None if its model is missing."""
        if self.hands is None and not self.hands_missing:
            model = self.model_dir / "hand_landmarker.task"
            if not model.is_file():
                self.hands_missing = True
                print(f"Hand gestures are off: {model} is missing. Run the installer again.", file=sys.stderr)
                return None
            vision = mp.tasks.vision
            self.hands = vision.HandLandmarker.create_from_options(
                vision.HandLandmarkerOptions(
                    base_options=mp.tasks.BaseOptions(model_asset_path=str(model)),
                    running_mode=vision.RunningMode.VIDEO,
                    num_hands=2,
                    # Clapping hands are blurred and seen edge-on, so be lenient.
                    min_hand_detection_confidence=0.3,
                    min_hand_presence_confidence=0.3,
                    min_tracking_confidence=0.3,
                )
            )
        return self.hands

    def set_faces(self, count: int) -> None:
        """Track up to `count` faces. Looking for more faces costs time, so
        the tracker is rebuilt only when the number actually changes."""
        if count == self.faces:
            return
        if self.landmarker is not None:
            self.landmarker.close()
        vision = mp.tasks.vision
        self.landmarker = vision.FaceLandmarker.create_from_options(
            vision.FaceLandmarkerOptions(
                base_options=mp.tasks.BaseOptions(model_asset_path=str(self.model_dir / "face_landmarker.task")),
                running_mode=vision.RunningMode.VIDEO,
                num_faces=count,
                output_face_blendshapes=True,
                min_face_detection_confidence=0.45,
                min_face_presence_confidence=0.45,
                min_tracking_confidence=0.45,
            )
        )
        self.faces = count

    def close(self) -> None:
        self.segmenter.close()
        self.landmarker.close()
        if self.hands is not None:
            self.hands.close()


class GStreamerSink:
    """Publishes to a V4L2 loopback device (Linux)."""

    def __init__(self, device: str, width: int, height: int, fps: int):
        command = [
            "gst-launch-1.0",
            "-q",
            "fdsrc",
            "fd=0",
            "do-timestamp=true",
            "!",
            "rawvideoparse",
            "format=bgr",
            f"width={width}",
            f"height={height}",
            f"framerate={fps}/1",
            "!",
            "queue",
            "leaky=downstream",
            "max-size-buffers=1",
            "!",
            "videoconvert",
            "!",
            "video/x-raw,format=YUY2",
            "!",
            "v4l2sink",
            f"device={device}",
            "sync=false",
        ]
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
        )

    def send(self, frame: np.ndarray) -> None:
        if self.process.poll() is not None:
            raise RuntimeError(f"GStreamer virtual-camera sink exited ({self.process.returncode})")
        if self.process.stdin is None:
            raise RuntimeError("GStreamer virtual-camera sink has no input pipe")
        self.process.stdin.write(np.ascontiguousarray(frame).tobytes())

    def close(self) -> None:
        if self.process.stdin is not None:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
        try:
            self.process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=2.0)


def open_sink(output: str, width: int, height: int, fps: int):
    """The virtual camera to publish to: `send(frame)` and `close()`."""
    if sys.platform == "win32":
        # There is one virtual camera on Windows, so `output` only switches it on.
        from wincam import WindowsCameraSink

        return WindowsCameraSink(width, height, fps)
    return GStreamerSink(output, width, height, fps)


class TrackedFace:
    """Smoothing state for one face, kept across frames."""

    def __init__(self):
        self.smoother = LandmarkSmoother()
        self.depth: np.ndarray | None = None
        self.center = np.zeros(2, np.float32)
        self.seen = False


class Wants:
    """Which kinds of work the settings ask for."""

    def __init__(self, settings: Settings):
        retouch = (settings.smoothing > 0.01 or abs(settings.skin_tone) > 0.01
                   or settings.eye_color != "natural" or settings.eye_brighten > 0.01
                   or (settings.lip_color != "none" and settings.lip_strength > 0.01)
                   or settings.blush > 0.01 or settings.teeth > 0.01)
        self.reshape = (settings.slimming > 0.01 or settings.nose_slim > 0.01 or settings.eye_size > 0.01
                        or settings.chin_slim > 0.01)
        self.eye_contact = settings.eye_contact > 0.01
        self.distortion = settings.distortion != "none" and settings.distortion_strength > 0.01
        self.paint = settings.mask != "none" and settings.mask_strength > 0.01
        self.lit = (settings.light_key > 0.01 or settings.light_fill > 0.01
                    or settings.light_rim > 0.01 or settings.light_dim > 0.01)
        # Lights use the person mask so they fall on you, not on the wall
        # behind; snow uses it to fall behind you as well as in front.
        self.mask = settings.background != "off" or self.lit or settings.snow
        self.hidden = settings.anonymise in ("eyes", "face")
        self.face = bool(retouch or self.reshape or self.eye_contact or settings.face_swap or settings.portrait
                         or self.distortion or self.paint or settings.stickers or settings.triggers
                         or self.hidden or settings.autoframe_on or settings.auto_enhance > 0.01
                         or settings.light_key > 0.01 or settings.light_fill > 0.01)
        # Hand gestures are only looked for while one of their effects is on.
        self.hands = any(name in settings.triggers for name in GESTURE_TRIGGERS)


class Sensed:
    """What the models found in one frame."""

    def __init__(self):
        self.faces: list[Face] = []
        # The outline of the person, if one was asked for.
        self.mask: np.ndarray | None = None
        # `None` unless hands were looked for and the tracker is available.
        self.hands: list[Hand] | None = None
        # How people moved since the last frame, while something reacts to it.
        self.motion: np.ndarray | None = None


class Effects:
    def __init__(self, width: int, height: int, models: VisionModels, eye_calibration: Path | None = None,
                 neural_dir: Path | None = None):
        self.width = width
        self.height = height
        self.models = models
        self.eye_contact = EyeContact(eye_calibration)
        self.face_swap = FaceSwap(neural_dir, models.model_dir / "face_landmarker.task")
        self.portrait = Portrait(neural_dir, models.model_dir / "face_landmarker.task", width, height)
        self.matte = Matte(width, height)
        self.background_path = ""
        self.background_image: np.ndarray | None = None
        self.field = WarpField(width, height)
        self.grader = Grader(width, height)
        self.triggers = Triggers(width, height)
        self.gestures = Gestures()
        self.tracks: list[TrackedFace] = []
        self.lights = Lights(width, height)
        self.anonymiser = Anonymiser()
        self.snow = Snow(width, height)
        self.motion = Motion()
        self.badge = overlay.BadgeTimer()
        self.enhance = AutoEnhance()
        self.keystone = Keystone(width, height)
        self.autoframe = AutoFrame(width, height)
        self.last_time_s: float | None = None
        self.last_output: np.ndarray | None = None
        self.held: tuple[str, str, np.ndarray] | None = None
        # None while no enabled effect needs a face.
        self.face_found: bool | None = None
        # Where the largest face was last frame (x0, y0, x1, y1), if known.
        self.face_box: tuple[float, float, float, float] | None = None

    def detect_faces(self, mp_image, timestamp_ms: int, limit: int) -> list[Face]:
        """The faces in view, largest first, each smoothed against its own history."""
        self.models.set_faces(limit)
        result = self.models.landmarker.detect_for_video(mp_image, timestamp_ms)
        scale = np.array([self.width, self.height], np.float32)
        found = []
        for index, landmarks in enumerate(result.face_landmarks[:limit]):
            points = np.array([(p.x, p.y) for p in landmarks], np.float32) * scale
            depth = np.array([p.z * self.width for p in landmarks], np.float32)
            shapes = {}
            if index < len(result.face_blendshapes):
                shapes = {category.category_name: category.score for category in result.face_blendshapes[index]}
            found.append((points, depth, shapes))

        # The tracker may list faces in a different order each frame, so pair
        # each one with the nearest face from the previous frame.
        free = list(self.tracks)
        tracks: list[TrackedFace] = []
        faces: list[Face] = []
        for points, depth, shapes in found:
            center = points.mean(axis=0)
            reach = float(np.linalg.norm(points[454] - points[234]))
            near = [track for track in free if np.linalg.norm(track.center - center) < reach]
            track = min(near, key=lambda item: float(np.linalg.norm(item.center - center))) if near else TrackedFace()
            if track in free:
                free.remove(track)
            if track.depth is not None and track.depth.shape == depth.shape:
                depth = track.depth + (depth - track.depth) * 0.4
            track.depth = depth
            track.center = center
            tracks.append(track)
            faces.append(Face(track.smoother.update(points), shapes, depth))
        self.tracks = tracks
        faces.sort(key=lambda face: face.size, reverse=True)
        return faces

    def process(self, frame: np.ndarray, settings: Settings, timestamp_ms: int) -> np.ndarray:
        """One camera frame in, one finished frame out."""
        return self.render(*self.sense(frame, settings, timestamp_ms), settings, timestamp_ms)

    def sense(self, frame: np.ndarray, settings: Settings, timestamp_ms: int) -> tuple[np.ndarray, Sensed | None]:
        """First half of a frame: orient it and run the models on it.

        The worker runs this for the next frame while `render` still draws
        the previous one, so the two must not touch the same state.
        """
        if settings.hold in ("freeze", "card"):
            self.face_found = None
            return frame, None
        if settings.mirror or settings.flip:
            frame = cv2.flip(frame, -1 if settings.mirror and settings.flip else (1 if settings.mirror else 0))
        if settings.keystone:
            frame = self.keystone.apply(frame, settings.keystone)
        if settings.auto_enhance > 0.01:
            frame = self.enhance.apply(frame, settings.auto_enhance, self.face_box)
        else:
            self.enhance.reset()

        wants = Wants(settings)
        sensed = Sensed()
        if wants.face or wants.mask or wants.hands:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(rgb))
        if wants.face:
            sensed.faces = self.detect_faces(mp_image, timestamp_ms, settings.faces)
            self.face_found = bool(sensed.faces)
        else:
            self.face_found = None
            self.tracks = []
        if sensed.faces:
            low, high = sensed.faces[0].pts.min(axis=0), sensed.faces[0].pts.max(axis=0)
            self.face_box = (float(low[0]), float(low[1]), float(high[0]), float(high[1]))
        else:
            self.face_box = None
        if wants.hands:
            tracker = self.models.hand_tracker()
            if tracker is not None:
                scale = np.array([self.width, self.height], np.float32)
                seen = tracker.detect_for_video(mp_image, timestamp_ms)
                sensed.hands = [Hand(np.array([(p.x, p.y) for p in hand], np.float32) * scale)
                                for hand in seen.hand_landmarks]
        if wants.mask:
            segment = self.models.segmenter.segment_for_video(mp_image, timestamp_ms)
            if segment.confidence_masks:
                sensed.mask = self.matte.refine(segment.confidence_masks[0].numpy_view(), frame)
        else:
            self.matte.reset()
        if settings.snow and settings.snow_react:
            sensed.motion = self.motion.measure(frame, sensed.mask, timestamp_ms)
        else:
            self.motion.reset()
        return frame, sensed

    def render(self, frame: np.ndarray, sensed: Sensed | None, settings: Settings, timestamp_ms: int) -> np.ndarray:
        """Second half of a frame: draw the effects with what `sense` found."""
        if sensed is None:
            return self._hold(frame, settings)
        self.held = None
        frame = self.apply(frame, sensed, settings, timestamp_ms)
        self.last_output = frame
        return frame

    def _hold(self, frame: np.ndarray, settings: Settings) -> np.ndarray:
        """Stand-in picture while the user is away; nothing live is shown."""
        key = (settings.hold, settings.hold_text)
        if self.held is None or self.held[:2] != key:
            still = self.last_output if self.last_output is not None else np.zeros_like(frame)
            if settings.hold == "card":
                still = overlay.hold_card(still, settings.hold_text)
            self.held = (*key, still.copy())
            # Start fresh when the picture comes back.
            self.last_time_s = None
            self.triggers.clear()
        return self.held[2]

    def apply(self, frame: np.ndarray, sensed: Sensed, settings: Settings, timestamp_ms: int) -> np.ndarray:
        time_s = timestamp_ms / 1000.0
        dt = 0.0 if self.last_time_s is None else min(0.25, time_s - self.last_time_s)
        self.last_time_s = time_s
        wants = Wants(settings)
        reshape, eye_contact, distortion, paint = wants.reshape, wants.eye_contact, wants.distortion, wants.paint
        lit, hidden = wants.lit, wants.hidden
        self.eye_contact.calibrate_on_change(settings.eye_contact_calibrate)
        faces = sensed.faces

        # 0. A swapped face comes first, so everything else applies to it. Only
        # the largest face: each one costs a full run of the model.
        self.face_swap.apply(frame, faces[0] if faces else None, settings.face_swap, settings.face_swap_source)

        # An animated photo replaces the camera picture altogether. Nothing that
        # follows the live face or body fits it, so those steps are skipped.
        stand_in = self.portrait.apply(frame, faces[0] if faces else None, settings.portrait,
                                       settings.portrait_source, settings.portrait_rest,
                                       settings.portrait_body)
        if stand_in is not None:
            frame = stand_in
            faces = []
            sensed.mask = None
            lit = hidden = False

        # 1. Paint on the untouched faces so makeup follows any later reshaping.
        for face in faces:
            if settings.smoothing > 0.01 or abs(settings.skin_tone) > 0.01:
                beauty.skin(frame, face, settings.smoothing, settings.skin_tone)
            if settings.teeth > 0.01:
                beauty.whiten_teeth(frame, face, settings.teeth)
            if settings.lip_color != "none" and settings.lip_strength > 0.01:
                beauty.tint_lips(frame, face, settings.lip_color, settings.lip_strength)
            if settings.blush > 0.01:
                beauty.blush(frame, face, settings.blush)
            if settings.eye_brighten > 0.01:
                beauty.brighten_eyes(frame, face, settings.eye_brighten)
            if settings.eye_color != "natural":
                beauty.recolor_eyes(frame, face, settings.eye_color)
            if paint:
                masks.apply(frame, face, settings.mask, settings.mask_strength)

        # 2. Reshape: beauty tweaks and funny distortions share one resample.
        self.field.reset()
        if not (faces and eye_contact):
            self.eye_contact.reset()
        if faces and (reshape or distortion or eye_contact):
            if eye_contact:
                # Only the largest face: one calibration cannot fit several people.
                self.eye_contact.apply(self.field, faces[0], settings.eye_contact, dt)
            for face in faces:
                reshape_face(self.field, face, settings.slimming, settings.nose_slim, settings.eye_size,
                             settings.chin_slim)
                if distortion:
                    distort(self.field, face, settings.distortion, settings.distortion_strength)
            frame = self.field.apply(frame)
            faces = [face.moved(self.field.move_points(face.pts)) for face in faces]
        # Expression triggers and the key light follow the largest face.
        lead = faces[0] if faces else None

        # Hand gestures, only looked for while one of their effects is on.
        gestures = None
        if sensed.hands is not None:
            self.gestures.update(sensed.hands, dt)
            gestures = self.gestures
        elif not wants.hands:
            self.gestures.reset()

        # 3. Background and lights, using a person mask that went through the same reshape.
        person = None
        if sensed.mask is not None:
            person = sensed.mask
            # The lights alone are content with the small mask.
            if settings.background != "off" or self.field.box is not None:
                person = cv2.resize(person, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
                person = self.field.apply(person, cv2.BORDER_REPLICATE)
        if person is not None and settings.background != "off":
            frame = self.composite_background(frame, person, settings)
        if lit:
            frame = self.lights.apply(frame, lead, person, settings.light_key, settings.light_x,
                                      settings.light_y, settings.light_warmth, settings.light_fill,
                                      settings.light_rim, settings.light_rim_color, settings.light_dim)

        # The far snow falls behind you and whatever you wear on your head.
        if settings.snow or self.snow.busy:
            self.snow.update(settings.snow_amount if settings.snow else 0.0, settings.snow_wind, dt, sensed.motion)
            frame = self.snow.draw(frame, False, person)

        # 4. Anonymise late, so nothing drawn earlier can show through, then
        #    add the things that sit on top of the picture.
        if hidden:
            self.anonymiser.apply(frame, faces, settings.anonymise, settings.anonymise_style,
                                  settings.anonymise_amount, dt)
        else:
            self.anonymiser.reset()
        if settings.stickers:
            for face in faces:
                stickers.draw_all(frame, face, settings.stickers, time_s)
        if settings.triggers or self.triggers.busy:
            self.triggers.question_color = settings.question_color
            self.triggers.star_color = settings.star_color
            self.triggers.update(lead, settings.triggers, dt, time_s, gestures, settings.storm_sensitivity)
            self.triggers.draw(frame, lead, time_s)
        if self.snow.busy and not settings.snow_behind:
            frame = self.snow.draw(frame, True)

        # 5. The grade, so stickers and backgrounds share the look.
        frame = self.grader.apply(frame, settings.look, settings.look_strength,
                                  settings.grain, settings.vignette, settings.glow,
                                  settings.lut, settings.lut_strength)

        # 6. Framing, then branding on top so it is never cropped or graded.
        if settings.autoframe_on:
            frame = self.autoframe.apply(frame, faces, settings.autoframe, dt)
        else:
            self.autoframe.reset()
        if settings.logo:
            overlay.draw_logo(frame, settings.logo)
        shown = self.badge.step(settings.badge, settings.badge_when, settings.badge_seconds, settings.badge_cue, dt)
        if shown > 0.0:
            name, title = overlay.badge_lines(settings.badge_name, settings.badge_title, settings.badge_company)
            overlay.draw_badge(frame, name, title, badge_design(settings), shown)
        return frame

    def composite_background(self, frame: np.ndarray, mask: np.ndarray, settings: Settings) -> np.ndarray:
        if settings.background == "image" and settings.background_path:
            background = self.load_background(settings.background_path)
        else:
            # Blur a quarter-size copy: same look, a fraction of the cost.
            sigma = (5.0 + settings.blur * 24.0) * self.width / 1280.0
            small = cv2.resize(frame, (self.width // 4, self.height // 4), interpolation=cv2.INTER_AREA)
            small = cv2.GaussianBlur(small, (0, 0), max(0.8, sigma / 4.0))
            background = cv2.resize(small, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        if background is None:
            return frame
        return cv2.blendLinear(frame, background, mask, 1.0 - mask)

    def load_background(self, path: str) -> np.ndarray | None:
        if path == self.background_path:
            return self.background_image
        self.background_path = path
        source = cv2.imread(path, cv2.IMREAD_COLOR)
        if source is None:
            self.background_image = None
            return None
        src_h, src_w = source.shape[:2]
        scale = max(self.width / src_w, self.height / src_h)
        resized = cv2.resize(source, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        y = max(0, (resized.shape[0] - self.height) // 2)
        x = max(0, (resized.shape[1] - self.width) // 2)
        self.background_image = resized[y:y + self.height, x:x + self.width].copy()
        return self.background_image


class PreviewStream:
    """Sends finished frames to the control center over the worker's stdout.

    Each frame is `b"OBSF"`, little-endian u32 width and height, then RGB bytes.
    """

    MAX_WIDTH = 1280

    def __init__(self):
        # Keep the real stdout for frames; anything else that prints goes to stderr.
        descriptor = os.dup(1)
        if sys.platform == "win32":
            import msvcrt

            # Text mode would turn every 0x0A byte of a frame into 0x0D 0x0A.
            msvcrt.setmode(descriptor, os.O_BINARY)
        self.pipe = os.fdopen(descriptor, "wb", buffering=0)
        os.dup2(2, 1)

    def send(self, frame: np.ndarray) -> None:
        height, width = frame.shape[:2]
        if width > self.MAX_WIDTH:
            height = round(height * self.MAX_WIDTH / width)
            width = self.MAX_WIDTH
            frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        try:
            self.pipe.write(b"OBSF" + struct.pack("<II", width, height))
            self.pipe.write(memoryview(np.ascontiguousarray(rgb)).cast("B"))
        except OSError as error:
            # Windows reports a closed pipe as a plain "invalid argument".
            raise BrokenPipeError from error


def write_status(path: Path, fps: float, frame_ms: float, face_found: bool | None, swap: str = "off",
                 portrait: str = "off", portrait_fps: float = 0.0, camera: str = "ok") -> None:
    """Publish worker health for the control center; best effort."""
    face = "none" if face_found is None else ("yes" if face_found else "no")
    try:
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(f"fps={fps:.1f}\nframe_ms={frame_ms:.1f}\nface={face}\nswap={swap}\n"
                             f"portrait={portrait}\nportrait_fps={portrait_fps:.1f}\ncamera={camera}\n",
                             encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        pass


def capture_source(path: str) -> tuple[str | int, int]:
    """What OpenCV should open for `--input`, and with which backend.

    Linux names cameras by device node; Windows and macOS number them.
    """
    if sys.platform.startswith("linux"):
        return path, cv2.CAP_V4L2
    if not path.isdigit():
        # A video file, handy for trying effects without a camera.
        return path, cv2.CAP_ANY
    source = int(path)
    if sys.platform == "win32":
        # DirectShow opens in a fraction of the time Media Foundation takes
        # and honours the MJPG request below.
        return source, cv2.CAP_DSHOW
    if sys.platform == "darwin":
        return source, cv2.CAP_AVFOUNDATION
    return source, cv2.CAP_ANY


def open_capture(path: str, width: int, height: int, fps: int, status: Path | None = None) -> cv2.VideoCapture:
    source, backend = capture_source(path)
    while True:
        pixel_format = "YUYV" if width <= 640 else "MJPG"
        wanted = [(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*pixel_format)),
                  (cv2.CAP_PROP_FRAME_WIDTH, width), (cv2.CAP_PROP_FRAME_HEIGHT, height),
                  (cv2.CAP_PROP_FPS, fps)]
        if backend == cv2.CAP_DSHOW:
            # DirectShow rebuilds its connection to the camera for every setting
            # made afterwards, at half a second each; given at opening they cost
            # nothing: 0.7 s to the first frame instead of 2.7 s.
            capture = cv2.VideoCapture(source, backend, [value for pair in wanted for value in pair])
        else:
            capture = cv2.VideoCapture(source, backend)
            for setting, value in wanted:
                capture.set(setting, value)
        capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if capture.isOpened():
            return capture
        capture.release()
        print(f"waiting for input camera {path}", file=sys.stderr, flush=True)
        if status is not None:
            # Tell the control center why there is no picture.
            write_status(status, 0.0, 0.0, None, camera="missing")
        time.sleep(1.0)


class Feed:
    """Camera frames with what the models found in them, ready to be drawn.

    Reading the camera (which decodes a JPEG) and running the models each
    have a thread of their own, so the next frame is prepared while the
    previous one is still being drawn. Frames the models are too late for
    are skipped, never queued up.
    """

    def __init__(self, args: argparse.Namespace, effects: Effects, config: ConfigFile):
        self.args = args
        self.effects = effects
        self.config = config
        self.stop = threading.Event()
        self.newest: np.ndarray | None = None
        self.arrived = threading.Condition()
        self.ready: queue.Queue = queue.Queue(maxsize=1)
        self.threads = [threading.Thread(target=self._guard, args=(work,), daemon=True)
                        for work in (self._read, self._sense)]
        for thread in self.threads:
            thread.start()

    def _guard(self, work) -> None:
        """Run a thread's loop and hand any error to `next`."""
        try:
            work()
        except BaseException as error:  # noqa: BLE001 - raised again in the main thread
            self._put(error)

    def _put(self, item) -> None:
        while not self.stop.is_set():
            try:
                self.ready.put(item, timeout=0.2)
                return
            except queue.Full:
                pass

    def _read(self) -> None:
        args = self.args
        capture = open_capture(args.input, args.width, args.height, args.fps, args.status)
        try:
            while not self.stop.is_set():
                ok, frame = capture.read()
                if not ok:
                    capture.release()
                    capture = open_capture(args.input, args.width, args.height, args.fps, args.status)
                    continue
                if frame.shape[:2] != (args.height, args.width):
                    frame = cv2.resize(frame, (args.width, args.height), interpolation=cv2.INTER_AREA)
                with self.arrived:
                    self.newest = frame
                    self.arrived.notify()
        finally:
            capture.release()

    def _sense(self) -> None:
        start = time.monotonic()
        last_timestamp_ms = -1
        taken_at = 0.0
        while not self.stop.is_set():
            with self.arrived:
                while self.newest is None:
                    self.arrived.wait(timeout=0.2)
                    if self.stop.is_set():
                        return
                frame, self.newest = self.newest, None
            # Hold the chosen frame rate when the camera delivers more.
            if time.monotonic() - taken_at < 0.75 / self.args.fps:
                continue
            taken_at = time.monotonic()
            timestamp_ms = max(last_timestamp_ms + 1, int((time.monotonic() - start) * 1000))
            last_timestamp_ms = timestamp_ms
            began = time.monotonic()
            settings = self.config.refresh()
            frame, sensed = self.effects.sense(frame, settings, timestamp_ms)
            self._put((frame, sensed, settings, timestamp_ms, time.monotonic() - began))

    def next(self) -> tuple[np.ndarray, Sensed | None, Settings, int, float]:
        """The next prepared frame: picture, findings, settings, time and seconds spent."""
        item = self.ready.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.stop.set()
        with self.arrived:
            self.arrived.notify_all()
        for thread in self.threads:
            thread.join(timeout=2.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True,
                        help="camera to read: a device node on Linux, a camera number elsewhere")
    parser.add_argument("--output", help="virtual camera to publish to: a V4L2 loopback device on Linux, "
                                         "any name on Windows")
    parser.add_argument("--preview", action="store_true", help="write frames to stdout")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--status", type=Path)
    parser.add_argument("--model-dir", required=True, type=Path)
    parser.add_argument("--neural-dir", type=Path, help="optional runtime for the GPU effects")
    parser.add_argument("--width", required=True, type=int)
    parser.add_argument("--height", required=True, type=int)
    parser.add_argument("--fps", default=30, type=int)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    preview = PreviewStream() if args.preview else None
    models = VisionModels(args.model_dir)
    effects = Effects(args.width, args.height, models, args.config.with_name("eye_contact.conf"), args.neural_dir)
    config = ConfigFile(args.config)
    sink = open_sink(args.output, args.width, args.height, args.fps) if args.output else None
    feed = Feed(args, effects, config)
    window_start = time.monotonic()
    window_frames = 0
    window_busy = 0.0
    try:
        print(f"effects worker ready (publishing to {args.output or 'preview only'})",
              file=sys.stderr, flush=True)
        while True:
            frame, sensed, settings, timestamp_ms, sense_busy = feed.next()
            began = time.monotonic()
            processed = effects.render(frame, sensed, settings, timestamp_ms)
            if sink is not None:
                sink.send(processed)
            if preview is not None and settings.preview:
                preview.send(processed)
            now = time.monotonic()
            window_frames += 1
            window_busy += sense_busy + now - began
            if args.status is not None and now - window_start >= 1.0:
                write_status(args.status, window_frames / (now - window_start),
                             1000.0 * window_busy / window_frames, effects.face_found, effects.face_swap.state,
                             effects.portrait.state, effects.portrait.take_frames() / (now - window_start))
                window_start, window_frames, window_busy = now, 0, 0.0
    except (KeyboardInterrupt, BrokenPipeError):
        # A closed preview pipe means the control center went away.
        return 0
    finally:
        feed.close()
        if sink is not None:
            sink.close()
        effects.face_swap.close()
        effects.portrait.close()
        models.close()


if __name__ == "__main__":
    raise SystemExit(main())
