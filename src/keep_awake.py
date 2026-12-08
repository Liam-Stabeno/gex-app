"""
keep_awake.py — keeps Windows awake for a few minutes, then exits.

Run by the 'GEXDashboard Wake' task (wake_task.py) right after it wakes the PC: on a wake
with nobody at the keyboard Windows goes back to sleep after about 2 minutes, before the
GEXDashboard task's start a few minutes later. Once the dashboard runs it keeps the PC
awake itself (dashboard._keep_awake).

    pythonw src/keep_awake.py [seconds]      (default 600)
"""
import ctypes
import sys
import time

ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
HOLD_SEC = 600


def main(secs: float = HOLD_SEC) -> bool:
    """Hold the system awake for secs; True if Windows took the request."""
    ok = bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
    time.sleep(secs)
    return ok


if __name__ == '__main__':
    main(float(sys.argv[1]) if len(sys.argv) > 1 else HOLD_SEC)
