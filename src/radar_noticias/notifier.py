"""Notificação nativa do Windows (Toast Notification) quando o relatório das 19h15 fica pronto."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

logger = logging.getLogger(__name__)


def send_windows_toast(title: str, message: str, report_path: Path | None = None) -> bool:
    """Dispara notificação nativa do Windows (WinRT Toast) com fallback silencioso para NotifyIcon."""
    safe_title = xml_escape(title)
    safe_msg = xml_escape(message)
    path_line = xml_escape(str(report_path)) if report_path else ""

    ps_script = f"""
$ErrorActionPreference = 'Stop'
try {{
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

    $xml = @"
<toast duration="long">
  <visual>
    <binding template="ToastGeneric">
      <text>{safe_title}</text>
      <text>{safe_msg}</text>
      <text>{path_line}</text>
    </binding>
  </visual>
</toast>
"@
    $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml($xml)
    $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
    # AppUserModelId padrão do PowerShell no Windows para exibição imediata na Central de Ações
    $appId = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
    $notifier.Show($toast)
    Write-Output 'TOAST_OK'
}} catch {{
    try {{
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $notify = New-Object System.Windows.Forms.NotifyIcon
        $notify.Icon = [System.Drawing.SystemIcons]::Information
        $notify.BalloonTipIcon = 'Info'
        $notify.BalloonTipTitle = '{title.replace("'", "''")}'
        $notify.BalloonTipText = '{message.replace("'", "''")}'
        $notify.Visible = $true
        $notify.ShowBalloonTip(8000)
        Start-Sleep -Seconds 3
        $notify.Dispose()
        Write-Output 'BALLOON_OK'
    }} catch {{
        Write-Error $_.Exception.Message
        exit 1
    }}
}}
"""
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode == 0:
            logger.info("Notificação do Windows enviada (%s).", res.stdout.strip())
            return True
        logger.warning("Não foi possível exibir notificação Toast: %s", res.stderr.strip())
        return False
    except Exception as exc:
        logger.warning("Erro ao disparar notificação Windows: %s", exc)
        return False
