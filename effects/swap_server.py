"""Face-swap model server, run by `faceswap.py` with the neural runtime's Python.

It lives in its own process because the swap model needs a GPU runtime the
effects worker's environment does not have: PyTorch on Linux; on Windows
OpenVINO for Intel graphics and ONNX Runtime with DirectML for the others.
Whichever is installed and finds a device is used. Protocol, over stdin and stdout, all pixels RGB `uint8`:

    startup         -> b"R" once the models are loaded
    b"S" + 112x112  -> b"K"            use this aligned face as the identity
    b"F" + 128x128  -> b"K" + 128x128  the aligned face with the identity swapped in
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SOURCE = 112
TARGET = 128


def read_exact(stream, count: int) -> bytes | None:
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            return None
        data.extend(chunk)
    return bytes(data)


class TorchModels:
    """The models converted to PyTorch, on a CUDA (or ROCm) graphics card."""

    def __init__(self, models: Path):
        import onnx
        import torch
        from onnx import numpy_helper
        from onnx2torch import convert

        if not torch.cuda.is_available():
            raise RuntimeError("face swap needs a GPU that PyTorch can use")
        self.torch = torch
        self.device = torch.device("cuda")
        swapper_onnx = onnx.load(str(models / "inswapper_128.onnx"))
        # The identity vector is mapped through this matrix before it goes in.
        self.emap = torch.from_numpy(numpy_helper.to_array(swapper_onnx.graph.initializer[-1]).copy()).to(self.device)
        self.swapper = convert(swapper_onnx).eval().to(self.device)
        del swapper_onnx
        self.embedder = convert(onnx.load(str(models / "w600k_r50.onnx"))).eval().to(self.device)
        self.latent = None
        with torch.no_grad():
            # Run once so the first real frame does not pay for kernel start-up.
            self.swapper(torch.zeros(1, 3, TARGET, TARGET, device=self.device),
                         torch.zeros(1, 512, device=self.device))

    def _tensor(self, data: bytes, size: int):
        import numpy as np

        pixels = np.frombuffer(data, np.uint8).reshape(size, size, 3)
        return self.torch.from_numpy(pixels.copy()).to(self.device).permute(2, 0, 1)[None].float()

    def set_identity(self, data: bytes) -> None:
        with self.torch.no_grad():
            identity = self.embedder((self._tensor(data, SOURCE) - 127.5) / 127.5)
            identity = identity / identity.norm()
            latent = identity @ self.emap
            self.latent = latent / latent.norm()

    def swap(self, data: bytes) -> bytes:
        if self.latent is None:
            return data
        with self.torch.no_grad():
            result = self.swapper(self._tensor(data, TARGET) / 255.0, self.latent)
            pixels = (result[0].clamp(0.0, 1.0) * 255.0).round().byte().permute(1, 2, 0)
            return pixels.cpu().numpy().tobytes()


class OnnxModels:
    """The models as they come, run by ONNX Runtime on the best device it has."""

    def __init__(self, models: Path):
        import numpy as np
        import onnx
        import onnxruntime
        from onnx import numpy_helper

        self.np = np
        swapper_path = models / "inswapper_128.onnx"
        # Only the one matrix is wanted from the file, not its 500 MB of weights in memory twice.
        graph = onnx.load(str(swapper_path)).graph
        self.emap = numpy_helper.to_array(graph.initializer[-1]).astype(np.float32)
        del graph

        wanted = ("DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider")
        providers = [name for name in wanted if name in onnxruntime.get_available_providers()]
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3
        self.swapper = onnxruntime.InferenceSession(str(swapper_path), options, providers=providers)
        self.embedder = onnxruntime.InferenceSession(str(models / "w600k_r50.onnx"), options, providers=providers)
        print(f"face swap runs on {self.swapper.get_providers()[0]}", file=sys.stderr, flush=True)

        # The swap model takes the face picture and the identity vector; tell them apart by shape.
        inputs = self.swapper.get_inputs()
        self.picture_input = next(item.name for item in inputs if len(item.shape) == 4)
        self.identity_input = next(item.name for item in inputs if len(item.shape) == 2)
        self.embedder_input = self.embedder.get_inputs()[0].name
        self.latent = None
        self.swapper.run(None, {self.picture_input: np.zeros((1, 3, TARGET, TARGET), np.float32),
                                self.identity_input: np.zeros((1, 512), np.float32)})

    def _tensor(self, data: bytes, size: int):
        pixels = self.np.frombuffer(data, self.np.uint8).reshape(size, size, 3)
        return self.np.ascontiguousarray(pixels.transpose(2, 0, 1)[None].astype(self.np.float32))

    def set_identity(self, data: bytes) -> None:
        np = self.np
        picture = (self._tensor(data, SOURCE) - 127.5) / 127.5
        identity = self.embedder.run(None, {self.embedder_input: picture})[0]
        identity = identity / np.linalg.norm(identity)
        latent = identity @ self.emap
        self.latent = (latent / np.linalg.norm(latent)).astype(np.float32)

    def swap(self, data: bytes) -> bytes:
        if self.latent is None:
            return data
        np = self.np
        result = self.swapper.run(None, {self.picture_input: self._tensor(data, TARGET) / 255.0,
                                         self.identity_input: self.latent})[0]
        pixels = np.rint(np.clip(result[0], 0.0, 1.0) * 255.0).astype(np.uint8).transpose(1, 2, 0)
        return np.ascontiguousarray(pixels).tobytes()


class OpenVinoModels:
    """The models run by OpenVINO, which is what Intel graphics are quickest with."""

    def __init__(self, models: Path):
        import numpy as np
        import onnx
        import openvino
        from onnx import numpy_helper

        self.np = np
        core = openvino.Core()
        if "GPU" not in core.available_devices:
            raise RuntimeError("OpenVINO found no Intel graphics")
        # Compiled models are kept, which cuts later starts from ten seconds to two.
        core.set_property({"CACHE_DIR": str(models.parent / "cache")})
        swapper_path = models / "inswapper_128.onnx"
        graph = onnx.load(str(swapper_path)).graph
        self.emap = numpy_helper.to_array(graph.initializer[-1]).astype(np.float32)
        del graph

        settings = {"PERFORMANCE_HINT": "LATENCY"}
        swapper = core.read_model(str(swapper_path))
        self.picture_input = next(item.get_any_name() for item in swapper.inputs if len(item.get_partial_shape()) == 4)
        self.identity_input = next(item.get_any_name() for item in swapper.inputs if len(item.get_partial_shape()) == 2)
        self.swapper = core.compile_model(swapper, "GPU", settings).create_infer_request()
        embedder = core.read_model(str(models / "w600k_r50.onnx"))
        embedder.reshape([1, 3, SOURCE, SOURCE])
        self.embedder = core.compile_model(embedder, "GPU", settings).create_infer_request()
        print(f"face swap runs on {core.get_property('GPU', 'FULL_DEVICE_NAME')} (OpenVINO)", file=sys.stderr, flush=True)
        self.latent = None
        self.swapper.infer({self.picture_input: np.zeros((1, 3, TARGET, TARGET), np.float32),
                            self.identity_input: np.zeros((1, 512), np.float32)})

    def _tensor(self, data: bytes, size: int):
        pixels = self.np.frombuffer(data, self.np.uint8).reshape(size, size, 3)
        return self.np.ascontiguousarray(pixels.transpose(2, 0, 1)[None].astype(self.np.float32))

    def set_identity(self, data: bytes) -> None:
        np = self.np
        picture = (self._tensor(data, SOURCE) - 127.5) / 127.5
        identity = self.embedder.infer([picture])[0]
        identity = identity / np.linalg.norm(identity)
        latent = identity @ self.emap
        self.latent = (latent / np.linalg.norm(latent)).astype(np.float32)

    def swap(self, data: bytes) -> bytes:
        if self.latent is None:
            return data
        np = self.np
        result = self.swapper.infer({self.picture_input: self._tensor(data, TARGET) / 255.0,
                                     self.identity_input: self.latent})[0]
        pixels = np.rint(np.clip(result[0], 0.0, 1.0) * 255.0).astype(np.uint8).transpose(1, 2, 0)
        return np.ascontiguousarray(pixels).tobytes()


def load_models(models: Path):
    """The quickest runtime that is installed and has a device to run on."""
    try:
        return OpenVinoModels(models)
    except (ImportError, RuntimeError):
        pass
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return TorchModels(models)
    return OnnxModels(models)


def main() -> int:
    models = Path(sys.argv[1])
    # Libraries print to stdout now and then; keep the protocol stream clean.
    descriptor = os.dup(1)
    if sys.platform == "win32":
        import msvcrt

        msvcrt.setmode(descriptor, os.O_BINARY)
        msvcrt.setmode(0, os.O_BINARY)
    out = os.fdopen(descriptor, "wb", buffering=0)
    os.dup2(2, 1)
    stdin = sys.stdin.buffer

    try:
        runtime = load_models(models)
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 3
    out.write(b"R")
    try:
        return serve(runtime, stdin, out)
    except OSError:
        # The worker went away in the middle of an answer.
        return 0


def serve(runtime, stdin, out) -> int:
    while True:
        op = stdin.read(1)
        if not op:
            return 0
        if op == b"S":
            data = read_exact(stdin, SOURCE * SOURCE * 3)
            if data is None:
                return 0
            runtime.set_identity(data)
            out.write(b"K")
        elif op == b"F":
            data = read_exact(stdin, TARGET * TARGET * 3)
            if data is None:
                return 0
            out.write(b"K" + runtime.swap(data))
        else:
            print(f"unknown request {op!r}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
