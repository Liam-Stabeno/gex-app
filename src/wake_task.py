"""
wake_task.py — the dashboard's WAKE PC switch: a Windows task that wakes the PC before the
app's daily start.

The GEXDashboard task starts the app every day (06:14 local, 09:14 ET) but can't wake a
sleeping PC, and it was registered from an admin prompt, so neither you nor the app can
turn on its own "wake to run" (Access is denied, 2026-12-08). So the switch keeps a second
task of its own instead, 'GEXDashboard Wake', registered as you (no admin):

  - Mon-Fri, WAKE_LEAD_MIN before the GEXDashboard task's time (read from that task), with
    "wake the computer to run this task" on;
  - runs keep_awake.py, which holds the PC awake for 10 minutes so the start happens
    (on an unattended wake Windows sleeps again after ~2 minutes).

Off disables it (it isn't deleted). It only wakes the PC when Windows allows wake timers
(Power Options > Sleep > Allow wake timers, plugged in): status() reports that setting.

Public API:
    status()          -> {'on', 'at', 'at_et', 'main_at', 'wake_timers'}
    set_wake(on)      -> status() after the change
"""
import base64
import json
import os
import subprocess
import sys
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TASK      = 'GEXDashboard Wake'
MAIN_TASK = 'GEXDashboard'
WAKE_LEAD_MIN = 4               # wake this long before the app's start
MAIN_AT_DEFAULT = dtime(6, 14)  # if the GEXDashboard task can't be read
ET = ZoneInfo('America/New_York')
_SRC = os.path.dirname(os.path.abspath(__file__))
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # the app runs with its console hidden


def _ps(script: str, timeout: float = 30) -> str:
    """Run a PowerShell script (sent encoded: no quoting trouble) and return its output."""
    enc = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', enc],
                       capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[0] if (r.stderr or r.stdout).strip()
                           else f'powershell exited {r.returncode}')
    return r.stdout.strip()


def _parse_wake_timers(powercfg_out: str) -> str | None:
    """'on' / 'off' / 'important' (Windows' own only: not enough for a task) from
    `powercfg /q SCHEME_CURRENT SUB_SLEEP RTCWAKE`, plugged in. None if it can't tell."""
    for line in powercfg_out.splitlines():
        if 'Current AC Power Setting Index' in line:
            try:
                return {0: 'off', 1: 'on', 2: 'important'}.get(int(line.split(':')[-1].strip(), 16))
            except ValueError:
                return None
    return None


def wake_timers() -> str | None:
    try:
        r = subprocess.run(['powercfg', '/q', 'SCHEME_CURRENT', 'SUB_SLEEP', 'RTCWAKE'], capture_output=True,
                           text=True, timeout=15, creationflags=_NO_WINDOW)
        return _parse_wake_timers(r.stdout)
    except (OSError, subprocess.SubprocessError):
        return None


def _time_of(boundary: str | None) -> dtime | None:
    """A trigger's StartBoundary ('2026-06-01T06:14:00', maybe with an offset) -> its local time of day."""
    try:
        return datetime.fromisoformat(boundary[:19]).time() if boundary else None
    except ValueError:
        return None


def wake_at(main_at: dtime | None) -> dtime:
    """The wake time: WAKE_LEAD_MIN before the app's start."""
    start = datetime.combine(date(2000, 1, 3), main_at or MAIN_AT_DEFAULT)
    return (start - timedelta(minutes=WAKE_LEAD_MIN)).time()


def _et(t: dtime | None) -> str | None:
    """A local time of day today, as HH:MM ET (this PC runs on Pacific time)."""
    if t is None:
        return None
    return datetime.combine(date.today(), t).astimezone().astimezone(ET).strftime('%H:%M')


_STATUS_PS = f"""
$w = Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue
$m = Get-ScheduledTask -TaskName '{MAIN_TASK}' -ErrorAction SilentlyContinue
[pscustomobject]@{{
  exists  = [bool]$w
  enabled = [bool]($w -and $w.State -ne 'Disabled' -and $w.Settings.WakeToRun)
  at      = if ($w) {{ $w.Triggers[0].StartBoundary }} else {{ $null }}
  main_at = if ($m) {{ $m.Triggers[0].StartBoundary }} else {{ $null }}
}} | ConvertTo-Json -Compress
"""


def status() -> dict:
    s = json.loads(_ps(_STATUS_PS) or '{}')
    at, main_at = _time_of(s.get('at')), _time_of(s.get('main_at'))
    on = bool(s.get('exists') and s.get('enabled'))
    return {'on': on, 'at': at.strftime('%H:%M') if at else None, 'at_et': _et(at),
            'main_at': main_at.strftime('%H:%M') if main_at else None, 'main_at_et': _et(main_at),
            'wake_timers': wake_timers()}


def _pythonw() -> str:
    exe = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')   # no console window at 6 am
    return exe if os.path.exists(exe) else sys.executable


def _register_ps(at: dtime) -> str:
    script = os.path.join(_SRC, 'keep_awake.py')
    return f"""
$a = New-ScheduledTaskAction -Execute '{_pythonw()}' -Argument '"{script}" 600' -WorkingDirectory '{os.path.dirname(_SRC)}'
$t = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At ([datetime]::Today.Add([timespan]'{at.strftime('%H:%M')}:00'))
$s = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
$p = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName '{TASK}' -Description 'Wakes the PC before the GEXDashboard task starts the app (the dashboard WAKE PC switch: src/wake_task.py)' -Action $a -Trigger $t -Settings $s -Principal $p -Force | Out-Null
"""


def set_wake(on: bool) -> dict:
    """On: (re)register the wake task at WAKE_LEAD_MIN before the GEXDashboard task's time,
    enabled. Off: disable it."""
    if on:
        main = _time_of(_ps(f"(Get-ScheduledTask -TaskName '{MAIN_TASK}' -ErrorAction SilentlyContinue).Triggers[0].StartBoundary"))
        _ps(_register_ps(wake_at(main)))
    else:
        _ps(f"if (Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue) "
            f"{{ Disable-ScheduledTask -TaskName '{TASK}' | Out-Null }}")
    return status()
