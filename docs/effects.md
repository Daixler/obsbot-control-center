# Effects pipeline

How the Effects panel turns settings into pictures, and how to extend it.
User-facing instructions are in the README; this file is for contributors.

## Overview

```
┌──────────────────────────┐  settings file   ┌──────────────────────────────┐
│ obsbot-control-center    │ ───────────────► │ effects/processor.py (worker) │
│  effects.rs   state      │                  │  camera → effects → output    │
│  effects_ui.rs panel     │ ◄─────────────── │                               │
│  preview.rs   live view  │  frames (stdout) └───────────────┬──────────────┘
└──────────────────────────┘  status file                     │ optional
                                                              ▼
                                               /dev/video42 "OBSBOT Virtual Camera"
```

The GUI never processes video itself. When the first effect is switched on it
releases the camera and starts the Python worker, which opens the camera,
applies the effects and sends finished frames back. If the `v4l2loopback`
device exists the worker also publishes to it; otherwise the effects are
visible in the app's preview only (the panel shows **PREVIEW** rather than
**LIVE**).

On Windows there is no loopback device. The worker writes each finished
frame into a named block of shared memory (`effects/wincam.py`), and the
DirectShow camera in `crates/obsbot-vcam` shows whatever is in it; the layout
of the block is documented in `crates/obsbot-vcam/src/shared.rs` and both
sides must agree on it. `--output` then only switches publishing on. Setting
`OBSBOT_VCAM_LOG` to a file name in the environment of a program that will
not show the camera makes the camera write down how the two negotiate.

The Windows control center has no camera preview of its own, so there the
worker runs whenever the window is open, effects or not, and is told which
webcam to read by its number. `OBSBOT_EFFECTS_INPUT` set to a video file
makes the control center play that file instead, for work without a camera.

## The three channels

| Channel | Direction | Format |
| --- | --- | --- |
| Settings | GUI → worker | `key=value` lines in `$XDG_CONFIG_HOME/obsbot-control-center/effects.conf`. Written with write-then-rename; the worker re-reads it when its modification time changes, so edits apply live. Unknown keys and bad values fall back to defaults on both sides. |
| Frames | worker → GUI | The worker's stdout. Each frame is `b"OBSF"`, little-endian `u32` width and height, then `width × height × 3` RGB bytes. Frames wider than 1280 px are scaled down for the preview. Everything else the worker prints goes to stderr. |
| Status | worker → GUI | A small `key=value` file written about once a second: `fps`, `frame_ms`, `face` (`yes`, `no`, or `none` when no enabled effect needs a face), and for the GPU effects `swap`, `portrait` and `portrait_fps`. |

`output=` and `fps=` in the settings file belong to the GUI (the worker takes
them as command-line arguments); the worker ignores them.

## One process, optional window

`main` owns a `Core` (camera handle, effects controller, saved settings,
tray, command channel, session monitor) and runs it in a loop: while the
window is open, `App::update` calls `Core::tick` and draws; when the window is
closed and *keep running* is on, `main` keeps calling `Core::tick` ten times a
second and opens the window again on request. eframe keeps its event loop
between `run_native` calls, which is what makes reopening possible.

With the window closed, or in the compact controls-only layout (`compact` in
`app.conf`), the controller writes `preview=false`, so the worker stops
sending frames; if no virtual camera exists it stops the worker altogether
and restarts it when the preview returns.

Switching the layout resizes the window. If `obsbot-pop-window`
(`scripts/hyprland-pop-window.sh`, installed on Omarchy only) sits next to the
program, it is then run with `--refresh` to fit a popped-out window again: an
app cannot place its own window on Wayland. Its `band_width` must match
`COMPACT_WIDTH` in `main.rs`.

`Core` looks for the loopback device once a second. `Broadcast` in
`effects.rs` turns device, worker and viewer count into the state shown on
the effects card, and when the device appears while effects run in the
preview only, the worker is restarted so it goes live by itself.

Outside commands arrive on a Unix socket (`obsbot_core::app_ipc`, one command
line in, one reply line out) from `obsbotctl app …`, and from the tray menu.
Both feed the same `Command` channel that `Core::handle` drains.

## Session settings

Some output options are not part of a profile: mirror, flip, the away text,
the name, title and design of the badge, the logo path, the whiteboard corners of the
current camera position, and the hold state. The controller appends them to
`effects.conf` after the profile settings; later lines win, which is also how
it overrides auto-framing while whiteboard corners are being placed.

## Profiles

A profile is a snapshot of every effect setting, stored as
`profiles/<name>.conf` next to `effects.conf` in the same `key=value` format
(without `output=` and `fps=`, which stay per machine). Applying one copies it
over the live settings, which then reach the worker like any other edit. The
GUI shows a profile as selected whenever the live settings equal it exactly.
Starter profiles are written only when the folder does not exist yet, so
deleting them is permanent. See `crates/obsbot-gui/src/profiles.rs`.

## Settings keys

Amounts are `0..1` unless noted. Names must match between
`crates/obsbot-gui/src/effects.rs` and the worker.

| Key | Values |
| --- | --- |
| `look`, `look_strength` | `none`, `golden`, `arctic`, `pop`, `vintage`, `cinema`, `sunset`, `dream`, `neon`, `mono`, `noir`, `sepia` |
| `lut`, `lut_strength` | absolute path of a 3D `.cube` file; empty for none |
| `grain`, `vignette`, `glow` | amounts |
| `light_key`, `light_x`, `light_y`, `light_warmth` | key light; position and warmth are `-1..1`, `+y` is above the head |
| `light_fill`, `light_rim`, `light_rim_color`, `light_dim` | rim colours: `white`, `warm`, `blue`, `pink`, `purple`, `green` |
| `smoothing`, `slimming`, `nose_slim`, `chin_slim`, `eye_size`, `eye_brighten`, `blush`, `teeth` | amounts |
| `skin_tone` | `-1..1` |
| `eye_contact` | amount; how far the irises are moved towards the lens |
| `eye_contact_calibrate` | any value; a change makes the worker measure where the irises rest now (the user is looking into the lens) and store it in `eye_contact.conf` |
| `eye_color` | `natural`, `blue`, `green`, `hazel`, `gray`, `violet`, `amber` |
| `lip_color`, `lip_strength` | `none`, `rose`, `red`, `coral`, `berry`, `plum`, `nude` |
| `stickers` | comma-separated: `sunglasses`, `heart_glasses`, `dog`, `cat`, `bunny`, `moustache`, `crown`, `party_hat`, `top_hat`, `halo`, `horns`, `santa_hat`, `antlers`, `clown_nose` |
| `snow`, `snow_amount`, `snow_wind` | flag; amount; `-1` (left) .. `1` (right) |
| `snow_react` | flag; movements in front of the camera blow the flakes about |
| `snow_behind` | flag; leaves out the few blurred flakes that pass in front of the person; all others always fall behind |
| `face_swap`, `face_swap_source` | flag; path of the photo whose face is swapped in |
| `portrait`, `portrait_source` | flag; path of the photo that is shown moving like the person in view |
| `portrait_body` | flag; the person in the photo also follows where the live person moves in the frame |
| `portrait_rest` | any value; a change makes the next live frame the animated photo's resting pose |
| `distortion`, `distortion_strength` | `none`, `big_head`, `tiny_face`, `bug_eyes`, `alien`, `big_mouth`, `big_nose`, `chipmunk`, `swirl` |
| `mask`, `mask_strength` | face paint: `none`, `hero`, `anon`, `clown`, `skull`, `zombie`, `gold`, `freckles` |
| `anonymise`, `anonymise_style`, `anonymise_amount` | `off`/`eyes`/`face`; `pixel`/`blur`/`bar` |
| `triggers` | comma-separated: `hearts`, `rainbow`, `questions`, `kisses`, `storm`, `applause`, `idea`, `fireworks` |
| `storm_sensitivity` | 0–1, how readily a concerned look starts the storm |
| `question_color`, `star_color` | `blue`, `gold`, `pink`, `green`, `purple`, `red`, `orange`, `white` |
| `background`, `background_path`, `blur` | `off`, `blur`, `image` |
| `auto_enhance` | amount; exposure and white-balance correction |
| `autoframe_on`, `autoframe` | flag; tightness 0 (wide) .. 1 (close-up) |
| `faces` | 1..4 people to follow |
| `badge`, `badge_name`, `badge_title`, `badge_company` | flag and texts for the name badge |
| `badge_when`, `badge_seconds` | `always` or `intro`; with `intro`, how long the badge stays after a cue |
| `badge_cue` | any value; a change shows an `intro` badge (the app changes it when the first program opens the virtual camera, and for `obsbotctl app badge`) |
| `badge_style`, `badge_layout` | `bar`, `underline`, `pill`, `block`, `plain`; `stacked`, `inline` |
| `badge_position` | `top-left`, `top-center`, `top-right`, `bottom-left`, `bottom-center`, `bottom-right` |
| `badge_size`, `badge_margin`, `badge_opacity` | amounts |
| `badge_accent` | `r,g,b` |
| `badge_font`, `badge_bold`, `badge_caps` | a fontconfig family name (empty for the default sans-serif); flags |
| `logo` | path of the corner logo (written only while the logo is on; the profile stores `logo_on`) |
| `mirror`, `flip` | flags, applied to the camera frame before anything else |
| `keystone` | eight 0..1 numbers: top-left, top-right, bottom-right, bottom-left corners to straighten |
| `hold`, `hold_text` | `off`, `freeze`, `card`; the card's message |
| `preview` | `false` while the app window is closed |

## Order of operations

`Effects.process` in `processor.py` handles one camera frame, in two halves:
`sense` orients the frame and runs the models on it, `render` draws the
effects. If a hold is on
it returns the frozen frame or the away card and does nothing else — no
detection runs and nothing live leaves the worker. Otherwise:

0. **Geometry**: mirror/flip, then whiteboard straightening, so everything
   after sees the picture the viewer will see.
1. **Auto-correct** (`enhance.py`), exposing for the face found last frame.
2. **Detect** up to `faces` faces (478 landmarks with depth, plus expression
   scores) and, if needed, the person outline. Each face is paired with its
   own smoothing history, because the tracker may reorder faces.
   Then the **face swap**, on the largest face only, so that everything
   after applies to the swapped face. An **animated photo** replaces the
   picture here: steps 3 to 7 follow the live face or body and do nothing
   for it, except that hand gestures are still read from the camera.
3. **Paint on the untouched faces** — skin, teeth, lips, blush, eyes, face
   paint — so make-up follows any later reshaping.
4. **Reshape** — beauty tweaks and funny distortions for every face
   accumulate into one displacement field (`warp.py`) that is resampled once.
5. **Background**, then **lights** (`lighting.py`), using the person outline,
   then the far **snow** (`snow.py`), which falls behind the person.
6. **Anonymise** (`privacy.py`), late, so nothing drawn earlier shows through.
7. **Stickers** on every face; **expression triggers** on the largest; then
   the near snow, in front of everything so far (none with `snow_behind`).
8. **Colour**: LUT, look, glow, vignette, grain.
9. **Auto-framing** (`framing.py`), then **logo and name badge**
   (`overlay.py`) last, so branding is never cropped, graded or mirrored.

## Modules

| File | Role |
| --- | --- |
| `processor.py` | Settings parsing, camera and output I/O, the pipeline above |
| `landmarks.py` | `Face` (landmarks, head axes and scale), landmark index lists, smoothing |
| `looks.py` | Looks as a 3×3 matrix plus per-channel curves; `.cube` loading; film finish |
| `lighting.py` | Key, fill and rim light and background dimming as one low-resolution gain map |
| `beauty.py` | Retouching inside small face regions |
| `warp.py` | The displacement field, face reshaping and distortions |
| `faceswap.py` | Face swap: aligns the face, asks the model server, blends the result back inside the face outline; reports `off`, `missing`, `loading`, `no-photo`, `ready` or `failed` as `swap=` in the status file |
| `swap_server.py` | The swap model itself, run with the optional runtime's Python as a child of the worker; talks over stdin/stdout |
| `portrait.py` | Animated photo: lays the photo out for the frame, crops the live face for the model server from a thread of its own and blends the newest result into the photo; reports its state as `portrait=` and the model's rate as `portrait_fps=` |
| `portrait_server.py` | The LivePortrait networks, run like `swap_server.py` |
| `neural.py` | What the two share: starting a model server, the request/reply protocol, finding the face in a still photo |
| `masks.py` | Face paint, drawn on a fixed-size canvas so cost does not grow with resolution |
| `enhance.py` | Auto-correct: measured a few times a second, applied as one lookup table |
| `framing.py` | Whiteboard straightening and the smoothed auto-framing crop |
| `overlay.py` | Name badge, logo and the away card, with text drawn by Pillow |
| `backgrounds/generate.py` | Regenerates the bundled background pictures |
| `privacy.py` | The anonymiser, including holding the hidden area when tracking drops |
| `art.py` | Procedurally drawn sprites (no image assets) and the sprite blitter |
| `stickers.py` | Where each sprite sits relative to the head |
| `air.py` | Measures how people move and simulates the air they stir, for the snow to follow |
| `matte.py` | Cleans up the person outline: decides unsure areas, drops specks, follows edges in the picture |
| `snow.py` | Falling snow: flakes in four depths, wind, and toning down a bright wall so that white flakes show |
| `triggers.py` | Expression-triggered particles, rainbow and storm cloud; applause and idea effects |
| `gaze.py` | Eye contact: moves each iris, inside the eye opening only, to its calibrated looking-at-the-lens position |
| `gestures.py` | Clap, raised-index-finger and shaken-fist detection from hand landmarks (the hand tracker runs only while `applause`, `idea` or `fireworks` is on) |
| `luts/generate.py` | Regenerates the bundled `.cube` files from formulas |

GUI side (`crates/obsbot-gui/src/`):

| File | Role |
| --- | --- |
| `main.rs` | `Core` (everything that outlives the window), the window, the Camera panel |
| `effects.rs` | Effect catalogue, `EffectSettings`, `Session`, worker control |
| `effects_ui.rs`, `app_panel.rs`, `positions_ui.rs` | The Effects and App panels and the Positions card |
| `profiles.rs`, `positions.rs`, `camera_store.rs`, `app_settings.rs` | Things saved to disk |
| `luts.rs`, `backgrounds.rs`, `picker.rs` | LUT and background libraries, the file chooser |
| `commands.rs`, `ipc.rs`, `tray.rs` | Outside commands, their socket, the tray icon |
| `automation.rs` | Lock and viewer detection, and the auto-sleep decision |
| `paths.rs`, `conf.rs` | Finding the runtime (installed or checkout); `key=value` helpers |
| `widgets.rs`, `theme.rs`, `preview.rs` | Custom controls, colours, the live view |

## Design notes

- **Cost must not scale with effect count where avoidable.** Warps share one
  resample; lights share one gain map; face paint and LUTs have fixed-size
  work. Typical combinations take roughly 15–20 ms per frame at 1080p on a
  desktop CPU; stacking nearly everything is around 45 ms at 720p.
- **Snow touches only the pixels under a flake** instead of blending whole
  layers, so it costs about 6 ms at 1080p, toning down a bright wall
  included. Small flakes are placed between pixels; rounded to whole ones,
  the slow ones would visibly jerk.
- **Snow that reacts to you follows simulated air, not the movement itself**
  (`air.py`). `sense` measures movement between two camera frames (optical
  flow at 160 × 90) inside the person mask and subtracts how the room moves,
  so a turning camera stirs nothing. That pushes a coarse air flow which
  whirls, spreads and dies down, and each flake follows it according to its
  size. It costs about 3 ms, most of it outside the drawing thread.
- **Expression triggers compare against a resting level**, not fixed
  thresholds (`Resting` in `triggers.py`), because scores such as "brows
  down" rest at very different values from face to face. The storm uses
  `Usual`, which settles in the middle of the everyday wobble instead of at
  its floor, plus a short hold and the user's sensitivity setting.
- **Clapping close to the camera is seen as one hand, not two.** The palms
  overlap, so the tracker reports a single hand that drifts and snaps back
  with every clap. `Shake` in `gestures.py` counts those direction changes;
  the same shaking is a clap with open hands and a cheer with a fist. The
  two-hand rule (palms closing by a small distance) covers hands further away.
  The hand model (`hand_landmarker.task`) is optional: without it the worker
  logs a note and the three gestures stay off.
- **LUTs** are expanded once into a table with an entry for every 24-bit
  colour (about 67 MB while a LUT is selected), so grading a frame is a single
  lookup.
- **The worker is a three-stage pipeline** (`Feed` in `processor.py`). One
  thread reads the camera (which decodes a JPEG), one runs `Effects.sense`
  (face landmarks, person mask, hands), and the main thread runs
  `Effects.render` and writes the result. The models take about 14 ms and the
  effects 20 to 30 ms at 1080p, so one after the other they missed 30 fps;
  side by side they hold it, at the price of one frame of delay. `sense` and
  `render` therefore must not share state: what `sense` finds travels in a
  `Sensed` object, and a frame the models are too late for is dropped, never
  queued. `frame_ms` in the status file is the work of both halves added up,
  so it can exceed the frame interval while the rate holds.
- **Cost should not grow with the output size where the result is soft
  anyway.** The lighting maps are 320 pixels wide and the person mask is
  cleaned up at 640 (`matte.py`) at any output size, and both are enlarged as integers;
  skin smoothing blends in 8-bit arithmetic.
- **The person mask is decided, not used as it comes.** The model marks
  things close to a person (a chair, a lamp on the wall) as half person, and
  blending by that number lets the room shine through a replaced background.
  `matte.py` therefore calls everything either person or room, with a narrow
  soft edge, removes specks too small to be a hand, and measures "sure"
  against how sure the model is of the person as a whole, so poor light does
  not punch holes into them. Small changes are averaged over time; large ones
  count at once, or the room would show where somebody just left.
- **MediaPipe's audio support is kept out of the worker** by blocking the
  `sounddevice` import. It opened a connection to the sound server that the
  worker never used, and closing it at exit aborted the process when the
  sound server had restarted in between.
- **Auto-privacy only wakes a camera it put to sleep itself**
  (`AutoSleep` in `automation.rs`), and the camera takes about three seconds
  to report a sleep or wake, so `Core` trusts its own command for a few
  seconds before believing the camera again.
- **"In use" for auto-privacy** means another program holds the virtual
  camera or the camera's own device node (`Monitor` scans `/proc/*/fd`,
  leaving out this app and its child processes), or the window is open and
  was clicked, scrolled or typed in within `sleep_idle_minutes`. Pointer
  movement alone does not count, and neither does the window merely being
  open.
- **A camera that drops off USB can come back under another device node**
  (`/dev/video0` became `/dev/video1` on the test machine). `Core::tick`
  looks for it every two seconds while it is gone and, when it is back,
  restarts the effects worker with the new node: a worker that outlived the
  camera keeps waiting for the old one. This has not been tried with a real
  unplug since it was fixed.
- **Viewer detection** counts other processes of the same user that hold the
  virtual camera open, by reading `/proc/<pid>/fd`. It cannot see other
  users' processes.
- **The anonymiser is not a security feature.** It covers nothing until a
  face is first detected, and other programs reading the camera directly see
  the unfiltered picture.
- **A slow face swap does not slow the picture.** The model runs on a thread
  of its own (`FaceSwap._serve`). A frame waits 45 ms for its swap; after
  that the newest swapped face is pasted instead. It is kept in the model's
  aligned crop, so it is placed with the current frame's alignment and still
  follows the head. After a swap that missed the 45 ms the thread rests for
  1.5 times as long as the swap took (`OBSBOT_SWAP_REST` changes the factor):
  an integrated graphics chip shares its power budget with the processor, and
  swapping back to back cut the frame rate from 24 to 6 on an Iris Xe.
- **The server picks its runtime.** `swap_server.py` uses OpenVINO when it is
  installed and finds Intel graphics (224 ms a swap on an Iris Xe), else ONNX
  Runtime (DirectML; 510 ms on the same chip), else PyTorch as on Linux.
  `scripts\setup-face-swap.ps1` installs the first two into `.face-swap` in
  the checkout, because Python from the Microsoft Store redirects what it
  writes under `%LOCALAPPDATA%`.
- **Face swap runs in its own process.** The model needs PyTorch on the GPU;
  the worker's environment has MediaPipe instead, and loading both into one
  process got it killed on the test machine. `scripts/setup-face-swap.sh`
  builds the second environment in `<data dir>/neural` and records in
  `neural/env` whether the card needs `HSA_OVERRIDE_GFX_VERSION` (unlisted
  AMD cards do). The worker starts the server on first use and carries on
  without the swap while it loads (a few seconds) or if it fails. The model
  is converted from ONNX at start-up and runs at full precision: half
  precision produced NaNs. One swap is a round trip of about 28 ms on a
  Radeon RX 6700 XT; on the CPU it took about 360 ms, so there is no CPU
  fallback.
- **The animated photo does not wait for its model.** One picture takes about
  75 ms on a Radeon RX 6700 XT (motion 6, warping 26, generator 38), so
  `portrait.py` asks from a thread and the worker shows the newest finished
  picture at its own frame rate. Only head turn and expression are taken from
  the live face, relative to a resting pose (the first frame, or the one after
  *Reset pose*); position and size stay the photo's, and the turn is limited
  to 35° because the picture tears beyond that.
  With `portrait_body`, the person is cut out of the photo once (the selfie
  segmenter; the whole photo if it finds nobody) and the gap behind them is
  filled in roughly. Every frame, the shift and growth of the live face crop
  since the resting pose then lean, slide and enlarge that cut-out over the
  filled photo, anchored at the bottom edge so no gap opens there. This is
  done on the finished picture rather than in the model, whose square around
  the head is too small to move in; arms therefore only move with the body.
  The model's size is fixed
  (256 pixels in, 512 out), so a smaller output size does not make it faster.
  `scripts/setup-animated-photo.sh` fetches only LivePortrait's network
  definitions at a pinned commit, plus the weights; faces are found with
  MediaPipe instead of LivePortrait's own detector, whose models are not free
  for commercial use.
- **AMD and NVIDIA.** The model servers use whatever `torch.cuda` offers: the
  CUDA build on NVIDIA, the ROCm build on AMD. On ROCm, 3D convolutions are
  run as a few 2D ones (`sliced_conv3d`), which is several times faster there
  with the same result; on CUDA they are left alone. Both run in half
  precision. Nothing has been run on an NVIDIA card yet. `torch.compile`
  fails on ROCm, and channels-last and MIOpen's exhaustive search made no
  difference.
- Eye contact moves pixels, it does not repaint the eye, so it only covers
  small angles: the iris travels at most 0.7 of its radius, and the correction
  fades out when the gaze is far from the lens, the eye closes, or the head
  is turned far or is moving. Larger moves were tried and smear the iris. The
  target follows the head: turned to a side screen, the irises are moved
  off-centre, back towards the lens. The resting position of an
  iris differs between faces, hence the calibration; it applies to the
  largest face only.

## Adding an effect

1. Implement it in the matching worker module and call it from the right
   step of `Effects.apply`.
2. Add its key to `Settings` and the field lists in `processor.py`.
3. Add it to the catalogue and `EffectSettings` in
   `crates/obsbot-gui/src/effects.rs` (`to_config`, `from_config`, `active`,
   `clear`), and to its tab in `effects_ui.rs`.
4. Icons must exist in the bundled egui fonts; the glyph tests fail otherwise.
5. Extend the round-trip test in `effects.rs`, then run
   `cargo test --workspace` and `cargo clippy --workspace -- -D warnings`.
