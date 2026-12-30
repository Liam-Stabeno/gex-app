"""
Find the narrow SPX areas for the Big Picture chart: 3-point bands where the open, high, low
and close of different days landed, and how long price spent inside each one.

    python tools/lineup_areas.py [--save] [--from 6760] [--width 3] [--landings 8] [--hours] [--day DATE]

The app runs it by itself after every close (big_picture.start_areas); --day is the session the
list must end with, and nothing is saved while that day's own SPX bars aren't there.

Which areas: every band --width points tall where at least --landings opens, highs, lows and
closes landed over the last 320 sessions, the fullest first, none overlapping. Of equally full
bands the one on the list before stays, so areas don't shift from day to day for nothing. The
areas of the newest wider list (the 32 found by hand on 12/29/2026) that have no such band
inside them keep their own fullest one. The search starts at --from, or lower when price has
been lower in the last 60 sessions.

Time in an area: each bar's minutes spread evenly over its low-high range. SPX's own bars
wherever they are saved (1-min, else 5-min). Days before those (1/26/2026) use SPY's 1-min bars
turned into SPX prices hour by hour: the ratio is the middle one of the hour's high, low and
close (SPX's real hour, from Yahoo, over SPY's), and the result is held inside the hour's real
SPX range. Checked 12/29/2026 on 135 days that have both: half the minutes within 0.32 points
of SPX, 95% within 1.4; one ratio for the whole day was off by 14 points on a day with a bad
SPY print. --hours fetches Yahoo's SPX hours first (kept in data/price_history_SPX_60m.csv).

--save writes data/lineup_areas_<last day>_<width>pt.json and .csv; an existing file is never
overwritten. The page shows the newest list. A map of past prices, not a signal.
"""
import argparse
import csv
import json
import os
import statistics
import sys
from datetime import date, datetime, timedelta

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, 'src'), os.path.join(ROOT, 'tools')]
os.environ.setdefault('GEX_NO_AUTO_REAUTH', '1')

import backfill_yahoo as yahoo  # noqa: E402
import big_picture  # noqa: E402
import price_history as ph  # noqa: E402
import saty  # noqa: E402

SESSIONS, RECENT = 320, 60
STEP = 0.25                                         # areas start on quarter points
KINDS = ('open', 'high', 'low', 'close')
SOURCES = ('SPX 1-min', 'SPX 5-min', 'SPY 1-min matched to SPX hours')


class NotReady(Exception):
    """The day asked for isn't finished, or its own SPX bars aren't saved yet."""


def hour_of(t) -> int:
    """Which hour from the 9:30 open, as Yahoo cuts them: 0 = 9:30-10:30."""
    return (t.hour * 60 + t.minute - 570) // 60


def by_hour(rows: list) -> dict:
    """{hour: (high, low, close)} of a session's [(time, candle), ...]."""
    out = {}
    for t, c in rows:
        h = out.get(hour_of(t))
        out[hour_of(t)] = (max(h[0], c['high']), min(h[1], c['low']), c['close']) if h else (c['high'], c['low'], c['close'])
    return out


def spy_as_spx(spy: list, spx_hours: dict) -> list:
    """SPY's bars as SPX (low, high), matched to SPX's own price in each hour; an hour SPX
    doesn't have uses the nearest one's ratio."""
    mine = by_hour(spy)
    ratio = {h: statistics.median(a / b for a, b in zip(spx_hours[h], mine[h])) for h in mine if h in spx_hours}
    if not ratio:
        return []
    out = []
    for t, c in spy:
        h = hour_of(t)
        r = ratio[min(ratio, key=lambda k: abs(k - h))]
        lo, hi = c['low'] * r, c['high'] * r
        if h in spx_hours:
            top, bottom = spx_hours[h][0], spx_hours[h][1]
            lo, hi = min(max(lo, bottom), top), min(max(hi, bottom), top)
        out.append((lo, hi))
    return out


def minutes_below(bars: list, grid: np.ndarray, minutes: float) -> np.ndarray:
    """Minutes spent below each grid price, each bar's time spread evenly over its range; the
    time in an area is the difference between its two edges."""
    if not bars:
        return np.zeros(len(grid))
    lo, hi = np.array(bars, float).T
    hi = np.maximum(hi, lo + 0.01)
    return np.clip((grid[:, None] - lo) / (hi - lo), 0, 1).sum(axis=1) * minutes


def pick(prices, hours, lows, width: float, landings: int, keep=(), before=()) -> list:
    """The lows of the areas: the fullest bands first (a tie goes to one of `before`, then to
    the most time), none overlapping; then the fullest band inside each area of `keep` that has
    none yet."""
    p = np.sort(np.asarray(prices, float))
    n = np.searchsorted(p, lows + width + 1e-9, 'right') - np.searchsorted(p, lows - 1e-9, 'left')
    out = []

    def add(idx) -> bool:
        for i in idx:
            if n[i] and all(abs(lows[i] - x) >= width for x in out):
                out.append(float(lows[i]))
                return True
        return False

    old = np.isin(np.round(lows / STEP), np.round(np.asarray(before, float) / STEP))
    order = np.lexsort((-np.asarray(hours), ~old, -n))
    for i in order:
        if n[i] < landings:
            break
        add([i])
    for a, b in keep:
        if not any(a <= x + width / 2 <= b for x in out):
            add([i for i in order if lows[i] >= a - 1e-9 and lows[i] + width <= b + 1e-9])
    return sorted(out, reverse=True)


def save_hours() -> int:
    """Yahoo's hourly SPX (two years back) into data/price_history_SPX_60m.csv; new bars only."""
    import yfinance as yf
    df = yf.Ticker('^GSPC').history(period='729d', interval='1h', auto_adjust=False)
    rows = ph.append_new('$SPX', ph.finished(yahoo.to_candles(df), 3_600_000), '60m')
    yahoo.log_rows('$SPX', '60m', '^GSPC', rows)
    return len(rows)


def sessions(symbol: str, interval: str, first: date, until: date) -> dict:
    """{date: the regular session's [(time, candle), ...]}, both days included."""
    days = saty._by_day(ph.load_range(symbol, saty._ms(first), saty._ms(until + timedelta(days=1)), interval=interval))
    return {d: [(t, c) for t, c in rows if t < saty._close(d)] for d, rows in days.items()}


def time_profile(days: list, grid: np.ndarray) -> tuple:
    """({day: minutes_below}, {day: where its minutes came from, None without any})."""
    first, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    one, five, spy = (sessions(s, i, first, last) for s, i in (('$SPX', '1m'), ('$SPX', '5m'), ('SPY', '1m')))
    hours = sessions('$SPX', '60m', first, last)
    out, used = {}, {}
    for day in days:
        d = date.fromisoformat(day)
        end = saty._close(d)
        full = end.hour * 60 + end.minute - 570
        if len(one.get(d, [])) >= 0.95 * full:
            src, bars, mins = SOURCES[0], one[d], 1
        elif len(five.get(d, [])) >= 0.95 * full / 5:
            src, bars, mins = SOURCES[1], five[d], 5
        else:
            src, bars, mins = SOURCES[2], None, 1
        pairs = [(c['low'], c['high']) for _, c in bars] if bars else spy_as_spx(spy.get(d, []), by_hour(hours.get(d, [])))
        used[day] = src if pairs else None
        if pairs:
            out[day] = minutes_below(pairs, grid, mins)
    return out, used


def find(start: float, width: float, landings: int, keep=(), before=(), day: str | None = None) -> dict:
    """The areas up to `day` (the latest finished session without one)."""
    today = datetime.now(ph.ET).date()
    live = ph.load_range('$SPX', saty._ms(today))
    if datetime.now(ph.ET).time() < saty._close(today):
        live = []                                    # a day still going isn't in the list
    days = [d for d in big_picture.daily('$SPX', live, today) if not day or d[0] <= day][-SESSIONS:]
    if day and days[-1][0] != day:
        raise NotReady(f'{day} is not in the saved prices yet (they end {days[-1][0]})')
    names, recent = [d[0] for d in days], {d[0] for d in days[-RECENT:]}
    land = [(v, d[0], k) for d in days for k, v in zip(KINDS, d[1:])]
    top = max(d[2] for d in days)
    start = min(start, min(d[3] for d in days[-RECENT:]) // 10 * 10)
    lows = np.arange(start, top, STEP)
    grid = np.arange(start, top + width + STEP, STEP)
    spent, used = time_profile(names, grid)
    if day and used[day] not in SOURCES[:2]:
        raise NotReady(f"{day}: SPX's own bars are not complete yet")
    w = round(width / STEP)
    total = lambda pick_days: sum((spent[d] for d in pick_days if d in spent), np.zeros(len(grid))) / 60  # noqa: E731
    everything, lately = total(names), total(recent)
    inside = lambda t: t[w:w + len(lows)] - t[:len(lows)]  # noqa: E731
    hours, hours_60 = inside(everything), inside(lately)
    areas = []
    for lo in pick([v for v, *_ in land], hours, lows, width, landings, keep, before):
        i = round((lo - start) / STEP)
        rows = [x for x in land if lo - 1e-9 <= x[0] <= lo + width + 1e-9]
        areas.append({'low': lo, 'high': lo + width, 'hours': round(float(hours[i]), 2), 'hours_60': round(float(hours_60[i]), 2),
                      'days_60': len({d for _, d, _ in rows if d in recent}),
                      'prices': [{'day': d, 'kind': k, 'price': round(v, 2)} for v, d, k in rows]})
    return {'asof': names[-1], 'symbol': 'SPX', 'width': width,
            'method': f'{width:g}-point bands where at least {landings} opens, highs, lows and closes landed, and the fullest one '
                      'inside each area of the last wider list; hours = time price spent inside, a bar\'s minutes spread over its range',
            'windows': {'days_60': names[-RECENT:][0], 'longest': names[0]}, 'time_from': {s: list(used.values()).count(s) for s in SOURCES},
            'days_without_minutes': [d for d, s in used.items() if not s], 'areas': areas}


def save(found: dict) -> str:
    """The .csv, then the .json under its own name only once it is whole: the page reads it."""
    base = os.path.join(ph.DATA_DIR, f"lineup_areas_{found['asof']}_{found['width']:g}pt")
    if os.path.exists(base + '.json'):
        raise FileExistsError(base + '.json')
    with open(base + '.csv', 'w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow('low high hours hours_60 landings opens highs lows closes days_and_prices'.split())
        for a in found['areas']:
            w.writerow([a['low'], a['high'], a['hours'], a['hours_60'], len(a['prices']),
                        *(sum(p['kind'] == k for p in a['prices']) for k in KINDS),
                        '; '.join(f"{p['day']} {p['kind']} {p['price']}" for p in a['prices'])])
    with open(base + '.json.tmp', 'w', encoding='utf-8', newline='\n') as f:
        json.dump(found, f, indent=1)
    os.replace(base + '.json.tmp', base + '.json')
    return base + '.json'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--from', dest='start', type=float, default=6760, help='lowest price to search')
    ap.add_argument('--width', type=float, default=3)
    ap.add_argument('--landings', type=int, default=8)
    ap.add_argument('--hours', action='store_true', help="fetch Yahoo's SPX hours first")
    ap.add_argument('--day', help='the session the list must end with (YYYY-MM-DD)')
    ap.add_argument('--save', action='store_true')
    ap.add_argument('--quiet', action='store_true', help='one line instead of every area')
    a = ap.parse_args()
    if a.hours:
        print('SPX hours added:', save_hours())
    wide, last = big_picture.latest_areas('SPX', wider_than=a.width), big_picture.latest_areas('SPX')
    try:
        found = find(a.start, a.width, a.landings, [(x['low'], x['high']) for x in wide['areas']] if wide else (),
                     [x['low'] for x in last['areas']] if last and last.get('width') == a.width else (), a.day)
    except NotReady as e:
        sys.exit(f'{datetime.now(ph.ET):%Y-%m-%d %H:%M} ET not saved: {e}')
    print(f"{found['asof']}: {len(found['areas'])} areas since {found['windows']['longest']}, time from {found['time_from']}, "
          f"no minutes for {found['days_without_minutes'] or 'no day'}")
    for x in [] if a.quiet else sorted(found['areas'], key=lambda x: -x['hours']):
        print(f"  {x['low']:.2f}-{x['high']:.2f}  {x['hours']:5.1f} h ({x['hours_60']:.1f} in the last {RECENT})  x{len(x['prices'])}")
    if a.save:
        try:
            print('saved', save(found))
        except FileExistsError as e:
            sys.exit(f'already saved: {e}')


if __name__ == '__main__':
    main()
