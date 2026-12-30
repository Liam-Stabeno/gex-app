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
    today_in_areas(list, minutes, today)   what today adds to each area so far
    areas_due(now), start_areas(day)   a new list after every close (background.daily_jobs_loop)

The lists are kept, one dated file each, and never rewritten: the page shows the newest one and
its date. Each area holds the days and prices behind it. They are a map of where past days
started, turned and ended; price turned at them no more often than at the same areas moved
12-44 points (12/29/2026, 643 days of SPY).
"""
import glob
import json
import os
import re
import subprocess
import sys
from datetime import datetime, date, time as dtime, timedelta

import numpy as np

import key_dates
import price_history as ph
import saty

STEP = 15           # minutes: the page's shortest candle, and what its longer ones are made of
FIRST_WIDTH = 8     # points: the areas of the first list, which doesn't say
AFTER = dtime(16, 20)   # ET: the daily jobs have put the day's SPX minutes right by then
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_lists = {}         # path -> (its modified time, the list)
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


def latest_areas(symbol: str, data_dir: str | None = None, wider_than: float = 0) -> dict | None:
    """The newest saved list of areas for the symbol, None when there is none; wider_than: only
    lists whose areas are taller than that many points."""
    for p in sorted(glob.glob(os.path.join(data_dir or ph.DATA_DIR, 'lineup_areas_*.json')), reverse=True):
        if not re.fullmatch(r'lineup_areas_\d{4}-\d{2}-\d{2}(_[\w.]+pt)?\.json', os.path.basename(p)):
            continue
        a = _read_list(p)
        if a and a.get('symbol') == symbol and a.get('areas') and a.get('width', FIRST_WIDTH) > wider_than:
            return a
    return None


def _read_list(path: str) -> dict | None:
    """A saved list, read once: the page asks every second."""
    try:
        stamp = os.stat(path).st_mtime_ns
        if _lists.get(path, (None,))[0] != stamp:
            with open(path, encoding='utf-8') as f:
                _lists[path] = (stamp, json.load(f))
        return _lists[path][1]
    except (OSError, ValueError):
        return None


def in_session(now: datetime) -> bool:
    d = now.date()
    return key_dates.session_on_or_after(d) == d and saty.OPEN <= now.time() < saty._close(d)


def today_in_areas(found: dict | None, minutes: list, today: date) -> dict | None:
    """What today adds to each area of a list from before today: the hours price has spent in
    it so far (a bar's minute spread over its range, as in tools/lineup_areas.py) and where the
    open, and the high and low so far, landed. The close joins with the next list."""
    if not found or found['asof'] >= today.isoformat():
        return None
    s = saty._session(today, _today_rows(minutes, today))
    if not s:
        return None
    lo, hi = np.array([(c['low'], c['high']) for c in s], float).T
    hi = np.maximum(hi, lo + 0.01)
    bottom, top = np.array([(a['low'], a['high']) for a in found['areas']], float).T
    inside = np.clip(np.minimum(hi, top[:, None]) - np.maximum(lo, bottom[:, None]), 0, None) / (hi - lo)
    day = {'open': s[0]['open'], 'high': max(c['high'] for c in s), 'low': min(c['low'] for c in s)}
    return {'day': today.isoformat(), 'hours': [round(float(h), 3) for h in inside.sum(axis=1) / 60],
            'landed': [[i, k, round(v, 2)] for i, a in enumerate(found['areas']) for k, v in day.items()
                       if a['low'] <= v <= a['high']]}


# ── A new list after every close ─────────────────────────────────────────────────────────
def areas_due(now: datetime) -> date | None:
    """The latest finished session when the newest list doesn't have it yet. Never from 9:25
    on a session day until AFTER, when that day's bars have been put right."""
    d = now.date()
    if key_dates.session_on_or_after(d) == d and dtime(9, 25) <= now.time() < AFTER:
        return None
    if now.time() < AFTER:
        d -= timedelta(days=1)
    while key_dates.session_on_or_after(d) != d:
        d -= timedelta(days=1)
    have = latest_areas('SPX')
    return d if have and have['asof'] < d.isoformat() else None


def start_areas(day: date) -> None:
    """Find and save the areas up to `day` in a process of its own, at low priority."""
    os.makedirs(os.path.join(ROOT, 'logs'), exist_ok=True)
    with open(os.path.join(ROOT, 'logs', 'lineup_areas.log'), 'a', encoding='utf-8') as log:
        subprocess.Popen([sys.executable, os.path.join(ROOT, 'tools', 'lineup_areas.py'), '--save', '--quiet', '--day', day.isoformat()],
                         cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0))
