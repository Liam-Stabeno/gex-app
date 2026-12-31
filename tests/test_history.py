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


def test_an_evening_list_is_checked_again_after_the_wait_for_the_lock(monkeypatch, tmp_path):
    """2026-12-30: another pull held the lock from 17:15 on; the evening pass had made its list
    before the wait, and would have asked again for what was saved meanwhile."""
    import background
    from datetime import date, datetime
    clock, day, d = datetime(2026, 11, 11, 17, 20, tzinfo=background._ET), "2026-11-11", str(tmp_path)
    monkeypatch.setattr(background, "_DATA_DIR", d)
    full, short, early, unknown = [f"SPXW  261113C0{k}000" for k in (7600, 7610, 7620, 7630)]
    con = lambda s: [s, "2026-11-13", int(s[13:]) / 1000, "call"]
    oh.save_rest(date(2026, 11, 11), [con(s) for s in (full, short, early, unknown)], d)
    oh.save_volumes(date(2026, 11, 11), {full: 5, short: 6, early: 5}, d)
    t = oh.trading_day_ms(date(2026, 11, 11))[0] // 1000 + 60
    oh.save_bars({day: [[t, *con(s), 1.0, 1.0, 1.0, 1.0, 5] for s in (full, short, early, unknown)]}, d)
    old = oh.trading_day_ms(date(2026, 11, 10))[0]
    monkeypatch.setattr(oh, "short_since", lambda *a, **k: {early: old})        # an earlier day lacks bars of it
    pulled = run_history_loop(monkeypatch, tmp_path, clock)
    assert [p[0] for p in pulled] == [[short, early, unknown]], "only what is still missing"
    assert "rest:done" in background._history_done(day)


def test_the_pull_before_expiry_also_asks_for_yesterdays_late_trades(monkeypatch, tmp_path):
    """Trades after 16:15 come out overnight; the evening recheck is too late for a contract
    that expires today."""
    import background
    from datetime import date, datetime
    clock, prev, d = datetime(2026, 11, 11, 15, 53, tzinfo=background._ET), date(2026, 11, 10), str(tmp_path)
    late, whole = "SPXW  261111C07600000", "SPXW  261111P07600000"
    con = lambda s: [s, "2026-11-11", 7600.0, "call" if s[12] == "C" else "put"]
    oh.save_volumes(prev, {late: 6, whole: 5}, d)
    t = oh.trading_day_ms(prev)[0] // 1000 + 60
    oh.save_bars({"2026-11-09": [[t, *con(s), 1.0, 1.0, 1.0, 1.0, 5] for s in (late, whole)]}, d)
    seen = {}
    real = oh.short_since
    monkeypatch.setattr(oh, "short_since", lambda *a: seen.update(real(*a)) or seen)
    pulled = run_history_loop(monkeypatch, tmp_path, clock)
    assert [p[0] for p in pulled] == [["SPXW  C7600"]] and pulled[0][1] == oh.trading_day_ms(date(2026, 11, 11))[0]
    assert seen == {late: oh.trading_day_ms(prev)[0]}, "only the one that is short, from its day's start"
    assert "0dte:done" in background._history_done("2026-11-11")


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
    assert pulled == [(["LEFT"], oh.trading_day_ms(date(2026, 11, 10))[0])], "only what was left, for that day"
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
    at = oh.day_range_ms(date(2026, 12, 22))[0] // 1000 + 10 * 3600
    oh.save_bars({"2026-12-22": [[at, listed[2][0], "2026-12-28", 7320.0, "call", 1, 1, 1, 1, 9]]}, str(tmp_path))
    assert [c[1:3] for c in oh.missed_contracts(date(2026, 12, 22), str(tmp_path))] == \
        [("2026-12-28", 7300.0), ("2027-03-19", 7300.0)], "traded, or past the chain's reach"
    oh.save_bars({"2026-12-22": [[at + 60, listed[0][0], "2026-12-28", 7300.0, "call", 1, 1, 1, 1, 3]]}, str(tmp_path))
    assert ("2026-12-28", 7300.0) in [c[1:3] for c in oh.missed_contracts(date(2026, 12, 22), str(tmp_path))], "3 of 4 saved"


# ── Check what is saved first, ask only for what is missing ──────────────────────────────
def _ms(day, h, m=0):
    from datetime import datetime
    return int(datetime(*map(int, day.split("-")), h, m, tzinfo=oh.ET).timestamp() * 1000)


def _bars(*at):
    """[(day, hour, minute, volume)] as Schwab's candles"""
    return [{"datetime": _ms(d, h, m), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": v} for d, h, m, v in at]


def _rows(sym, *at):
    out = {}
    for b in _bars(*at):
        from datetime import datetime
        d = datetime.fromtimestamp(b["datetime"] / 1000, oh.ET).date().isoformat()
        out.setdefault(d, []).append([b["datetime"] // 1000, *oh.contract_of(sym), 1.0, 1.0, 1.0, 1.0, b["volume"]])
    return out


A, B, C = "SPXW  270115C07400000", "SPXW  270115P07300000", "SPX   270115C07500000"


def test_a_trading_day_starts_the_evening_before():
    from datetime import date
    assert oh.trading_day_ms(date(2026, 12, 29)) == (_ms("2026-12-28", 20), _ms("2026-12-29", 18))
    assert oh.trading_day_ms(date(2026, 12, 28))[0] == _ms("2026-12-24", 20), "over the weekend and Christmas"
    assert oh.contract_of(A) == (A, "2027-01-15", 7400.0, "call") and oh.contract_of(C)[1:] == ("2027-01-15", 7500.0, "call")


def test_saved_volume_counts_overnight_trades_once(tmp_path):
    from datetime import date
    days, d = [date(2026, 12, 28), date(2026, 12, 29)], str(tmp_path)
    oh.save_bars(_rows(A, ("2026-12-28", 10, 0, 5), ("2026-12-28", 16, 30, 1), ("2026-12-28", 21, 0, 2), ("2026-12-29", 3, 0, 4), ("2026-12-29", 21, 0, 9)), d)
    import gzip
    for x in ("28", "29"):                                         # archived, then merged again: the .csv repeats the .gz
        p = tmp_path / f"option_trade_bars_SPX_2026-12-{x}.csv"
        with gzip.open(str(p) + ".gz", "wb") as f:
            f.write(p.read_bytes())
    assert oh.saved_volumes(days, d) == {days[0]: {A: 6}, days[1]: {A: 6}}, "21:00 and 3:00 are the next day's"
    assert oh.saved_volumes([], d) == {}


def test_the_evening_pass_asks_only_for_what_is_missing(tmp_path, monkeypatch):
    from datetime import date
    mon, tue, d = date(2026, 12, 28), date(2026, 12, 29), str(tmp_path)
    today = {A: 7, B: 3, "SPXW  261229C07400000": 50}

    def listed(band, traded_only=False, volumes=None):
        volumes.update(today)
        return [(*oh.contract_of(s), "W") for s in today], 7400.0
    monkeypatch.setattr(oh, "all_listed_contracts", listed)
    oh.save_volumes(mon, {A: 4, C: 10, B: 2, "SPXW  261229C07400000": 1}, d)
    oh.save_bars(_rows(A, ("2026-12-29", 10, 0, 7), ("2026-12-28", 10, 0, 4)), d)
    oh.save_bars(_rows(C, ("2026-12-28", 10, 0, 9)), d)             # one of Monday's trades came out overnight
    oh.save_bars(_rows(B, ("2026-12-28", 10, 0, 1)), d)
    assert [c[0] for c in oh.evening_list(tue, [mon], d)] == [B, C], "A is complete, the 0DTE expired"
    assert oh.load_volumes(tue, d) == today
    assert oh.short_since(tue, [mon], d) == {C: oh.trading_day_ms(mon)[0], B: oh.trading_day_ms(mon)[0]}
    assert [c[0] for c in oh.evening_list(tue, [], d)] == [B] and oh.short_since(tue, [], d) == {}
    asked = []
    monkeypatch.setattr(oh, "fetch_bars", lambda sym, a, b, *k: asked.append((sym, a)) or [])
    monkeypatch.setattr(oh, "get_access_token", lambda *a, **k: "t")
    oh.pull_rest(tue, [oh.contract_of(B), oh.contract_of("SPXW  270115C07000000")], 1, rate=0, data_dir=d, starts=oh.short_since(tue, [mon], d))
    assert asked == [(B, oh.trading_day_ms(mon)[0]), ("SPXW  270115C07000000", oh.trading_day_ms(tue)[0])]


def test_an_earlier_day_is_rechecked_once(tmp_path, monkeypatch):
    import background
    from datetime import date, datetime
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    for day in ("2026-11-09", "2026-11-10"):
        background._history_mark(day, "rest:done")
    oh.save_volumes(date(2026, 11, 10), {A: 5}, str(tmp_path))
    assert background._recheck_days(date(2026, 11, 11)) == [date(2026, 11, 10)], "11/09 kept no volumes to compare with"
    pulled = run_history_loop(monkeypatch, tmp_path, datetime(2026, 11, 11, 17, 20, tzinfo=background._ET))
    assert pulled[0][0] == ["SPXW  C7700", A]
    assert "recheck:done" in background._history_done("2026-11-10") and background._recheck_days(date(2026, 11, 11)) == []


def test_fill_missing_checks_each_contract_before_asking_for_minutes(tmp_path, monkeypatch):
    from datetime import date
    days, d, asked = [date(2026, 12, 24), date(2026, 12, 28), date(2026, 12, 29)], str(tmp_path), []
    daily = {A: _bars(("2026-12-28", 1, 0, 6), ("2026-12-29", 1, 0, 5)), B: _bars(("2026-12-29", 1, 0, 3)), C: None}
    minutes = {A: _bars(("2026-12-28", 3, 0, 2), ("2026-12-28", 10, 0, 4))}

    def fetch(sym, a, b, token=None, size="1m"):
        asked.append((sym, size, a, b))
        return daily[sym] if size == "1d" else minutes[sym]
    monkeypatch.setattr(oh, "fetch_bars", fetch)
    oh.save_bars(_rows(A, ("2026-12-28", 10, 0, 4), ("2026-12-29", 10, 0, 5)), d)
    oh.save_bars(_rows(B, ("2026-12-29", 10, 0, 3)), d)
    s = oh.fill_missing([oh.contract_of(x) for x in (A, B, C)], days, rate=0, data_dir=d)
    assert [x[:2] for x in asked] == [(A, "1d"), (A, "1m"), (B, "1d"), (C, "1d")], "B's minutes add up already"
    assert asked[1][2:] == oh.trading_day_ms(days[1]), "only the day that is short"
    assert s == {"checked": 2, "short": 1, "failed": 1, "minutes added": 1, "daily added": 3}
    asked.clear()
    assert oh.fill_missing([oh.contract_of(A)], days, rate=0, data_dir=d)["short"] == 0 and len(asked) == 1, "now complete"
    assert oh.fill_missing([oh.contract_of(A)], [], rate=0, data_dir=d)["checked"] == 0 and len(asked) == 1


def test_finished_sessions():
    from datetime import date, datetime
    at = lambda d, h: datetime(2026, 12, d, h, tzinfo=oh.ET)  # noqa: E731
    assert oh.finished_sessions(5, at(29, 17)) == [date(2026, 12, 24), date(2026, 12, 28)]
    assert oh.finished_sessions(2, at(29, 18)) == [date(2026, 12, 28), date(2026, 12, 29)]


def _save_day(ph, sym, day, first, last, step=1, interval="1m"):
    ph.append_new(sym, [{"datetime": _ms(day, 0) + m * 60_000, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0}
                        for m in range(first, last + 1, step)], interval)


def test_prices_are_asked_for_only_from_where_they_are_missing(tmp_path, monkeypatch):
    import market_history as mh
    from datetime import datetime
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    now = datetime(2026, 12, 29, 20, 0, tzinfo=oh.ET)
    since = lambda i="1m", n=now: mh.missing_since("$VIX", i, 6, n)  # noqa: E731
    assert since() == int((now.timestamp() - 6 * 86_400) * 1000), "nothing saved: all of it"
    for day in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-28", "2026-12-29"):
        _save_day(mh.ph, "$VIX", day, 570, 975)
    assert since() == _ms("2026-12-23", 20), "a session with no bars: from the evening before"
    _save_day(mh.ph, "$VIX", "2026-12-24", 570, 795)
    assert since() is None, "complete; an early close has fewer"
    assert since(n=datetime(2026, 12, 30, 9, 0, tzinfo=oh.ET)) is None, "before the open"
    assert since(n=datetime(2026, 12, 30, 11, 0, tzinfo=oh.ET)) == _ms("2026-12-29", 20), "today's"
    _save_day(mh.ph, "$VIX", "2026-12-30", 570, 700)
    assert since(n=datetime(2026, 12, 31, 9, 0, tzinfo=oh.ET)) == _ms("2026-12-29", 20), "cut off at 11:40"


def test_price_bars_that_schwab_hands_out_late_are_asked_for_again(tmp_path, monkeypatch):
    """2026-12-30: the index bars after 16:00 weren't out a day later, and SPY's before 7:00 are
    left out of the first day of an answer. Asked from the newest bar on, both were lost."""
    import market_history as mh
    from datetime import datetime
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    since = lambda s, d, h: mh.missing_since(s, "1m", 7, datetime(2026, 12, d, h, 30, tzinfo=oh.ET))  # noqa: E731
    for day in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-28"):
        _save_day(mh.ph, "$VIX", day, 195, 975)
        _save_day(mh.ph, "SPY", day, 0, 1439)
    _save_day(mh.ph, "$VIX", "2026-12-24", 195, 795)
    _save_day(mh.ph, "SPY", "2026-12-24", 0, 1010)
    _save_day(mh.ph, "$VIX", "2026-12-29", 195, 960)                 # 98% of a day, but not its last 15 minutes
    _save_day(mh.ph, "$VIX", "2026-12-30", 195, 975)
    assert since("$VIX", 30, 17) == _ms("2026-12-28", 20), "the day after has bars, 12/29 still lacks its end"
    _save_day(mh.ph, "$VIX", "2026-12-29", 961, 975)
    assert since("$VIX", 30, 17) is None
    _save_day(mh.ph, "SPY", "2026-12-29", 60, 1439)                  # 96% of a day, but not its first hour
    _save_day(mh.ph, "SPY", "2026-12-30", 420, 1050)
    assert since("SPY", 30, 17) == _ms("2026-12-28", 20)
    _save_day(mh.ph, "SPY", "2026-12-29", 0, 59)
    assert since("SPY", 30, 17) is None, "today's bars before 7:00 come out tomorrow"
    _save_day(mh.ph, "SPY", "2026-12-30", 1051, 1439)
    assert since("SPY", 31, 9) == _ms("2026-12-29", 20), "and now they are due"


def test_a_friday_ends_earlier_and_that_is_no_gap(tmp_path, monkeypatch):
    import market_history as mh
    from datetime import datetime
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    for day in (7, 8, 9, 10, 11, 14, 15, 16, 17, 18, 21):
        _save_day(mh.ph, "SPY", f"2026-12-{day:02d}", 0, 1199 if day in (11, 18) else 1439, 5, "5m")
    at = datetime(2026, 12, 22, 9, 0, tzinfo=oh.ET)
    assert mh.missing_since("SPY", "5m", 7, at) is None


def test_no_request_for_a_symbol_that_is_complete(tmp_path, monkeypatch):
    import market_history as mh
    asked = []
    monkeypatch.setattr(mh, "_get", lambda s, p, t=None: asked.append((p.get("frequency"), p.get("startDate"))) or [])
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mh, "missing_since", lambda s, i, days, now=None: {"1m": None, "5m": 777, "1d": None}[i])
    assert mh.pull_symbol("$VIX", "t") == {"1m": 0, "5m": 0, "1d": 0} and asked == [(5, 777)]


def test_a_daily_bar_is_missing_once_its_day_is_over(tmp_path, monkeypatch):
    import market_history as mh
    from datetime import datetime
    monkeypatch.setattr(mh.ph, "DATA_DIR", str(tmp_path))
    for day in ("2026-12-23", "2026-12-24", "2026-12-28"):
        _save_day(mh.ph, "$VIX", day, 60, 60, interval="1d")
    assert mh.missing_since("$VIX", "1d", 6, datetime(2026, 12, 29, 17, 15, tzinfo=oh.ET)) is None
    assert mh.missing_since("$VIX", "1d", 6, datetime(2026, 12, 30, 1, 0, tzinfo=oh.ET)) is not None
