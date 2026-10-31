"""
Does an early GEX reading say what kind of day it will be? On the scoreboard GEX at price
doesn't rank a day's moments, yet days that sit in negative GEX run bigger than days in
positive. That only helps if it's known early, so each day is scored once, from one reading:

  at 9:45, 10:00, 10:30 or 12:00   GEX at price, or net GEX, negative -> the rest of the
                                   day's range beats its usual (median of the 20 sessions
                                   before, for the same stretch)

Against two guesses that need no GEX: the day so far has run bigger than usual, so the rest
will; and yesterday ran bigger than usual, so today will (big days cluster, and negative
GEX tends to follow them). One day is one observation, so moments inside a day can't
inflate it. The fair score is predictions._fair; a reading counts only if it beats both
guesses by more than its 95% bar over days, in both halves of the days.

Run:  python tools/day_type_test.py      (the .venv)
"""
import os
import statistics
import sys
from bisect import bisect_right
from datetime import date

import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import gex_stats  # noqa: E402
import predictions as P  # noqa: E402
import signed_gex_test as sg  # noqa: E402

CHECKS = {'9:45': 15, '10:00': 30, '10:30': 60, '12:00': 150}
USUAL_DAYS, MIN_USUAL = 20, 10
READINGS = ('at_price', 'net')
NAMES = {'at_price': 'GEX at price', 'net': 'net GEX'}


def session_range(bars: list, t_open: int, lo: int, hi: int) -> float | None:
    """The range of minutes lo..hi after 9:30 (None if much of it is missing)."""
    w = [b for b in bars if t_open + 60 * lo <= b[0] < t_open + 60 * hi]
    return P._range(w) if len(w) >= 0.8 * (hi - lo) else None


def usual_range(day: str, days: list, by_day: dict, lo: int, hi: int) -> float | None:
    """The median of that stretch over the sessions before `day`."""
    i = days.index(day)
    vals = [v for d in days[max(i - USUAL_DAYS, 0):i]
            if (v := session_range(by_day[d], P._open_ts(d), lo, hi)) is not None]
    return statistics.median(vals) if len(vals) >= MIN_USUAL else None


def reading_at(t: float, tl: list, tt: list) -> float | None:
    j = bisect_right(tt, t) - 1
    return tl[j][3] if j >= 0 and t - tt[j] <= P.STALE_SEC else None


def day_rows(day: str, days: list, by_day: dict) -> list:
    bars, t_open = by_day[day], P._open_ts(day)
    snaps = P.snapshots(day)
    heat = gex_stats.load_heatmap('SPX', day=date.fromisoformat(day))
    tl = P.level_timeline(heat) if heat.get('times') else []
    tt = [x[0] for x in tl]
    rows = []
    i = days.index(day)
    r, u = (session_range(by_day[days[i - 1]], P._open_ts(days[i - 1]), 0, P.SESSION_MIN),
            usual_range(days[i - 1], days, by_day, 0, P.SESSION_MIN)) if i else (None, None)
    for name, m in CHECKS.items():
        rest, so_far = session_range(bars, t_open, m, P.SESSION_MIN), session_range(bars, t_open, 0, m)
        u_rest, u_far = usual_range(day, days, by_day, m, P.SESSION_MIN), usual_range(day, days, by_day, 0, m)
        if None in (rest, so_far, u_rest, u_far) or rest == u_rest:
            continue
        t = t_open + 60 * m
        rows.append({'day': day, 'check': name, 'bigger': rest > u_rest, 'ratio': rest / u_rest, 'guess': so_far > u_far,
                     'yesterday': None if r is None or u is None else r > u,
                     'at_price': reading_at(t, tl, tt), 'net': P._at(snaps, t, 'total_gex')})
    return rows


def score(x: pd.DataFrame, col: str) -> dict:
    """The reading's fair score and bar, and for each guess its fair score and the reading
    less it per day (mean, bar, first half, later half), on the days that have this reading."""
    said = x[col] < 0
    fair = P._fair(list(zip(said, x['bigger'])))
    hit = (said == x['bigger']).astype(float).set_axis(x['day'])
    out = {'fair': fair['rate'], 'bar': fair['ci']}
    for g in ('guess', 'yesterday'):
        y = x[g].astype(bool)
        out[g] = P._fair(list(zip(y, x['bigger'])))['rate']
        out[f'{g}_edge'] = sg.day_edge(hit, (y == x['bigger']).astype(float).set_axis(x['day']))
    return out


def main():
    by_day = P.sessions(max_age=0)
    days = [d for d in sorted(by_day) if len(by_day[d]) >= sg.SIZE_DAYS]
    rows = []
    for day in days:
        if P.snapshots(day):
            rows += day_rows(day, days, by_day)
    df = pd.DataFrame(rows)
    print(f'{df["day"].nunique()} days {df["day"].min()} .. {df["day"].max()}: one reading a day, the rest of the day bigger than usual?')
    print(f'  {"at":>5s}  {"reading":13s} {"days":>4s} {"bigger":>6s} {"negative":>8s} | {"fair":>9s} {"so far":>6s} {"yesterday":>9s} | '
          f'{"less so far (first / later half)":34s} {"less yesterday":30s} rest of day bigger, negative vs positive')
    tests, passed = 0, []
    for name in CHECKS:
        for col in READINGS:
            x = df[(df['check'] == name) & df[col].notna() & df['yesterday'].notna()]
            if x['bigger'].nunique() < 2 or x['guess'].nunique() < 2 or x['yesterday'].nunique() < 2 or len(x) < MIN_USUAL:
                continue
            s = score(x, col)
            neg, pos = x[x[col] < 0], x[x[col] >= 0]
            print(f'  {name:>5s}  {NAMES[col]:13s} {len(x):4d} {100 * x["bigger"].mean():5.0f}% {100 * (x[col] < 0).mean():7.0f}% | {s["fair"]:3.0f} ±{s["bar"]:3.0f} {s["guess"]:5.0f}% {s["yesterday"]:8.0f}% | '
                  f'{sg.show(s["guess_edge"])}   {sg.show(s["yesterday_edge"])}   '
                  f'{100 * neg["bigger"].mean() if len(neg) else 0:3.0f}% (n {len(neg)}) vs {100 * pos["bigger"].mean() if len(pos) else 0:3.0f}% (n {len(pos)})')
            tests += 1
            if all(sg.holds(s[e]) and s[e][0] > 0 for e in ('guess_edge', 'yesterday_edge')):
                passed.append(f'{NAMES[col]} at {name} beats both guesses')
    print(f'\nRESULT: {tests} tests; about {0.05 * tests:.1f} by chance; passed: ' + (' | '.join(passed) or 'none'))
    df.to_csv(os.path.join(os.environ.get('TEMP', '.'), 'day_type_rows.csv'), index=False)


if __name__ == '__main__':
    main()
