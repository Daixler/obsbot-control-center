"""Face-swap model server, run by `faceswap.py` with the neural runtime's Python.

It lives in its own process because the swap model needs PyTorch on the GPU,
which the effects worker's environment does not have. Protocol, over stdin and
stdout, all pixels RGB `uint8`:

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


def main() -> int:
    models = Path(sys.argv[1])
    # Libraries print to stdout now and then; keep the protocol stream clean.
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    stdin = sys.stdin.buffer

    import numpy as np
    import onnx
    import torch
    from onnx import numpy_helper
    from onnx2torch import convert

    if not torch.cuda.is_available():
        print("face swap needs a GPU that PyTorch can use", file=sys.stderr)
        return 3
    device = torch.device("cuda")
    swapper_onnx = onnx.load(str(models / "inswapper_128.onnx"))
    # The identity vector is mapped through this matrix before it goes in.
    emap = torch.from_numpy(numpy_helper.to_array(swapper_onnx.graph.initializer[-1]).copy()).to(device)
    swapper = convert(swapper_onnx).eval().to(device)
    del swapper_onnx
    embedder = convert(onnx.load(str(models / "w600k_r50.onnx"))).eval().to(device)

    def tensor(data: bytes, size: int) -> "torch.Tensor":
        pixels = np.frombuffer(data, np.uint8).reshape(size, size, 3)
        return torch.from_numpy(pixels.copy()).to(device).permute(2, 0, 1)[None].float()

    latent = None
    with torch.no_grad():
        # Run once so the first real frame does not pay for kernel start-up.
        swapper(torch.zeros(1, 3, TARGET, TARGET, device=device), torch.zeros(1, 512, device=device))
        out.write(b"R")
        while True:
            op = stdin.read(1)
            if not op:
                return 0
            if op == b"S":
                data = read_exact(stdin, SOURCE * SOURCE * 3)
                if data is None:
                    return 0
                identity = embedder((tensor(data, SOURCE) - 127.5) / 127.5)
                identity = identity / identity.norm()
                latent = identity @ emap
                latent = latent / latent.norm()
                out.write(b"K")
            elif op == b"F":
                data = read_exact(stdin, TARGET * TARGET * 3)
                if data is None:
                    return 0
                if latent is None:
                    out.write(b"K" + data)
                    continue
                result = swapper(tensor(data, TARGET) / 255.0, latent)
                pixels = (result[0].clamp(0.0, 1.0) * 255.0).round().byte().permute(1, 2, 0)
                out.write(b"K" + pixels.cpu().numpy().tobytes())
            else:
                print(f"unknown request {op!r}", file=sys.stderr)
                return 2


if __name__ == "__main__":
    raise SystemExit(main())
