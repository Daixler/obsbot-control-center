# Shared by the setup scripts of the GPU effects (face swap, animated photo):
# the PyTorch environment they both run in. Source it, do not run it.
#
# Environment:
#   TORCH_INDEX   pip index for PyTorch; default depends on the GPU found

data_dir="${XDG_DATA_HOME:-$HOME/.local/share}/obsbot-control-center"
neural_dir="$data_dir/neural"
amd_index="https://download.pytorch.org/whl/rocm7.14"

# Create the environment and install PyTorch for the graphics card found,
# plus any further packages named. NVIDIA cards get the standard (CUDA)
# build, AMD cards the ROCm one.
neural_install() {
  local gpu index python candidate
  gpu="$(lspci 2>/dev/null | grep -iE 'vga|3d|display' || true)"
  if [ -n "${TORCH_INDEX:-}" ]; then
    index="$TORCH_INDEX"
  elif grep -qi nvidia <<<"$gpu"; then
    index=""
  elif grep -qiE 'amd|ati|radeon' <<<"$gpu"; then
    index="$amd_index"
  else
    echo "No NVIDIA or AMD graphics card was found; this effect needs one." >&2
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
  # torchvision has to come from the same index as torch or the two do not
  # load together, so it is installed here even though only one effect uses it.
  if [ -n "$index" ]; then
    "${install[@]}" torch torchvision --index-url "$index"
  else
    "${install[@]}" torch torchvision
  fi
  "${install[@]}" numpy "$@"
}

# Check that PyTorch runs on the graphics card and note what it needs. AMD
# cards that PyTorch does not list (RX 6600/6700 series and others) work when
# they claim to be a supported sibling; find out which setting runs.
neural_probe() {
  local override probe='import torch
x = torch.randn(1, 8, 32, 32, device="cuda")
torch.nn.Conv2d(8, 8, 3).cuda()(x).sum().item()'
  : >"$neural_dir/env"
  for override in "" 10.3.0 11.0.0; do
    if HSA_OVERRIDE_GFX_VERSION="$override" "$neural_dir/venv/bin/python" -c "$probe" >/dev/null 2>&1; then
      if [ -n "$override" ]; then
        echo "HSA_OVERRIDE_GFX_VERSION=$override" >"$neural_dir/env"
      fi
      return 0
    fi
  done
  echo "PyTorch could not run on this graphics card, so the effect will not work." >&2
  echo "The runtime stays in $neural_dir; remove it with: $0 --remove" >&2
  exit 1
}

# Delete the whole runtime once no effect's models are left in it.
neural_remove_if_unused() {
  rmdir "$neural_dir/models" 2>/dev/null || true
  if [ ! -d "$neural_dir/models" ]; then
    rm -rf "$neural_dir"
    echo "Removed $neural_dir"
  fi
}
