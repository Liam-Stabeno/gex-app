"""
The Big Picture page (/big_picture): SPX's daily candles with the areas where the open, high,
low and close of different days line up.

    daily(symbol, minutes, today)      every session's [date, open, high, low, close], today's
                                       included (minutes: the live 1-min candles)
    intraday(symbol, minutes, today)   the same sessions in 15-minute candles, as far back as
                                       the saved minutes go; the page adds them up to 30 min,
                                       1 hour and 4 hours
    latest_areas(symbol)               the newest saved list: data/lineup_areas_<date>.json, or
                                       _<width>pt.json from tools/lineup_areas.py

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

STEP = 15           # minutes: the page's shortest candle, and what its longer ones are made of
_cache = {}         # (symbol, which) -> (what the files looked like, sessions before today)


def _last_print(d: date, rows: list) -> float:
    """A session's close: the last print in the first minutes after the bell, as in
    saty.daily_bars."""
    until = (datetime.combine(d, saty._close(d)) + timedelta(minutes=saty.PRINT_MIN)).time()
    return [c for t, c in rows if t <= until][-1]['close']


def _bar(d: date, rows: list) -> list | None:
    """A session from its minute bars."""
    s = saty._session(d, rows)
    if not s:
        return None
    return [d.isoformat(), s[0]['open'], max(c['high'] for c in s), min(c['low'] for c in s), _last_print(d, rows)]


def _steps(d: date, rows: list) -> list | None:
    """A session in 15-minute candles: [date, epoch second of 9:30, [[n, open, high, low,
    close], ...]], n = how many quarter hours after 9:30 it starts. The last one closes at the
    session's close."""
    first = int(datetime.combine(d, saty.OPEN, ph.ET).timestamp())
    out = {}
    for c in saty._session(d, rows):
        n = (c['datetime'] // 1000 - first) // (STEP * 60)
        b = out.get(n)
        if b is None:
            out[n] = [n, c['open'], c['high'], c['low'], c['close']]
        else:
            b[2], b[3], b[4] = max(b[2], c['high']), min(b[3], c['low']), c['close']
    if not out:
        return None
    end = (datetime.combine(d, saty._close(d), ph.ET).timestamp() - first) // (STEP * 60)
    b = out.get(int(end) - 1)
    if b:
        b[4] = _last_print(d, rows)
        b[2], b[3] = max(b[2], b[4]), min(b[3], b[4])
    return [d.isoformat(), first, [out[n] for n in sorted(out)]]


def _today_rows(minutes: list, today: date) -> list:
    start = saty._ms(today)
    return saty._by_day([c for c in minutes if c['datetime'] >= start]).get(today, [])


def today_bar(minutes: list, today: date) -> list | None:
    """Today's candle so far, from the live 1-min candles; None before the open."""
    return _bar(today, _today_rows(minutes, today))


def today_steps(minutes: list, today: date) -> list | None:
    """Today so far in 15-minute candles, None before the open."""
    return _steps(today, _today_rows(minutes, today))


def _stamp(symbol: str, today: date, interval: str) -> tuple:
    """Changes when that file does, or the day; the 1-min file grows every minute, and only its
    finished days matter here."""
    p = ph.csv_path(symbol, interval)
    return today, os.path.getmtime(p) if os.path.exists(p) else 0


def daily(symbol: str, minutes: list, today: date) -> list:
    """[date, open, high, low, close] per session, oldest first. A daily bar is saved a day
    late, so days the daily file misses at its end come from the saved minutes, and today from
    the live ones."""
    stamp, key = _stamp(symbol, today, '1d'), (symbol, 'daily')
    if _cache.get(key, (None,))[0] != stamp:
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
        _cache[key] = (stamp, [out[d] for d in sorted(out)])
    now = today_bar(minutes, today)
    return _cache[key][1] + ([now] if now else [])


def intraday(symbol: str, minutes: list, today: date) -> list:
    """Each session in 15-minute candles (_steps), oldest first: a day's 1-min bars, or its
    5-min ones where those cover more of it (they go back further), and today's live ones."""
    stamp, key = _stamp(symbol, today, '5m'), (symbol, 'intraday')
    if _cache.get(key, (None,))[0] != stamp:
        out = {}
        for interval in ('1m', '5m'):
            for d, rows in saty._by_day(ph.load_range(symbol, 0, saty._ms(today), interval=interval)).items():
                s = _steps(d, rows)
                if s and (d not in out or len(s[2]) > len(out[d][2])):
                    out[d] = s
        _cache[key] = (stamp, [out[d] for d in sorted(out)])
    now = today_steps(minutes, today)
    return _cache[key][1] + ([now] if now else [])


def latest_areas(symbol: str, data_dir: str | None = None) -> dict | None:
    """The newest saved list of areas for the symbol, None when there is none."""
    for p in sorted(glob.glob(os.path.join(data_dir or ph.DATA_DIR, 'lineup_areas_*.json')), reverse=True):
        if not re.fullmatch(r'lineup_areas_\d{4}-\d{2}-\d{2}(_[\w.]+pt)?\.json', os.path.basename(p)):
            continue
        try:
            with open(p, encoding='utf-8') as f:
                a = json.load(f)
        except (OSError, ValueError):
            continue
        if a.get('symbol') == symbol and a.get('areas'):
            return a
    return None
