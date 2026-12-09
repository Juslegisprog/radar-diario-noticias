# Rotina unificada para a Automação das 19h00 (BRT) — Coleta multifonte + Curadoria + Entrega MD/PDF + Toast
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
$TranscriptLog = Join-Path $LogsDir "automation_19h_$DateStamp.log"

"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Iniciando automação diária das 19h00..." | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
$Output = & $PythonExe -W ignore -m radar_noticias.cli run-all 2>&1
$ExitCode = $LASTEXITCODE
$Output | ForEach-Object { "$_" } | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Finalizado com código $ExitCode." | Out-File -FilePath $TranscriptLog -Append -Encoding utf8

# Publicação automática no GitHub Pages (quando repositório Git estiver configurado)
if ($ExitCode -eq 0 -and (Test-Path -LiteralPath (Join-Path $ProjectRoot ".git"))) {
    $HasRemote = (git remote 2>$null)
    if ($HasRemote) {
        git add data/radar_latest.json data/indice.json data/historico/ 2>$null
        git commit -m "chore: atualiza dados do Radar Diário ($DateStamp)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            git push 2>&1 | Out-File -FilePath $TranscriptLog -Append -Encoding utf8
        }
    }
}

# Exibe resumo estruturado no stdout para leitura direta pelo agente da automação
$Output | ForEach-Object { Write-Output "$_" }
exit $ExitCode
