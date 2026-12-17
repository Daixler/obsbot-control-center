# Run the effects on Windows and publish them as "OBSBOT Virtual Camera".
#
# The control center is not available on Windows yet, so the effects are
# chosen in a settings file: one `key=value` per line, re-read whenever the
# file is saved. docs/effects.md lists the keys.
#
#   scripts\run-effects.ps1                    # camera 0, 1280x720, 30 fps
#   scripts\run-effects.ps1 -Camera 1 -Width 1920 -Height 1080
#   scripts\run-effects.ps1 -Camera clip.mp4   # a video file instead of a camera
param(
    [string]$Camera = '0',
    [int]$Width = 1280,
    [int]$Height = 720,
    [int]$Fps = 30,
    # Not under %APPDATA%: Python from the Microsoft Store is shown a private
    # copy of that folder and would never see the file being edited.
    [string]$Config = (Join-Path $env:USERPROFILE '.obsbot-control-center\effects.conf')
)
$ErrorActionPreference = 'Stop'

$repoDir = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repoDir '.effects-venv\Scripts\python.exe'
$modelDir = Join-Path $repoDir 'effects\models'
if (-not (Test-Path $python) -or -not (Test-Path (Join-Path $modelDir 'face_landmarker.task'))) {
    throw 'The effects runtime is missing. Run scripts\setup-effects.ps1 first.'
}

$configDir = Split-Path -Parent $Config
New-Item -ItemType Directory -Force -Path $configDir | Out-Null
if (-not (Test-Path $Config)) {
    # A gentle start: blurred background and a light colour grade.
    [IO.File]::WriteAllLines($Config, [string[]]@(
        'background=blur'
        'blur=0.55'
        'look=golden'
        'look_strength=0.5'
    ))
    Write-Host "Created $Config - edit it while this runs to change the effects."
}

$arguments = @(
    (Join-Path $repoDir 'effects\processor.py')
    '--input', $Camera
    '--config', $Config
    '--status', (Join-Path $configDir 'effects.status')
    '--model-dir', $modelDir
    '--width', $Width, '--height', $Height, '--fps', $Fps
    '--output', 'OBSBOT Virtual Camera'
)

Write-Host 'Effects running. Pick "OBSBOT Virtual Camera" in your video app; Ctrl+C stops.'
& $python @arguments
