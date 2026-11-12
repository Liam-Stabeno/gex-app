"""tools/backfill_yahoo.py: Yahoo bars become price_history candles, only missing ones are added, and the source is logged."""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import backfill_yahoo as by  # noqa: E402
import price_history as ph   # noqa: E402

ET = ZoneInfo("America/New_York")
T0 = datetime(2026, 11, 5, 9, 30, tzinfo=ET)


def frame(minutes, step=5):
    """A Yahoo-shaped frame: bar-start index in ET, one row per `minutes` offset."""
    idx = pd.DatetimeIndex([T0 + pd.Timedelta(minutes=m) for m in minutes])
    n = len(idx)
    return pd.DataFrame({"Open": [10.0 + i for i in range(n)], "High": [11.0 + i for i in range(n)],
                         "Low": [9.0 + i for i in range(n)], "Close": [10.5 + i for i in range(n)],
                         "Volume": [0] * n}, index=idx)


def test_to_candles_uses_bar_start_in_ms_and_skips_empty_rows():
    df = frame([0, 5, 10])
    df.loc[df.index[1], "Close"] = float("nan")                  # a bar Yahoo has no price for
    c = by.to_candles(df)
    assert [x["datetime"] for x in c] == [int(T0.timestamp() * 1000), int((T0 + pd.Timedelta(minutes=10)).timestamp() * 1000)]
    assert c[0] == {"datetime": c[0]["datetime"], "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 0}


def test_fill_adds_only_missing_bars_and_logs_where_they_came_from(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    ph.append_new("$VIX1D", by.to_candles(frame([5])), "5m")     # Schwab already has the 9:35 bar
    seen = []
    fetch = lambda ticker, interval: seen.append((ticker, interval)) or frame([0, 5, 10], 5 if interval == "5m" else 1)
    now = int((T0 + pd.Timedelta(hours=8)).timestamp() * 1000)

    res = by.fill(["$VIX1D"], fetch_fn=fetch, now_ms=now)

    assert seen == [("^VIX1D", "5m"), ("^VIX1D", "1m")]
    assert [r["datetime"] for r in res[("$VIX1D", "5m")]] == [int(T0.timestamp() * 1000), int((T0 + pd.Timedelta(minutes=10)).timestamp() * 1000)]
    saved = ph.load_candles("$VIX1D", "5m")
    assert [c["datetime"] for c in saved] == sorted({c["datetime"] for c in saved}) and len(saved) == 3   # no duplicate
    assert len(res[("$VIX1D", "1m")]) == 3
    log = [json.loads(line) for line in (tmp_path / "price_history_sources.jsonl").read_text().splitlines()]
    assert [(r["interval"], r["rows"], r["source"], r["days"]) for r in log] == \
        [("5m", 2, "yahoo ^VIX1D", ["2026-11-05"]), ("1m", 3, "yahoo ^VIX1D", ["2026-11-05"])]
    assert by.fill(["$VIX1D"], fetch_fn=fetch, now_ms=now)[("$VIX1D", "5m")] == []         # a second run adds nothing
    assert len((tmp_path / "price_history_sources.jsonl").read_text().splitlines()) == 2    # and logs nothing


def test_fill_skips_the_bar_still_in_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    now = int((T0 + pd.Timedelta(minutes=7)).timestamp() * 1000)   # the 9:35 bar is still open
    res = by.fill(["$VIXEQ"], fetch_fn=lambda t, i: frame([0, 5]), now_ms=now)
    assert [r["datetime"] for r in res[("$VIXEQ", "5m")]] == [int(T0.timestamp() * 1000)]


def test_dry_run_counts_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    ph.append_new("$VIXEQ", by.to_candles(frame([0])), "5m")
    now = int((T0 + pd.Timedelta(hours=8)).timestamp() * 1000)
    res = by.fill(["$VIXEQ"], dry_run=True, fetch_fn=lambda t, i: frame([0, 5, 10]), now_ms=now)
    assert len(res[("$VIXEQ", "5m")]) == 2 and len(res[("$VIXEQ", "1m")]) == 3
    assert len(ph.load_candles("$VIXEQ", "5m")) == 1 and not (tmp_path / "price_history_sources.jsonl").exists()
