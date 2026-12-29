import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delta_flow as D  # noqa: E402

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 10, 21, 10, 0, tzinfo=ET).timestamp()     # a Wednesday, in session


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(D, "_state", {"day": None, "cum": dict.fromkeys(D.SERIES, 0.0),
                                      "points": {k: [] for k in D.SERIES}})
    monkeypatch.setattr(D, "_last", {})
    monkeypatch.setattr(D, "_big", {})
    monkeypatch.setattr(D, "_saved_at", 0.0)
    monkeypatch.setattr(D, "_pushed_at", 0.0)
    monkeypatch.setattr(D, "_sse_push", None)
    monkeypatch.setattr(D, "_DATA_DIR", str(tmp_path))
    return tmp_path


def test_classify():
    assert D.classify(1.0, 1.2, None, 1.2) == 1          # at the ask
    assert D.classify(1.0, 1.2, None, 1.25) == 1         # through it, within a spread
    assert D.classify(1.0, 1.2, None, 1.0) == -1         # at the bid
    assert D.classify(1.0, 1.2, None, 1.15) == 1         # above the mid
    assert D.classify(1.0, 1.2, None, 1.05) == -1        # below it
    assert D.classify(1.0, 1.2, 1.0, 1.1) == 1           # at the mid, up from the last trade
    assert D.classify(1.0, 1.2, 1.2, 1.1) == -1          # down from it
    assert D.classify(1.0, 1.2, 1.1, 1.1) == 0           # no change: unknown
    assert D.classify(1.0, 1.2, None, 1.5) is None       # more than a spread outside: a leg of a package
    assert D.classify(1.0, 1.2, None, 0.7) is None
    assert D.classify(0.0, 0.0, None, 1.0) is None       # no quote
    assert D.classify(1.0, 1.2, None, 0.0) is None       # no trade price


def tick(sym, bid, ask, last, vol, t, side="call", odte=True, dl=0.5, spot=7700.0, gm=0.01):
    D.record_tick(sym, bid, ask, last, vol, lambda: (side, odte, dl, spot, gm), ts=t)


def test_classify_isnt_fooled_by_binary_rounding():
    """8.7 + 0.2 is 8.899999999999999: a print exactly a spread outside the quote was skipped."""
    assert D.classify(8.5, 8.7, None, 8.9) == 1 and D.classify(8.5, 8.7, None, 8.95) is None
    assert D.classify(0.3, 0.4, None, 0.2) == -1 and D.classify(0.3, 0.4, None, 0.15) is None
    cents = [(b / 100, (b + w) / 100) for b in range(5, 900, 5) for w in (10, 20, 30)]
    for bid, ask in cents:
        mid, spread = round((bid + ask) / 2, 2), round(ask - bid, 2)
        assert D.classify(bid, ask, mid, mid) == 0, f"{bid} x {ask}: the mid has no side"
        assert D.classify(bid, ask, None, round(ask + spread, 2)) == 1, f"{bid} x {ask}"
        if bid > spread:
            assert D.classify(bid, ask, None, round(bid - spread, 2)) == -1, f"{bid} x {ask}"


def test_record_tick_returns_the_trade():
    rec = lambda last, vol, t, info=("call", True, 0.5, 7700.0, 0.01): D.record_tick("C", 1.0, 1.2, last, vol, lambda: info, ts=T0 + t)
    assert rec(1.1, 100, 0) is None, "the first tick is only a baseline"
    assert rec(1.2, 110, 1) == (1, 10, pytest.approx(10 * 0.5 * 100 * 7700))
    assert rec(1.0, 113, 2) == (-1, 3, pytest.approx(-3 * 0.5 * 100 * 7700))
    assert rec(1.0, 113, 3) is None, "no trade"
    assert rec(1.2, 115, 4, None) == (1, 2, 0.0), "its side is known even without a delta"


def test_signs_and_series():
    # call bought at the ask: +; put bought at the ask (delta < 0): -; call sold at the bid: -
    tick("C", 1.0, 1.2, 1.1, 100, T0)                   # first tick: baseline only
    tick("C", 1.0, 1.2, 1.2, 110, T0 + 1)                # 10 bought
    tick("P", 2.0, 2.2, 2.1, 50, T0 + 2, side="put", dl=-0.4)
    tick("P", 2.0, 2.2, 2.2, 55, T0 + 3, side="put", dl=-0.4)      # 5 bought
    tick("N", 3.0, 3.2, 3.1, 7, T0 + 4, odte=False)
    tick("N", 3.0, 3.2, 3.0, 9, T0 + 5, odte=False)                # 2 sold, next expiration
    c = D._state["cum"]
    assert c["call"] == pytest.approx(10 * 0.5 * 100 * 7700 - 2 * 0.5 * 100 * 7700)
    assert c["0dte_call"] == pytest.approx(10 * 0.5 * 100 * 7700), "the next expiration isn't 0DTE"
    assert c["put"] == pytest.approx(-5 * 0.4 * 100 * 7700) == c["0dte_put"]
    assert D.get_series(datetime.fromtimestamp(T0, ET))["call"] == [{"time": int(T0 // 60) * 60, "value": c["call"]}]


def test_gex_flow_is_the_dealers_side():
    """Bought, calls or puts: dealers shorter gamma, so down; sold: up. 0DTE only."""
    unit = 0.01 * 100 * 7700
    gex = lambda: D._state["cum"]["0dte_gex"]
    tick("C", 1.0, 1.2, 1.1, 100, T0)
    tick("C", 1.0, 1.2, 1.2, 110, T0 + 1)                                  # 10 calls bought
    assert gex() == pytest.approx(-10 * unit)
    tick("P", 2.0, 2.2, 2.1, 50, T0 + 2, side="put", dl=-0.4)
    tick("P", 2.0, 2.2, 2.2, 55, T0 + 3, side="put", dl=-0.4)              # 5 puts bought
    assert gex() == pytest.approx(-15 * unit), "puts bought add up with calls bought"
    tick("P", 2.0, 2.2, 2.0, 75, T0 + 61, side="put", dl=-0.4)             # 20 puts sold
    tick("N", 3.0, 3.2, 3.1, 7, T0 + 62, odte=False)
    tick("N", 3.0, 3.2, 3.0, 9, T0 + 63, odte=False)                       # the next expiration
    tick("C", 1.0, 1.2, 1.2, 111, T0 + 64, gm=None)                        # no gamma: delta only
    assert gex() == pytest.approx(5 * unit)
    minute = int(T0 // 60) * 60
    now = datetime.fromtimestamp(T0 + 70, ET)
    assert D.get_series_0dte(now)["gex"] == [{"time": minute, "value": pytest.approx(-15 * unit)},
                                             {"time": minute + 60, "value": pytest.approx(5 * unit)}]
    assert D.get_series_0dte(datetime.fromtimestamp(T0 + 86400, ET)) == {"call": [], "put": [], "gex": []}


def test_biggest_trade_is_kept_through_a_restart(fresh):
    put = "SPXW  261021P07450000"
    tick("C", 1.0, 1.2, 1.1, 100, T0)
    tick("C", 1.0, 1.2, 1.2, 110, T0 + 1)
    tick(put, 62.3, 63.4, 63.0, 0, T0 + 2, side="put", dl=-0.98)
    tick(put, 62.3, 63.4, 61.8, 5250, T0 + 3, side="put", dl=-0.98)
    minute = int(T0 // 60) * 60
    want = [pytest.approx(5250 * 0.98 * 100 * 7700), 5250, put]
    assert D.biggest(minute, minute + 60) == want and D.biggest(minute + 60, minute + 120) is None
    tick("C", 1.0, 1.2, 1.2, 111, T0 + 61)                                 # the next minute saves the file
    D._big.clear()
    D.load_today(datetime.fromtimestamp(T0 + 120, ET))
    assert D.biggest(minute, minute + 60) == want


def test_a_file_from_before_gex_flow_loads(fresh):
    minute = int(T0 // 60) * 60
    (fresh / "delta_flow_ticks_2026-10-21.json").write_text(json.dumps({
        "day": "2026-10-21", "cum": {"call": 5.0, "put": 0.0, "0dte_call": 5.0, "0dte_put": 0.0},
        "points": {k: [{"time": minute, "value": 5.0}] for k in ("call", "0dte_call")}}))
    D.load_today(datetime.fromtimestamp(T0 + 120, ET))
    assert D._state["cum"]["0dte_gex"] == 0.0 and D._state["points"]["0dte_gex"] == []
    tick("C", 1.0, 1.2, 1.1, 0, T0 + 120)
    tick("C", 1.0, 1.2, 1.0, 1, T0 + 121)                                  # one sold: counting starts
    assert D._state["cum"]["0dte_gex"] == pytest.approx(0.01 * 100 * 7700)


def test_quote_only_and_resets_dont_count():
    tick("C", 1.0, 1.2, 1.1, 100, T0)
    tick("C", 1.1, 1.3, 1.1, 100, T0 + 1)               # quote moved, no trade
    tick("C", 1.1, 1.3, 1.1, 40, T0 + 2)                # volume fell (a new day's count)
    assert D._state["day"] is None
    tick("C", 1.1, 1.3, 1.3, 45, T0 + 3)                # 5 bought against the quote before
    assert D._state["cum"]["call"] == pytest.approx(5 * 0.5 * 100 * 7700)


def test_package_legs_and_out_of_session_skipped():
    tick("C", 1.0, 1.2, 1.1, 100, T0)
    tick("C", 1.0, 1.2, 2.0, 200, T0 + 1)               # far above the ask: a multi-leg print
    pre = datetime(2026, 10, 21, 9, 29, tzinfo=ET).timestamp()
    tick("D", 1.0, 1.2, 1.1, 1, pre - 1)
    tick("D", 1.0, 1.2, 1.2, 9, pre)                    # before the open
    assert D._state["day"] is None


def test_minutes_save_restore_and_new_day(fresh):
    tick("C", 1.0, 1.2, 1.1, 0, T0)
    tick("C", 1.0, 1.2, 1.2, 1, T0 + 1)
    tick("C", 1.0, 1.2, 1.2, 3, T0 + 61)                # the next minute
    pts = D._state["points"]["call"]
    assert [p["time"] for p in pts] == [int(T0 // 60) * 60, int(T0 // 60) * 60 + 60]
    saved = json.loads((fresh / "delta_flow_ticks_2026-10-21.json").read_text())
    assert saved["cum"]["call"] == pytest.approx(3 * 0.5 * 100 * 7700)
    D._state = {"day": None, "cum": dict.fromkeys(D.SERIES, 0.0), "points": {k: [] for k in D.SERIES}}
    D.load_today(datetime.fromtimestamp(T0 + 120, ET))
    assert D._state["cum"]["call"] == pytest.approx(3 * 0.5 * 100 * 7700) and len(D._state["points"]["call"]) == 2
    # the next day starts from zero, and yesterday's series isn't served as today's
    assert D.get_series(datetime.fromtimestamp(T0 + 86400, ET)) == {"call": [], "put": []}
    tick("C", 1.0, 1.2, 1.2, 5, T0 + 86400)
    assert D._state["day"] == "2026-10-22" and D._state["cum"]["call"] == pytest.approx(2 * 0.5 * 100 * 7700)


def test_push_throttled(monkeypatch):
    sent = []
    monkeypatch.setattr(D, "_sse_push", sent.append)
    tick("C", 1.0, 1.2, 1.1, 0, T0)
    for i in range(1, 6):
        tick("C", 1.0, 1.2, 1.2, i, T0 + i * 0.2)        # five trades within a second
    assert len(sent) == 1 and sent[0]["type"] == "delta_flow" and set(D.SERIES) <= set(sent[0])
