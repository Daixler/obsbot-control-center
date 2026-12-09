# Install the optional runtime for the face-swap effect on Windows: OpenVINO
# (for Intel graphics), ONNX Runtime with DirectML (for any other card) and
# two model files, about 800 MB in all, into .face-swap in this checkout. No
# administrator needed. The counterpart of setup-face-swap.sh.
#
#   scripts\setup-face-swap.ps1 -AcceptModelLicense   install
#   scripts\setup-face-swap.ps1 -Remove               delete it again
#
# The models (inswapper_128 and the buffalo_l face recognition model, both
# from the InsightFace project) are licensed for NON-COMMERCIAL RESEARCH USE
# ONLY. Only swap in faces you have the right to use.
param(
    [switch]$AcceptModelLicense,
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'

# Not under %LOCALAPPDATA%: Python from the Microsoft Store quietly redirects
# what it writes there to a place no other program looks in.
$neuralDir = Join-Path (Split-Path -Parent $PSScriptRoot) '.face-swap'
$modelDir = Join-Path $neuralDir 'models'
$python = Join-Path $neuralDir 'venv\Scripts\python.exe'

if ($Remove) {
    if (Test-Path $neuralDir) { Remove-Item -Recurse -Force $neuralDir }
    Write-Host "Removed $neuralDir"
    exit 0
}
if (-not $AcceptModelLicense) {
    Get-Content $PSCommandPath | Select-Object -Skip 8 -First 3 | ForEach-Object { $_ -replace '^# ?', '' }
    Write-Host ''
    Write-Host 'Run again with -AcceptModelLicense to install.'
    exit 1
}

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

New-Item -ItemType Directory -Force -Path $modelDir | Out-Null
Invoke-Checked 'python' @('-m', 'venv', (Join-Path $neuralDir 'venv'))
Write-Host 'Installing OpenVINO and ONNX Runtime...'
Invoke-Checked $python @('-m', 'pip', 'install', '--quiet', '--upgrade', 'pip')
Invoke-Checked $python @('-m', 'pip', 'install', '--quiet', 'onnxruntime-directml', 'openvino', 'onnx', 'numpy')

Write-Host 'Downloading the models...'
# Without the progress bar a large download is many times faster.
$ProgressPreference = 'SilentlyContinue'
$swapper = Join-Path $modelDir 'inswapper_128.onnx'
if (-not (Test-Path $swapper) -or (Get-Item $swapper).Length -eq 0) {
    Invoke-WebRequest -UseBasicParsing -OutFile $swapper `
        -Uri 'https://huggingface.co/ezioruan/inswapper_128.onnx/resolve/main/inswapper_128.onnx'
}
$embedder = Join-Path $modelDir 'w600k_r50.onnx'
if (-not (Test-Path $embedder) -or (Get-Item $embedder).Length -eq 0) {
    $archive = Join-Path $neuralDir 'buffalo_l.zip'
    Invoke-WebRequest -UseBasicParsing -OutFile $archive `
        -Uri 'https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip'
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($archive)
    try {
        $entry = $zip.Entries | Where-Object { $_.Name -eq 'w600k_r50.onnx' } | Select-Object -First 1
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $embedder, $true)
    } finally {
        $zip.Dispose()
    }
    Remove-Item $archive
}

Write-Host "Face-swap runtime installed in $neuralDir"
Write-Host 'Switch it on under Effects > Funny > Face swap.'
