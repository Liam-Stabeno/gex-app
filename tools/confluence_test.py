"""
Do turns work better when more of the chart's tools agree? (the user's idea, 12/31/2026)

Every turn: a candle makes a new 20-minute low, closes in its upper half, and the next one closes
over its high. Turns down are the mirror. Known at that close, how many of these agree:

  places      within 1.5 points of one, each also tested against the same places moved 6 to 13 points:
              yesterday    its high, low or close, or today's open
              last 5 days  the highs and lows of the 4 sessions before yesterday
              their swings where the last 5 sessions turned inside the day (the extreme of an hour)
              today's lows  where price turned up earlier today; today's highs, where it turned down
              day's end    the low of the day so far, half an hour old or more
              overnight    /ES's high or low before 9:30, at SPX's distance from it
              ATR levels   23.6 to 100% of the 14-day ATR from the previous close (Saty)
              old prices   3 or more opens, highs, lows, closes of the last 320 days
  638 days    higher low   above the lowest price of the 50 minutes before
              volume       /ES's busiest minute of the last 15
              phase        the oscillator past 61.8, stretched
              compressed   compression in the 5 minutes before
              ribbon       the 13 average on the turn's side of the 48
              average      within 2 points of the 200 average
  newer data  green        into a strike with positive 0DTE GEX, 5% or more of the biggest
              medal        at one of the 3 biggest 0DTE strikes
              support      at the app's own support (turns up) or resist (down) of the last half hour
              pin          the True Pin 3 to 25 points away on the turn's side
              charm        the charm flow with the turn
              TICK         past -300 in that minute, back over 0 by the next close
              VIX          lower at the confirming close than at the low
              flow         0DTE flow against the turn in the 3 minutes before, with it in the last
              /ES delta    more bought than sold in the minute of the new low

Written down before any result was seen; every one counts the same. Scored by idea_stats, each
clock minute's drift out. The first part runs again on days whose minutes got coin-flip directions.

Run:  python tools/confluence_test.py      (the .venv; about a minute)
"""
import bisect
import csv
import glob
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import date

import numpy as np
import pandas as pd

import book_rules_test as T
import idea_stats as I

N = 390
PLACES = ('yesterday', 'last 5 days', 'their swings', "today's lows", "today's highs", "day's end", 'overnight', 'ATR levels', 'old prices')
OLD = ('higher low', 'volume', 'phase', 'compressed', 'ribbon', 'average') + PLACES
NEW = ('green', 'medal', 'support', 'pin', 'charm', 'TICK', 'VIX', 'flow', '/ES delta')
NEAR, SHIFTS = 1.5, (-13, -9, -6, 6, 9, 13)
FIBS = (.236, .382, .5, .618, .786, 1)
WIN, LOSE = 9, 4


def grid(sym, days, col):
    x = I.history(sym)
    x = x[(x.m >= 0) & (x.m < N)]
    return x.pivot(index='day', columns='m', values=col).reindex(index=days, columns=range(N)).values


def swings(lo, w):
    """[(minute it was known, price)] of the lows that were the lowest of w minutes either side"""
    v = pd.Series(lo).rolling(2 * w + 1, center=True).min().values
    return [(i + w, lo[i]) for i in np.flatnonzero(lo == v)]


def overnight(days, z):
    """/ES's high and low from 18:00 to 9:30 in SPX's terms: less their distance at 9:31"""
    x = I.history('ES', weekends=True)
    t, H, L, C = x.datetime.values // 60000, x.high.values, x.low.values, x.close.values
    out = []
    for i, d in enumerate(days):
        t0 = int(pd.Timestamp(f'{d} 09:30', tz='America/New_York').timestamp()) // 60
        a, b = np.searchsorted(t, [t0 - 930, t0])
        k = np.searchsorted(t, t0 + 1)
        ok = b - a > 300 and k < len(t) and t[k] == t0 + 1
        gap = T.LEVEL * np.log(C[k]) - z[3][i, 1] if ok else np.nan
        out.append((T.LEVEL * np.log(H[a:b].max()) - gap, T.LEVEL * np.log(L[a:b].min()) - gap) if ok else (np.nan, np.nan))
    return out


def turns(z, vol, daily, night=None):
    """One row a turn: day, minute of the confirming close, side, what agreed, what came next"""
    out = []
    drift = {k: np.array([(z[3][:, m + k] - z[3][:, m]).mean() if m + k < N else np.nan for m in range(N)]) for k in (15, 30, 60)}
    for s in (1, -1):
        o, h, lo, c = z if s > 0 else (-z[0], -z[2], -z[1], -z[3])
        flat = pd.Series(c.ravel())
        pc = np.r_[c[0, 0], c.ravel()[:-1]]
        tr = pd.Series(np.maximum(h.ravel(), pc) - np.minimum(lo.ravel(), pc))
        e = {n: flat.ewm(span=n, adjust=False).mean() for n in (13, 21, 48, 200)}
        atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
        ph = ((flat - e[21]) / (3 * atr) * 100).ewm(span=3, adjust=False).mean().values.reshape(c.shape)
        comp = (flat.rolling(21).std(ddof=0) < atr).values.reshape(c.shape)
        e = {n: v.values.reshape(c.shape) for n, v in e.items()}
        hd, ld = h.max(1), lo.min(1)
        dtr = np.r_[hd[0] - ld[0], np.maximum(hd[1:], c[:-1, -1]) - np.minimum(ld[1:], c[:-1, -1])]
        datr = pd.Series(dtr).ewm(alpha=1 / 14, adjust=False).mean().values
        wide = [[p for w in (lo[d], -h[d]) for _, p in swings(w, 30)] for d in range(len(c))]
        wide = [[abs(p) for p in x] if s > 0 else [-abs(p) for p in x] for x in wide]
        for d in range(5, len(c)):
            ups, dns = swings(lo[d], 10), [(m, -p) for m, p in swings(-h[d], 10)]
            fixed = {'yesterday': [o[d, 0], hd[d - 1], ld[d - 1], c[d - 1, -1]],
                     'last 5 days': [x for q in range(d - 5, d - 1) for x in (hd[q], ld[q])],
                     'their swings': [x for q in range(d - 5, d) for x in wide[q]],
                     'overnight': [s * x for x in night[d]] if night is not None else [],
                     'ATR levels': [c[d - 1, -1] + g * f * datr[d - 1] for f in FIBS for g in (1, -1)]}
            old = np.sort(s * np.array([x for y in daily[max(0, d - 320):d] for x in y[1:5]])) if daily is not None else np.empty(0)
            last = -99
            for m in range(65, 361):
                k = m - 1
                if m - last < 10 or lo[d, k] > lo[d, k - 20:k].min() or c[d, m] <= h[d, k] or c[d, k] < (h[d, k] + lo[d, k]) / 2:
                    continue
                last, low = m, lo[d, k]
                a = {'higher low': low > lo[d, k - 60:k - 10].min(), 'phase': ph[d, k] <= -61.8, 'compressed': comp[d, k - 5:k + 1].any(),
                     'ribbon': e[13][d, k] > e[48][d, k], 'average': abs(low - e[200][d, k]) <= 2,
                     'volume': bool((vol[d, k] >= np.nan_to_num(vol[d, k - 15:k])).all())}
                i = lo[d, :k].argmin()
                at = {**fixed, "today's lows": [p for q, p in ups if q <= k], "today's highs": [p for q, p in dns if q <= k], "day's end": [lo[d, i]] if k - i >= 30 else []}
                for name, x in at.items():
                    gap = np.abs(np.asarray(x, float) - low)
                    a[name] = bool((gap <= NEAR).any())
                    a['moved ' + name] = np.mean([(np.abs(np.asarray(x, float) + q - low) <= NEAR).any() for q in SHIFTS]) if len(x) else 0.0
                there = lambda q: np.searchsorted(old, low + q + NEAR) - np.searchsorted(old, low + q - NEAR) >= 3        # noqa: E731
                a['old prices'], a['moved old prices'] = bool(there(0)), np.mean([there(q) for q in SHIFTS])
                e0 = c[d, m]
                u, w = np.flatnonzero(h[d, m + 1:] >= e0 + WIN), np.flatnonzero(lo[d, m + 1:] <= e0 - LOSE)
                u, w = u[0] if len(u) else 999, w[0] if len(w) else 999
                r = {f'r{n}': c[d, m + n] - e0 - s * drift[n][m] if m + n < N else np.nan for n in (15, 30, 60)}
                out.append({'d': d, 'm': m, 's': s, 'k': k, 'low': s * low, 'close': s * c[d, k], **a, **r, 'race': float(u < w)})
    return pd.DataFrame(out)


def newer(a):
    """What only the app's own recordings can say about one day's turns: [{indication: True / False}]"""
    day, rows, level = a
    sys.path.insert(0, os.path.join(I.ROOT, 'src'))
    import gex_stats as G
    t0 = int(pd.Timestamp(f'{day} 09:30', tz='America/New_York').timestamp())
    try:
        h = G.load_heatmap('SPX', day=date.fromisoformat(day))
    except Exception:
        h = {'times': []}
    try:
        with G.open_text(G.archived(G.day_file(f'delta_flow_ticks_{day}.json'))) as f:
            p = json.load(f)['points']
        f_ = {k: {x['time']: x['value'] for x in p[k]} for k in ('0dte_call', '0dte_put')}
        flow = lambda m: sum(v[t0 + 60 * m] - v[t0 + 60 * m - 60] for v in f_.values())      # noqa: E731
        flow(100)
    except Exception:
        flow = None
    snap = G.day_file(f'gex_snapshots_SPX_{day}.csv')
    snap = [(int(pd.Timestamp(r['timestamp']).tz_localize('America/Los_Angeles').timestamp()), r) for r in csv.DictReader(G.open_text(snap))] if snap else []
    p = G.day_file(f'internals_{day}.csv')
    tick = {int(r['time']): (float(r['high']), float(r['low']), float(r['close'])) for r in csv.DictReader(G.open_text(p)) if r['symbol'] == '$TICK'} if p else {}
    steps = G.gamma_level_steps('odte', day=date.fromisoformat(day)) if h['times'] else []
    p = G.day_file(f'volume_split_ES_{day}.csv')
    split = {int(r['time']): float(r['buy']) - float(r['sell']) for r in csv.DictReader(G.open_text(p))} if p else {}
    out = []
    for i, m, s, low in rows:
        a, k, t = {}, m - 1, t0 + 60 * (m - 1)
        j = bisect.bisect_right(h['times'], t) - 1
        if j >= 0 and t - h['times'][j] <= 300:
            K, g = np.array(h['strikes'], float), np.array(h['odte'][j], float)
            px = np.exp(low / level)
            near = np.abs(K - px) <= 2.6
            big = np.abs(g[np.abs(K - px) <= 100]).max() if len(g) else 0
            if near.any() and big:
                a['green'] = bool((g[near] >= .05 * big).any())
                a['medal'] = bool((np.abs(g[near]) >= np.sort(np.abs(g[np.abs(K - px) <= 150]))[-3]).any())
            seen = {x[q]['strike'] for x in steps if t - 1800 <= x['time'] <= t for q in [('support' if s > 0 else 'resistance')] if x.get(q)}
            a['support'] = any(abs(x - px) <= 2.6 for x in seen)
        j = bisect.bisect_right([x[0] for x in snap], t + 60) - 1
        if j >= 0 and t - snap[j][0] <= 300:
            px, q = np.exp(low / level), snap[j][1]
            if q.get('true_pin'):
                a['pin'] = bool(3 <= s * (float(q['true_pin']) - px) <= 25)
            if q.get('charm_flow'):
                a['charm'] = bool(s * float(q['charm_flow']) > 0)
        if t in tick and t + 60 in tick:
            a['TICK'] = bool((tick[t][1] <= -300 if s > 0 else tick[t][0] >= 300) and s * tick[t + 60][2] > 0)
        if flow:
            try:
                a['flow'] = bool(s * sum(flow(x) for x in range(k - 2, k + 1)) < 0 < s * flow(m))
            except KeyError:
                pass
        if t in split:
            a['/ES delta'] = bool(s * split[t] > 0)
        out.append((i, a))
    return out


def report(x, names, title, coins=None):
    n = x[list(names)].astype(int).sum(axis=1)
    print(f'\n== {title}: {len(x)} turns on {x.day.nunique()} days. How many of {len(names)} agree:')
    base = x.race.mean()
    lo, hi = int(n.quantile(.05)), int(n.quantile(.98))
    for q in range(lo, hi + 1):
        y = x[n <= q] if q == lo else x[n >= q] if q == hi else x[n == q]
        tag = f'{q} or fewer' if q == lo else f'{q} or more' if q == hi else str(q)
        c = '' if coins is None else f' | coin-flip days {np.mean([v[q] for v in coins if q in v]):.0%}'
        print(f'  {tag:11} {len(y):5} turns, {y.day.nunique():3} days | +{WIN} before -{LOSE}: {y.race.mean():.0%} | 15 min {y.r15.mean():+.2f}, 30 min {y.r30.mean():+.2f}, right {(y.r30 > 0).mean():.0%}{c}')
    B = I.Board(quiet=True)
    w = n - n.mean()
    for r in ('r15', 'r30', 'r60'):
        ok = x[r].notna()
        z = B.days(f'more agree, {r[1:]} min', I.weighted((w * x[r])[ok] / w.var(), x.day[ok]), int(ok.sum()))
        print(f'  each one more that agrees adds {z["mean"]:+.2f} ±{z["bar"]:.2f} points over {r[1:]} min (halves {z["first"]:+.2f} / {z["later"]:+.2f}), p {z["p"]:.2f}')
    print('  each on its own, 30 min, with it against without it:')
    ok = x.r30.notna()
    res = []
    for k in names:
        if 'moved ' + k in x:                       # a place: against the same places moved
            a, w_ = x[ok & x[k].astype(bool)], x['moved ' + k][ok]
            if len(a) < 20:
                print(f'    {k:13} only {len(a)}')
                continue
            dd = sorted(set(x.day[ok]))
            f = (w_ * x.r30[ok]).groupby(x.day[ok]).sum().reindex(dd, fill_value=0.0) * len(dd) / w_.sum()
            z = B.days(k, I.weighted(a.r30, a.day, dd) - f, len(a))
            print(f'    {k:13} {len(a):5} turns there, moved places {w_.sum():5.0f}: {z["mean"]:+.2f} ±{z["bar"]:.2f}, p {z["p"]:.2f}{"  PASS" if z["pass"] else ""} | +{WIN} before -{LOSE} {a.race.mean():.0%} / {(w_ * x.race[ok]).sum() / w_.sum():.0%}')
            continue
        a, b = x[ok & x[k].astype(bool)], x[ok & ~x[k].astype(bool)]
        if len(a) < 20 or len(b) < 20:
            print(f'    {k:13} only {len(a)}')
            continue
        dd = sorted(set(x.day[ok]))
        z = B.days(k, I.weighted(a.r30, a.day, dd) - I.weighted(b.r30, b.day, dd), len(a))
        res.append(z)
        print(f'    {k:13} {len(a):5} turns: {z["mean"]:+.2f} ±{z["bar"]:.2f}, p {z["p"]:.2f}{"  PASS" if z["pass"] else ""} | +{WIN} before -{LOSE} {a.race.mean():.0%} / {b.race.mean():.0%}')
    return base


def counted(z, vol, days):
    x = turns(z, vol, None)
    names = [k for k in OLD if k not in ('old prices', 'overnight')]
    n = x[names].astype(int).sum(axis=1)
    return {q: x.race[n == q].mean() for q in range(16) if (n == q).sum() > 20}


def coin(a):
    seed, z, vol, days = a
    return counted(T.coin(*z, seed), vol, days)


def main():
    t0 = time.time()
    days, *z, _ = T.minutes()
    z = tuple(z)
    vol = grid('ES', days, 'volume')
    d1 = I.history('SPX', '_1d', weekends=True).drop_duplicates('day').set_index('day')
    daily = [[d, *(T.LEVEL * np.log([d1.open.get(d, np.nan), d1.high.get(d, np.nan), d1.low.get(d, np.nan), d1.close.get(d, np.nan)])
                   if d in d1.index else (z[0][i, 0], z[1][i].max(), z[2][i].min(), z[3][i, -1]))] for i, d in enumerate(days)]
    with ProcessPoolExecutor(6) as ex:
        coins = ex.map(coin, [(s, z, vol, days) for s in range(6)])
        x = turns(z, vol, [list(q) for q in daily], overnight(days, z))
        x['day'] = np.array(days)[x.d]
        vix = grid('VIX', days, 'close')
        dv = x.s * (vix[x.d, x.m] - vix[x.d, x.k])
        x['VIX'] = np.where(np.isnan(dv), np.nan, dv < 0)
        have = {os.path.basename(p)[13:23] for p in glob.glob(os.path.join(I.DATA, 'gex_grid_SPX_2026-*'))}
        jobs = [(d, list(zip(g.index, g.m, g.s, g.low)), T.LEVEL) for d, g in x.groupby('day') if d in have]
        for k in [k for k in NEW if k != 'VIX']:
            x[k] = np.nan
        for res in ex.map(newer, jobs):
            for i, a in res:
                for k, v in a.items():
                    x.loc[i, k] = float(v)
        coins = list(coins)
    report(x, PLACES, 'places only')
    report(x, OLD, 'places, price, the Saty tools and volume')
    real = counted(z, vol, days)
    print('  without old prices and overnight, +9 before -4, real / coin-flip days: ' + ', '.join(f'{q}: {real[q]:.0%} / {np.mean([c[q] for c in coins if q in c]):.0%}' for q in real))
    y = x.dropna(subset=list(NEW))
    if len(y) > 60:
        report(y, NEW, 'GEX, TICK, VIX and flow')
        report(y, OLD + NEW, 'everything together')
    x.to_csv(os.path.join(os.environ.get('TEMP', '.'), 'confluence.csv'), index=False)
    print(f'\n{time.time() - t0:.0f} s')


if __name__ == '__main__':
    main()
