"""Desktop windows kept where they can be reached, and the control panel's Schwab login
(desktop/gexdash.py)."""
import io
import json
import os
import subprocess
import sys
import types

import pytest

sys.modules.setdefault('webview', types.ModuleType('webview'))   # only in desktop\.venv
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'desktop'))
import gexdash

# this PC on 2026-12-11: the main 2560 x 1440 monitor, a second one to its left (work areas)
MAIN = (0, 0, 2560, 1392, True)
LEFT = (-2560, 0, 0, 1392, False)


def test_the_window_lost_on_12_11_is_brought_back():
    # the control panel's restore place: x 3728, right of everything
    new = gexdash.reachable_place(3728, 176, 5022, 879, [MAIN, LEFT], (1500, 40))
    assert new == (1246, 40, 1246 + 1294, 40 + 703)      # its default x, pulled left to fit the screen
    l, t, r, b = new
    assert gexdash.title_bar_reachable(l, t, r, b, [MAIN, LEFT])


def test_a_window_that_can_be_reached_stays():
    assert gexdash.reachable_place(48, 111, 1448, 693, [MAIN, LEFT], (40, 40)) is None
    assert gexdash.reachable_place(-1500, 200, -300, 900, [MAIN, LEFT], (40, 40)) is None   # on the left one
    assert gexdash.reachable_place(-15, 26, 929, 893, [MAIN, LEFT], (40, 40)) is None       # across the seam
    assert gexdash.reachable_place(2400, 300, 3400, 900, [MAIN, LEFT], (40, 40)) is None    # 160 px still on


def test_a_title_bar_off_the_top_or_too_little_showing_is_moved():
    assert gexdash.reachable_place(100, -400, 900, 300, [MAIN], (40, 40)) == (40, 40, 840, 740)   # bar above
    assert gexdash.reachable_place(2500, 300, 3500, 900, [MAIN], (40, 40)) is not None            # 60 px on
    assert gexdash.reachable_place(-32000, -32000, -31840, -31972, [MAIN], (40, 40)) is not None


def test_a_window_bigger_than_the_main_monitor_is_shrunk_to_fit():
    l, t, r, b = gexdash.reachable_place(5000, 0, 9000, 3000, [MAIN], (1500, 40))
    assert (l, t) == (20, 20) and r - l == 2560 - 40 and b - t == 1392 - 40


def test_no_monitor_list_moves_nothing():
    assert gexdash.reachable_place(5000, 0, 6000, 500, [], (40, 40)) is None


def test_default_places():
    assert gexdash.default_xy(gexdash.CONTROL) == gexdash.CONTROL_PLACE[:2]
    assert gexdash.default_xy('flow') == gexdash.PANELS['flow'][1:3]
    assert gexdash.default_xy('rp1-3') == gexdash.SOLO_PLACE(3)[:2]


@pytest.fixture
def app(monkeypatch, tmp_path):
    (tmp_path / 'reauth.bat').write_text('@echo off\n')
    monkeypatch.setattr(gexdash, 'PROJECT', str(tmp_path))
    return gexdash.App(test=True)


def test_schwab_login_opens_reauth_bat_in_its_own_window(app, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(gexdash.subprocess, 'Popen', lambda cmd, **kw: opened.append((cmd, kw)))
    assert app.schwab_login() == ''
    cmd, kw = opened[0]
    assert cmd == ['cmd.exe', '/c', str(tmp_path / 'reauth.bat')]
    assert kw['cwd'] == str(tmp_path) and kw['creationflags'] & subprocess.CREATE_NEW_CONSOLE


def test_schwab_login_says_why_when_it_cant(app, monkeypatch, tmp_path):
    os.remove(tmp_path / 'reauth.bat')
    assert 'reauth.bat not found' in app.schwab_login()


def test_the_login_note_is_the_servers_warning_read_now_and_then(app, monkeypatch):
    reads = []

    def urlopen(url, timeout):
        reads.append(url)
        return io.BytesIO(json.dumps({'text': 'Schwab login lapses Fri 12/11 17:05 ET'}).encode())
    monkeypatch.setattr(gexdash.urllib.request, 'urlopen', urlopen)
    assert app.login_note().startswith('Schwab login lapses')
    assert app.login_note() and len(reads) == 1                  # within LOGIN_CHECK_SEC: no second read
    monkeypatch.setattr(gexdash.urllib.request, 'urlopen', lambda url, timeout: (_ for _ in ()).throw(OSError()))
    app.login_at = 0
    assert app.login_note() == ''                                # server down: no note


def test_the_project_folder_is_the_apps():
    assert os.path.exists(os.path.join(gexdash.PROJECT, 'reauth.bat'))
