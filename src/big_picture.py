"""
The Big Picture page (/big_picture): SPX's daily candles with the areas where the open, high,
low and close of different days line up.

    daily(symbol, today_bars)   every session's [date, open, high, low, close], today's included
    latest_areas(symbol)        the newest saved list: data/lineup_areas_<date>.json

The lists are kept, one dated file each, and never rewritten: the page shows the newest one and
its date. Each area holds the days and prices behind it. They are a map of where past days
started, turned and ended; price turned at them no more often than at the same areas moved
12-44 points (12/29/2026, 643 days of SPY).
"""
import glob
import json
import os
import re
from datetime import datetime, date, timedelta

import price_history as ph
import saty

_cache = {}         # symbol -> (what the files looked like, sessions before today)


def _bar(d: date, rows: list) -> list | None:
    """A session from its minute bars; the close is the last print in the first minutes after
    the bell, as in saty.daily_bars."""
    s = saty._session(d, rows)
    if not s:
        return None
    until = (datetime.combine(d, saty._close(d)) + timedelta(minutes=saty.PRINT_MIN)).time()
    close = [c for t, c in rows if t <= until][-1]['close']
    return [d.isoformat(), s[0]['open'], max(c['high'] for c in s), min(c['low'] for c in s), close]


def today_bar(minutes: list, today: date) -> list | None:
    """Today's candle so far, from the live 1-min candles; None before the open."""
    start = saty._ms(today)
    rows = saty._by_day([c for c in minutes if c['datetime'] >= start]).get(today)
    return _bar(today, rows) if rows else None


def _stamp(symbol: str, today: date) -> tuple:
    """Changes when the daily file does, or the day; the 1-min file grows every minute, and only
    matters here for finished days the daily file doesn't have yet."""
    p = ph.csv_path(symbol, '1d')
    return today, os.path.getmtime(p) if os.path.exists(p) else 0


def daily(symbol: str, minutes: list, today: date) -> list:
    """[date, open, high, low, close] per session, oldest first. A daily bar is saved a day
    late, so days the daily file misses at its end come from the saved minutes, and today from
    the live ones."""
    stamp = _stamp(symbol, today)
    if _cache.get(symbol, (None,))[0] != stamp:
        out = {}
        for c in ph.load_range(symbol, 0, saty._ms(today), interval='1d'):
            d = datetime.fromtimestamp(c['datetime'] / 1000, tz=ph.ET).date()
            if d.weekday() < 5:
                out[d] = [d.isoformat(), c['open'], c['high'], c['low'], c['close']]
        late = saty._ms(max(out) + timedelta(days=1)) if out else 0
        for d, rows in saty._by_day(ph.load_range(symbol, late, saty._ms(today))).items():
            b = _bar(d, rows)
            if b:
                out.setdefault(d, b)
        _cache[symbol] = (stamp, [out[d] for d in sorted(out)])
    now = today_bar(minutes, today)
    return _cache[symbol][1] + ([now] if now else [])


def latest_areas(symbol: str, data_dir: str | None = None) -> dict | None:
    """The newest saved list of areas for the symbol, None when there is none."""
    for p in sorted(glob.glob(os.path.join(data_dir or ph.DATA_DIR, 'lineup_areas_*.json')), reverse=True):
        if not re.fullmatch(r'lineup_areas_\d{4}-\d{2}-\d{2}\.json', os.path.basename(p)):
            continue
        try:
            with open(p, encoding='utf-8') as f:
                a = json.load(f)
        except (OSError, ValueError):
            continue
        if a.get('symbol') == symbol and a.get('areas'):
            return a
    return None
