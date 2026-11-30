#!/usr/bin/env bash
# Install the optional runtime for the face-swap effect: PyTorch for the GPU
# (a download of several gigabytes, up to about 18 GB on disk for AMD cards)
# and two model files. No sudo needed.
#
#   scripts/setup-face-swap.sh --accept-model-license   install
#   scripts/setup-face-swap.sh --remove                  delete it again
#
# The models (inswapper_128 and the buffalo_l face recognition model, both
# from the InsightFace project) are licensed for NON-COMMERCIAL RESEARCH USE
# ONLY. Only swap in faces you have the right to use.
#
# Environment:
#   TORCH_INDEX   pip index for PyTorch; default depends on the GPU found
set -euo pipefail

data_dir="${XDG_DATA_HOME:-$HOME/.local/share}/obsbot-control-center"
neural_dir="$data_dir/neural"
amd_index="https://download.pytorch.org/whl/rocm7.14"

accepted=false
case "${1:-}" in
  --accept-model-license) accepted=true ;;
  --remove)
    rm -rf "$neural_dir"
    echo "Removed $neural_dir"
    exit 0
    ;;
  -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac
if ! $accepted; then
  sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  echo
  echo "Run again with --accept-model-license to install." >&2
  exit 1
fi

gpu="$(lspci 2>/dev/null | grep -iE 'vga|3d|display' || true)"
if [ -n "${TORCH_INDEX:-}" ]; then
  index="$TORCH_INDEX"
elif grep -qi nvidia <<<"$gpu"; then
  index=""
elif grep -qiE 'amd|ati|radeon' <<<"$gpu"; then
  index="$amd_index"
else
  echo "No NVIDIA or AMD graphics card was found; the face swap needs one." >&2
  exit 1
fi

mkdir -p "$neural_dir/models"
# PyTorch has no wheels for the newest Python releases, so pin one that has.
if command -v uv >/dev/null 2>&1; then
  uv venv --quiet --allow-existing --python 3.12 "$neural_dir/venv"
  install=(uv pip install --quiet --python "$neural_dir/venv/bin/python")
else
  python=""
  for candidate in python3.12 python3.13 python3.11; do
    if command -v "$candidate" >/dev/null 2>&1; then python="$candidate"; break; fi
  done
  if [ -z "$python" ]; then
    echo "Python 3.11 to 3.13 is needed. Install 'uv' (it fetches one) or one of them." >&2
    exit 1
  fi
  "$python" -m venv "$neural_dir/venv"
  install=("$neural_dir/venv/bin/python" -m pip install --quiet)
fi

echo "Installing PyTorch (this is the big download)…"
# torchvision is only needed because the model converter imports it; it has
# to come from the same index as torch or the two do not load together.
if [ -n "$index" ]; then
  "${install[@]}" torch torchvision --index-url "$index"
else
  "${install[@]}" torch torchvision
fi
"${install[@]}" onnx onnx2torch numpy

echo "Downloading the models…"
if [ ! -s "$neural_dir/models/inswapper_128.onnx" ]; then
  curl --fail --location --retry 3 --output "$neural_dir/models/inswapper_128.onnx" \
    "https://huggingface.co/ezioruan/inswapper_128.onnx/resolve/main/inswapper_128.onnx"
fi
if [ ! -s "$neural_dir/models/w600k_r50.onnx" ]; then
  archive="$(mktemp)"
  curl --fail --location --retry 3 --output "$archive" \
    "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
  unzip -o -q "$archive" w600k_r50.onnx -d "$neural_dir/models"
  rm -f "$archive"
fi

# AMD cards that PyTorch does not list (RX 6600/6700 series and others) work
# when they claim to be a supported sibling. Find out which setting runs.
probe='import torch
x = torch.randn(1, 8, 32, 32, device="cuda")
torch.nn.Conv2d(8, 8, 3).cuda()(x).sum().item()'
: >"$neural_dir/env"
works=false
for override in "" 10.3.0 11.0.0; do
  if HSA_OVERRIDE_GFX_VERSION="$override" "$neural_dir/venv/bin/python" -c "$probe" >/dev/null 2>&1; then
    if [ -n "$override" ]; then
      echo "HSA_OVERRIDE_GFX_VERSION=$override" >"$neural_dir/env"
    fi
    works=true
    break
  fi
done
if ! $works; then
  echo "PyTorch could not run on this graphics card, so the face swap will not work." >&2
  echo "The runtime stays in $neural_dir; remove it with: $0 --remove" >&2
  exit 1
fi

echo "Face-swap runtime installed in $neural_dir"
echo "Switch it on under Effects → Funny → Face swap."
