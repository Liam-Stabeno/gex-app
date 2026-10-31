"""
Is price moving because options are being bought or sold? tick_flow_test finds 0DTE flow
moves with SPX (same-minute corr +0.65) but says nothing over the next 5-30 min. A
same-minute link can't say who went first, and much of it can be the classification:
when price jumps, a trade lands on a quote that hasn't caught up and reads as bought
(+0.65 falls to +0.17 on trades whose quote stood still). So, against ES, which moves on
its own clock, in 2 s bins:

  WHO GOES FIRST    flow now vs the ES move k seconds later (k < 0: price went first)
  EVERY MINUTE      flow over the last 1 / 5 / 15 min -> ES over the next 1 / 5 / 15, the
                    same as price's own last move, every minute from 9:45
  HEAVY AND QUIET   a minute of heavy flow with price standing still, the one place stale
                    quotes can't be the reason: does price then follow?
  THE MOVES         each move of MOVE_PTS in 5 min: was flow already that way before it
                    started? did it run further when it was?

flow = customer delta bought, 0DTE, quote before the trade, a far-off print skipped (the
page's Δ FLOW). steady = the same, only trades whose quote didn't move on their tick.
One day is one observation; up and down events are averaged so a falling market scores
nothing; a pass needs the 95% bar over days and the same sign in both halves of the days.

Every row is stamped on arrival, and Schwab sends about one update a second. Measured 10/31:
ES and option quotes land on the same pulse, but volume jumps come about 0.9 s after ES, so
ES a second or two before the flow is at least partly the feed, not price going first. This
shows what is left of a move once the flow can be seen, not what caused it.

Run:  python tools/flow_lead_test.py      (the .venv)
"""
import glob
import os
import sys
import tempfile

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import gex_stats  # noqa: E402
import level_growth_test as lg  # noqa: E402
import predictions as P  # noqa: E402
import signed_gex_test as sg  # noqa: E402
import tick_flow_test as tf  # noqa: E402

BIN_SEC = 2
FIRST_MIN, LAST_MIN = 15, 385    # 9:45-15:55: past the open's orders, short of the close's
LEADS_SEC = (2, 4, 10, 30, 60)
LOOKS, NEXTS = (1, 5, 15), (1, 5, 15)
COLS = ('flow', 'steady')
Z_WINDOW = 60                    # minutes of the day so far that say what heavy is
HEAVY_Z, QUIET_PTS = 3.0, 1.0    # that many sd of flow in a minute, price within this much
COOLDOWN_MIN = 5
MOVE_MIN, MOVE_PTS = 5, 10.0     # the biggest 5% of 5-min changes, set from their sizes alone
MOVE_COOLDOWN = 15
ES_POINT = 50                    # dollars


def bins(day: str) -> pd.DataFrame:
    """Per BIN_SEC of the session: flow, steady, mid (ES) and es_vol (contracts)."""
    cache = os.path.join(tempfile.gettempdir(), f'flow_lead_{day}.csv')
    if os.path.exists(cache):
        return pd.read_csv(cache, index_col=0)
    tr = tf.trades(day)
    tr = tr[tr['odte'] & ~tr['outside']]
    delta = tr['s'] * tr['dv'] * tr['delta'] * 100 * tr['spot']
    b = tr['ts_ms'] // (BIN_SEC * 1000)
    es = pd.read_csv(gex_stats.day_file(f'es_ticks_{day}.csv'), usecols=['ts_ms', 'bid', 'ask', 'volume'])
    es = es[(es['bid'] > 0) & (es['ask'] >= es['bid'])].sort_values('ts_ms')
    eb = es['ts_ms'] // (BIN_SEC * 1000)
    t0 = P._open_ts(day) // BIN_SEC
    out = pd.DataFrame(index=range(t0, t0 + P.SESSION_MIN * 60 // BIN_SEC))
    out['flow'] = delta.groupby(b).sum().reindex(out.index).fillna(0.0)
    out['steady'] = (delta * tr['stable']).groupby(b).sum().reindex(out.index).fillna(0.0)
    out['mid'] = ((es['bid'] + es['ask']) / 2).groupby(eb).last().reindex(out.index).ffill()
    out['es_vol'] = es['volume'].groupby(eb).last().reindex(out.index).ffill().diff().clip(lower=0).fillna(0.0)
    out.to_csv(cache)
    return out


def session(f: pd.DataFrame, per_min: int = 60 // BIN_SEC) -> pd.DataFrame:
    return f.iloc[FIRST_MIN * per_min:LAST_MIN * per_min]


def lag_corr(f: pd.DataFrame, col: str, k: int) -> float:
    """Flow in a bin vs ES's move k bins later (k < 0: earlier), within the session."""
    x, y = f[col], f['mid'].diff().shift(-k)
    ok = session(x.notna() & y.notna())
    x, y = session(x)[ok], session(y)[ok]
    return float(np.corrcoef(x, y)[0, 1]) if len(x) > 10 and x.std() and y.std() else float('nan')


def minutes(f: pd.DataFrame) -> pd.DataFrame:
    """The bins as minutes: flow summed, ES's last mid, ES volume summed."""
    n = 60 // BIN_SEC
    m = (np.arange(len(f)) // n)
    g = f.groupby(m)
    return pd.DataFrame({'flow': g['flow'].sum(), 'steady': g['steady'].sum(), 'mid': g['mid'].last(), 'es_vol': g['es_vol'].sum()})


def minute_hits(m: pd.DataFrame, col: str, look: int, nxt: int) -> tuple:
    """(flow's hit rate, price's own hit rate): each minute's last `look` min, signed, against
    ES's next `nxt` min. Minutes from FIRST_MIN to LAST_MIN, where all of it is known."""
    fwd = m['mid'].shift(-nxt) - m['mid']
    x = m[col].rolling(look).sum()
    past = m['mid'] - m['mid'].shift(look)
    use = (m.index >= FIRST_MIN) & (m.index + nxt <= LAST_MIN) & x.notna() & past.notna() & (fwd != 0) & fwd.notna()
    a, b = use & (x != 0), use & (past != 0)
    return ((np.sign(x[a]) == np.sign(fwd[a])).mean(), (np.sign(past[b]) == np.sign(fwd[b])).mean())


def heavy(m: pd.DataFrame, col: str) -> pd.Series:
    """Each minute's flow in sd of the day's own earlier minutes (NaN until there are enough)."""
    return m[col] / m[col].rolling(Z_WINDOW, min_periods=Z_WINDOW // 2).std().shift(1)


def heavy_rows(m: pd.DataFrame, col: str, day: str) -> list:
    """Minutes of heavy flow with price standing still, and ES's move after them, signed the
    flow's way."""
    z = heavy(m, col)
    moved = (m['mid'] - m['mid'].shift(1)).abs()
    rows, last = [], -10**9
    for i in m.index:
        if not FIRST_MIN <= i < LAST_MIN or i - last < COOLDOWN_MIN or not abs(z[i]) >= HEAVY_Z or not moved[i] <= QUIET_PTS:
            continue
        last, d = i, np.sign(z[i])
        r = {'day': day, 'above': bool(d > 0), 'm': i}
        for h in NEXTS:
            if i + h < len(m):
                r[f'next_{h}'] = d * (m['mid'][i + h] - m['mid'][i])
        rows.append(r)
    return rows


def move_rows(m: pd.DataFrame, day: str) -> list:
    """Each move of MOVE_PTS over MOVE_MIN: flow before it, during it and after, signed the
    move's way, the hedging it could explain, and how far price ran on."""
    chg = m['mid'] - m['mid'].shift(MOVE_MIN)
    rows, last = [], -10**9
    for t in m.index:
        s = t - MOVE_MIN                     # the move ran from the end of minute s to the end of t
        if not FIRST_MIN + MOVE_MIN <= t < LAST_MIN or t - last < MOVE_COOLDOWN or not abs(chg[t]) >= MOVE_PTS:
            continue
        last, d = t, np.sign(chg[t])
        agree = lambda col, a, b: float(np.sign(m[col].loc[a:b].sum()) == d)
        during = m.loc[s + 1:t]
        dollars = during['es_vol'].sum() * ES_POINT * during['mid'].mean()
        rows.append({'day': day, 'above': bool(d > 0), 'm': t,
                     'before': agree('flow', s - MOVE_MIN + 1, s), 'before_steady': agree('steady', s - MOVE_MIN + 1, s),
                     'during': agree('flow', s + 1, t), 'during_steady': agree('steady', s + 1, t),
                     'after': agree('flow', t + 1, t + MOVE_MIN),
                     'share': abs(during['flow'].sum()) / dollars if dollars else np.nan,
                     'share_steady': abs(during['steady'].sum()) / dollars if dollars else np.nan,
                     'run': d * (m['mid'][t + MOVE_COOLDOWN] - m['mid'][t]) if t + MOVE_COOLDOWN < len(m) else np.nan})
    return rows


def main():
    days = sorted(os.path.basename(f)[17:27] for f in glob.glob(os.path.join(ROOT, 'data', 'option_ticks_SPX_2026-*.csv.gz')))
    days = [d for d in days if d != tf.TODAY and gex_stats.day_file(f'es_ticks_{d}.csv')]
    frames = {d: bins(d) for d in days}
    mins = {d: minutes(f) for d, f in frames.items()}
    print(f'{len(days)} days {days[0]} .. {days[-1]}: 0DTE flow vs ES, every {BIN_SEC} s, 9:45-15:55')
    k = lambda sec: sec // BIN_SEC
    tests, passed = 0, []

    def note(e, name):
        nonlocal tests
        tests += 1
        if sg.holds(e):
            passed.append(f'{name} ({"with" if e[0] > 0 else "against"} it)')

    print('\nWHO GOES FIRST: flow now vs the ES move at that lag, corr x 100 (first / later half of the days)')
    for col in COLS:
        for sec in (*sorted(-s for s in LEADS_SEC), 0, *LEADS_SEC):
            e = sg.day_edge(pd.Series({d: lag_corr(f, col, k(sec)) for d, f in frames.items()}), 0)
            when = f'ES {-sec} s before' if sec < 0 else f'ES {sec} s after' if sec else 'ES the same 2 s'
            print(f'  {col:8s} {when:16s} {sg.show(e)}')
            if sec > 0:
                note(e, f'{col} ahead of ES by {sec} s')

    print('\nEVERY MINUTE: last N min of flow -> ES next M min, % right less 50, per day; then price\'s own last N min')
    for col in COLS:
        for look in LOOKS:
            for nxt in NEXTS:
                hits = {d: minute_hits(m, col, look, nxt) for d, m in mins.items()}
                e = sg.day_edge(pd.Series({d: h[0] for d, h in hits.items()}))
                p = sg.day_edge(pd.Series({d: h[1] for d, h in hits.items()}))
                print(f'  {col:8s} last {look:2d} -> next {nxt:2d}   {sg.show(e)}   price alone {sg.show(p)}')
                note(e, f'{col} last {look} min calls next {nxt} min')

    print(f'\nHEAVY AND QUIET: a minute of {HEAVY_Z:g} sd of flow, price within {QUIET_PTS:g} pt: ES pts the flow\'s way after')
    for col in COLS:
        h = pd.DataFrame([r for d, m in mins.items() for r in heavy_rows(m, col, d)])
        all_heavy = sum(int(((heavy(m, col).abs() >= HEAVY_Z) & (m.index >= FIRST_MIN) & (m.index < LAST_MIN)).sum()) for m in mins.values())
        print(f'  {col:8s} {all_heavy} heavy minutes; {len(h)} events with price still, on {h["day"].nunique()} days, {100 * h["above"].mean():.0f}% bought')
        for n in NEXTS:
            e = lg.side_edge(h, f'next_{n}')
            print(f'    next {n:2d} min {e[0]:+6.2f} +-{e[1]:5.2f} ({e[2]:+6.2f} / {e[3]:+6.2f})')
            note(e, f'heavy quiet {col} leads ES {n} min')

    mv = pd.DataFrame([r for d, m in mins.items() for r in move_rows(m, d)])
    print(f'\nTHE MOVES: {len(mv)} moves of {MOVE_PTS:g} pts in {MOVE_MIN} min on {mv["day"].nunique()} days, {100 * mv["above"].mean():.0f}% up: '
          f'% with flow the move\'s way, less 50')
    labels = {'before': f'{MOVE_MIN} min before it', 'before_steady': f'{MOVE_MIN} min before, steady only', 'during': 'during it',
              'during_steady': 'during it, steady only', 'after': f'{MOVE_MIN} min after it'}
    for col, name in labels.items():
        e = tuple(100 * x for x in lg.side_edge(mv, col, 0.5))
        print(f'  {name:30s} {sg.show(e)}')
        if col.startswith('before'):
            note(e, f'flow leads the moves: {name}')
    a = mv[mv['before'] == 1].groupby('day')['run'].mean()
    b = mv[mv['before'] == 0].groupby('day')['run'].mean()
    both = a.index.intersection(b.index)
    e = sg.day_edge(a[both] / 100, b[both] / 100)
    print(f'  ran on {MOVE_COOLDOWN} min after, flow agreed {mv[mv["before"] == 1]["run"].mean():+.2f} pts (n {int((mv["before"] == 1).sum())}) '
          f'vs not {mv[mv["before"] == 0]["run"].mean():+.2f} (n {int((mv["before"] == 0).sum())}); difference over {len(both)} days {sg.show(e)}')
    note(e, 'moves run further when flow led')
    s = 100 * mv['share'].dropna()
    q = 100 * mv['share_steady'].dropna()
    print(f'  net flow during a move as a share of ES dollars traded in it: median {s.median():.1f}%, 90th percentile {s.quantile(0.9):.1f}%; steady only {q.median():.1f}%, {q.quantile(0.9):.1f}%')

    print(f'\nRESULT: {tests} tests; about {0.05 * tests:.1f} by chance; passed: ' + (' | '.join(passed) or 'none'))


if __name__ == '__main__':
    main()
