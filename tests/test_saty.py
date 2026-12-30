"""src/saty.py: the bars before the chart's first candle, and the ATR levels' previous close and
ATR in every mode.
The page side is tests/saty.test.js.

Run from the project root:   python -m pytest tests/test_saty.py -q
"""
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import key_dates  # noqa: E402
import price_history as ph  # noqa: E402
import saty  # noqa: E402


def ms(d, h=0, m=0):
    return int(datetime.combine(d, dtime(h, m), ph.ET).timestamp() * 1000)


def bar(t, c, r=1.0):
    return {"datetime": t, "open": c, "high": c + r, "low": c - r, "close": c, "volume": 0}


def session(d, base, step=1, end=(16, 0), first=(9, 30)):
    n = (end[0] * 60 + end[1] - first[0] * 60 - first[1]) // step
    return [bar(ms(d, *first) + i * step * 60_000, base + i * step * 0.01) for i in range(n)]


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Mon 11/23 to Fri 11/27/2026 (Thanksgiving off, 13:00 close on Friday)."""
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(key_dates, "stock_close", lambda day, *a: "13:00" if day == "2026-11-27" else "16:00")
    mon, tue, wed, fri = (date(2026, 11, x) for x in (23, 24, 25, 27))
    one = session(mon, 100) + session(wed, 300) + session(fri, 400, end=(13, 0))
    one += [bar(ms(mon, 8, 0), 9000), bar(ms(mon, 16, 0), 999), bar(ms(fri, 13, 0), 555), bar(ms(fri, 13, 19), 556)]
    ph.save_candles("$SPX", sorted(one, key=lambda c: c["datetime"]))
    ph.save_candles("$SPX", session(mon, 100, 5) + session(tue, 200, 5) + session(wed, 300, 5), "5m")   # Tuesday: 5-min only
    return mon, tue, wed, fri


def et(t):
    return datetime.fromtimestamp(t, tz=ph.ET)


def test_warmup_is_regular_hours_only(data):
    out = saty.warmup_bars("$SPX", 1, ms(date(2026, 11, 28)), n=10_000)
    assert len(out) == 390 + 390 + 210                         # no 8:00, 16:00 or half-day 13:00+ bars
    assert et(out[-1][0]).strftime("%m-%d %H:%M") == "11-27 12:59"
    assert max(b[1] for b in out) < 500
    assert [b[0] for b in out] == sorted(b[0] for b in out)


def test_warmup_fills_a_missing_day_from_5_minute_bars(data):
    out = saty.warmup_bars("$SPX", 15, ms(date(2026, 11, 28)), n=10_000)
    per_day = {}
    for t, h, l, c in out:
        per_day.setdefault(et(t).date().day, []).append((h, l, c))
    assert {d: len(v) for d, v in per_day.items()} == {23: 26, 24: 26, 25: 26, 27: 14}
    h, l, c = per_day[25][0]                                    # 9:30-9:44 out of the 1-min bars
    assert (h, l, c) == (pytest.approx(301.14), 299.0, pytest.approx(300.14))
    assert not [b for b in saty.warmup_bars("$SPX", 1, ms(date(2026, 11, 28)), n=10_000) if et(b[0]).day == 24]


def test_warmup_stops_before_the_chart_and_keeps_the_last_n(data):
    out = saty.warmup_bars("$SPX", 5, ms(date(2026, 11, 25), 9, 30), n=30)
    assert len(out) == 30 and et(out[-1][0]).strftime("%d %H:%M") == "24 15:55"


def test_daily_bars_skip_weekends_and_build_the_days_not_saved_yet(data):
    mon, tue, wed, fri = data
    ph.save_candles("$SPX", [bar(ms(date(2026, 11, 20), 1), 90, 5), bar(ms(date(2026, 11, 22), 1), 1, 0),   # a Sunday row
                             bar(ms(mon, 1), 104, 5)], "1d")
    rows = saty.daily_bars("$SPX", date(2026, 11, 1), date(2026, 11, 28))
    assert [r[0].day for r in rows] == [20, 23, 24, 25, 27]
    assert rows[1][1:] == (109, 99, 104)                        # saved: as saved
    assert rows[2][0] == tue and rows[2][3] == pytest.approx(203.85)          # from 5-min bars
    assert rows[4][3] == 556 and rows[4][1] < 500               # half day: the print after 13:00, the session's own high
    assert [r[0] for r in saty.daily_bars("$SPX", date(2026, 11, 1), fri)][-1] == wed       # end not included


def test_atr_is_wilders():
    bars = [(date(2026, 1, 1) + timedelta(days=i), 10.0 + i, 8.0 + i, 9.0 + i) for i in range(14)]
    assert saty.atr_series(bars)[:13] == [None] * 13 and saty.atr_series(bars)[13] == 2.0
    gap = bars + [(date(2026, 2, 1), 40.0, 38.0, 39.0)]         # gapped up from a 22 close: true range 18
    assert saty.atr_series(gap)[-1] == pytest.approx((2.0 * 13 + 18.0) / 14)


def test_prior_periods_day_mode_uses_only_earlier_sessions(data, monkeypatch):
    days = [date(2026, 11, 2) + timedelta(days=i) for i in range(30)]
    rows = [(d, 102.0 + i, 98.0 + i, 100.0 + i) for i, d in enumerate(x for x in days if x.weekday() < 5 and x.day != 26)]
    monkeypatch.setattr(saty, "daily_bars", lambda s, a, b: [r for r in rows if a <= r[0] < b])
    out = saty.prior_periods("$SPX", date(2026, 11, 25), date(2026, 11, 30))
    assert {d: v["D"]["close"] for d, v in out.items()} == {"2026-11-25": 116.0, "2026-11-26": 117.0,
                                                            "2026-11-27": 117.0, "2026-11-30": 118.0}
    assert out["2026-11-27"] == {"end": "13:00", "D": {"close": 117.0, "atr": 4.0}}    # no week etc. with 14 before it
    assert saty.prior_periods("$SPX", date(2026, 11, 3), date(2026, 11, 3)) == {"2026-11-03": {"end": "16:00"}}


def test_prior_periods_longer_modes(monkeypatch):
    """20 years of weekdays, each closing 1 higher: every mode's close is the last finished
    period's, its range the running period's sessions before the day."""
    monkeypatch.setattr(key_dates, "stock_close", lambda day, *a: "16:00")
    days = [d for d in (date(2006, 10, 12) + timedelta(days=i) for i in range(7400)) if d.weekday() < 5]
    rows = [(d, 1002.0 + i, 998.0 + i, 1000.0 + i) for i, d in enumerate(days)]
    close = {r[0]: r[3] for r in rows}
    monkeypatch.setattr(saty, "daily_bars", lambda s, a, b: [r for r in rows if a <= r[0] < b])
    v = saty.prior_periods("$SPX", date(2026, 11, 18), date(2026, 11, 18))["2026-11-18"]     # a Wednesday
    last = {"D": date(2026, 11, 17), "W": date(2026, 11, 13), "M": date(2026, 10, 30), "Q": date(2026, 9, 30), "Y": date(2025, 12, 31)}
    assert {k: v[k]["close"] for k in last} == {k: close[d] for k, d in last.items()}
    assert "high" not in v["D"]
    for k, d in {"W": date(2026, 11, 16), "M": date(2026, 11, 2), "Q": date(2026, 10, 1), "Y": date(2026, 1, 1)}.items():
        assert (v[k]["high"], v[k]["low"]) == (close[date(2026, 11, 17)] + 2, close[d] - 2), k
    # a week is 5 sessions: its true range runs from the previous close - or its own low - to its high
    assert v["W"]["atr"] == pytest.approx(8.0) and v["D"]["atr"] == pytest.approx(4.0)
    assert v["D"]["atr"] < v["W"]["atr"] < v["M"]["atr"] < v["Q"]["atr"] < v["Y"]["atr"]
    # the first session of a week has no range yet, and the week before it is the finished one
    mon = saty.prior_periods("$SPX", date(2026, 11, 16), date(2026, 11, 16))["2026-11-16"]["W"]
    assert mon["close"] == close[date(2026, 11, 13)] and "high" not in mon


def test_period_bars_leave_out_the_cut_first_period():
    rows = [(date(2026, 1, 28) + timedelta(days=i), 10.0 + i, 5.0 + i, 7.0 + i) for i in range(40)]
    assert saty.period_bars(rows, saty.PERIODS["D"]) == rows
    m = saty.period_bars(rows, saty.PERIODS["M"])
    assert m == [(date(2026, 2, 1), 41.0, 9.0, 38.0), (date(2026, 3, 1), 49.0, 37.0, 46.0)]
    assert saty.PERIODS["W"](date(2026, 12, 31)) == saty.PERIODS["W"](date(2027, 1, 1))      # one week across the year


def test_route(data, monkeypatch):
    from flask import Flask
    import routes
    app = Flask(__name__)
    routes.register(app)
    c = app.test_client()
    seen = {}
    monkeypatch.setattr(saty, "warmup_bars", lambda *a: seen.update(bars=a) or [[1, 2, 3, 4]])
    monkeypatch.setattr(saty, "prior_periods", lambda *a: seen.update(days=a[:2]) or {"d": 1})
    t = ms(date(2026, 11, 25), 9, 30) // 1000
    assert c.get(f"/api/saty/SPX?minutes=5&before={t}").get_json() == {"bars": [[1, 2, 3, 4]], "days": {"d": 1}}
    assert seen == {"bars": ("$SPX", 5, t * 1000), "days": ("$SPX", date(2026, 11, 25))}
    for q in ("", "?minutes=5", "?minutes=x&before=1", "?minutes=7&before=1", "?minutes=5&before=99999999999999999999"):
        assert c.get("/api/saty/SPX" + q).status_code == 400
