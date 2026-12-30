"""
What the SPX chart's Saty indicators (templates/dashboard.html, the SATY block) need from
before the chart's first candle:

    warmup_bars(symbol, minutes, before_ms)   earlier bars, so the averages start right
                                              (a 200-bar average needs far more than the
                                              two sessions the chart loads)
    prior_periods(symbol, first, last)        each day's previous close and ATR, for the ATR
                                              levels: by day, week, month, quarter and year

Regular hours only, 9:30 up to the close (16:00, or the calendar's 13:00). The minutes the
chart also shows after it aren't part of the session on TradingView: a one-minute candle on a
1 h chart, or a half day's flat bars after 13:00, would pull the ATR down.
"""
import bisect
import math
from datetime import datetime, date, time as dtime, timedelta

import key_dates
import price_history as ph

MINUTES = (1, 3, 5, 15, 30, 60)         # the chart's timeframes
WARM_BARS = 800                         # what's left of a 200-bar average's start: e^-8
ATR_LEN = 14
OPEN = dtime(9, 30)
PRINT_MIN = 20                          # the official close prints in the first minutes after the bell


def _ms(d: date) -> int:
    return int(datetime.combine(d, dtime(0, 0), ph.ET).timestamp() * 1000)


def _by_day(candles: list) -> dict:
    """{ET date: [(ET time, candle), ...]} from the open on, weekdays only."""
    out = {}
    for c in candles:
        t = datetime.fromtimestamp(c['datetime'] / 1000, tz=ph.ET)
        if t.weekday() < 5 and t.time() >= OPEN:
            out.setdefault(t.date(), []).append((t.time(), c))
    return out


def _close(d: date) -> dtime:
    return dtime.fromisoformat(key_dates.stock_close(d.isoformat()))


def _session(d: date, rows: list) -> list:
    end = _close(d)
    return [c for t, c in rows if t < end]


def warmup_bars(symbol: str, minutes: int, before_ms: int, n: int = WARM_BARS) -> list:
    """The last n bars of `minutes` that start before before_ms, oldest first:
    [epoch s, high, low, close]. Days the 1-min file misses come from the 5-min file when
    the timeframe is a multiple of 5."""
    sessions = math.ceil(n * minutes / 390)
    start = before_ms - (sessions * 2 + 15) * 86_400_000
    days = {d: _session(d, r) for d, r in _by_day(ph.load_range(symbol, start, before_ms)).items()}
    if minutes % 5 == 0:
        for d, r in _by_day(ph.load_range(symbol, start, before_ms, interval='5m')).items():
            five = _session(d, r)
            if len(days.get(d, ())) < 5 * len(five) - 10:
                days[d] = five
    bucket, out = minutes * 60, {}
    for d in sorted(days):
        for c in days[d]:
            t = c['datetime'] // 1000 // bucket * bucket
            b = out.get(t)
            if b is None:
                out[t] = [t, c['high'], c['low'], c['close']]
            else:
                b[1], b[2], b[3] = max(b[1], c['high']), min(b[2], c['low']), c['close']
    return [out[t] for t in sorted(out)][-n:]


def daily_bars(symbol: str, start: date, end: date) -> list:
    """(date, high, low, close) per session from start up to (not including) end: the saved
    daily bars, and days those don't have yet built from the minute bars (a daily bar is
    saved a day late). Weekend rows are left out."""
    a, b = _ms(start), _ms(end)
    out = {}
    for c in ph.load_range(symbol, a, b, interval='1d'):
        d = datetime.fromtimestamp(c['datetime'] / 1000, tz=ph.ET).date()
        if d.weekday() < 5:
            out[d] = (d, c['high'], c['low'], c['close'])
    last = max(out, default=start)
    late = _ms(last + timedelta(days=1))
    for interval in ('1m', '5m'):
        for d, rows in _by_day(ph.load_range(symbol, late, b, interval=interval)).items():
            s = _session(d, rows)
            if d in out or not s:
                continue
            until = (datetime.combine(d, _close(d)) + timedelta(minutes=PRINT_MIN)).time()
            close = [c for t, c in rows if t <= until][-1]['close']
            out[d] = (d, max(c['high'] for c in s), min(c['low'] for c in s), close)
    return [out[d] for d in sorted(out)]


def atr_series(bars: list, n: int = ATR_LEN) -> list:
    """Wilder's ATR after each (date, high, low, close); None until n bars are in."""
    out, atr, seed, prev = [], None, [], None
    for _, h, l, c in bars:
        tr = h - l if prev is None else max(h - l, abs(h - prev), abs(l - prev))
        prev = c
        if atr is None:
            seed.append(tr)
            atr = sum(seed) / n if len(seed) == n else None
        else:
            atr += (tr - atr) / n
        out.append(atr)
    return out


PERIODS = {                             # the ATR levels' modes: a date -> the period it is in
    'D': lambda d: d,                                       # Day
    'W': lambda d: d.isocalendar()[:2],                     # Multiday
    'M': lambda d: (d.year, d.month),                       # Swing
    'Q': lambda d: (d.year, (d.month - 1) // 3),            # Position
    'Y': lambda d: d.year,                                  # Long-term
}
HISTORY_START = date(1990, 1, 1)        # all the daily bars there are: 14 yearly bars need them


def period_bars(days: list, key) -> list:
    """Daily (date, high, low, close) rows added up by key(date): (first date, high, low,
    close). The first period is left out unless it's a day: the file can start inside it."""
    out, last = [], None
    for d, h, l, c in days:
        k = key(d)
        if k == last:
            f, h0, l0, _ = out[-1]
            out[-1] = (f, max(h0, h), min(l0, l), c)
        else:
            out.append((d, h, l, c))
            last = k
    return out if key is PERIODS['D'] else out[1:]


def prior_periods(symbol: str, first: date, last: date) -> dict:
    """For each weekday first..last, what the ATR levels need in every mode:
    {'YYYY-MM-DD': {'end': when that day closes ('HH:MM' ET),
                    'D' | 'W' | 'M' | 'Q' | 'Y': {'close', 'atr'}}}
    close: the previous period's close, atr: the 14-period ATR through it. The longer modes
    also have 'high' and 'low', the current period's so far from the sessions before that day
    (absent on its first session). A mode without 14 earlier periods is left out."""
    rows = daily_bars(symbol, HISTORY_START, last)
    dates = [r[0] for r in rows]
    done = {}
    for name, key in PERIODS.items():
        bars = period_bars(rows, key)
        done[name] = list(zip(bars, atr_series(bars)))
    out, d = {}, first
    while d <= last:
        if d.weekday() < 5:
            o = out[d.isoformat()] = {'end': key_dates.stock_close(d.isoformat())}
            for name, key in PERIODS.items():
                (_, _, _, close), atr = next((x for x in reversed(done[name]) if x[0][0] < d and key(x[0][0]) != key(d)),
                                             ((None,) * 4, None))
                if not atr:
                    continue
                o[name] = {'close': close, 'atr': round(atr, 4)}
                a = b = bisect.bisect_left(dates, d)               # rows[a:b]: this period's before d
                while a and key(dates[a - 1]) == key(d):
                    a -= 1
                if a < b:
                    o[name].update(high=max(r[1] for r in rows[a:b]), low=min(r[2] for r in rows[a:b]))
        d += timedelta(days=1)
    return out
