[CmdletBinding()]
param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$venv = Join-Path $root ".venv"

& $Python -m venv $venv
if ($LASTEXITCODE -ne 0) {
    throw "Could not create the Python virtual environment."
}

$venvPython = Join-Path $venv "Scripts\python.exe"
& $venvPython -m pip install --disable-pip-version-check -r (Join-Path $root "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Could not install the Python dependencies."
}

Write-Host "Ready. Start with: .\start-live.ps1"
