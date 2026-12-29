"""
The thinkorswim RTD client's pieces that don't need a running thinkorswim.
Run from the project root:   python -m pytest tests/test_tos_rtd.py -q
"""
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
tos_rtd = pytest.importorskip("tos_rtd")


def test_refresh_answer_with_and_without_the_count():
    data = ((3, 4), (101.5, "N/A"))
    assert tos_rtd._refresh_pairs((data, 2)) == [(3, 101.5), (4, "N/A")], "pywin32: (array, topic count)"
    assert tos_rtd._refresh_pairs(data) == [(3, 101.5), (4, "N/A")], "the array alone"
    assert tos_rtd._refresh_pairs(((), 0)) == [] and tos_rtd._refresh_pairs(None) == []
    assert tos_rtd._refresh_pairs(((7,), (2.5,))) == [(7, 2.5)], "one topic"


def test_connect_answer_is_the_value():
    assert tos_rtd._value(("", True)) == "" and tos_rtd._value((6893.46, False)) == 6893.46
    assert tos_rtd._value(12.5) == 12.5


CALL, PUT = ".SPXW261224C7365", ".SPXW261224P7365"


def at(*ymdhm) -> float:
    return datetime(*ymdhm, tzinfo=tos_rtd._ET).timestamp()


OPEN = at(2026, 12, 23, 11, 0)          # a Wednesday, options trading


def test_quotes_count_only_while_the_feed_is_live(monkeypatch):
    monkeypatch.setattr(tos_rtd, "_quotes", {CALL: {"bid": 24.3, "ask": 24.7}})
    monkeypatch.setattr(tos_rtd, "_spx", (7365.0, 1000.0))
    monkeypatch.setattr(tos_rtd, "_last_change", 1000.0)
    monkeypatch.setattr(tos_rtd, "_connected", True)
    now, late = 1000.0 + tos_rtd.QUIET_SEC, 1000.1 + tos_rtd.QUIET_SEC
    assert tos_rtd.is_live(now) and tos_rtd.get_quote(CALL, now) == (24.3, 24.7) and tos_rtd.get_spot(now) == 7365.0
    assert tos_rtd.get_quote(PUT, now) == (0.0, 0.0), "never quoted"
    assert not tos_rtd.is_live(late), "connected, but silent"
    assert tos_rtd.get_quote(CALL, late) == (0.0, 0.0) and tos_rtd.get_spot(late) == 0.0
    monkeypatch.setattr(tos_rtd, "_connected", False)
    assert not tos_rtd.is_live(now)


def test_when_spx_options_trade():
    trades = lambda d, h, m: tos_rtd.options_trading(at(2026, 12, d, h, m))
    assert trades(23, 9, 24) and not trades(23, 9, 25), "the overnight session ends at 09:25"
    assert not trades(23, 9, 29) and trades(23, 9, 30) and trades(23, 16, 59) and not trades(23, 17, 0)
    assert not trades(23, 20, 14) and trades(23, 20, 15)
    assert not trades(18, 20, 30) and not trades(19, 3, 0) and not trades(19, 11, 0), "Friday night to Saturday"
    assert not trades(20, 11, 0) and trades(20, 20, 15) and trades(21, 3, 0), "Sunday evening opens the week"


def test_expired_contracts_are_not_asked_for_again():
    syms, later = {CALL, ".SPXW261223C7365", ".SPXW270115P7000", "junk"}, {CALL, ".SPXW270115P7000"}
    assert tos_rtd._unexpired(syms, at(2026, 12, 23, 15, 59)) == syms - {"junk"}
    assert tos_rtd._unexpired(syms, at(2026, 12, 23, 16, 0)) == later
    assert tos_rtd._unexpired(syms, at(2026, 12, 24, 9, 0)) == later


class FakeRtd:
    """thinkorswim's side of one connection: feed(seconds since start) -> {(symbol, field): value},
    every value repeated on each refresh, as thinkorswim does."""
    def __init__(self, clock, feed):
        self.clock, self.feed, self.topics, self.t0 = clock, feed, {tos_rtd._PROBE_TOPIC: ("SPX", "LAST")}, clock.now

    def ConnectData(self, tid, strings, new):
        self.topics[tid] = (strings[1], strings[0])
        return "", True

    def RefreshData(self, n):
        now = self.feed(self.clock.now - self.t0)
        out = [(t, now[k]) for t, k in self.topics.items() if k in now]
        return (tuple(t for t, _ in out), tuple(v for _, v in out)), len(out)


@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(now=OPEN)
    monkeypatch.setattr(tos_rtd, "time", SimpleNamespace(
        time=lambda: c.now, sleep=lambda s: setattr(c, "now", c.now + s)))
    for name, v in (("_quotes", {}), ("_wanted", {CALL, PUT}), ("_last_change", 0.0),
                    ("_spx", (0.0, 0.0)), ("_running", True), ("_connected", True)):
        monkeypatch.setattr(tos_rtd, name, v)
    return c


def test_a_feed_that_goes_silent_is_dropped(clock):
    """12/21-12/23: quotes until 09:26, then the same values forever on a connected link."""
    mid = lambda t: 24.0 + int(min(t, 30.0))                 # changes each second for 30 s, then frozen
    rtd = FakeRtd(clock, lambda t: {(CALL, "BID"): mid(t), (CALL, "ASK"): mid(t) + 0.4, ("SPX", "LAST"): 7365.0 + t})
    assert tos_rtd._poll(rtd, wait=20.0) is True, "it had brought live quotes"
    assert clock.now - OPEN == pytest.approx(50, abs=1), "20 s after the last change, SPX ticking or not"
    assert not tos_rtd.is_live(clock.now) and tos_rtd.get_quote(CALL, clock.now) == (0.0, 0.0)


def test_a_snapshot_alone_is_not_live(clock):
    rtd = FakeRtd(clock, lambda t: {(CALL, "BID"): 24.0, (CALL, "ASK"): 24.4})
    assert tos_rtd._poll(rtd, wait=20.0) is False
    assert clock.now - OPEN == pytest.approx(20, abs=1)
    assert tos_rtd._last_change == 0.0 and tos_rtd._quotes[CALL] == {"bid": 24.0, "ask": 24.4}


def test_a_silent_feed_is_left_alone_while_options_are_closed(clock, monkeypatch):
    clock.now = at(2026, 12, 23, 9, 25)
    assert tos_rtd._poll(FakeRtd(clock, lambda t: {}), wait=20.0) is False
    assert clock.now == pytest.approx(at(2026, 12, 23, 9, 30), abs=1), "connected again right at the open"


def test_a_zero_bid_is_a_quote_and_na_is_none(clock):
    def feed(t):
        if t < 5:
            return {(CALL, "BID"): 0.05, (CALL, "ASK"): 0.1, (PUT, "BID"): 40.0, (PUT, "ASK"): 41.0}
        return {(CALL, "BID"): 0.0, (CALL, "ASK"): 0.05, (PUT, "BID"): "N/A", (PUT, "ASK"): "N/A"}
    tos_rtd._poll(FakeRtd(clock, feed), wait=20.0)
    assert tos_rtd._quotes[CALL] == {"bid": 0.0, "ask": 0.05}, "the old bid would have stayed"
    assert tos_rtd._quotes[PUT] == {}


def test_reconnects_back_off_until_quotes_change_again(monkeypatch):
    waits, results = [], [True, False, False, False, True, False]
    def poll(rtd, wait):
        waits.append(wait)
        if len(waits) == len(results):
            tos_rtd._running = False
        return results[len(waits) - 1]
    monkeypatch.setattr(tos_rtd, "_running", True)
    monkeypatch.setattr(tos_rtd, "_connected", False)
    monkeypatch.setattr(tos_rtd, "_try_connect", lambda: SimpleNamespace(ServerTerminate=lambda: None))
    monkeypatch.setattr(tos_rtd, "_poll", poll)
    monkeypatch.setattr(tos_rtd, "_pump", lambda s: None)
    monkeypatch.setattr(tos_rtd.pythoncom, "CoInitializeEx", lambda flags: None)
    tos_rtd._rtd_thread_main()
    assert waits == [20.0, 20.0, 40.0, 80.0, 160.0, 20.0]
    assert tos_rtd._connected is False


def test_topic_ids_stay_inside_thinkorswims_array():
    assert 0 < tos_rtd._PROBE_TOPIC < tos_rtd._MAX_TOPIC < 200_000


def test_option_symbol_format():
    c = {"symbol": "SPXW  261216C06850000", "expiry_date": "2026-12-16", "side": "call", "strike": 6850.0}
    assert tos_rtd.contract_to_tos(c) == ".SPXW261216C6850"
    assert tos_rtd.contract_to_tos({**c, "side": "put", "strike": 6852.5}) == ".SPXW261216P6852.5"


def test_the_main_thread_leaves_the_single_threaded_apartment_free():
    """Imported first, the module puts the importing thread in the MTA, so the RTD thread's
    STA is the process's main one (where COM must create thinkorswim's RTDService)."""
    import subprocess
    code = ("import sys; sys.path.insert(0, r'%s'); import tos_rtd, pythoncom; "
            "print(sys.coinit_flags)") % str(Path(__file__).resolve().parent.parent / "src")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "0", out.stderr
