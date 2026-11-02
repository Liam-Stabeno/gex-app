"""
What the price idea tests share (daily_bias_test, intraday_pattern_test, cross_asset_test,
gamma_path_test, es_micro_test, option_surface_test): bars by session, and one way of scoring
a signal, so a pass means the same thing in all of them.

A signal says +1 or -1 at a moment; r is what price did next, less `base`, the drift over that
stretch, so a market that rose all year can't flatter a buy signal. One day is one observation,
so calls minutes apart can't inflate a score: the bar comes from how far days differ. A test
passes when the mean clears its 95% bar (Student's t) and the first and later halves of the days
point the same way. A minus means the opposite of the signal worked.

Each call counts once, though, and a day doesn't get one vote: see `weighted`. Averaging a day's
calls first invents reversal. A trending day makes many new highs that win, a day that turns
makes one that loses, and giving those days a vote each overweights the turn: on pure random
walks that scored new highs -11.6 pts to the close and VWAP stretches +8.9, when the truth is 0.

With this many tests some pass by luck, so each Board also:
  placebo   flips each day's result by coin and scores it the same: what luck alone passes
  FDR       marks the passes that survive a 10% false discovery rate (Benjamini-Hochberg)

Prices are logs scaled to the latest close, so a point means the same in 2024 as now.
"""
import math
import os
import zlib
from datetime import datetime, time as dtime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo('America/New_York')
ROOT = r'C:\Productivity\TradingApp'
DATA = os.path.join(ROOT, 'data')
OPEN_MIN = 570                   # 9:30
SESSION_MIN = 390
SESSION_SHARE = 0.75             # of a session's bars, or it doesn't count (drops half days)
SETTLED = dtime(16, 15)          # a session counts as finished from here
MIN_DAYS = 10
FDR = 0.10
SHOW_BEST = 10


def finished(now: datetime | None = None) -> str:
    """The last day that can count: today only once it has settled."""
    now = now or datetime.now(ET)
    return (now if now.time() >= SETTLED else now - timedelta(days=1)).date().isoformat()


def history(sym: str, grain: str = '', weekends: bool = False) -> pd.DataFrame:
    """Bars with day and m, minutes since 9:30. grain: '' 1 min, '_5m', '_1d'."""
    x = pd.read_csv(os.path.join(DATA, f'price_history_{sym}{grain}.csv'))
    x = x.drop_duplicates('datetime').sort_values('datetime', ignore_index=True)
    et = pd.to_datetime(x['datetime'], unit='ms', utc=True).dt.tz_convert(ET)
    x['day'] = et.dt.strftime('%Y-%m-%d')
    x['m'] = et.dt.hour * 60 + et.dt.minute - OPEN_MIN
    x['weekday'] = et.dt.weekday
    return x[(x['day'] <= finished()) & (weekends | (x['weekday'] < 5))].reset_index(drop=True)


def grids(sym: str, grain: int = 1):
    """Regular hours, a function of a column giving days x bars, unchanged. Column j is the bar
    from 9:30 + j * grain."""
    x = history(sym, '' if grain == 1 else f'_{grain}m')
    x = x[(x['m'] >= 0) & (x['m'] < SESSION_MIN) & (x['m'] % grain == 0)]
    bars = SESSION_MIN // grain
    x = x[x.groupby('day')['m'].transform('size') >= SESSION_SHARE * bars].assign(j=lambda f: f['m'] // grain)
    return lambda col: x.pivot(index='day', columns='j', values=col).reindex(columns=range(bars))


def sessions(sym: str, grain: int = 1, level: float | None = None) -> SimpleNamespace:
    """o, h, l, c are logs scaled to `level` (default the last close), v is volume, raw the real
    closes, all days x bars."""
    grid = grids(sym, grain)
    level = level or float(grid('close').ffill(axis=1).iloc[-1, -1])
    days = list(grid('close').index)
    raw = grid('close').ffill(axis=1).values
    scaled = {k: level * np.log(grid(k).values) for k in ('open', 'high', 'low')}
    return SimpleNamespace(days=days, o=scaled['open'], h=scaled['high'], l=scaled['low'], c=level * np.log(raw), raw=raw,
                           v=grid('volume').fillna(0.0).values, level=level, grain=grain)


def daily(sym: str) -> pd.Series:
    """Daily closes by day."""
    x = history(sym, '_1d')
    return x.set_index('day')['close']


def t_bar(df: int) -> float:
    """Student's t at 95%, two-sided (Cornish-Fisher; right to 0.01 from 5 degrees of freedom)."""
    z = 1.959964
    return (z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)
            + (3 * z ** 7 + 19 * z ** 5 + 17 * z ** 3 - 15 * z) / (384 * df ** 3))


def p_value(t: float, df: int) -> float:
    """Two-sided, through the normal (Abramowitz & Stegun 26.7.8)."""
    z = abs(t) * (1 - 1 / (4 * df)) / math.sqrt(1 + t * t / (2 * df))
    return math.erfc(z / math.sqrt(2))


def survivors(ps: list, rate: float = FDR) -> list:
    """Benjamini-Hochberg: which of these p-values survive."""
    order = sorted(range(len(ps)), key=lambda i: ps[i])
    cut = -1
    for k, i in enumerate(order):
        if ps[i] <= rate * (k + 1) / len(ps):
            cut = k
    keep = [False] * len(ps)
    for i in order[:cut + 1]:
        keep[i] = True
    return keep


def _stats(d: pd.Series) -> dict:
    n = len(d)
    se = d.std(ddof=1) / n ** 0.5
    half = n // 2
    mean = d.mean()
    return {'days': n, 'mean': mean, 'bar': t_bar(n - 1) * se, 'first': d.iloc[:half].mean(), 'later': d.iloc[half:].mean(),
            'p': p_value(mean / se, n - 1) if se > 0 else 1.0}


def holds(r: dict) -> bool:
    return abs(r['mean']) > r['bar'] and r['first'] * r['later'] > 0


def weighted(v: pd.Series, day: pd.Series, days=None) -> pd.Series:
    """One value a day, whose mean is the mean over calls: a day's total over the average calls
    a day. `days` adds days with no calls, as zeros, to compare two sets of calls."""
    totals = v.groupby(day).sum()
    if days is not None:
        totals = totals.reindex(days, fill_value=0.0)
    return totals * len(totals) / len(v)


class Board:
    """The tests of one tool: prints each as it's scored, then the RESULT line."""

    def __init__(self, unit: str = 'pts', min_days: int = MIN_DAYS, quiet: bool = False):
        self.unit, self.min_days, self.quiet, self.rows, self.placebo = unit, min_days, quiet, [], 0

    def section(self, title: str):
        if self.quiet:
            return
        print(f'\n== {title}')
        print(f'  {"":52s} {"days":>4s} {"calls":>6s} | {self.unit + " (first / later half)":34s} {"hit":>4s} {"p":>6s}')

    def days(self, name: str, per_day: pd.Series, calls: int, hit: float = float('nan')) -> dict | None:
        """Score one value a day."""
        d = per_day.dropna().sort_index()
        if len(d) < self.min_days:
            return None
        r = {'name': name, 'calls': calls, 'hit': hit, **_stats(d)}
        flips = np.random.default_rng(zlib.crc32(name.encode())).choice([-1.0, 1.0], len(d))
        self.placebo += holds(_stats(d * flips))
        r['pass'] = holds(r)
        self.rows.append(r)
        if self.quiet:
            return r
        print(f'  {name:52s} {r["days"]:4d} {calls:6d} | {r["mean"]:+7.2f} ±{r["bar"]:5.2f} ({r["first"]:+7.2f} / {r["later"]:+7.2f})    '
              f'{"" if hit != hit else f"{100 * hit:3.0f}%":>4s} {r["p"]:6.3f}{"  PASS" if r["pass"] else ""}', flush=True)
        return r

    def direction(self, name: str, x: pd.DataFrame, base=0.0) -> dict | None:
        """x has day, s (+1 / -1, 0 is no call) and r. The hit is averaged over up and down
        calls, so a signal that only ever says buy gets no credit for a rising market."""
        x = x[(x['s'] != 0) & x['s'].notna() & x['r'].notna()]
        if x.empty:
            return None
        base = base if np.isscalar(base) else base[x.index]
        right = x['s'] * x['r'] > 0
        sides = [right[x['s'] == k].mean() for k in (1, -1) if (x['s'] == k).any()]
        return self.days(name, weighted(x['s'] * (x['r'] - base), x['day']), len(x), float(np.mean(sides)))

    def passes(self) -> int:
        return sum(r['pass'] for r in self.rows)

    def best(self) -> list:
        return sorted(self.rows, key=lambda r: r['p'])[:SHOW_BEST]

    def finish(self, rows_file: str | None = None):
        keep = survivors([r['p'] for r in self.rows])
        for r, k in zip(self.rows, keep):
            r['fdr'] = k
        print('\nBEST, by p:')
        for r in self.best():
            print(f'  {r["name"]:52s} {r["mean"]:+7.2f} ±{r["bar"]:5.2f} ({r["first"]:+7.2f} / {r["later"]:+7.2f}) p {r["p"]:.4f}'
                  f'{"  FDR" if r["fdr"] else ""}{"  PASS" if r["pass"] else ""}')
        n = len(self.rows)
        passed = [r for r in self.rows if r['pass']]
        print(f'\nplacebo: {self.placebo} of {n} pass with each day flipped by coin')
        print(f'FDR {100 * FDR:.0f}%: ' + (' | '.join(r['name'] for r in self.rows if r['fdr']) or 'none survive'))
        if rows_file:
            pd.DataFrame(self.rows).to_csv(os.path.join(os.environ.get('TEMP', '.'), rows_file), index=False)
        print(f'RESULT: {n} tests; about {0.05 * n:.1f} by chance; passed: '
              + (' | '.join(r['name'] + (' (against)' if r['mean'] < 0 else '') for r in passed) or 'none'))
