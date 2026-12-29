"""
notify.py — A Windows notification (bottom right, with its sound), over whatever is in front.

Shown through PowerShell, which Windows already knows as an app, so nothing has to be
installed. It is quiet when Windows' Do not disturb is on.
"""
import os
import subprocess
import threading

_APP = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
# the words come in through the environment and are set as text, never pasted into the script
_SCRIPT = r'''
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
$t.Item(0).InnerText = $env:GEX_TITLE
$t.Item(1).InnerText = $env:GEX_LINE
$n = [Windows.UI.Notifications.ToastNotification]::new($x)
$n.ExpirationTime = [DateTimeOffset]::Now.AddMinutes(10)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:GEX_APP).Show($n)
'''


def show(title: str, line: str) -> bool:
    """True when Windows took it."""
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', _SCRIPT],
                           env={**os.environ, 'GEX_TITLE': title, 'GEX_LINE': line, 'GEX_APP': _APP},
                           capture_output=True, text=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError) as e:
        print(f'[notify] {e}')
        return False
    if r.returncode or r.stderr.strip():
        print(f'[notify] {r.stderr.strip()[:200]}')
        return False
    return True


def windows(title: str, line: str):
    """show(), without waiting for it (PowerShell takes about a second)."""
    threading.Thread(target=show, args=(title, line), daemon=True).start()
