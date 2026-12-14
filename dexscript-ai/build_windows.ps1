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
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name "DexScript AI" run.py

Write-Host ""
Write-Host "Build complete: $PSScriptRoot\dist\DexScript AI"
Write-Host "Copy the entire output folder for the portable edition."
