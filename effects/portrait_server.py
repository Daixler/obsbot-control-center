"""Portrait animation server, run by `portrait.py` with the neural runtime's Python.

It redraws the face of a still photo with the head pose and expression of a
live face, using the LivePortrait networks. Protocol, over stdin and stdout,
all pixels RGB `uint8`:

    startup         -> b"R" once the models are loaded
    b"S" + 256x256  -> b"K"            use this face crop of the photo as the portrait
    b"N"            -> b"K"            take the next live frame as the resting pose
    b"F" + 256x256  -> b"K" + 512x512  the portrait moved like this live face crop

Runs on NVIDIA cards (CUDA) and on AMD cards (ROCm). The only difference is
that 3D convolutions are run as 2D ones on AMD, whose library is slow at them.
"""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

INPUT = 256
OUTPUT = 512
WEIGHTS = ("appearance_feature_extractor.pth", "motion_extractor.pth", "warping_module.pth",
           "spade_generator.pth", "stitching_retargeting_module.pth")
# The network sizes the published weights were trained with.
APPEARANCE = dict(image_channel=3, block_expansion=64, num_down_blocks=2, max_features=512,
                  reshape_channel=32, reshape_depth=16, num_resblocks=6)
MOTION = dict(num_kp=21, backbone="convnextv2_tiny")
WARPING = dict(num_kp=21, block_expansion=64, max_features=512, num_down_blocks=2, reshape_channel=32,
               estimate_occlusion_map=True,
               dense_motion_params=dict(block_expansion=32, max_features=1024, num_blocks=5,
                                        reshape_depth=16, compress=4))
GENERATOR = dict(upscale=2, block_expansion=64, max_features=512, num_down_blocks=2)
STITCHING = dict(input_size=126, hidden_sizes=[128, 128, 64], output_size=65)
# How far the head may turn away from the photo's own pose, in degrees; the
# picture tears beyond that.
MAX_TURN = 35.0


def read_exact(stream, count: int) -> bytes | None:
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


def sliced_conv3d(torch):
    """A drop-in for `Conv3d` that runs one 2D convolution per kernel depth."""
    functional = torch.nn.functional

    class SlicedConv3d(torch.nn.Module):
        def __init__(self, conv):
            super().__init__()
            self.weight, self.bias, self.pad = conv.weight, conv.bias, conv.padding

        def forward(self, x):
            n, c, d, h, w = x.shape
            depth = self.weight.shape[2]
            pad_d, pad_h, pad_w = self.pad
            x = functional.pad(x, (0, 0, 0, 0, pad_d, pad_d))
            out_d = d + 2 * pad_d - depth + 1
            out = None
            for k in range(depth):
                part = x[:, :, k:k + out_d].transpose(1, 2).reshape(n * out_d, c, h, w)
                y = functional.conv2d(part, self.weight[:, :, k].to(part.dtype), None, padding=(pad_h, pad_w))
                out = y if out is None else out + y
            out = out.reshape(n, out_d, -1, out.shape[-2], out.shape[-1]).transpose(1, 2)
            if self.bias is not None:
                out = out + self.bias.to(out.dtype).view(1, -1, 1, 1, 1)
            return out

    def patch(module) -> None:
        for name, child in module.named_children():
            plain = (isinstance(child, torch.nn.Conv3d) and child.stride == (1, 1, 1)
                     and child.dilation == (1, 1, 1) and child.groups == 1
                     and not isinstance(child.padding, str))
            if plain:
                setattr(module, name, SlicedConv3d(child))
            else:
                patch(child)

    return patch


class Animator:
    def __init__(self, torch, code: Path, weights: Path):
        sys.path.insert(0, str(code))
        from src.modules.appearance_feature_extractor import AppearanceFeatureExtractor
        from src.modules.motion_extractor import MotionExtractor
        from src.modules.spade_generator import SPADEDecoder
        from src.modules.stitching_retargeting_network import StitchingRetargetingNetwork
        from src.modules.warping_network import WarpingNetwork

        self.torch = torch
        self.device = torch.device("cuda")

        def load(model, name: str):
            state = torch.load(str(weights / name), map_location="cpu", weights_only=True)
            model.load_state_dict(state)
            return model.eval().to(self.device)

        self.appearance = load(AppearanceFeatureExtractor(**APPEARANCE), WEIGHTS[0])
        self.motion = load(MotionExtractor(**MOTION), WEIGHTS[1])
        self.warping = load(WarpingNetwork(**WARPING), WEIGHTS[2])
        self.generator = load(SPADEDecoder(**GENERATOR), WEIGHTS[3])
        stitching = torch.load(str(weights / WEIGHTS[4]), map_location="cpu", weights_only=True)["retarget_shoulder"]
        self.stitcher = StitchingRetargetingNetwork(**STITCHING)
        self.stitcher.load_state_dict({key.replace("module.", ""): value for key, value in stitching.items()})
        self.stitcher = self.stitcher.eval().to(self.device)

        # The generator's weights are stored with spectral normalisation still
        # attached; fold it in instead of recomputing it for every frame.
        for module in self.generator.modules():
            try:
                torch.nn.utils.remove_spectral_norm(module)
            except ValueError:
                pass
        if getattr(torch.version, "hip", None):
            patch = sliced_conv3d(torch)
            patch(self.appearance)
            patch(self.warping)
        else:
            torch.backends.cudnn.benchmark = True

        self.source = None
        self.rest = None

    def _half(self):
        return self.torch.autocast("cuda", dtype=self.torch.float16)

    def _tensor(self, data: bytes):
        torch = self.torch
        pixels = torch.frombuffer(bytearray(data), dtype=torch.uint8).reshape(INPUT, INPUT, 3)
        return pixels.to(self.device).permute(2, 0, 1)[None].float() / 255.0

    def _rotation(self, pitch, yaw, roll):
        """Rotation matrix (already transposed, for row vectors) from degrees."""
        torch = self.torch
        x, y, z = (math.radians(float(angle)) for angle in (pitch, yaw, roll))
        rot_x = torch.tensor([[1, 0, 0], [0, math.cos(x), -math.sin(x)], [0, math.sin(x), math.cos(x)]])
        rot_y = torch.tensor([[math.cos(y), 0, math.sin(y)], [0, 1, 0], [-math.sin(y), 0, math.cos(y)]])
        rot_z = torch.tensor([[math.cos(z), -math.sin(z), 0], [math.sin(z), math.cos(z), 0], [0, 0, 1]])
        return (rot_z @ rot_y @ rot_x).T.to(self.device, torch.float32)[None]

    def _pose(self, image) -> dict:
        """Head pose in degrees, expression offsets, scale and shift of a face crop."""
        torch = self.torch
        with self._half():
            raw = self.motion(image)
        bins = torch.arange(66, device=self.device, dtype=torch.float32)

        def degrees(logits):
            return float((torch.softmax(logits.float(), dim=1) * bins).sum() * 3.0 - 97.5)

        return dict(pitch=degrees(raw["pitch"]), yaw=degrees(raw["yaw"]), roll=degrees(raw["roll"]),
                    exp=raw["exp"].float().reshape(1, -1, 3), kp=raw["kp"].float().reshape(1, -1, 3),
                    scale=raw["scale"].float(), t=raw["t"].float())

    def set_source(self, data: bytes) -> None:
        image = self._tensor(data)
        with self._half():
            feature = self.appearance(image)
        pose = self._pose(image)
        shift = pose["t"].clone()
        shift[..., 2] = 0.0
        points = pose["scale"] * (pose["kp"] @ self._rotation(pose["pitch"], pose["yaw"], pose["roll"])
                                  + pose["exp"]) + shift
        self.source = dict(pose, feature=feature.float(), shift=shift, points=points)
        self.rest = None

    def reset_rest(self) -> None:
        self.rest = None

    def frame(self, data: bytes):
        """The portrait moved like the live face in `data`, as a 512x512x3 uint8 tensor."""
        torch = self.torch
        source = self.source
        live = self._pose(self._tensor(data))
        if self.rest is None:
            self.rest = live
        rest = self.rest

        # The live head's turn since the resting pose, applied to the photo's
        # own pose and held within what the picture survives.
        def turn(axis: str) -> float:
            return source[axis] + max(-MAX_TURN, min(MAX_TURN, live[axis] - rest[axis]))

        rotation = self._rotation(turn("pitch"), turn("yaw"), turn("roll"))
        expression = source["exp"] + (live["exp"] - rest["exp"])
        target = source["scale"] * (source["kp"] @ rotation + expression) + source["shift"]

        # The stitching network nudges the points so shoulders and background
        # stay where they are in the photo.
        delta = self.stitcher(torch.cat([source["points"].reshape(1, -1), target.reshape(1, -1)], dim=1))
        count = target.shape[1]
        target = target + delta[:, :3 * count].reshape(1, count, 3)
        target[..., :2] += delta[:, 3 * count:3 * count + 2].reshape(1, 1, 2)

        with self._half():
            warped = self.warping(source["feature"], kp_source=source["points"], kp_driving=target)["out"]
            image = self.generator(feature=warped)
        return (image.float()[0].clamp(0.0, 1.0) * 255.0).round().byte().permute(1, 2, 0)


def main() -> int:
    code, weights = Path(sys.argv[1]), Path(sys.argv[2])
    # Libraries print to stdout now and then; keep the protocol stream clean.
    descriptor = os.dup(1)
    if sys.platform == "win32":
        import msvcrt

        # Text mode would mangle the pixels on their way through the pipes.
        msvcrt.setmode(descriptor, os.O_BINARY)
        msvcrt.setmode(0, os.O_BINARY)
    out = os.fdopen(descriptor, "wb", buffering=0)
    os.dup2(2, 1)
    stdin = sys.stdin.buffer

    import torch

    if not torch.cuda.is_available():
        print("portrait animation needs a GPU that PyTorch can use", file=sys.stderr)
        return 3
    with torch.no_grad():
        animator = Animator(torch, code, weights)
        # Run once so the first real frame does not pay for kernel start-up.
        blank = bytes(INPUT * INPUT * 3)
        animator.set_source(blank)
        animator.frame(blank)
        animator.source = None
        out.write(b"R")
        while True:
            op = stdin.read(1)
            if not op:
                return 0
            if op == b"S":
                data = read_exact(stdin, INPUT * INPUT * 3)
                if data is None:
                    return 0
                animator.set_source(data)
                out.write(b"K")
            elif op == b"N":
                animator.reset_rest()
                out.write(b"K")
            elif op == b"F":
                data = read_exact(stdin, INPUT * INPUT * 3)
                if data is None:
                    return 0
                if animator.source is None:
                    out.write(b"K" + bytes(OUTPUT * OUTPUT * 3))
                    continue
                out.write(b"K" + animator.frame(data).cpu().numpy().tobytes())
            else:
                print(f"unknown request {op!r}", file=sys.stderr)
                return 2


if __name__ == "__main__":
    raise SystemExit(main())
