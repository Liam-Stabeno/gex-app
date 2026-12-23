"""option_history / market_history: contract selection, per-day merge, lock, finished bars."""
import csv
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
os.environ["GEX_NO_AUTO_REAUTH"] = "1"
import option_history as oh  # noqa: E402


def _chain():
    o = lambda sym, v: [{"symbol": sym, "totalVolume": v}]
    return {"callExpDateMap": {"2026-10-13:0": {"7800.0": o("C0_7800", 5), "8200.0": o("C0_8200", 1)},
                               "2026-10-14:1": {"7805.0": o("C1_7805", 0), "7790.0": o("C1_7790", 3)}},
            "putExpDateMap": {"2026-10-13:0": {"7795.0": o("P0_7795", 0)}}}


def test_contracts_from_chain():
    c = oh.contracts_from_chain(_chain(), 7800.0, 300)
    assert [x[0] for x in c] == ["C0_7800", "P0_7795", "C1_7805", "C1_7790"]   # nearest expiry, then distance
    assert oh.contracts_from_chain(_chain(), 7800.0, 300, expiries={"2026-10-14"})[0][1] == "2026-10-14"
    assert [x[0] for x in oh.contracts_from_chain(_chain(), 7800.0, 300, traded_only=True)] == ["C0_7800", "C1_7790"]


def test_save_bars_merges_per_day_without_duplicates(tmp_path):
    row = lambda t, s, c: [t, s, "2026-10-13", 7800.0, "call", c, c, c, c, 10]
    assert oh.save_bars({"2026-10-13": [row(200, "A", 1.0), row(100, "A", 2.0)]}, str(tmp_path)) == 2
    assert oh.save_bars({"2026-10-13": [row(100, "A", 9.9), row(300, "B", 3.0)]}, str(tmp_path)) == 1
    r = list(csv.DictReader(open(tmp_path / "option_trade_bars_SPX_2026-10-13.csv")))
    assert [(x["time"], x["symbol"], x["close"]) for x in r] == [("100", "A", "2.0"), ("200", "A", "1.0"), ("300", "B", "3.0")]


def test_history_lock(tmp_path):
    p = str(tmp_path / "x.lock")
    with oh.history_lock(wait=0, path=p) as a:
        assert a.ok and os.path.exists(p)
        with oh.history_lock(wait=0, path=p) as b:
            assert not b.ok                                   # second writer waits / gives up
    assert not os.path.exists(p)
    open(p, "w").write("1")                                  # a crashed run's lock...
    os.utime(p, (time.time() - oh.LOCK_STALE_SEC - 5,) * 2)
    with oh.history_lock(wait=0, path=p) as c:
        assert c.ok                                           # ...is taken over


def test_market_history_saves_only_finished_bars(monkeypatch):
    import market_history as mh
    saved = []
    monkeypatch.setattr(mh.ph, "append_new", lambda sym, c, interval: saved.extend(c) or c)
    now_ms = int(time.time() * 1000)
    bars = [{"datetime": now_ms - 600_000}, {"datetime": now_ms - 120_000}]     # the second: 5-min bar in progress
    assert mh._save("$VIX", bars, "5m", 300_000) == 1 and saved == bars[:1]


def test_live_refresh_saves_todays_finished_bars_at_both_sizes(tmp_path, monkeypatch):
    import market_history as mh
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    now_ms = int(time.time() * 1000)
    bar = lambda t: {"datetime": t, "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.2, "volume": 0}
    asked = []

    def fake_get(symbol, params, token=None):
        asked.append((symbol, params["frequency"]))
        step = params["frequency"] * 60_000
        assert now_ms - 2 * 86_400_000 < params["startDate"] < params["endDate"], "today only"
        return [bar(now_ms - 3 * step), bar(now_ms - 2 * step), bar(now_ms - step // 2)]    # the last: in progress
    monkeypatch.setattr(mh, "_get", fake_get)
    assert mh.refresh_live(pause=0) == {s: {"1m": 2, "5m": 2} for s in mh.LIVE}
    assert asked == [(s, n) for s in mh.LIVE for n in (1, 5)] and "$VIX1D" in mh.LIVE
    assert mh.refresh_live(pause=0) == {s: {"1m": 0, "5m": 0} for s in mh.LIVE}, "nothing saved twice"
    assert len(mh.ph.load_candles("$VIX1D", "5m")) == 2


def test_live_history_is_fetched_once_per_5_minutes_of_the_session():
    import background
    from datetime import datetime
    at = lambda h, m, s=30, d=11: datetime(2026, 11, d, h, m, s, tzinfo=background._ET)     # 11/11: a Wednesday
    due = background.live_history_due
    assert due(at(9, 30), None) is None and due(at(9, 34), None) is None, "no finished bar to ask for yet"
    slot = due(at(9, 35), None)
    assert slot is not None and due(at(9, 35, 10), None) is None, "the bar that just ended gets 20 s to arrive"
    last = (at(9, 35).date(), slot)
    assert due(at(9, 36), last) is None and due(at(9, 39, 59), last) is None, "once per bar"
    assert due(at(9, 40), last) not in (None, slot)
    assert due(at(16, 10), None) is not None and due(at(16, 11), None) is None, "to just past the close"
    assert due(at(12, 0, d=14), None) is None, "Saturday"
    assert due(at(9, 35, d=12), last) == slot, "the same time the next day is a new bar"


def test_a_history_step_cut_off_is_retried_once(tmp_path, monkeypatch):
    import background
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    day = "2026-11-11"
    pending = lambda step: background._history_pending(background._history_done(day), step)
    assert pending("rest")
    background._history_start(day, "rest")
    assert pending("rest"), "started, never finished: the app was cut off"
    background._history_start(day, "rest")                      # the retry
    assert not pending("rest"), "one retry only: a restart loop can't redo a 2.5 h pass each time"
    background._history_start(day, "0dte")
    background._history_mark(day, "0dte:done")
    assert not pending("0dte"), "finished"
    assert pending("0dte_final"), "steps are separate"
    assert background._history_done("2026-11-12") == set(), "and so are days"


def run_history_loop(monkeypatch, tmp_path, clock, lock_ok=True, bars=True, catch_up=False):
    """One pass of option_history_loop at `clock` (ET), with Schwab and the lock faked.
    Returns what it pulled, as [(contract symbols, start ms)]."""
    import types
    import background
    from datetime import datetime as real

    class Clock(real):
        @classmethod
        def now(cls, tz=None):
            return clock

    class Stop(BaseException):
        pass
    sleeps = []

    def sleep(_):
        sleeps.append(1)
        if len(sleeps) > 1:
            raise Stop
    pulled = []
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(background, "datetime", Clock)
    monkeypatch.setattr(background, "time", types.SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(background, "get_access_token", lambda force=False: "t")
    monkeypatch.setattr(background, "fetch_option_chain", lambda *a, **k: {"underlyingPrice": 7600.0})
    class Lock:                                   # the lock: held by someone else for this pass, or free
        def __init__(self, wait=0, path=None):
            self.ok = lock_ok

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass
    monkeypatch.setattr(oh, "history_lock", Lock)
    monkeypatch.setattr(oh, "contracts_from_chain", lambda chain, spot, band, expiries=None, traded_only=False:
                        [("SPXW  C7600", clock.date().isoformat(), 7600.0, "call")])
    monkeypatch.setattr(oh, "all_listed_contracts", lambda *a, **k: ([("SPXW  C7700", "2026-11-12", 7700.0, "call", "W")], 7600.0))
    monkeypatch.setattr(oh, "fetch_bars", lambda *a, **k: [1] if bars else [])

    def pull(contracts, start_ms, end_ms, on_saved=None, **k):
        pulled.append(([c[0] for c in contracts], start_ms))
        if on_saved:
            on_saved([c[0] for c in contracts])
        return {"bars": 1}
    monkeypatch.setattr(oh, "pull", pull)
    import market_history
    monkeypatch.setattr(market_history, "refresh_recent", lambda *a, **k: {})
    if not catch_up:
        monkeypatch.setattr(background, "_catch_up_day", lambda now: None)
    try:
        background.option_history_loop()
    except Stop:
        pass
    return pulled


def test_a_restart_inside_the_after_close_window_still_pulls_the_0dte_bars(monkeypatch, tmp_path):
    """2026-11-11: the app restarted at 16:02:50, the new process marked the step done and had no
    contract list, so the after-close 0DTE bars were never pulled."""
    import background
    from datetime import datetime
    clock = datetime(2026, 11, 11, 16, 3, tzinfo=background._ET)
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    background._history_start("2026-11-11", "0dte_final")             # the old process got this far, then died
    pulled = run_history_loop(monkeypatch, tmp_path, clock)
    assert [p[0] for p in pulled] == [["SPXW  C7600"]], "its list rebuilt from the chain, and pulled"
    assert "0dte_final:done" in background._history_done("2026-11-11")
    assert run_history_loop(monkeypatch, tmp_path, clock) == [], "finished: not again"


def test_a_pass_that_never_got_the_lock_is_not_marked_done(monkeypatch, tmp_path):
    import background
    from datetime import datetime
    clock = datetime(2026, 11, 11, 17, 20, tzinfo=background._ET)
    assert run_history_loop(monkeypatch, tmp_path, clock, lock_ok=False) == []
    done = background._history_done("2026-11-11")
    assert "rest" in done and "rest:done" not in done, "started, but nothing was pulled"
    pulled = run_history_loop(monkeypatch, tmp_path, clock)             # the lock is free: its one retry
    assert [p[0] for p in pulled] == [["SPXW  C7700"]]
    assert {"rest", "rest:retry", "rest:done"} <= background._history_done("2026-11-11")
    assert run_history_loop(monkeypatch, tmp_path, clock) == []


def test_save_bars_keeps_rows_of_an_already_gzipped_day(tmp_path):
    import gzip as gz
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    import gex_stats
    from datetime import date
    row = lambda t, s: [t, s, "2026-09-01", 7800.0, "call", 1.0, 1.0, 1.0, 1.0, 5]
    oh.save_bars({"2026-09-01": [row(100, "A"), row(200, "A")]}, str(tmp_path))
    gex_stats.archive_old_files("SPX", today=date(2026, 10, 1), data_dir=str(tmp_path))   # gzipped, plain gone
    assert (tmp_path / "option_trade_bars_SPX_2026-09-01.csv.gz").exists()
    assert oh.save_bars({"2026-09-01": [row(200, "A"), row(300, "B")]}, str(tmp_path)) == 1   # 200/A already there
    gex_stats.archive_old_files("SPX", today=date(2026, 10, 1), data_dir=str(tmp_path))   # re-gzip the superset
    with gz.open(tmp_path / "option_trade_bars_SPX_2026-09-01.csv.gz", "rt") as f:
        lines = f.read().splitlines()
    assert [l.split(",")[:2] for l in lines[1:]] == [["100", "A"], ["200", "A"], ["300", "B"]]



def test_archive_leaves_bar_files_alone_while_a_pull_holds_the_lock(tmp_path):
    import gzip as gz
    import gex_stats
    from datetime import date
    row = lambda t, s: [t, s, "2026-09-01", 7800.0, "call", 1.0, 1.0, 1.0, 1.0, 5]
    oh.save_bars({"2026-09-01": [row(100, "A")]}, str(tmp_path))
    (tmp_path / "option_chain_SPX_2026-09-01.csv").write_text("time\n1\n", encoding="utf-8")
    lock = tmp_path / "option_history.lock"
    lock.write_text(str(os.getpid()), encoding="utf-8")          # a live pull
    done = gex_stats.archive_old_files("SPX", today=date(2026, 10, 1), data_dir=str(tmp_path))
    assert done == ["option_chain_SPX_2026-09-01.csv.gz"], "other day files still go"
    assert (tmp_path / "option_trade_bars_SPX_2026-09-01.csv").exists(), "the pull's file is left"
    lock.write_text("999999", encoding="utf-8")                   # its holder is gone: a stale lock
    assert gex_stats.archive_old_files("SPX", today=date(2026, 10, 1), data_dir=str(tmp_path)) == \
        ["option_trade_bars_SPX_2026-09-01.csv.gz"]
    lock.unlink()
    with gz.open(tmp_path / "option_trade_bars_SPX_2026-09-01.csv.gz", "rt") as f:
        assert f.read().splitlines()[1].split(",")[:2] == ["100", "A"]

def test_lock_held_by_a_dead_process_is_taken_over(tmp_path):
    p = str(tmp_path / "x.lock")
    open(p, "w").write("999999")                    # no such process (a killed app copy)
    with oh.history_lock(wait=0, path=p) as l:
        assert l.ok and open(p).read() == str(os.getpid())
    open(p, "w").write(str(os.getpid()))            # a live holder (this process) is respected
    with oh.history_lock(wait=0, path=p) as l2:
        assert not l2.ok
    os.remove(p)


def test_daily_request_params_and_failed_requests_not_marked_done(monkeypatch, tmp_path):
    sent, codes = [], iter([500, 200, 200, 500])       # A fails, and fails its retry too
    class R:
        def __init__(self, code): self.status_code, self.ok, self.text = code, code == 200, "err"
        def json(self): return {"candles": [{"datetime": 1_791_900_000_000, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]}
    monkeypatch.setattr(oh.requests, "get", lambda url, **kw: sent.append(kw["params"]) or R(next(codes)))
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: "t")
    monkeypatch.setattr(oh.time, "sleep", lambda s: None)
    done = []
    c = [("A", "2026-12-18", 7800.0, "call"), ("B", "2026-12-18", 7800.0, "put"), ("C", "2026-12-18", 7805.0, "call")]
    s = oh.pull(c, 0, 1, rate=0, size="1d", data_dir=str(tmp_path), on_saved=done.extend)
    assert sent[0]["periodType"] == "year" and sent[0]["frequencyType"] == "daily"
    assert s["errors"] == 1 and done == ["B", "C"]          # A failed: retried next run


def test_all_listed_contracts_every_expiration(monkeypatch):
    class R:
        def __init__(self, data, ok=True): self.data, self.ok = data, ok
        def json(self): return self.data
    def get(url, **kw):
        if url.endswith("expirationchain"):
            return R({"expirationList": [{"expirationDate": "2026-10-13", "expirationType": "W"},
                                         {"expirationDate": "2026-12-18", "expirationType": "S"}]})
        if kw["params"]["fromDate"] == "2026-10-13":
            return R({}, ok=False)                                   # an expiration that ended today
        o = lambda s, v: [{"symbol": s, "totalVolume": v}]
        return R({"underlyingPrice": 7800.0, "callExpDateMap": {"2026-12-18:66": {
            "7800.0": o("D7800", 3), "8700.0": o("D8700", 9), "7100.0": o("D7100", 0)}}, "putExpDateMap": {}})
    monkeypatch.setattr(oh.requests, "get", get)
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: "t")
    c, spot = oh.all_listed_contracts(10.0, pause=0)
    assert spot == 7800.0 and [(x[0], x[4]) for x in c] == [("D7800", "S"), ("D7100", "S")]   # 8700: beyond 10% (780 pts)
    c2, _ = oh.all_listed_contracts(10.0, traded_only=True, pause=0)
    assert [x[0] for x in c2] == ["D7800"]                                                    # D7100 didn't trade


def test_failed_request_is_retried_once_at_the_end(monkeypatch, tmp_path):
    codes = iter([503, 200, 200])                     # A fails, B ok, then A's retry ok
    class R:
        def __init__(self, c): self.status_code, self.ok, self.text = c, c == 200, ""
        def json(self): return {"candles": [{"datetime": 1_791_900_000_000, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]}
    monkeypatch.setattr(oh.requests, "get", lambda url, **kw: R(next(codes)))
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: "t")
    monkeypatch.setattr(oh.time, "sleep", lambda s: None)
    done = []
    s = oh.pull([("A", "2026-12-18", 7800.0, "call"), ("B", "2026-12-18", 7800.0, "put")], 0, 1, rate=0,
                data_dir=str(tmp_path), on_saved=done.extend)
    assert s["errors"] == 0 and sorted(done) == ["A", "B"] and s["with_bars"] == 2


def test_timeouts_are_retried_not_fatal(monkeypatch, tmp_path):
    """2026-10-15 / 10-26: one read timeout ended the whole night's pull."""
    import requests
    calls = {"A": 0, "B": 0}
    class R:
        status_code, ok, text = 200, True, ""
        def json(self): return {"candles": [{"datetime": 1_791_900_000_000, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]}
    def get(url, **kw):
        sym = kw["params"]["symbol"]
        calls[sym] += 1
        if sym == "A" or calls[sym] == 1:          # A always times out; B once, then answers
            raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=5)")
        return R()
    monkeypatch.setattr(oh.requests, "get", get)
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: "t")
    monkeypatch.setattr(oh.time, "sleep", lambda s: None)
    done = []
    s = oh.pull([("A", "2026-12-18", 7800.0, "call"), ("B", "2026-12-18", 7800.0, "put")], 0, 1, rate=0,
                data_dir=str(tmp_path), on_saved=done.extend)
    assert done == ["B"] and s["errors"] == 1, "B saved after its retry; A counted failed, the pull went on"
    assert calls["A"] == 6, "3 tries, then 3 more when pull() retries the failed ones"


def test_listing_survives_a_timeout(monkeypatch):
    import requests
    seen = []
    class R:
        def __init__(self, data, ok=True): self.data, self.ok = data, ok
        def json(self): return self.data
    def get(url, **kw):
        if url.endswith("expirationchain"):
            return R({"expirationList": [{"expirationDate": "2026-11-20", "expirationType": "S"},
                                         {"expirationDate": "2026-12-18", "expirationType": "S"}]})
        d = kw["params"]["fromDate"]
        seen.append(d)
        if d == "2026-11-20":
            raise requests.exceptions.ConnectionError("dropped")           # every try
        if seen.count(d) == 1:
            raise requests.exceptions.ReadTimeout("slow")                  # once, then fine
        return R({"underlyingPrice": 7800.0, "callExpDateMap": {"2026-12-18:53": {
            "7800.0": [{"symbol": "D7800", "totalVolume": 3}]}}, "putExpDateMap": {}})
    monkeypatch.setattr(oh.requests, "get", get)
    monkeypatch.setattr(oh, "get_access_token", lambda force=False: "t")
    monkeypatch.setattr(oh.time, "sleep", lambda s: None)
    c, spot = oh.all_listed_contracts(10.0, pause=0)
    assert [x[0] for x in c] == ["D7800"] and spot == 7800.0
    assert seen.count("2026-11-20") == 3 and seen.count("2026-12-18") == 2


def test_zero_dte_pull_windows_follow_the_options_close():
    import background
    assert background.zero_dte_windows("16:00") == ("15:52", "15:59", "16:01", "16:15"), "the usual close"
    assert background.zero_dte_windows("13:15") == ("13:07", "13:14", "13:16", "13:30"), "an early close"


def test_an_evening_pull_goes_on_where_it_was_cut_off(tmp_path, monkeypatch):
    """12/18, 12/21 and 12/22: the app was closed 1-1.5 h into the pass, and it started over or never ran again."""
    from datetime import date
    day = date(2026, 12, 22)
    todo = [(f"S{i}", "2027-01-15", 7300.0 + i, "call") for i in range(5)]
    asked = []

    class Closed(BaseException):
        pass

    def fetch(sym, *a, **k):
        asked.append(sym)
        if len(asked) == 4:
            raise Closed                                    # the app is closed during the 4th request
        return []
    monkeypatch.setattr(oh, "fetch_bars", fetch)
    monkeypatch.setattr(oh, "get_access_token", lambda *a, **k: "t")
    real = oh.pull
    monkeypatch.setattr(oh, "pull", lambda *a, **k: real(*a, **{**k, "log_every": 2}))
    try:
        oh.pull_rest(day, todo, 1, rate=0, data_dir=str(tmp_path))
    except Closed:
        pass
    left = oh.load_rest(day, str(tmp_path))
    assert [c[0] for c in left] == ["S2", "S3", "S4"], "what was saved is crossed off, the rest kept"
    _, finished = oh.pull_rest(day, left, 1, rate=0, data_dir=str(tmp_path))
    assert finished and oh.load_rest(day, str(tmp_path)) == []
    _, finished = oh.pull_rest(day, todo, 1, rate=0, stop_at=1.0, data_dir=str(tmp_path))
    assert not finished and len(oh.load_rest(day, str(tmp_path))) == 5, "past the deadline: nothing asked, all kept"
    assert oh.load_rest(date(2026, 12, 21), str(tmp_path)) is None, "no list was ever made"


def test_which_evening_pass_is_caught_up_and_when(tmp_path, monkeypatch):
    import background
    from datetime import date, datetime
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    et = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=background._ET)
    for d in (15, 16, 17, 18, 21):
        background._history_mark(f"2026-12-{d}", "rest:done")
    background._history_mark("2026-12-22", "rest")                                    # cut off
    assert background._catch_up_day(et(23, 6, 46)) == date(2026, 12, 22), "the next morning"
    assert background._catch_up_day(et(23, 8, 55)) is None and background._catch_up_day(et(23, 12)) is None, "not in the session"
    assert background._catch_up_day(et(23, 18)) is None, "that day's own pass first"
    background._history_mark("2026-12-23", "rest:done")
    assert background._catch_up_day(et(23, 20)) == date(2026, 12, 22)
    background._history_mark("2026-12-22", "rest:done")
    assert background._catch_up_day(et(24, 7)) is None, "nothing unfinished"
    assert background._catch_up_day(et(25, 12)) == date(2026, 12, 24), "a holiday: any time"
    assert background._next_session_9am(et(24, 19)) == et(28, 9).timestamp(), "Christmas and the weekend skipped"


def test_the_loop_finishes_yesterdays_pass_in_the_morning(monkeypatch, tmp_path):
    import background
    from datetime import date, datetime
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    background._history_start("2026-11-10", "rest")
    for d in ("2026-11-09", "2026-11-06", "2026-11-05", "2026-11-04"):
        background._history_mark(d, "rest:done")
    oh.save_rest(date(2026, 11, 10), [("GONE", "2026-11-10", 1.0, "call"), ("LEFT", "2026-11-12", 2.0, "put")], str(tmp_path))
    clock = datetime(2026, 11, 11, 7, 0, tzinfo=background._ET)
    pulled = run_history_loop(monkeypatch, tmp_path, clock, catch_up=True)
    assert pulled == [(["LEFT"], oh.day_range_ms(date(2026, 11, 10))[0])], "only what was left, for that day"
    assert {"prices:done", "rest:done"} <= background._history_done("2026-11-10")
    assert run_history_loop(monkeypatch, tmp_path, clock, catch_up=True) == [], "finished: not again"


def test_missed_contracts_leaves_out_what_is_saved_or_never_traded(tmp_path, monkeypatch):
    from datetime import date
    sym = lambda exp, k: f"SPXW  {exp}C{k * 1000:08d}"
    listed = [(sym(e.replace("-", "")[2:], k), e, float(k), "call", "W") for e, k in
              (("2026-12-28", 7300), ("2026-12-28", 7310), ("2026-12-28", 7320), ("2027-03-19", 7300))]
    monkeypatch.setattr(oh, "all_listed_contracts", lambda *a, **k: (listed, 7300.0))
    (tmp_path / "option_chain_SPX_2026-12-22.csv").write_text(
        "root,expiry,strike,side,volume\nSPXW,2026-12-28,7300,call,4\nSPXW,2026-12-28,7310,call,0\n"
        "SPXW,2026-12-28,7320,call,9\n", encoding="utf-8")
    oh.save_bars({"2026-12-22": [[100, listed[2][0], "2026-12-28", 7320.0, "call", 1, 1, 1, 1, 9]]}, str(tmp_path))
    assert [c[1:3] for c in oh.missed_contracts(date(2026, 12, 22), str(tmp_path))] == \
        [("2026-12-28", 7300.0), ("2027-03-19", 7300.0)], "traded, or past the chain's reach"
