# Rotina agendada das 19h15 (BRT) — Consolidação editorial, geração MD/PDF e notificação Toast
$ErrorActionPreference = "Continue"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

$env:PYTHONPATH = Join-Path $ProjectRoot "src"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONWARNINGS = "ignore"

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Error "Ambiente virtual não encontrado em $PythonExe"
    exit 1
}

$LogsDir = Join-Path $ProjectRoot "logs"
if (-not (Test-Path -LiteralPath $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
}

$DateStamp = Get-Date -Format "yyyy-MM-dd"
$TranscriptLog = Join-Path $LogsDir "scheduler_19h15_$DateStamp.log"

"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Iniciando geração/entrega agendada das 19h15..." | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
& $PythonExe -W ignore -m radar_noticias.cli publish 2>&1 | ForEach-Object { "$_" } | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
$ExitCode = $LASTEXITCODE
"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Finalizado com código $ExitCode." | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
exit $ExitCode
