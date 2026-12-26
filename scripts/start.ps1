# Industrial Device Simulator Studio - Windows One-Click Launcher
param(
    [string]$BindHost = $(if ($env:SIM_HOST) { $env:SIM_HOST } else { "127.0.0.1" }),
    [int]$Port = $(if ($env:SIM_PORT) { [int]$env:SIM_PORT } else { 8090 }),
    [string]$StateFile = $(if ($env:SIM_STATE_FILE) { $env:SIM_STATE_FILE } else { "data/device_simulator_fleet.json" })
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    $VenvDir = Join-Path $RepoRoot ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"

    if (-not (Test-Path $VenvPython)) {
        Write-Host "[ind-ops-sim] Creating virtual environment in .venv..." -ForegroundColor Cyan
        python -m venv $VenvDir
        & $VenvPython -m pip install --upgrade pip
        & $VenvPython -m pip install -e .
    }

    Write-Host "[ind-ops-sim] Starting Industrial Device Simulator Studio at http://$($BindHost):$Port" -ForegroundColor Green
    & $VenvPython -m device_simulator --host $BindHost --port $Port --state-file $StateFile
}
finally {
    Pop-Location
}
