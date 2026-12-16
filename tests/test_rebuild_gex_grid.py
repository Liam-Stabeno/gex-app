"""
Run from the project root:   python -m pytest tests/test_rebuild_gex_grid.py -q
"""
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
import bs                    # noqa: E402
import gex_stats as gs       # noqa: E402
import rebuild_gex_grid as rb  # noqa: E402

ET = rb.ET
DAY = "2026-10-19"


def ts(hm: str) -> int:
    return int(datetime.fromisoformat(f"{DAY}T{hm}:00-04:00").timestamp())


@pytest.fixture
def day_files(tmp_path, monkeypatch):
    """Recorded from 12:56; full chain at 12:59 with a 0DTE call/put at 7700 and a next-day call at 7750."""
    grid = {"ts": f"{DAY}T12:56:51-04:00", "spot": 7702.0, "exp": [DAY, "2026-10-20"],
            "rows": [[7700.0, 0, 100, 200, -1.0], [7750.0, 1, 50, 0, 1.0]]}
    (tmp_path / f"gex_grid_SPX_{DAY}.jsonl").write_text(json.dumps(grid) + "\n" + json.dumps(
        {**grid, "ts": f"{DAY}T12:57:51-04:00"}) + "\n", encoding="utf-8")
    full = {"ts": f"{DAY}T12:59:46-04:00", "spot": 7702.0, "exp": [DAY, "2026-10-20", "2026-12-18"],
            "fields": ["strike", "exp_idx", "side", "oi", "volume", "gamma", "iv", "delta", "bid", "ask", "mark"],
            "rows": [[7700.0, 0, 0, 100, 5, 0.017, 15.0, 0.5, 9, 10, 9.5],
                     [7700.0, 0, 1, 200, 5, 0.017, 16.0, -0.5, 8, 9, 8.5],
                     [7750.0, 1, 0, 50, 1, 0.004, 14.0, 0.3, 20, 21, 20.5],
                     [7900.0, 2, 0, 999, 1, 0.001, 13.0, 0.1, 5, 6, 5.5],    # not in the grid: left out
                     [7650.0, 0, 1, 0, 9, 0.010, 18.0, -0.2, 2, 3, 2.5]]}    # no OI: left out
    (tmp_path / f"gex_full_SPX_{DAY}.jsonl").write_text(json.dumps(full) + "\n", encoding="utf-8")
    candles = [{"datetime": ts(hm) * 1000, "close": px} for hm, px in
               (("09:30", 7690.0), ("09:31", 7695.0), ("12:55", 7701.0), ("12:56", 7702.0))]
    monkeypatch.setattr(rb, "load_range", lambda sym, a, b: [c for c in candles if a <= c["datetime"] < b])
    return tmp_path


def gex_at(rows, exps, exp, k):
    return next(r[4] for r in rows if exps[r[1]] == exp and r[0] == k)


def test_rebuilds_only_the_minutes_before_recording(day_files):
    path = rb.rebuild(DAY, str(day_files))
    lines = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines()]
    # 12:56's minute closes at 12:56:59, after recording started at 12:56:51
    assert [l["ts"][11:19] for l in lines] == ["09:30:59", "09:31:59", "12:55:59"]
    first = lines[0]
    assert first["spot"] == 7690.0 and first["rebuilt"]["contracts"] == 3
    assert {(first["exp"][r[1]], r[0]): (r[2], r[3]) for r in first["rows"]} == {
        (DAY, 7700.0): (100, 200), ("2026-10-20", 7750.0): (50, 0)}
    when = datetime.fromisoformat(first["ts"])
    T0 = bs.t_to_close(DAY, now=when)
    g = lambda iv: round(bs._bs_gamma(7690.0, 7700.0, T0, rb.RISK_FREE, iv), 3)   # Schwab's 3 decimals
    assert gex_at(first["rows"], first["exp"], DAY, 7700.0) == round((g(0.15) * 100 - g(0.16) * 200) * 100 * 7690.0)
    assert (day_files / f"gex_grid_SPX_{DAY}.jsonl").read_text().count("\n") == 2, "recorded file untouched"


def test_vol_from_trade_bars_when_saved(day_files):
    T = bs.t_to_close(DAY, now=datetime.fromisoformat(f"{DAY}T09:30:59-04:00"))
    px = bs._bs_price(7690.0, 7700.0, T, rb.RISK_FREE, 0.25, "c")               # a 25% vol trade at 9:30
    (day_files / f"option_trade_bars_SPX_{DAY}.csv").write_text(
        "time,symbol,expiry,strike,side,open,high,low,close,volume\n"
        f"{ts('09:30')},SPXW  261019C07700000,{DAY},7700.0,call,{px},{px},{px},{px},3\n", encoding="utf-8")
    lines = [json.loads(l) for l in Path(rb.rebuild(DAY, str(day_files))).read_text().splitlines()]
    assert [l["rebuilt"]["iv_from_trades"] for l in lines] == [1, 1, 1], "held from the last trade"
    when = datetime.fromisoformat(lines[0]["ts"])
    T0 = bs.t_to_close(DAY, now=when)
    g = lambda iv: round(bs._bs_gamma(7690.0, 7700.0, T0, rb.RISK_FREE, iv), 3)
    assert gex_at(lines[0]["rows"], lines[0]["exp"], DAY, 7700.0) == round((g(0.25) * 100 - g(0.16) * 200) * 100 * 7690.0)


def mins(*hm):
    return [ts(x) for x in hm]


def test_minutes_to_rebuild_takes_the_lead_in_and_long_holes_only():
    d = date(2026, 10, 19)
    # recorded 09:33, then a 1-minute skip (09:35), a 3-minute hole (09:37-09:39), recorded to 09:41
    rec = [ts(h) + 20 for h in ("09:33", "09:34", "09:36", "09:40", "09:41")]
    got = rb.minutes_to_rebuild(rec, d)
    assert [datetime.fromtimestamp(t, ET).strftime("%H:%M") for t in got[:6]] == ["09:30", "09:31", "09:32", "09:37", "09:38", "09:39"]
    assert "09:35" not in [datetime.fromtimestamp(t, ET).strftime("%H:%M") for t in got], "one skipped minute is not a hole"
    assert datetime.fromtimestamp(got[-1], ET).strftime("%H:%M") == "15:59", "everything after the last snapshot is a hole"
    # recorded to 15:59: nothing after it
    assert rb.minutes_to_rebuild([ts("09:30") + 5, ts("15:59") + 5, ts("15:58") + 5], d)[-1] != ts("15:59")


@pytest.fixture
def hole_files(tmp_path, monkeypatch):
    """Recorded 09:30-09:31, a hole to 09:40, 09:40-09:41, a 2-minute skip, 09:44, then nothing.
    Full chains at 09:30 (call vol 15%) and 09:36 (call vol 20%)."""
    grid = {"ts": f"{DAY}T09:30:51-04:00", "spot": 7700.0, "exp": [DAY, "2026-10-20"],
            "rows": [[7700.0, 0, 100, 200, -1.0], [7750.0, 1, 50, 0, 1.0]]}
    lines = [{**grid, "ts": f"{DAY}T{hm}:51-04:00"} for hm in ("09:30", "09:31", "09:40", "09:41", "09:44")]
    (tmp_path / f"gex_grid_SPX_{DAY}.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n", encoding="utf-8")
    fields = ["strike", "exp_idx", "side", "oi", "volume", "gamma", "iv", "delta", "bid", "ask", "mark"]
    full = lambda hm, call_iv: {"ts": f"{DAY}T{hm}:46-04:00", "spot": 7700.0, "exp": [DAY, "2026-10-20"], "fields": fields,
                                "rows": [[7700.0, 0, 0, 100, 5, 0.017, call_iv, 0.5, 9, 10, 9.5],
                                         [7700.0, 0, 1, 200, 5, 0.017, 16.0, -0.5, 8, 9, 8.5]]}
    (tmp_path / f"gex_full_SPX_{DAY}.jsonl").write_text(
        json.dumps(full("09:30", 15.0)) + "\n" + json.dumps(full("09:36", 20.0)) + "\n", encoding="utf-8")
    candles = [{"datetime": ts(f"09:{m:02d}") * 1000, "close": 7700.0 + m} for m in range(30, 47)]
    monkeypatch.setattr(rb, "load_range", lambda sym, a, b: [c for c in candles if a <= c["datetime"] < b])
    return tmp_path


def test_rebuilds_a_hole_inside_the_session_from_the_latest_full_chain(hole_files):
    lines = [json.loads(l) for l in Path(rb.rebuild(DAY, str(hole_files))).read_text(encoding="utf-8").splitlines()]
    got = [l["ts"][11:16] for l in lines]
    assert got == [f"09:{m:02d}" for m in range(32, 40)] + ["09:45", "09:46"], "the hole and the tail, not the 2-minute skip"
    assert [l["rebuilt"]["base"][11:16] for l in lines] == ["09:30"] * 4 + ["09:36"] * 6, "vol from the latest chain before each minute"
    last = lines[3], lines[4]                                                  # 09:35 on the 15% chain, 09:36 on the 20% one
    for line, vol in zip(last, (0.15, 0.20)):
        spot, when = line["spot"], datetime.fromisoformat(line["ts"])
        g = lambda iv: round(bs._bs_gamma(spot, 7700.0, bs.t_to_close(DAY, now=when), rb.RISK_FREE, iv), 3)
        assert gex_at(line["rows"], line["exp"], DAY, 7700.0) == round((g(vol) * 100 - g(0.16) * 200) * 100 * spot)


def test_heatmap_fills_holes_flags_them_and_recorded_wins_its_minute(hole_files, monkeypatch):
    monkeypatch.setattr(gs, "_hm_cache", {})
    path = Path(rb.rebuild(DAY, str(hole_files)))
    stats = gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=hole_files)
    assert len(stats["times"]) == 5 and "rebuilt" not in stats, "stats: recorded only"
    h = gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=hole_files, rebuilt=True)
    assert len(h["times"]) == 15 and h["times"] == sorted(h["times"])
    assert h["rebuilt_until"] is None, "nothing rebuilt before the first recorded snapshot"
    assert [t for t, r in zip(h["times"], h["rebuilt"]) if not r] == [ts(x) + 51 for x in ("09:30", "09:31", "09:40", "09:41", "09:44")]
    # a rebuilt line in a minute that has a recorded snapshot is dropped
    first = path.read_text(encoding="utf-8").splitlines()[0]
    path.write_text(path.read_text(encoding="utf-8") + first.replace("T09:32:59", "T09:40:59") + "\n", encoding="utf-8")
    assert len(gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=hole_files, rebuilt=True)["times"]) == 15


def test_check_runs(day_files, capsys):
    rb.check(DAY, str(day_files))
    out = capsys.readouterr().out
    assert "recorded" in out and "rebuilt" in out


def test_heatmap_puts_rebuilt_minutes_first_for_the_chart_only(day_files, monkeypatch):
    monkeypatch.setattr(gs, "_hm_cache", {})
    rb.rebuild(DAY, str(day_files))
    rec = gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=day_files)
    assert len(rec["times"]) == 2 and rec["rebuilt_until"] is None, "stats: recorded only"
    h = gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=day_files, rebuilt=True)
    assert len(h["times"]) == 5 and h["times"] == sorted(h["times"])
    assert h["rebuilt_until"] == ts("12:55") + 59
    assert h["times"][3] == ts("12:56") + 51                                  # recorded from here
    # rebuilt again (e.g. with trade bars): picked up without a restart
    p = day_files / f"gex_grid_rebuilt_SPX_{DAY}.jsonl"
    p.write_text(p.read_text().splitlines()[0] + "\n", encoding="utf-8")
    h2 = gs.load_heatmap("SPX", day=date(2026, 10, 19), data_dir=day_files, rebuilt=True)
    assert len(h2["times"]) == 3 and h2["rebuilt_until"] == ts("09:30") + 59


# ── a whole missed session, from an open-interest capture taken after it ──────────────────
CAP_DAY = "2026-12-04"


def cap_ts(hm: str) -> int:
    return int(datetime.fromisoformat(f"{CAP_DAY}T{hm}:00-05:00").timestamp())


def chain(exp: str, calls: dict, puts: dict) -> dict:
    """Schwab's raw chain shape: {strike: (oi, vol %)} per side."""
    key = f"{exp}:0"
    side = lambda d: {key: {f"{k:.1f}": [{"openInterest": oi, "volatility": vol}] for k, (oi, vol) in d.items()}}
    return {"callExpDateMap": side(calls), "putExpDateMap": side(puts)}


@pytest.fixture
def capture_files(tmp_path, monkeypatch):
    """Nothing recorded on 12/04. The capture: the expired 0DTE (vol after expiry: junk), a
    12/07 expiration, and one past the 30-day window. VIX1D 20% at 9:30."""
    cap = {"captured_at": f"{CAP_DAY}T17:32:13-05:00", "session": CAP_DAY, "chains": {
        CAP_DAY: chain(CAP_DAY, {7300.0: (100, 4.0)}, {7300.0: (200, 630.0)}),
        "2026-12-07": chain("2026-12-07", {7300.0: (50, 14.0), 7350.0: (0, 14.0)}, {}),
        "2027-01-15": chain("2027-01-15", {7300.0: (999, 15.0)}, {})}}
    path = tmp_path / f"oi_capture_SPX_{CAP_DAY}.json"
    path.write_text(json.dumps(cap), encoding="utf-8")
    series = {"$SPX": [{"datetime": cap_ts("09:30") * 1000, "close": 7290.0},
                       {"datetime": cap_ts("09:31") * 1000, "close": 7295.0}],
              "$VIX1D": [{"datetime": cap_ts("09:30") * 1000, "close": 20.0}]}
    monkeypatch.setattr(rb, "load_range", lambda sym, a, b: [c for c in series[sym] if a <= c["datetime"] < b])
    return tmp_path, path


def test_capture_base_keeps_the_live_window_and_leaves_the_0dte_vol_to_trades(capture_files):
    _, path = capture_files
    cap = json.loads(path.read_text(encoding="utf-8"))
    exps, contracts = rb.capture_base(cap, CAP_DAY, 7290.0)
    assert exps == [CAP_DAY, "2026-12-07"], "the live chain's 30 days"
    assert sorted(contracts) == [(CAP_DAY, 7300.0, "c", 100, None), (CAP_DAY, 7300.0, "p", 200, None),
                                 ("2026-12-07", 7300.0, "c", 50, 0.14)], "no OI: left out; 0DTE vol: none"


def test_capture_base_takes_the_chain_strike_count_either_side(capture_files, monkeypatch):
    monkeypatch.setattr(rb, "CHAIN_STRIKES", 1)
    cap = {"chains": {"2026-12-07": chain("2026-12-07", {7200.0: (1, 14.0), 7300.0: (1, 14.0), 7400.0: (1, 14.0)}, {})}}
    assert [c[1] for c in rb.capture_base(cap, CAP_DAY, 7290.0)[1]] == [7200.0, 7300.0]


def test_rebuilds_the_whole_session_from_the_capture(capture_files):
    data_dir, path = capture_files
    lines = [json.loads(l) for l in Path(rb.rebuild_from_capture(CAP_DAY, str(path), str(data_dir))).read_text().splitlines()]
    assert [l["ts"][11:19] for l in lines] == ["09:30:59", "09:31:59"]
    assert lines[1]["rebuilt"] == {"iv_from_trades": 0, "iv_from_vix1d": 2, "contracts": 3,
                                   "base": f"oi capture {CAP_DAY}T17:32:13-05:00"}
    for line in lines:                       # 0DTE on VIX1D (the latest bar for 9:31), 12/07 on its chain vol
        spot, when = line["spot"], datetime.fromisoformat(line["ts"])
        g = lambda exp, iv: round(bs._bs_gamma(spot, 7300.0, bs.t_to_close(exp, now=when), rb.RISK_FREE, iv), 3)
        assert gex_at(line["rows"], line["exp"], CAP_DAY, 7300.0) == round((g(CAP_DAY, 0.20) * 100 - g(CAP_DAY, 0.20) * 200) * 100 * spot)
        assert gex_at(line["rows"], line["exp"], "2026-12-07", 7300.0) == round(g("2026-12-07", 0.14) * 50 * 100 * spot)


def test_capture_rebuild_takes_0dte_vol_from_trades(capture_files):
    data_dir, path = capture_files
    T = bs.t_to_close(CAP_DAY, now=datetime.fromisoformat(f"{CAP_DAY}T09:30:59-05:00"))
    px = bs._bs_price(7290.0, 7300.0, T, rb.RISK_FREE, 0.25, "c")
    (data_dir / f"option_trade_bars_SPX_{CAP_DAY}.csv").write_text(
        "time,symbol,expiry,strike,side,open,high,low,close,volume\n"
        f"{cap_ts('09:30')},SPXW  261204C07300000,{CAP_DAY},7300.0,call,{px},{px},{px},{px},3\n", encoding="utf-8")
    first = json.loads(Path(rb.rebuild_from_capture(CAP_DAY, str(path), str(data_dir))).read_text().splitlines()[0])
    assert (first["rebuilt"]["iv_from_trades"], first["rebuilt"]["iv_from_vix1d"]) == (1, 1)
    g = lambda iv: round(bs._bs_gamma(7290.0, 7300.0, T, rb.RISK_FREE, iv), 3)
    assert gex_at(first["rows"], first["exp"], CAP_DAY, 7300.0) == round((g(0.25) * 100 - g(0.20) * 200) * 100 * 7290.0)


def test_capture_rebuild_refuses_a_recorded_day_or_another_days_capture(capture_files):
    data_dir, path = capture_files
    with pytest.raises(SystemExit):
        rb.rebuild_from_capture("2026-12-03", str(path), str(data_dir))
    (data_dir / f"gex_grid_SPX_{CAP_DAY}.jsonl").write_text("{}\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        rb.rebuild_from_capture(CAP_DAY, str(path), str(data_dir))


def test_a_day_with_only_rebuilt_minutes_shows_on_the_chart_and_in_replay_not_in_stats(capture_files, monkeypatch):
    data_dir, path = capture_files
    monkeypatch.setattr(gs, "_hm_cache", {})
    rb.rebuild_from_capture(CAP_DAY, str(path), str(data_dir))
    assert gs.load_heatmap("SPX", day=date(2026, 12, 4), data_dir=data_dir)["times"] == [], "stats: recorded only"
    h = gs.load_heatmap("SPX", day=date(2026, 12, 4), data_dir=data_dir, rebuilt=True)
    assert h["times"] == [cap_ts("09:30") + 59, cap_ts("09:31") + 59] and h["rebuilt"] == [True, True]
    assert h["rebuilt_until"] == cap_ts("09:31") + 59 and 7300.0 in h["strikes"]
    assert {"date": CAP_DAY, "levels": False, "heatmap": True, "es_split": False, "flow": False} in gs.history_days("SPX", str(data_dir))
