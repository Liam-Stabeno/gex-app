"""
The WAKE PC switch: wake_task.py (the 'GEXDashboard Wake' task), its /api/wake route and
keep_awake.py. PowerShell is stubbed: nothing here touches the real Task Scheduler.

Run from the project root:   python -m pytest tests/test_wake_task.py -q
"""
import base64
import json
import sys
import threading
from datetime import time as dtime
from pathlib import Path

import pytest
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import routes  # noqa: E402
import wake_task  # noqa: E402

POWERCFG = """Power Setting GUID: bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d  (Allow wake timers)
      Possible Setting Index: 000
      Possible Setting Index: 001
      Possible Setting Index: 002
    Current AC Power Setting Index: 0x0000000{ac}
    Current DC Power Setting Index: 0x00000000
"""


@pytest.fixture
def ps(monkeypatch):
    """Stub PowerShell: records each script; answers status queries from `state`."""
    calls, state = [], {"exists": True, "enabled": True, "at": "2026-12-08T06:10:00", "main_at": "2026-06-01T06:14:00"}

    def fake(script, timeout=30):
        calls.append(script)
        if "ConvertTo-Json" in script:
            return json.dumps(state)
        if ".Triggers[0].StartBoundary" in script:
            return state["main_at"]
        return ""
    monkeypatch.setattr(wake_task, "_ps", fake)
    monkeypatch.setattr(wake_task, "wake_timers", lambda: "on")
    return calls, state


def test_wake_timers_from_powercfg():
    assert wake_task._parse_wake_timers(POWERCFG.format(ac=1)) == "on"
    assert wake_task._parse_wake_timers(POWERCFG.format(ac=0)) == "off"
    assert wake_task._parse_wake_timers(POWERCFG.format(ac=2)) == "important", "Windows' own timers only"
    assert wake_task._parse_wake_timers("") is None


def test_wakes_ahead_of_the_apps_start():
    assert wake_task.wake_at(dtime(6, 14)) == dtime(6, 10)
    assert wake_task.wake_at(None) == dtime(6, 10), "the GEXDashboard task unreadable: its usual time"
    assert wake_task._time_of("2026-06-01T06:14:00-07:00") == dtime(6, 14)
    assert wake_task._time_of(None) is None and wake_task._time_of("garbage") is None


def test_status(ps):
    _, state = ps
    s = wake_task.status()
    assert s["on"] is True and s["at"] == "06:10" and s["main_at"] == "06:14" and s["wake_timers"] == "on"
    assert s["at_et"] and s["main_at_et"]
    state["enabled"] = False                       # disabled, or "wake to run" turned off in Task Scheduler
    assert wake_task.status()["on"] is False
    state.update(exists=False, enabled=False, at=None)
    assert wake_task.status() == {**s, "on": False, "at": None, "at_et": None}


def test_on_registers_its_own_task_mon_fri_with_wake(ps):
    calls, _ = ps
    assert wake_task.set_wake(True)["on"] is True
    reg = next(c for c in calls if "Register-ScheduledTask" in c)
    assert f"-TaskName '{wake_task.TASK}'" in reg and "-WakeToRun" in reg
    assert "Monday,Tuesday,Wednesday,Thursday,Friday" in reg and "'06:10:00'" in reg
    assert "keep_awake.py" in reg and "pythonw" in reg.lower()
    assert "-LogonType Interactive -RunLevel Limited" in reg, "as you, no admin"
    for c in calls:                                # the GEXDashboard task itself is only read
        assert "Set-ScheduledTask" not in c and "Unregister-ScheduledTask" not in c
        assert f"-TaskName '{wake_task.MAIN_TASK}'" not in c or c.lstrip().startswith("(Get-ScheduledTask") or "Get-ScheduledTask -TaskName 'GEXDashboard' -ErrorAction" in c


def test_off_disables_only_the_wake_task(ps):
    calls, state = ps
    state["enabled"] = False
    assert wake_task.set_wake(False)["on"] is False
    off = [c for c in calls if "Disable-ScheduledTask" in c]
    assert len(off) == 1 and f"Disable-ScheduledTask -TaskName '{wake_task.TASK}'" in off[0]
    assert not any("Register-ScheduledTask" in c or "Unregister" in c for c in calls), "disabled, not deleted"


def test_powershell_gets_the_script_encoded(monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "ok\n", ""

    def run(args, **kw):
        seen["args"] = args
        return Done()
    monkeypatch.setattr(wake_task.subprocess, "run", run)
    script = "Get-ScheduledTask -TaskName 'GEXDashboard Wake' | Out-Null; \"quoted\""
    assert wake_task._ps(script) == "ok"
    assert seen["args"][-2] == "-EncodedCommand"
    assert base64.b64decode(seen["args"][-1]).decode("utf-16-le") == script, "no quoting to go wrong"

    class Failed:
        returncode, stdout, stderr = 1, "", "Access is denied.\nmore"
    monkeypatch.setattr(wake_task.subprocess, "run", lambda args, **kw: Failed())
    with pytest.raises(RuntimeError, match="Access is denied"):
        wake_task._ps("x")


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    routes.init({}, {}, threading.Lock())
    routes.register(app)
    seen = []
    monkeypatch.setattr(wake_task, "status", lambda: {"on": False})
    monkeypatch.setattr(wake_task, "set_wake", lambda on: seen.append(on) or {"on": on})
    return app.test_client(), seen


def test_route(client):
    c, seen = client
    assert c.get("/api/wake").get_json() == {"on": False}
    assert c.post("/api/wake", json={"on": True}).get_json() == {"on": True} and seen == [True]
    assert c.post("/api/wake", data={"on": "true"}).status_code == 400, "a form post (another site) is refused"
    assert c.post("/api/wake", data='{"on": false}', content_type="text/plain").status_code == 400
    assert c.post("/api/wake", json={"on": "yes"}).status_code == 400
    assert seen == [True]


def test_route_reports_errors(client, monkeypatch):
    c, _ = client

    def boom(on):
        raise RuntimeError("Access is denied.")
    monkeypatch.setattr(wake_task, "set_wake", boom)
    r = c.post("/api/wake", json={"on": True})
    assert r.status_code == 500 and r.get_json() == {"error": "Access is denied."}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_keep_awake_holds_the_system(monkeypatch):
    import ctypes
    import keep_awake
    got = []
    monkeypatch.setattr(ctypes.windll.kernel32, "SetThreadExecutionState", lambda flags: got.append(flags) or 1)
    monkeypatch.setattr(keep_awake.time, "sleep", lambda s: got.append(s))
    assert keep_awake.main(600) is True
    assert got == [0x80000001, 600], "ES_CONTINUOUS | ES_SYSTEM_REQUIRED, then hold"
