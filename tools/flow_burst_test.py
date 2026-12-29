"""
Does a burst of one-way 0DTE flow (src/flow_burst.py, the rule the dashboard flags live) come
before SPX moves? From each day's saved flow and SPX's 1-min bars, scored by idea_stats.

  from the flag     SPX's move the burst's way, from the price it was flagged at
  1 min later       the same, getting in a minute after it: what you could really get
  vs same move      less what SPX did after equal 5-min price moves with no burst: what the
                    options add to price alone
  calm              flagged before SPX had moved; moving: after

Run:  python tools/flow_burst_test.py      (the .venv; in the weekly rerun)
"""
import glob
import json
import os
import re
import sys

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path[:0] = [os.path.join(ROOT, 'src'), os.path.join(ROOT, 'tools')]
import flow_burst as F  # noqa: E402
import idea_stats as I  # noqa: E402
from gex_stats import open_text  # noqa: E402

HORIZONS = (5, 15, 30)
MATCH = 60                # minutes with the nearest price move, each side


def load():
    """(flags, every minute) with SPX's moves after each"""
    spx = {d: g for d, g in I.history('SPX').groupby('day')}
    flags, minutes = [], []
    for path in sorted(glob.glob(os.path.join(I.DATA, 'delta_flow_ticks_2*.json*'))):
        day = re.search(r'\d{4}-\d\d-\d\d', os.path.basename(path)).group()
        g = spx.get(day)
        if g is None or path.endswith('.tmp'):
            continue
        g = g[g['m'].between(0, F.SESSION - 1)]
        if len(g) < 150:
            continue
        with open_text(path) as f:
            pts = json.load(f)['points']
        t, n = F._open_ts(day), int(g['m'].max()) + 1
        close = {t + 60 * int(m): c for m, c in zip(g['m'], g['close'])}
        px = pd.Series(F._filled(close, t, n), dtype=float)
        d = pd.DataFrame({'day': day, 'i': range(n), 'back': px.diff(F.LOOK) / px.diff().abs().rolling(30, min_periods=15).mean()})
        for h in HORIZONS:
            d[f'r{h}'] = px.shift(-h) - px
            d[f'd{h}'] = px.shift(-h - 1) - px.shift(-1)
        found = F.scan(F.per_minute(pts.get('0dte_call', []), t), F.per_minute(pts.get('0dte_put', []), t), close, t, n)
        at = {(f['time'] - t) // 60 - 1: f for f in found}
        d['s'] = [at[i]['dir'] if i in at else 0 for i in range(n)]
        d['calm'] = [at[i]['calm'] if i in at else False for i in range(n)]
        d['near'] = [any(abs(i - j) <= F.GAP for j in at) for i in range(n)]
        d['moved'] = [at[i]['moved'] * at[i]['dir'] if i in at else np.nan for i in range(n)]
        minutes.append(d[d['i'] >= F.WARM])
    x = pd.concat(minutes, ignore_index=True)
    return x[x['s'] != 0].copy(), x


def matched(flags, x, col):
    """What SPX did after the flags' own 5-min price moves when there was no burst about."""
    pool = x[~x['near'] & x['back'].notna() & x[col].notna()].sort_values('back')
    back, after = pool['back'].values, pool[col].values
    at = np.searchsorted(back, flags['back'].values)
    return pd.Series([after[max(0, j - MATCH):j + MATCH].mean() for j in at], index=flags.index)


def main():
    flags, x = load()
    days = x['day'].nunique()
    print(f'{days} days with saved flow, {len(flags)} flags ({len(flags) / days:.1f} a day), {int(flags["calm"].sum())} from a calm price')
    print(f'SPX had already gone the burst\'s way in {100 * (flags["moved"] > 0).mean():.0f}%, by {flags["moved"].mean():.1f} pts on average')
    b = I.Board()
    for name, f in (('all', flags), ('calm', flags[flags['calm']]), ('moving', flags[~flags['calm']])):
        b.section(f'{name}: SPX after the flag, its way')
        for h in HORIZONS:
            b.direction(f'{name}, {h} min, from the flag', f.assign(r=f[f'r{h}']), x[f'r{h}'].mean())
            b.direction(f'{name}, {h} min, 1 min later', f.assign(r=f[f'd{h}']), x[f'd{h}'].mean())
            b.direction(f'{name}, {h} min, 1 min later, vs same move', f.assign(r=f[f'd{h}']), matched(f, x, f'd{h}'))
    b.finish()


if __name__ == '__main__':
    main()
