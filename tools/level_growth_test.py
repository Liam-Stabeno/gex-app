"""
When a GEX level appears or grows, does price go there? And does a move follow?

Open interest doesn't change inside a session, so a strike's GEX on the page can only grow
through gamma: price nearing it, time passing, vol moving. New positions show up in trades
instead. So each moment, from 9:45 to 15:30, the strikes 5-40 pts from price are read both ways:

  appear +/-  the page: a strike wasn't a level LOOK_MIN ago and is now (LEVEL_SHARE of the
              biggest GEX near price), by the sign of its GEX
  grow +/-    the page: it was a level and has grown GROW times
  still       either of those with price NOT having moved toward the strike: not just the
              band brightening because price came to it
  volume      contracts traded there in LOOK_MIN are VOL_X the strikes around it
  bought      customers net bought gamma there in LOOK_MIN, worth LEVEL_SHARE of that
              biggest GEX (signed_gex_test.py)
  sold        the same, net sold

One event per strike per COOLDOWN_MIN, from data already known at that moment, measured from
the next bar's open:

  toward   pts toward the strike after 5 / 15 / 30 / 60 min
  first    of the strike and the same distance on the other side of price, which is hit
           first (chance 50%)
  size     the next 30 min's range over usual, against that day's moments in general

toward and first average the events above price with those below, which cancels the
market's drift over these days (down, in 2026-10). One day is one observation, and a test
counts only if it clears its 95% bar and points the same way in both halves of the days.

Run:  python tools/level_growth_test.py      (the .venv) -> %TEMP%\\level_growth_rows.csv
"""
import glob
import os
import sys
from bisect import bisect_right
from datetime import date, datetime, time as dtime

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import gex_stats  # noqa: E402
import predictions as P  # noqa: E402
import signed_gex_test as sg  # noqa: E402
import tick_flow_test as tf  # noqa: E402

LOOK_MIN = 15
FROM_MIN = 15                    # 9:45
GAP_SEC = 300                    # the older snapshot may be this much older than LOOK_MIN
MIN_DIST, BAND_PTS = 5.0, 40.0
LEVEL_SHARE = 0.25
GROW = 1.5
VOL_X, VOL_MIN = 3.0, 1000
COOLDOWN_MIN = 30
HORIZONS = (5, 15, 30, 60)
FIRST_MIN = 60
EVERY_MIN = 5                    # the day's moments in general, for size
KINDS = ('appear +', 'appear -', 'grow +', 'grow -', 'still', 'volume', 'bought', 'sold')
MIN_EVENTS = 30


# ── Events ───────────────────────────────────────────────────────────────────────────────
def classify(g: float, g0: float, top: float, top0: float) -> str | None:
    """'appear', 'grow' or None from a strike's GEX now and LOOK_MIN ago, and the biggest GEX
    near price each time."""
    if not top or abs(g) < LEVEL_SHARE * top:
        return None
    if not top0 or abs(g0) < LEVEL_SHARE * top0 or g * g0 <= 0:
        return 'appear'
    return 'grow' if abs(g) >= GROW * abs(g0) else None


def moments(heat: dict, t_open: int):
    """(time, spot, its snapshot, the snapshot LOOK_MIN before), 9:45 to the cutoff."""
    times, spots = heat['times'], heat['spots']
    for j, (t, sp) in enumerate(zip(times, spots)):
        if not sp or not t_open + 60 * FROM_MIN <= t < t_open + 60 * sg.CUTOFF_MIN:
            continue
        i = bisect_right(times, t - 60 * LOOK_MIN) - 1
        if i >= 0 and t - times[i] <= 60 * LOOK_MIN + GAP_SEC and spots[i]:
            yield t, sp, j, i


def near(S: np.ndarray, spot: float) -> np.ndarray:
    return (np.abs(S - spot) >= MIN_DIST) & (np.abs(S - spot) <= BAND_PTS)


def top_gex(S: np.ndarray, col: np.ndarray, spot: float) -> float:
    return float(np.abs(col[np.abs(S - spot) <= BAND_PTS]).max(initial=0.0))


def page_events(heat: dict, t_open: int) -> tuple:
    """(events, how many of them price had moved toward the strike first)"""
    S, C = np.array(heat['strikes'], float), np.array(heat['all'], float)
    out, last = [], {}
    moved = total = 0
    for t, sp, j, i in moments(heat, t_open):
        sp0 = heat['spots'][i]
        top, top0 = top_gex(S, C[j], sp), top_gex(S, C[i], sp0)
        for n in np.nonzero(near(S, sp))[0]:
            kind = classify(C[j, n], C[i, n], top, top0)
            k = float(S[n])
            if not kind or t - last.get(k, -1e12) < 60 * COOLDOWN_MIN:
                continue
            last[k] = t
            came = (k - sp) * (sp - sp0) > 0
            total += 1
            moved += came
            out.append({'t': t, 'strike': k, 'kind': f'{kind} {"+" if C[j, n] > 0 else "-"}'})
            if not came:
                out.append({'t': t, 'strike': k, 'kind': 'still'})
    return out, moved, total


def trade_events(heat: dict, t_open: int, flows: pd.DataFrame, book: dict) -> list:
    S, C = np.array(heat['strikes'], float), np.array(heat['all'], float)
    where = {k: i for i, k in enumerate(heat['strikes'])}
    meta = book['meta']
    on = lambda frame: [s for s in frame.columns if s in meta.index and meta.at[s, 'strike'] in where]
    vs, fs = on(book['volume']), [s for s in on(flows) if s in book['gamma'].columns]
    V, F, G = book['volume'][vs], flows[fs], book['gamma'][fs]
    at_v = np.array([where[meta.at[s, 'strike']] for s in vs], dtype=int)
    at_f = np.array([where[meta.at[s, 'strike']] for s in fs], dtype=int)
    zero_v, zero_f = np.zeros(len(vs)), np.zeros(len(fs))
    arr = lambda row, zero: zero if row is None else np.nan_to_num(row.to_numpy(float))
    out, last = [], {}

    def add(t, k, kind):
        if t - last.get((kind == 'volume', k), -1e12) >= 60 * COOLDOWN_MIN:
            last[(kind == 'volume', k)] = t
            out.append({'t': t, 'strike': k, 'kind': kind})

    for t, sp, j, _ in moments(heat, t_open):
        t0 = t - 60 * LOOK_MIN
        band = near(S, sp)
        if not band.any():
            continue
        v, d = np.zeros(len(S)), np.zeros(len(S))
        np.add.at(v, at_v, arr(sg.latest(V, t), zero_v) - arr(sg.latest(V, t0), zero_v))
        np.add.at(d, at_f, sg.dealer_gex_change(arr(sg.latest(F, t), zero_f) - arr(sg.latest(F, t0), zero_f),
                                                arr(sg.latest(G, t), zero_f), sp))
        usual, top = float(np.median(v[band])), top_gex(S, C[j], sp)
        for n in np.nonzero(band)[0]:
            if v[n] >= VOL_MIN and v[n] >= VOL_X * usual:
                add(t, float(S[n]), 'volume')
            if top and abs(d[n]) >= LEVEL_SHARE * top:
                add(t, float(S[n]), 'bought' if d[n] < 0 else 'sold')
    return out


# ── What happened next ───────────────────────────────────────────────────────────────────
def first_hit(bars: list, strike: float, mirror: float, up: bool) -> int | None:
    """1 if the strike is hit first, 0 if its mirror is, None if neither or both in one bar."""
    for b in bars:
        k = b[2] >= strike if up else b[3] <= strike
        m = b[3] <= mirror if up else b[2] >= mirror
        if k or m:
            return None if k and m else int(k)
    return None


def outcome(ev: dict, bars: list, at: dict, base: dict, t_open: int) -> dict | None:
    t = (int(ev['t']) + 59) // 60 * 60                       # the next bar
    i = at.get(t)
    if i is None:
        return None
    e, k = bars[i][1], ev['strike']
    if e == k:
        return None
    up = k > e
    d = 1 if up else -1
    r = {**ev, 'above': up, 'first': first_hit(bars[i:i + FIRST_MIN], k, 2 * e - k, up)}
    for h in HORIZONS:
        r[f'to_{h}'] = d * (bars[i + h - 1][4] - e) if i + h - 1 < len(bars) else np.nan
    r['size'] = size_ratio(bars, (t - t_open) // 60, t, base)
    return r


def size_ratio(bars: list, m: int, t: int, base: dict) -> float:
    w = P._window(bars, t, 30)
    return P._range(w) / base[(m, 30)] if len(w) >= 27 and base.get((m, 30)) else np.nan


# ── Scoring ──────────────────────────────────────────────────────────────────────────────
def side_edge(df: pd.DataFrame, col: str, target: float = 0.0) -> tuple:
    """(mean, 95% bar, first half of the days, later half) of col, the events above price and
    those below averaged, so a market drifting one way scores nothing."""
    days = sorted(df['day'].unique())
    if len(days) < 2:
        return (np.nan,) * 4

    def parts(x):
        return [x[x['above'] == s].groupby('day')[col].mean().dropna() for s in (True, False)]

    a, b = parts(df)
    if len(a) < 3 or len(b) < 3:
        return (np.nan,) * 4
    cut = days[len(days) // 2]
    half = [sum(p.mean() for p in parts(x)) / 2 - target for x in (df[df['day'] < cut], df[df['day'] >= cut])]
    return ((a.mean() + b.mean()) / 2 - target, 0.98 * (a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b)) ** 0.5, *half)


def cell(e: tuple, scale: float = 1.0, width: int = 12) -> str:
    if e[0] != e[0]:
        return f'{"-":>{width}s}'
    return f'{f"{scale * e[0]:+.1f} ±{scale * e[1]:.1f}{"*" if sg.holds(e) else ""}":>{width}s}'


def report(df: pd.DataFrame, moments_df: pd.DataFrame, passed: list) -> int:
    print('\n* clears its 95% bar and points the same way in both halves of the days')
    print(f'  {"":9s} {"events":>6s} {"days":>4s} {"above":>5s} |' + ''.join(f'{f"toward {h}m":>12s}' for h in HORIZONS)
          + f'{"first %":>12s}{"size %":>12s}')
    tests = 0
    for kind in KINDS:
        x = df[df['kind'] == kind]
        if len(x) < MIN_EVENTS:
            print(f'  {kind:9s} {len(x):6d} too few')
            continue
        edges = [(f'at {h}m', side_edge(x, f'to_{h}')) for h in HORIZONS]
        first = side_edge(x.dropna(subset=['first']), 'first', 0.5)
        ev = sg.per_day(x, lambda g: g['size'].mean())
        size = sg.day_edge(ev, moments_df.groupby('day')['size'].mean().reindex(ev.index))
        print(f'  {kind:9s} {len(x):6d} {x["day"].nunique():4d} {100 * x["above"].mean():4.0f}% |'
              + ''.join(cell(e) for _, e in edges) + cell(first, 100) + cell(size))
        for name, e in edges:
            tests += 1
            if sg.holds(e):
                passed.append(f'{kind}: {"toward it" if e[0] > 0 else "away from it"} {name}')
        tests += 2
        if sg.holds(first):
            passed.append(f'{kind}: {"strike" if first[0] > 0 else "other side"} hit first')
        if sg.holds(size):
            passed.append(f'{kind}: {"bigger" if size[0] > 0 else "smaller"} next 30m')
    return tests


def main():
    by_day = P.sessions(max_age=0)
    now = datetime.now(sg.cm.ET)
    days = sorted(os.path.basename(f)[len('gex_grid_SPX_'):][:10]
                  for f in glob.glob(os.path.join(gex_stats._DATA_DIR, 'gex_grid_SPX_2*')))
    days = [d for d in days if len(by_day.get(d, ())) >= sg.SIZE_DAYS and (d != now.date().isoformat() or now.time() >= dtime(16, 15))]
    rows, general = [], []
    moved = total = oi_moved = contracts = 0
    tick_days = 0
    for day in days:
        heat = gex_stats.load_heatmap('SPX', day=date.fromisoformat(day))
        if not heat.get('times'):
            continue
        bars = by_day[day]
        t_open = P._open_ts(day)
        base = P.baselines(day, by_day)
        at = {b[0]: i for i, b in enumerate(bars)}
        ev, m_, n_ = page_events(heat, t_open)
        moved, total = moved + m_, total + n_
        if gex_stats.day_file(f'option_ticks_SPX_{day}.csv') and gex_stats.day_file(f'option_bars_SPX_{day}.csv'):
            book = sg.load_bars(day)
            ev = ev + trade_events(heat, t_open, sg.net_bought(tf.trades(day)), book)
            oi_moved += int((book['oi'].nunique() > 1).sum())
            contracts += book['oi'].shape[1]
            tick_days += 1
        rows += [dict(r, day=day) for e in ev if (r := outcome(e, bars, at, base, t_open))]
        general += [{'day': day, 'size': size_ratio(bars, m, t_open + 60 * m, base)}
                    for m in range(FROM_MIN, sg.CUTOFF_MIN, EVERY_MIN)]
        print(day, len(rows), flush=True)
    df = pd.DataFrame(rows)
    print(f'\n{df["day"].nunique()} days {df["day"].min()} .. {df["day"].max()} ({tick_days} with ticks), 9:45-15:30; {len(df)} events')
    print(f'OI changed inside the session on {oi_moved} of {contracts} contract-days: the page\'s GEX grows only through gamma')
    print(f'the page\'s appearing and growing strikes: price had moved toward the strike first at {100 * moved / max(total, 1):.0f}% of {total}')
    passed = []
    tests = report(df, pd.DataFrame(general), passed)
    print(f'\nRESULT: {tests} tests; about {0.05 * tests:.1f} by chance; passed: ' + (' | '.join(passed) or 'none'))
    out = os.path.join(os.environ.get('TEMP', '.'), 'level_growth_rows.csv')
    df.to_csv(out, index=False)
    print('rows:', out)


if __name__ == '__main__':
    main()
