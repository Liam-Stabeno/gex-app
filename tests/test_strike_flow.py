import csv
import gzip
import random
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import delta_flow  # noqa: E402
import strike_flow as SF  # noqa: E402

ET = ZoneInfo("America/New_York")
DAY = date(2026, 12, 9)
T10 = int(datetime(2026, 12, 9, 10, 0, tzinfo=ET).timestamp() * 1000)
C7200 = "SPXW  261209C07200000"
P7200 = "SPXW  261209P07200000"
C7205 = "SPXW  261209C07205000"
NEXT = "SPXW  261210C07200000"           # tomorrow's expiration: not today's 0DTE
TICK_HEAD = ["ts_ms", "symbol", "bid", "ask", "last", "volume", "bid_size", "ask_size", "last_size"]
BAR_HEAD = ["time", "symbol", "expiry", "strike", "side", "mid_open", "mid_high", "mid_low", "mid_close",
            "bid", "ask", "last", "volume", "quotes", "iv", "delta", "gamma", "oi", "spot"]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(SF, "_days", SF.OrderedDict())


def reference(rows):
    """delta_flow.record_tick's rule, one tick at a time: [(symbol, ts, contracts, sign)]."""
    last, out = {}, []
    for ts, sym, bid, ask, lst, vol in rows:
        prev = last.get(sym)
        last[sym] = (bid, ask, lst, vol)
        if prev is None or vol is None or prev[3] is None or vol <= prev[3]:
            continue
        s = delta_flow.classify(prev[0], prev[1], prev[2], lst)
        out.append((sym, ts, vol - prev[3], np.nan if s is None else float(s)))
    return out


def random_ticks(n, seed=1):
    rnd = random.Random(seed)
    syms = [C7200, P7200, C7205]
    state = {s: [1.0, 1.2, 1.1, 0] for s in syms}
    rows = []
    for i in range(n):
        s = rnd.choice(syms)
        b, a, l, v = state[s]
        if rnd.random() < 0.5:                      # a trade somewhere around the quote
            v += rnd.randint(1, 20)
            l = rnd.choice([b, a, (a + b) / 2, b + 0.05, a - 0.05, a + 0.1, b - 0.1, a + 1.0, l])
        else:                                       # the quote moves
            b = round(max(0.05, b + rnd.choice([-0.1, 0, 0.1])), 2)
            a = round(b + rnd.choice([0.1, 0.2]), 2)
        state[s] = [b, a, l, v]
        rows.append((T10 + i * 100, s, b, a, l, v))
    return rows


def frame(rows):
    return pd.DataFrame(rows, columns=SF.TICK_COLS)


def test_classify_frame_matches_delta_flow():
    cases = [(1.0, 1.2, None, 1.2), (1.0, 1.2, None, 1.25), (1.0, 1.2, None, 1.0), (1.0, 1.2, None, 0.95),
             (1.0, 1.2, None, 1.15), (1.0, 1.2, None, 1.05), (1.0, 1.2, 1.0, 1.1), (1.0, 1.2, 1.2, 1.1),
             (1.0, 1.2, 1.1, 1.1), (1.0, 1.2, None, 1.1), (1.0, 1.2, None, 1.5), (1.0, 1.2, None, 0.7),
             (None, 1.2, None, 1.1), (1.0, 0.0, None, 0.5), (1.3, 1.2, None, 1.25), (1.0, 1.2, None, 0.0),
             (0.0, 0.05, None, 0.05), (2.0, 2.0, None, 2.0),
             # exactly a spread outside, and mids, where binary rounding used to decide
             (8.5, 8.7, None, 8.9), (8.5, 8.7, None, 8.95), (0.3, 0.4, None, 0.2), (0.15, 0.25, 0.2, 0.2),
             (0.7, 0.8, None, 0.75), (1.15, 1.25, 1.1, 1.2)]
    got = SF.classify_frame(*[[np.nan if c[i] is None else c[i] for c in cases] for i in range(4)])
    for c, g in zip(cases, got):
        want = delta_flow.classify(*c)
        assert (np.isnan(g) and want is None) or g == want, c


def test_trades_match_the_live_rule_and_split_reads():
    rows = random_ticks(3000)
    want = reference(rows)
    whole, _ = SF.trades(frame(rows))
    assert len(whole) == len(want)
    for (sym, ts, n, s), r in zip(want, whole.itertuples(index=False)):
        assert (r.symbol, r.ts_ms, r.contracts) == (sym, ts, n)
        assert (np.isnan(s) and np.isnan(r.sign)) or s == r.sign
    # the same ticks in three reads, the tick before carried across
    parts, prev = [], None
    for lo, hi in ((0, 700), (700, 701), (701, 3000)):
        t, prev = SF.trades(frame(rows[lo:hi]), prev)
        parts.append(t)
    split = pd.concat(parts, ignore_index=True)
    pd.testing.assert_frame_equal(split, whole)


def write_ticks(path, rows, partial=None):
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if f.tell() == 0:
            w.writerow(TICK_HEAD)
        for ts, sym, b, a, l, v in rows:
            w.writerow([ts, sym, b, a, l, v, 1, 1, 1])
        if partial:
            f.write(partial)


def bar(t, sym, strike, side, mid, iv, gamma, oi, spot, vol=0):
    return [t, sym, "2026-12-09", strike, side, mid, mid, mid, mid, mid - 0.1, mid + 0.1, mid, vol, 5,
            iv, 0.5, gamma, oi, spot]


def write_bars(path, rows):
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if f.tell() == 0:
            w.writerow(BAR_HEAD)
        w.writerows(rows)


def day_files(tmp_path):
    t = T10
    ticks = [
        (t, C7200, 10.0, 10.4, 10.2, 100), (t + 1, P7200, 9.0, 9.4, 9.2, 50), (t + 2, NEXT, 5.0, 5.2, 5.1, 10),
        (t + 1000, C7200, 10.0, 10.4, 10.4, 110),     # 10 bought (at the ask)
        (t + 2000, P7200, 9.0, 9.4, 9.0, 80),         # 30 sold (at the bid)
        (t + 3000, NEXT, 5.0, 5.2, 5.0, 40),          # tomorrow's: not counted
        (t + 61000, C7200, 10.0, 10.4, 10.0, 115),    # next minute: 5 sold
        (t + 62000, C7200, 10.0, 10.4, 12.0, 125),    # 10 skipped (far outside the quote)
    ]
    write_ticks(tmp_path / "option_ticks_SPX_2026-12-09.csv", ticks)
    m0, m1 = t // 1000, t // 1000 + 60
    write_bars(tmp_path / "option_bars_SPX_2026-12-09.csv", [
        bar(m0, C7200, 7200.0, "call", 10.2, 0.50, 0.01, 1000, 7201.0),
        bar(m0, P7200, 7200.0, "put", 9.2, 0.50, 0.01, 2000, 7201.0),
        bar(m0, C7205, 7205.0, "call", 8.0, 0.48, 0.01, 500, 7201.0),
        bar(m1, C7200, 7200.0, "call", 10.0, 0.52, 0.01, 1000, 7199.0),
        bar(m1, P7200, 7200.0, "put", 9.5, 0.52, 0.01, 2000, 7199.0),
    ])
    return m0, m1


def test_a_day_from_its_files(tmp_path, monkeypatch):
    m0, m1 = day_files(tmp_path)
    monkeypatch.setattr(SF, "_today", lambda: DAY)          # the live day: volume from the ticks
    r = SF.get(DAY, data_dir=str(tmp_path))
    row = {x["strike"]: x for x in r["strikes"]}[7200.0]
    assert (row["call"]["bought"], row["call"]["sold"]) == (10, 5)
    assert row["call"]["sold_pct"] == pytest.approx(100 * 5 / 15, abs=0.1)
    assert (row["put"]["bought"], row["put"]["sold"], row["put"]["sold_pct"]) == (0, 30, 100.0)
    assert row["call"]["volume"] == 125 and row["put"]["volume"] == 80
    assert row["call"]["iv"] == 0.52 and row["put"]["oi"] == 2000
    h = r["header"]
    assert h["calls_sold_pct"] == pytest.approx(33.3, abs=0.1) and h["puts_sold_pct"] == 100.0
    assert h["atm_iv"] == 0.52 and h["straddle"] == pytest.approx(19.5)
    assert r["spot"] == 7199.0
    assert h["em_top"] == pytest.approx(7199.0 + 19.5) and h["em_bot"] == pytest.approx(7199.0 - 19.5)
    g = 0.01 * 100 * 7199.0 ** 2 * 0.01
    assert h["gamma_1pct"] == pytest.approx(g * (1000 - 2000 + 500))
    s = {p["time"]: p for p in r["series"]}
    assert s[m0]["call_sold_pct"] == 0.0 and s[m0]["put_sold_pct"] == 100.0 and s[m0]["spot"] == 7201.0
    assert s[m1]["call_sold_pct"] == pytest.approx(33.33, abs=0.01) and s[m1]["atm_iv"] == 0.52
    assert row["call"]["recent_bought"] == 10 and row["call"]["recent_sold"] == 5
    # a live spot replaces the bars' for today only
    monkeypatch.setattr(SF, "_today", lambda: date(2026, 12, 10))
    assert SF.get(DAY, spot=7210.0, data_dir=str(tmp_path))["spot"] == 7199.0
    monkeypatch.setattr(SF, "_today", lambda: DAY)
    assert SF.get(DAY, spot=7210.0, data_dir=str(tmp_path))["spot"] == 7210.0


def test_a_growing_file_is_read_a_line_at_a_time(tmp_path):
    day_files(tmp_path)
    p = tmp_path / "option_ticks_SPX_2026-12-09.csv"
    write_ticks(p, [], partial=f"{T10 + 70000},{C7200},10.0,10.4,10.4,1")    # a half-written line
    r = SF.get(DAY, data_dir=str(tmp_path))
    assert {x["strike"]: x for x in r["strikes"]}[7200.0]["call"]["bought"] == 10
    with open(p, "a", newline="") as f:
        f.write("35,1,1,1\n")                                                   # the line completes: 10 more bought
    r = SF.get(DAY, data_dir=str(tmp_path))
    assert {x["strike"]: x for x in r["strikes"]}[7200.0]["call"]["bought"] == 20


def test_a_finished_day_reads_its_archive(tmp_path):
    day_files(tmp_path)
    for name in ("option_ticks_SPX_2026-12-09.csv", "option_bars_SPX_2026-12-09.csv"):
        src = tmp_path / name
        with open(src, "rb") as f, gzip.open(str(src) + ".gz", "wb") as g:
            g.write(f.read())
        src.unlink()
    r = SF.get(DAY, data_dir=str(tmp_path))
    assert {x["strike"]: x for x in r["strikes"]}[7200.0]["put"]["sold"] == 30
    assert SF.get(date(2026, 12, 8), data_dir=str(tmp_path)) is None           # no files that day


def test_a_past_minute(tmp_path, monkeypatch):
    m0, m1 = day_files(tmp_path)
    monkeypatch.setattr(SF, "_today", lambda: DAY)
    r = SF.get(DAY, spot=7210.0, at="10:00", data_dir=str(tmp_path))
    row = {x["strike"]: x for x in r["strikes"]}[7200.0]
    assert (row["call"]["bought"], row["call"]["sold"]) == (10, 0)      # the 10:01 sale is later
    assert row["put"]["sold"] == 30 and row["call"]["iv"] == 0.50
    assert r["spot"] == 7201.0 and r["at"] == m0                        # that minute's price, not the live one
    assert [p["time"] for p in r["series"]] == [m0]
    assert r["header"]["atm_iv"] == 0.50 and r["header"]["straddle"] == pytest.approx(19.4)
    assert row["call"]["recent_bought"] == 10 and row["call"]["recent_sold"] == 0
    # a finished day opens at its last minute with gamma
    monkeypatch.setattr(SF, "_today", lambda: date(2026, 12, 10))
    assert SF.get(DAY, data_dir=str(tmp_path))["at"] == m1
