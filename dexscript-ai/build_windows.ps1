param(
    [switch]$Clean
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw "Python launcher 'py' was not found. Install Python 3.11 or 3.12 first."
}

$pythonVersion = $null
foreach ($candidate in @("3.12", "3.11")) {
    & py "-$candidate" --version *> $null
    if ($LASTEXITCODE -eq 0) { $pythonVersion = $candidate; break }
}
if (-not $pythonVersion) {
    throw "Python 3.11 or 3.12 is required to build DexScript AI."
}

if ($Clean) {
    Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue
}

& py "-$pythonVersion" -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "DexScript AI tests failed." }

& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name "DexScript AI" run.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

$portableZip = Join-Path $PSScriptRoot "dist\DexScriptAI-Portable.zip"
Compress-Archive -Path (Join-Path $PSScriptRoot "dist\DexScript AI\*") -DestinationPath $portableZip -Force

$iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue
if ($iscc) {
    & $iscc.Source (Join-Path $PSScriptRoot "installer\DexScriptAI.iss")
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup installer build failed." }
    Write-Host "Installer created under dist\installer."
} else {
    Write-Host "Inno Setup was not found. Portable ZIP was created; install Inno Setup to build the installer edition."
}

Write-Host ""
Write-Host "Portable application: $PSScriptRoot\dist\DexScript AI"
Write-Host "Portable ZIP: $portableZip"
