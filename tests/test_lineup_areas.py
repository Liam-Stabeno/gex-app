"""tools/lineup_areas.py: which narrow areas are picked, the time price spends in them, SPY
turned into SPX prices hour by hour, and saved lists never being overwritten."""
import json
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import big_picture  # noqa: E402
import lineup_areas as la  # noqa: E402
import price_history as ph  # noqa: E402

GRID = np.arange(90, 130.01, 0.25)


def bar(lo, hi, close=None):
    return {"open": lo, "high": hi, "low": lo, "close": hi if close is None else close, "volume": 1}


def spent(t, lo, hi):
    return float(np.interp(hi, GRID, t) - np.interp(lo, GRID, t))


def test_time_is_spread_over_each_bars_range():
    t = la.minutes_below([(100, 110), (105, 105)], GRID, 5)       # one 10-point bar, one flat one
    assert spent(t, 100, 110) == pytest.approx(10) and spent(t, 110, 130) == 0
    assert spent(t, 100, 103) == pytest.approx(1.5)
    assert spent(t, 104, 107) == pytest.approx(1.5 + 5)
    assert la.minutes_below([], GRID, 1).sum() == 0


def test_the_fullest_bands_first_and_none_overlap():
    lows = np.arange(90, 126.01, 0.25)
    prices = [100, 101, 102, 103, 104, 104.5, 104.6, 115, 116, 120]
    none = np.zeros(len(lows))
    landed = lambda lo: sum(lo <= p <= lo + 3 for p in prices)  # noqa: E731
    got = la.pick(prices, none, lows, 3, 2)
    assert [landed(x) for x in got] == [2, 5, 2]                      # 115-116, 102-104.6, 100-101
    assert all(a - b >= 3 for a, b in zip(got, got[1:]))
    assert [landed(x) for x in la.pick(prices, none, lows, 3, 3)] == [5]
    # the same landings anywhere from 113 to 115: the one with most time wins
    hours = np.where(lows == 114.25, 9.0, 1.0)
    assert 114.25 in la.pick(prices, hours, lows, 3, 2)
    # unless the list before had one of them; a fuller band still beats that
    assert 113.5 in la.pick(prices, hours, lows, 3, 2, before=[113.5, 99])
    assert 99 not in la.pick(prices, hours, lows, 3, 3, before=[99])


def test_an_area_of_the_old_list_gets_narrower_and_stays():
    lows = np.arange(90, 126.01, 0.25)
    prices = [100, 101, 102, 115, 116, 120]
    got = la.pick(prices, np.zeros(len(lows)), lows, 3, 3, keep=[(97, 105), (112, 120), (91, 95)])
    assert len(got) == 2                                              # nothing ever landed in 91-95
    assert 112 <= got[0] and got[0] + 3 <= 120 and got[0] <= 115 and got[0] + 3 >= 116
    assert got[1] <= 100 and got[1] + 3 >= 102


def test_spy_follows_spx_hour_by_hour():
    """The ratio moves from 10.00 to 10.03 between the hours; a bad SPY print in the second
    hour can't leave SPX's real range."""
    spy = [(dtime(9, 30), bar(600, 601, 600.5)), (dtime(10, 29), bar(600.5, 601, 601)),
           (dtime(10, 30), bar(601, 602, 602)), (dtime(11, 0), bar(601.5, 640, 602)), (dtime(11, 30), bar(602, 602, 602))]
    hours = {0: (6010, 6000, 6010), 1: (6038.06, 6028.03, 6038.06)}
    got = la.spy_as_spx(spy, hours)
    assert got[0] == pytest.approx((6000, 6010)) and got[2] == pytest.approx((6028.03, 6038.06))
    assert got[3] == pytest.approx((6033.045, 6038.06))
    assert got[4] == pytest.approx((6038.06, 6038.06))                # no SPX hour: the nearest one's ratio
    assert la.spy_as_spx(spy, {}) == []


@pytest.fixture
def three_days(tmp_path, monkeypatch):
    """Wed 1-min SPX, Tue 5-min SPX, Mon only SPY (a tenth) with SPX hours."""
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(big_picture, "_cache", {})
    mon, tue, wed = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)

    def rows(d, n, step, lo, hi):
        t0 = datetime.combine(d, dtime(9, 30), ph.ET)
        return [{"datetime": int((t0 + timedelta(minutes=i * step)).timestamp() * 1000), **bar(lo, hi)} for i in range(n)]

    ph.save_candles("$SPX", rows(wed, 390, 1, 6800, 6806))
    ph.save_candles("$SPX", rows(tue, 78, 5, 6803, 6809), "5m")
    ph.save_candles("SPY", rows(mon, 390, 1, 680, 680.6))
    ph.save_candles("$SPX", rows(mon, 7, 60, 6800, 6806), "60m")
    daily = [[d.isoformat(), 6801, 6806, 6800, 6804] for d in (mon, tue, wed)]
    monkeypatch.setattr(big_picture, "daily", lambda *a: daily)
    return tmp_path


def test_each_day_uses_the_best_minutes_there_are(three_days):
    j = la.find(6795, 3, 3)
    assert j["time_from"] == {"SPX 1-min": 1, "SPX 5-min": 1, "SPY 1-min matched to SPX hours": 1} and not j["days_without_minutes"]
    assert j["asof"] == "2026-06-03" and all(a["high"] - a["low"] == 3 for a in j["areas"])
    grid = np.arange(6790, 6815, 0.25)
    t, _ = la.time_profile(["2026-06-01", "2026-06-02", "2026-06-03"], grid)
    for day, lo, hi in (("2026-06-01", 6800, 6806), ("2026-06-02", 6803, 6809), ("2026-06-03", 6800, 6806)):
        inside = np.interp(hi, grid, t[day]) - np.interp(lo, grid, t[day])
        assert inside == pytest.approx(390, abs=0.5)                  # the whole session, wherever it came from


def test_a_day_that_isnt_complete_is_not_saved(three_days):
    assert la.find(6795, 3, 3, day="2026-06-02")["asof"] == "2026-06-02"
    with pytest.raises(la.NotReady, match="end 2026-06-03"):
        la.find(6795, 3, 3, day="2026-06-04")
    with pytest.raises(la.NotReady, match="own bars"):
        la.find(6795, 3, 3, day="2026-06-01")                         # only SPY has that day


def test_the_search_goes_lower_when_price_did(three_days):
    assert min(a["low"] for a in la.find(6900, 3, 3)["areas"]) < 6810


def test_a_saved_list_is_never_overwritten_and_the_page_uses_it(three_days):
    old = three_days / "lineup_areas_2026-06-03.json"
    old.write_text(json.dumps({"asof": "2026-06-03", "symbol": "SPX", "areas": [{"low": 1, "high": 9}]}), encoding="utf-8")
    j = la.find(6795, 3, 3)
    assert la.save(j).endswith("lineup_areas_2026-06-03_3pt.json")
    assert big_picture.latest_areas("SPX")["width"] == 3 and json.loads(old.read_text(encoding="utf-8"))["areas"][0]["high"] == 9
    with pytest.raises(FileExistsError):
        la.save(j)
