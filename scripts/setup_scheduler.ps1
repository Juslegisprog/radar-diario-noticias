# Configura os dois agendamentos diários persistentes no Windows Task Scheduler
# Horários (America/Sao_Paulo): 18h00 (coleta) e 19h15 (entrega do relatório)
# Executa todos os dias (inclusive sábados, domingos e feriados), sem depender do Antigravity.

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$CollectScript = Join-Path $ProjectRoot "scripts\run_collect_18h.ps1"
$PublishScript = Join-Path $ProjectRoot "scripts\run_publish_19h15.ps1"

$TaskCollectName = "RadarDiarioNoticias_Coleta_18h00"
$TaskPublishName = "RadarDiarioNoticias_Entrega_19h15"

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 5)

# Tarefa 1: Coleta às 18h00 (todos os dias)
$ActionCollect = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$CollectScript`"" `
    -WorkingDirectory $ProjectRoot

$TriggerCollect = New-ScheduledTaskTrigger -Daily -At "18:00"

Register-ScheduledTask `
    -TaskName $TaskCollectName `
    -Action $ActionCollect `
    -Trigger $TriggerCollect `
    -Settings $Settings `
    -Description "Radar Diário de Notícias: coleta multifonte diária às 18h00 (BRT) com validação rigorosa de 48h." `
    -Force | Out-Null

# Tarefa 2: Finalização e entrega às 19h15 (todos os dias)
$ActionPublish = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PublishScript`"" `
    -WorkingDirectory $ProjectRoot

$TriggerPublish = New-ScheduledTaskTrigger -Daily -At "19:15"

Register-ScheduledTask `
    -TaskName $TaskPublishName `
    -Action $ActionPublish `
    -Trigger $TriggerPublish `
    -Settings $Settings `
    -Description "Radar Diário de Notícias: curadoria editorial, geração MD/PDF e notificação Toast às 19h15 (BRT)." `
    -Force | Out-Null

Write-Output "Tarefas agendadas configuradas com sucesso:"
Get-ScheduledTask -TaskName $TaskCollectName, $TaskPublishName | ForEach-Object {
    $info = Get-ScheduledTaskInfo -TaskName $_.TaskName
    [PSCustomObject]@{
        TaskName      = $_.TaskName
        State         = $_.State
        NextRunTime   = $info.NextRunTime
        LastRunTime   = $info.LastRunTime
        LastTaskResult = $info.LastTaskResult
    }
} | Format-Table -AutoSize
