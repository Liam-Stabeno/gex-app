"""Schwab login automation: the login window opens by itself, at most once per 15 min."""
import json
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import auth  # noqa: E402
import gex   # noqa: E402

ET = ZoneInfo("America/New_York")


def test_code_from_redirect_url():
    url = "https://127.0.0.1/?code=C0.b2F1dGg%40&session=abc-123"
    assert auth.code_from_url(url) == "C0.b2F1dGg@"          # %40 decoded, like before
    assert auth.code_from_url("  " + url + "\r\n") == "C0.b2F1dGg@"
    assert auth.code_from_url("https://127.0.0.1/") is None
    assert auth.code_from_url("not a url") is None


def test_save_tokens_is_atomic_and_records_login_time(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "TOKENS_FILE", str(tmp_path / "data" / "tokens.json"))
    monkeypatch.setattr(auth, "AUTH_STATE_FILE", str(tmp_path / "data" / "auth_state.json"))
    auth.save_tokens({"access_token": "a", "refresh_token": "r"})
    assert json.loads((tmp_path / "data" / "tokens.json").read_text())["refresh_token"] == "r"
    assert not (tmp_path / "data" / "tokens.json.tmp").exists()
    assert abs(json.loads((tmp_path / "data" / "auth_state.json").read_text())["logged_in_at"] - time.time()) < 5


def test_request_reauth_opens_one_window_per_15_min(monkeypatch):
    import subprocess
    opened = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: opened.append((cmd, kw)))
    monkeypatch.delenv("GEX_NO_AUTO_REAUTH", raising=False)
    monkeypatch.setattr(gex, "_reauth_opened_at", 0.0)
    assert gex.request_reauth() is True
    assert gex.request_reauth() is False                     # within 15 min: no second window
    assert len(opened) == 1
    cmd, kw = opened[0]
    assert cmd[1].endswith("auth.py") and cmd[2] == "--auto"
    assert kw["creationflags"] & subprocess.CREATE_NEW_CONSOLE
    monkeypatch.setattr(gex, "_reauth_opened_at", time.time() - gex.REAUTH_EVERY_SEC - 1)
    assert gex.request_reauth(renew=True) is True and opened[1][0][2] == "--renew"
    monkeypatch.setenv("GEX_NO_AUTO_REAUTH", "1")
    monkeypatch.setattr(gex, "_reauth_opened_at", 0.0)
    assert gex.request_reauth() is False and len(opened) == 2   # switched off


def test_login_lapses_7_days_after_it_was_made(tmp_path, monkeypatch):
    monkeypatch.setattr(gex, "_PROJECT_DIR", str(tmp_path))
    assert gex.login_lapses_at() is None                     # never logged in through auth.py
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "auth_state.json").write_text(json.dumps({"logged_in_at": 1000.0}))
    assert gex.login_lapses_at() == 1000.0 + 7 * 86400


def et(*args):
    return datetime(*args, tzinfo=ET)


def asks(monkeypatch, lapse, now) -> bool:
    """Would the check at `now` ask for a login that lapses at `lapse` (ET datetimes)?"""
    import background
    asked = []
    monkeypatch.setattr(background, "request_reauth", lambda renew=False: asked.append(renew) or True)
    monkeypatch.setattr(background, "login_lapses_at", lambda: lapse and lapse.timestamp())
    background.renew_login_if_old(now)
    assert asked in ([], [True])                             # always the renew flow
    return bool(asked)


def test_the_lapse_that_cost_11_02_is_asked_for_on_the_friday(monkeypatch):
    lapse = et(2026, 11, 2, 10, 4)
    assert not asks(monkeypatch, lapse, et(2026, 10, 29, 16, 25))    # Thursday: Friday's close comes first
    assert not asks(monkeypatch, lapse, et(2026, 10, 30, 9, 14))     # Friday morning: same
    assert asks(monkeypatch, lapse, et(2026, 10, 30, 16, 25))        # after Friday's close: Monday's lapse
    assert asks(monkeypatch, lapse, et(2026, 11, 1, 9, 14))          # Sunday's restart asks again


def test_the_current_login_is_asked_for_after_fridays_close(monkeypatch):
    lapse = et(2026, 11, 9, 12, 56)
    for now, expect in ((et(2026, 11, 5, 16, 25), False), (et(2026, 11, 6, 9, 14), False),
                        (et(2026, 11, 6, 16, 25), True), (et(2026, 11, 7, 9, 14), True),
                        (et(2026, 11, 8, 9, 14), True), (et(2026, 11, 9, 9, 14), True)):
        assert asks(monkeypatch, lapse, now) is expect, now


def test_no_login_on_record_never_asks(monkeypatch):
    assert not asks(monkeypatch, None, et(2026, 11, 6, 16, 25))


def test_the_next_session_skips_holidays(monkeypatch):
    # Friday before MLK Monday: the next session is Tuesday's
    assert asks(monkeypatch, et(2027, 1, 19, 10, 0), et(2027, 1, 15, 16, 25))
    assert not asks(monkeypatch, et(2027, 1, 20, 10, 0), et(2027, 1, 15, 16, 25))
    # the day before Thanksgiving: Friday's half day, a session like any other
    assert asks(monkeypatch, et(2026, 11, 27, 10, 0), et(2026, 11, 25, 16, 25))
    assert not asks(monkeypatch, et(2026, 11, 28, 10, 0), et(2026, 11, 25, 16, 25))


def test_the_session_counts_until_its_rest_passes_are_done(monkeypatch):
    # a login renewed after Monday's close lapses a week later at that time: 16:25 Monday
    # would be 5 minutes' notice, with the 17:15 pass still to run, so Friday asks
    assert asks(monkeypatch, et(2026, 11, 9, 16, 30), et(2026, 11, 6, 16, 25))
    assert not asks(monkeypatch, et(2026, 11, 9, 20, 30), et(2026, 11, 6, 16, 25))


def test_clock_change_is_counted_in_real_hours(monkeypatch):
    # Friday 10/30 is EDT, Monday 11/02 is EST: the limit is 20:00 by Monday's clock
    assert asks(monkeypatch, et(2026, 11, 2, 19, 30), et(2026, 10, 30, 16, 25))
    assert not asks(monkeypatch, et(2026, 11, 2, 20, 30), et(2026, 10, 30, 16, 25))


def test_no_lapse_can_land_in_a_session_without_a_check_asking_first(monkeypatch):
    """Whatever time a login lapses, the after-close check on the weekday before that
    session has asked for it, even with no restart to ask again."""
    import key_dates
    day = date(2026, 11, 2)
    while day < date(2027, 12, 31):
        if key_dates.session_on_or_after(day) == day:
            before = day - timedelta(days=1)
            while before.weekday() >= 5:
                before -= timedelta(days=1)
            for hhmm in ((0, 5), (9, 14), (9, 30), (12, 56), (15, 59), (16, 5), (17, 15), (19, 59)):
                assert asks(monkeypatch, et(day.year, day.month, day.day, *hhmm),
                            et(before.year, before.month, before.day, 16, 25)), (day, hhmm)
        day += timedelta(days=1)


def test_a_fresh_login_is_never_asked_for(monkeypatch):
    """Even over the longest market closures, or it would nag right after each login."""
    now = et(2026, 11, 2, 0, 0)
    while now < et(2027, 12, 31, 0, 0):
        assert not asks(monkeypatch, now + timedelta(days=7), now), now
        now += timedelta(hours=7)


def test_login_warning_says_when(monkeypatch):
    import background
    monkeypatch.setattr(background, "login_lapses_at", lambda: et(2026, 11, 9, 12, 56).timestamp())
    assert background.login_warning(et(2026, 11, 5, 16, 25)) is None
    due = background.login_warning(et(2026, 11, 6, 16, 25))
    assert "lapses Mon 11/09 12:56 ET" in due and "reauth.bat" in due
    assert "lapsed Mon 11/09 12:56 ET" in background.login_warning(et(2026, 11, 9, 13, 0))


def test_a_lapsed_login_is_flagged_on_any_day_until_the_new_login(monkeypatch):
    import background
    monkeypatch.setattr(background, "login_lapses_at", lambda: et(2026, 11, 7, 10, 0).timestamp())
    assert "lapsed" in background.login_warning(et(2026, 11, 8, 12, 0))     # Sunday, market shut


def test_login_warning_route(monkeypatch):
    import background
    import flask
    import routes
    app = flask.Flask(__name__)
    routes.register(app)
    monkeypatch.setattr(background, "login_warning", lambda: None)
    assert app.test_client().get("/api/login_warning").get_json() == {"text": None}
    monkeypatch.setattr(background, "login_warning", lambda: "log in")
    assert app.test_client().get("/api/login_warning").get_json() == {"text": "log in"}


def test_a_second_prompt_opens_the_login_page_again_unless_auto(monkeypatch):
    import single_instance
    monkeypatch.setattr(single_instance, "acquire", lambda name: False)     # a window is open
    monkeypatch.setattr(auth, "CLIENT_ID", "id")
    opened = []
    monkeypatch.setattr(auth.webbrowser, "open", opened.append)
    for flags, expect in ((["--renew"], 1), ([], 1), (["--auto"], 0)):      # reauth.bat has no flag
        opened.clear()
        monkeypatch.setattr(sys, "argv", ["auth.py"] + flags)
        auth.main()
        assert len(opened) == expect, flags


def test_tokens_shared_between_processes(tmp_path, monkeypatch):
    f = tmp_path / "tokens.json"
    monkeypatch.setattr(gex, "TOKENS_FILE", str(f))
    refreshed = []
    def fake_refresh(rt):
        refreshed.append(rt)
        t = {"access_token": f"NEW{len(refreshed)}", "refresh_token": rt}
        f.write_text(json.dumps(t))
        return t
    monkeypatch.setattr(gex, "refresh_access_token", fake_refresh)
    f.write_text(json.dumps({"access_token": "A", "refresh_token": "R"}))
    monkeypatch.setattr(gex, "_cached_token", {"access_token": "B", "expires_at": time.time() + 600, "file_mtime": 0.0})
    assert gex.get_access_token() == "A" and refreshed == []        # another process refreshed: adopt
    assert gex.get_access_token() == "A"                             # no file change: cached
    assert gex.get_access_token(force=True) == "NEW1" and refreshed == ["R"]   # A rejected, file still A
    f.write_text(json.dumps({"access_token": "C", "refresh_token": "R"}))      # the other process again
    assert gex.get_access_token(force=True) == "C" and len(refreshed) == 1    # newer in the file: no refresh


def test_history_request_retries_after_401(monkeypatch):
    import option_history as oh
    codes, forced = iter([401, 200]), []
    class R:
        def __init__(self, c): self.status_code, self.ok, self.text = c, c == 200, ""
        def json(self): return {"candles": [{"datetime": 1}]}
    monkeypatch.setattr(oh.requests, "get", lambda url, **kw: R(next(codes)))
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: forced.append(force) or "t")
    assert oh.fetch_bars("X", 0, 1) == [{"datetime": 1}]
    assert True in forced                                            # a fresh token was fetched


def test_a_login_button_opens_the_window_any_time(monkeypatch):
    import subprocess
    opened = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: opened.append((cmd, kw)))
    monkeypatch.setenv("GEX_NO_AUTO_REAUTH", "1")              # only the automatic ones
    monkeypatch.setattr(gex, "_reauth_opened_at", time.time() - 60)   # an automatic one a minute ago
    assert gex.request_reauth(manual=True) is True
    assert opened[0][0][1].endswith("auth.py") and len(opened[0][0]) == 2   # as reauth.bat runs it: no flag
    assert gex.request_reauth(manual=True) is False                         # a double click: one window
    monkeypatch.setattr(gex, "_reauth_opened_at", time.time() - gex.MANUAL_REAUTH_GAP_SEC - 1)
    assert gex.request_reauth(manual=True) is True and len(opened) == 2
