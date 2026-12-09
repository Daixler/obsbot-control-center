"""Publishes frames to the OBSBOT Virtual Camera on Windows.

The camera (`crates/obsbot-vcam`) shows whatever is in a named block of
shared memory. The layout of that block is documented in
`crates/obsbot-vcam/src/shared.rs`; the two files must agree.
"""

from __future__ import annotations

import ctypes
import mmap
import struct

import numpy as np

MAPPING_NAME = "Local\\ObsbotVirtualCamera"
MAGIC = b"OBSV"
VERSION = 1
HEADER_SIZE = 64
MAX_WIDTH, MAX_HEIGHT = 3840, 2160
MAPPING_SIZE = HEADER_SIZE + MAX_WIDTH * MAX_HEIGHT * 3

_VERSION, _WIDTH, _HEIGHT, _FPS, _SEQUENCE, _FRAMES, _HEARTBEAT, _VIEWERS = 4, 8, 12, 16, 20, 24, 32, 40

CLASS_KEY = r"Software\Classes\CLSID\{7B2E9C41-5D3A-4F86-A1C7-3E9D0B6F2A58}"


def installed() -> bool:
    """Whether the camera has been set up with `obsbot-vcam install`."""
    import winreg

    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            winreg.CloseKey(winreg.OpenKey(root, CLASS_KEY))
            return True
        except OSError:
            continue
    return False


class WindowsCameraSink:
    def __init__(self, width: int, height: int, fps: int):
        if not (0 < width <= MAX_WIDTH and 0 < height <= MAX_HEIGHT):
            raise ValueError(f"the virtual camera cannot show {width}x{height}")
        if not installed():
            raise RuntimeError("OBSBOT Virtual Camera is not set up; run `obsbot-vcam install --all-users`")
        self.size = width * height * 3
        self.frames = 0
        self._ticks = ctypes.windll.kernel32.GetTickCount64
        self._ticks.restype = ctypes.c_ulonglong
        # Opens the block if a program showing the camera still holds it.
        self.block = mmap.mmap(-1, MAPPING_SIZE, tagname=MAPPING_NAME)
        self.pixels = np.frombuffer(self.block, dtype=np.uint8, count=self.size, offset=HEADER_SIZE)
        # Odd while the block is being changed, so readers skip half-written frames.
        self.sequence = self._read("<I", _SEQUENCE) | 1
        self._write("<I", _SEQUENCE, self.sequence)
        self._write("<III", _WIDTH, width, height, fps)
        self._write("<I", _VERSION, VERSION)
        self.block[0:4] = MAGIC
        self._settle()

    def _read(self, layout: str, offset: int) -> int:
        return struct.unpack_from(layout, self.block, offset)[0]

    def _write(self, layout: str, offset: int, *values: int) -> None:
        struct.pack_into(layout, self.block, offset, *values)

    def _settle(self) -> None:
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        self._write("<I", _SEQUENCE, self.sequence)

    @property
    def viewers(self) -> int:
        """How many programs are showing the camera."""
        return self._read("<I", _VIEWERS)

    def send(self, frame: np.ndarray) -> None:
        """Publish one BGR frame of the size given at the start."""
        if frame.size != self.size:
            raise ValueError("frame has the wrong size")
        self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        self._write("<I", _SEQUENCE, self.sequence)
        self.pixels[:] = frame.reshape(-1)
        self.frames += 1
        self._write("<QQ", _FRAMES, self.frames, self._ticks())
        self._settle()

    def close(self) -> None:
        # No heartbeat: the camera shows its idle picture at once.
        self._write("<Q", _HEARTBEAT, 0)
        del self.pixels
        self.block.close()
