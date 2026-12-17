#!/usr/bin/env bash
# Install the optional runtime for the animated photo effect: PyTorch for the
# GPU (a download of several gigabytes, up to about 18 GB on disk for AMD
# cards; shared with the face swap if that is installed) and the LivePortrait
# model, about 500 MB. No sudo needed.
#
#   scripts/setup-animated-photo.sh            install
#   scripts/setup-animated-photo.sh --remove   delete it again
#
# Needs an NVIDIA or AMD graphics card. LivePortrait's code and weights are
# MIT licensed. Only animate photos of people who agreed to it.
#
# Environment:
#   TORCH_INDEX   pip index for PyTorch; default depends on the GPU found
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/neural-runtime.sh"

# The LivePortrait version whose network code the effect was written against.
commit="9b294b3d0536135442ea73cb01e6cb3ca7029dd3"
weights_url="https://huggingface.co/KwaiVGI/LivePortrait/resolve/main/liveportrait"
code_dir="$neural_dir/liveportrait"
weights_dir="$neural_dir/models/liveportrait"

case "${1:-}" in
  --remove)
    rm -rf "$code_dir" "$weights_dir"
    echo "Removed the animated photo model"
    neural_remove_if_unused
    exit 0
    ;;
  -h|--help) sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) echo "unknown option: $1" >&2; exit 2 ;;
esac

neural_install

echo "Downloading the model…"
if [ ! -d "$code_dir/src/modules" ]; then
  # Only the network definitions are needed, not the rest of the project.
  mkdir -p "$code_dir"
  curl --fail --location --retry 3 --silent --show-error \
    "https://github.com/KwaiVGI/LivePortrait/archive/$commit.tar.gz" |
    tar -xz -C "$code_dir" --strip-components=1 \
      "LivePortrait-$commit/src/modules" "LivePortrait-$commit/LICENSE"
fi
mkdir -p "$weights_dir"
for file in base_models/appearance_feature_extractor.pth base_models/motion_extractor.pth \
  base_models/warping_module.pth base_models/spade_generator.pth \
  retargeting_models/stitching_retargeting_module.pth; do
  target="$weights_dir/$(basename "$file")"
  if [ ! -s "$target" ]; then
    curl --fail --location --retry 3 --output "$target.part" "$weights_url/$file"
    mv "$target.part" "$target"
  fi
done

neural_probe
echo "Animated photo runtime installed in $neural_dir"
echo "Switch it on under Effects → Funny → Animated photo."
