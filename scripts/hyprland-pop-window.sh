#!/usr/bin/env bash
# For Omarchy (Hyprland): pop the focused window out like Super+O does, but
# make the control center a narrow band along the right edge of the screen, as
# high as the screen, while its preview is hidden.
#
#   obsbot-pop-window            toggle the focused window (for a key binding)
#   obsbot-pop-window --refresh  fit an already popped-out control center to
#                                its current layout (the app calls this)
#
# Every other window is handed to Omarchy's own command unchanged.
set -euo pipefail

title="OBSBOT Control Center"
# The compact layout's width: COMPACT_WIDTH plus margins in main.rs.
band_width=412
full_width=1300
full_height=900

refresh=0
[ "${1:-}" = "--refresh" ] && refresh=1

if [ "$refresh" = 1 ]; then
  # Let the app's own resize go through first, or it would win.
  sleep 0.3
  window="$(hyprctl clients -j | jq -c --arg title "$title" \
    '[.[] | select(.title == $title and .pinned and .floating)][0] // empty')"
  [ -n "$window" ] || exit 0
else
  window="$(hyprctl activewindow -j)"
  if ! jq -e --arg title "$title" '.title == $title and (.pinned | not)' <<<"$window" >/dev/null; then
    exec omarchy-hyprland-window-pop
  fi
fi

compact=0
grep -qx 'compact=true' "${XDG_CONFIG_HOME:-$HOME/.config}/obsbot-control-center/app.conf" 2>/dev/null && compact=1
if [ "$compact" = 0 ]; then
  [ "$refresh" = 1 ] || exec omarchy-hyprland-window-pop
fi

# The free part of the window's screen, without the bar, in scaled pixels.
# `reserved` is left, top, right, bottom; a turned screen swaps its sides.
read -r left top width height < <(hyprctl monitors -j | jq -r --argjson id "$(jq .monitor <<<"$window")" '
  .[] | select(.id == $id)
  | .scale as $scale
  | (if .transform % 2 == 1 then [.height, .width] else [.width, .height] end | map(. / $scale | floor)) as [$w, $h]
  | .reserved as [$l, $t, $r, $b]
  | "\(.x + $l) \(.y + $t) \($w - $l - $r) \($h - $t - $b)"')

if [ "$compact" = 1 ]; then
  border="$(hyprctl getoption general:border_size -j | jq '.int // 0')"
  w=$band_width
  h=$((height - 2 * border))
  x=$((left + width - w - border))
  y=$((top + border))
else
  w=$((full_width < width ? full_width : width))
  h=$((full_height < height ? full_height : height))
  x=$((left + (width - w) / 2))
  y=$((top + (height - h) / 2))
fi

if [ "$refresh" = 0 ]; then
  exec omarchy-hyprland-window-pop "$w" "$h" "$x" "$y"
fi
target="address:$(jq -r .address <<<"$window")"
hyprctl --batch "dispatch hl.dsp.window.resize({ window = \"$target\", x = $w, y = $h }) ; dispatch hl.dsp.window.move({ window = \"$target\", x = $x, y = $y })" >/dev/null
