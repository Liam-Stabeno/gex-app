"""
Does GEX say whether a move carries on or turns back? The textbook reason GEX should matter:
dealers short gamma buy as price rises and sell as it falls, which feeds a move; dealers long
gamma do the opposite, which leans against it. The scoreboard has only asked whether moves get
bigger. This asks the direction question that follows from the same idea, and is the published
form of it (Baltussen et al., "Hedging demand and market intraday momentum"): the day's move
carries into the close when gamma is negative and reverses when it's positive.

  at each 5 min     k min move, then the next k min: with it under negative GEX, against it
                    under positive, each arm and both together. Both together is the real test:
                    a market that simply tends to run on would score one arm and lose the other
  all / big moves   every move, then only those 1.5x their usual for that clock time
  the close         the open to 15:30, then to the close; the morning, then the afternoon
  the walls         the room to the call wall vs the put wall
  the flip          first closes across the flip level

Readings: net GEX, 0DTE net GEX, GEX at the price (heatmap, from 10/06). All are the latest
snapshot at that moment, none older than predictions.STALE_SEC. SPX 1-minute bars, scored by
idea_stats, each clock minute's drift out.

The same tests run again with each day's GEX on the wrong day: the moves stay, the regime is
no longer that day's, so what passes there is what this design passes by luck.

Run:  python tools/gamma_path_test.py      (the .venv)
"""
import sys
import warnings
from bisect import bisect_right
from datetime import date

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import gex_stats  # noqa: E402
import idea_stats as I  # noqa: E402
import intraday_pattern_test as T  # noqa: E402
import predictions as P  # noqa: E402

warnings.filterwarnings('ignore', category=RuntimeWarning)

EVERY_MIN, FIRST, LAST = 5, 15, 360       # 9:45 to 15:30
LOOKS = (5, 15, 30)
BIG = 1.5
USUAL_DAYS = 20
READINGS = {'net': 'net GEX', 'zero': '0DTE net GEX', 'price': 'GEX at price'}


def snap(rows: list, t: float, field: str) -> float:
    v = P._at(rows, t, field)
    return np.nan if v is None else float(v)


def readings(p) -> dict:
    """{name: days x minutes} of what each reading said at each moment, NaN where it had none."""
    out = {k: np.full(p.c.shape, np.nan) for k in ('net', 'zero', 'price', 'put_wall', 'call_wall', 'flip_level')}
    moments = list(range(FIRST, LAST + 1, EVERY_MIN))
    for i, day in enumerate(p.days):
        snaps, snaps0 = P.snapshots(day), P.snapshots(day, zero_dte=True)
        if not snaps:
            continue
        heat = gex_stats.load_heatmap('SPX', day=date.fromisoformat(day))
        tl = P.level_timeline(heat) if heat.get('times') else []
        tt = [x[0] for x in tl]
        t0 = P._open_ts(day)
        for j in moments:
            t = t0 + 60 * (j + 1)         # bar j has closed
            out['net'][i, j] = snap(snaps, t, 'total_gex')
            out['zero'][i, j] = snap(snaps0, t, 'total_gex')
            for f in ('put_wall', 'call_wall', 'flip_level'):
                out[f][i, j] = snap(snaps, t, f)
            k = bisect_right(tt, t) - 1
            if k >= 0 and t - tt[k] <= P.STALE_SEC and tl[k][3] is not None:
                out['price'][i, j] = tl[k][3]
    return out


def moved(c: np.ndarray, k: int) -> np.ndarray:
    out = np.full(c.shape, np.nan)
    out[:, k:] = c[:, k:] - c[:, :-k]
    return out


def big_only(m: np.ndarray, days: int = USUAL_DAYS) -> np.ndarray:
    """m, kept where it's BIG times its usual size for that clock minute in the sessions before."""
    usual = pd.DataFrame(np.abs(m)).rolling(days, min_periods=days // 2).median().shift().values
    return np.where(np.abs(m) >= BIG * usual, m, np.nan)


def arms(g: np.ndarray, m: np.ndarray) -> dict:
    """The calls: with the move under negative GEX, against it under positive."""
    with_it = np.nan_to_num(np.sign(m)) * (g < 0)
    against = -np.nan_to_num(np.sign(m)) * (g > 0)
    return {'negative: with it': with_it, 'positive: against it': against, 'both': with_it + against}


def score_moves(b, p, g: dict, wrong: bool):
    for label, keep in (('every move', lambda m: m), ('big moves', big_only)):
        for k in LOOKS:
            b.section(f'{label}: {k} min, then the next {k}')
            m, r = keep(moved(p.c, k)), T.ahead(p.c, k)
            for name, title in READINGS.items():
                for arm, s in arms(np.roll(g[name], 1, axis=0) if wrong else g[name], m).items():
                    b.direction(f'{label} {k} min, {title}, {arm}', T.rows(p, s, r))


def score_close(b, p, g: dict, wrong: bool):
    b.section('the day into its end: the move so far, then the rest')
    for label, j in (('open to 15:30 -> close', T.hm(1530)), ('open to 12:00 -> close', T.hm(1200))):
        move = p.c[:, j] - p.o[:, 0]
        r = p.c[:, -1] - p.c[:, j]
        base = float(np.nanmean(r))
        for name, title in READINGS.items():
            at = (np.roll(g[name], 1, axis=0) if wrong else g[name])[:, j - j % EVERY_MIN]
            for arm, s in arms(at, move).items():
                b.direction(f'{label}, {title}, {arm}', pd.DataFrame({'day': p.days, 's': s, 'r': r}), base)


def score_levels(b, p, g: dict):
    s = np.sign((g['call_wall'] - p.raw) - (p.raw - g['put_wall']))
    b.section('the walls: +1 the call wall is further than the put wall, room to rise')
    for h in (15, 30, 60):
        b.direction(f'more room to the call wall, next {h}', T.rows(p, s, T.ahead(p.c, h)))
    f = g['flip_level']
    side = np.sign(p.raw - f)
    before = pd.DataFrame(side).T.ffill().shift().T.values
    cross = np.where((side != before) & np.isfinite(before) & np.isfinite(side), side, 0.0)
    b.section('the flip: first close across it, with it')
    for h in (15, 30, 60):
        b.direction(f'crossed the flip, next {h}', T.rows(p, T.cool(cross), T.ahead(p.c, h)))


def main():
    p = I.sessions('SPX')
    g = readings(p)
    have = {k: int(np.isfinite(g[k]).any(axis=1).sum()) for k in READINGS}
    print(f'{len(p.days)} SPX sessions {p.days[0]} .. {p.days[-1]}; days with a reading: {have}; points at {p.level:.0f}')
    neg = {k: 100 * np.nanmean((g[k] < 0)[np.isfinite(g[k])]) for k in READINGS}
    print('share of moments negative: ' + ', '.join(f'{READINGS[k]} {v:.0f}%' for k, v in neg.items()))
    b = I.Board()
    score_moves(b, p, g, False)
    score_close(b, p, g, False)
    score_levels(b, p, g)
    q = I.Board(quiet=True)
    score_moves(q, p, g, True)
    score_close(q, p, g, True)
    print(f'\nGEX on the wrong day: {q.passes()} of {len(q.rows)} pass')
    b.finish('gamma_path_rows.csv')


if __name__ == '__main__':
    main()
