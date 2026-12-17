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
source "$(dirname "${BASH_SOURCE[0]}")/neural-runtime.sh"

accepted=false
case "${1:-}" in
  --accept-model-license) accepted=true ;;
  --remove)
    rm -f "$neural_dir/models/inswapper_128.onnx" "$neural_dir/models/w600k_r50.onnx"
    echo "Removed the face-swap models"
    neural_remove_if_unused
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

# onnx and onnx2torch turn the model files into PyTorch models.
neural_install onnx onnx2torch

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

neural_probe
echo "Face-swap runtime installed in $neural_dir"
echo "Switch it on under Effects → Funny → Face swap."
