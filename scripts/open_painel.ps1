$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

Write-Host "Iniciando servidor local do Painel Radar Diário em http://127.0.0.1:8765/web/"
Start-Process "http://127.0.0.1:8765/web/"
& $PythonExe -m http.server 8765 --bind 127.0.0.1
