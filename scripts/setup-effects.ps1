# Effects runtime for Windows: a Python environment and the MediaPipe models.
# The counterpart of setup-effects.sh.
$ErrorActionPreference = 'Stop'

$repoDir = Split-Path -Parent $PSScriptRoot
$venvDir = Join-Path $repoDir '.effects-venv'
$modelDir = Join-Path $repoDir 'effects\models'
$python = Join-Path $venvDir 'Scripts\python.exe'

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

Invoke-Checked 'python' @('-m', 'venv', $venvDir)
Invoke-Checked $python @('-m', 'pip', 'install', '--upgrade', 'pip')
Invoke-Checked $python @('-m', 'pip', 'install', '-r', (Join-Path $repoDir 'effects\requirements.txt'))

New-Item -ItemType Directory -Force -Path $modelDir | Out-Null
$models = @{
    'face_landmarker.task'    = 'https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task'
    'selfie_segmenter.tflite' = 'https://storage.googleapis.com/mediapipe-models/image_segmenter/selfie_segmenter/float16/1/selfie_segmenter.tflite'
    'hand_landmarker.task'    = 'https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task'
}
foreach ($name in $models.Keys) {
    Invoke-WebRequest -Uri $models[$name] -OutFile (Join-Path $modelDir $name) -UseBasicParsing
}

Write-Host "Effects runtime installed in $venvDir"
