# Install the optional runtime for the animated photo effect on Windows:
# PyTorch for NVIDIA graphics cards (a download of several gigabytes) and the
# LivePortrait model, about 500 MB, into .face-swap in this checkout, next to
# the face swap if that is installed. No administrator needed. The
# counterpart of setup-animated-photo.sh.
#
#   scripts\setup-animated-photo.ps1            install
#   scripts\setup-animated-photo.ps1 -Remove    delete it again
#
# Needs an NVIDIA graphics card: PyTorch drives no other kind on Windows.
# LivePortrait's code and weights are MIT licensed. Only animate photos of
# people who agreed to it.
#
# Environment:
#   TORCH_INDEX   pip index for PyTorch, if the default does not suit the card
param(
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'

# The LivePortrait version whose network code the effect was written against.
$commit = '9b294b3d0536135442ea73cb01e6cb3ca7029dd3'
$weightsUrl = 'https://huggingface.co/KwaiVGI/LivePortrait/resolve/main/liveportrait'
$torchIndex = if ($env:TORCH_INDEX) { $env:TORCH_INDEX } else { 'https://download.pytorch.org/whl/cu132' }

# Not under %LOCALAPPDATA%: Python from the Microsoft Store quietly redirects
# what it writes there to a place no other program looks in.
$neuralDir = Join-Path (Split-Path -Parent $PSScriptRoot) '.face-swap'
$codeDir = Join-Path $neuralDir 'liveportrait'
$weightsDir = Join-Path $neuralDir 'models\liveportrait'
$python = Join-Path $neuralDir 'venv\Scripts\python.exe'

if ($Remove) {
    foreach ($dir in $codeDir, $weightsDir) {
        if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
    }
    Write-Host 'Removed the animated photo model'
    # The environment goes too once no effect's models are left in it.
    $models = Join-Path $neuralDir 'models'
    if ((Test-Path $neuralDir) -and -not (Test-Path $models -PathType Container |
            Where-Object { $_ -and (Get-ChildItem $models | Select-Object -First 1) })) {
        Remove-Item -Recurse -Force $neuralDir
        Write-Host "Removed $neuralDir"
    }
    exit 0
}

$cards = (Get-CimInstance Win32_VideoController).Name
if (-not ($cards -match 'NVIDIA') -and -not $env:TORCH_INDEX) {
    Write-Host "No NVIDIA graphics card was found ($($cards -join ', ')); this effect needs one."
    exit 1
}

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

New-Item -ItemType Directory -Force -Path $weightsDir | Out-Null
if (-not (Test-Path $python)) {
    Invoke-Checked 'python' @('-m', 'venv', (Join-Path $neuralDir 'venv'))
}
Write-Host 'Installing PyTorch (this is the big download)...'
Invoke-Checked $python @('-m', 'pip', 'install', '--quiet', '--upgrade', 'pip')
# torchvision has to come from the same index as torch or the two do not load together.
Invoke-Checked $python @('-m', 'pip', 'install', '--quiet', 'torch', 'torchvision', '--index-url', $torchIndex)
Invoke-Checked $python @('-m', 'pip', 'install', '--quiet', 'numpy')

Write-Host 'Downloading the model...'
# Without the progress bar a large download is many times faster.
$ProgressPreference = 'SilentlyContinue'
if (-not (Test-Path (Join-Path $codeDir 'src\modules'))) {
    # Only the network definitions are needed, not the rest of the project.
    $archive = Join-Path $neuralDir 'liveportrait.zip'
    Invoke-WebRequest -UseBasicParsing -OutFile $archive `
        -Uri "https://github.com/KwaiVGI/LivePortrait/archive/$commit.zip"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($archive)
    try {
        $root = "LivePortrait-$commit/"
        foreach ($entry in $zip.Entries) {
            $inside = $entry.FullName.Substring([Math]::Min($root.Length, $entry.FullName.Length))
            if (-not $entry.Name -or -not ($inside.StartsWith('src/modules/') -or $inside -eq 'LICENSE')) { continue }
            $target = Join-Path $codeDir ($inside -replace '/', '\')
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
        }
    } finally {
        $zip.Dispose()
    }
    Remove-Item $archive
}
$files = @(
    'base_models/appearance_feature_extractor.pth', 'base_models/motion_extractor.pth',
    'base_models/warping_module.pth', 'base_models/spade_generator.pth',
    'retargeting_models/stitching_retargeting_module.pth'
)
foreach ($file in $files) {
    $target = Join-Path $weightsDir (Split-Path -Leaf $file)
    if (-not (Test-Path $target) -or (Get-Item $target).Length -eq 0) {
        Invoke-WebRequest -UseBasicParsing -OutFile "$target.part" -Uri "$weightsUrl/$file"
        Move-Item -Force "$target.part" $target
    }
}

# Check that PyTorch really runs on the graphics card.
$probe = 'import torch; x = torch.randn(1, 8, 32, 32, device="cuda"); torch.nn.Conv2d(8, 8, 3).cuda()(x).sum().item()'
& $python -c $probe 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'PyTorch could not run on this graphics card, so the effect will not work.'
    Write-Host "The runtime stays in $neuralDir; remove it with: scripts\setup-animated-photo.ps1 -Remove"
    exit 1
}

Write-Host "Animated photo runtime installed in $neuralDir"
Write-Host 'Switch it on under Effects > Funny > Animated photo.'
