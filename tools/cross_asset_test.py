"""
Does anything move before ES does? Everything on file that trades alongside it: Nasdaq and small
caps, the sectors, the big stocks, credit, bonds, the dollar, gold, oil, the VIX family, and the
market's internals. At each 5 min bar (and each 1 min bar, on fewer days), has X moved more than
its beta to ES says over the last k minutes, and does ES then follow over the next k? ES is
scored from the close of that bar, each clock minute's drift out, one day one observation.

Beyond beta matters: X and ES rise together, so X's plain move would mostly be ES's own. The beta
comes from the 20 sessions before, so nothing here sees the future.

  (the sign) +1 X beat its beta, so ES should follow; -1 for the fear gauges, gold, the dollar
             and yields: X rising says ES falls. A minus result means ES went the other way.
  groups     the seven big stocks together, cyclicals vs defensives, how many sectors beat
             their beta
  VIX curve  VIX9D vs VIX, VIX vs VIX3M, VVIX vs VIX, each changing faster than ES says
  internals  TICK's average and its extremes, advancers vs decliners, up vs down volume, TRIN

The same tests also run with X paired to the wrong day: that keeps every clock pattern and
leaves nothing real, so what passes there is what this design passes by luck.

Run:  python tools/cross_asset_test.py      (the .venv)
"""
import sys
import warnings

import numpy as np
import pandas as pd

sys.path.insert(0, r'C:\Productivity\TradingApp\tools')
import idea_stats as I  # noqa: E402

warnings.filterwarnings('ignore', category=RuntimeWarning)

BETA_DAYS = 20
LOOKS_5M = (1, 3, 6)             # bars of 5 min: 5, 15, 30 min, and as many ahead
LOOKS_1M = (1, 5)
TICK_EXTREME = 1000
PCT = 100.0                      # X's log moves in %

RISK_ON = ('NQ', 'RTY', 'YM', 'QQQ', 'IWM', 'RSP', 'SPXEW', 'SMH', 'XLF', 'XLK', 'XLY', 'XLI', 'XLE', 'XLB', 'XLC', 'XLP', 'XLU', 'XLV', 'XLRE', 'KRE',
           'NVDA', 'MSFT', 'AAPL', 'AMZN', 'META', 'GOOGL', 'AVGO', 'TSLA', 'JPM', 'HYG', 'LQD', 'TLT', 'ZN', 'ZB', 'CL', 'SVXY')
RISK_OFF = ('VIX', 'VVIX', 'VIX9D', 'VIX3M', 'VXN', 'UVXY', 'VXX', 'UUP', 'GC', 'TNX')
BIG = ('NVDA', 'MSFT', 'AAPL', 'AMZN', 'META', 'GOOGL', 'TSLA')
SECTORS = ('XLF', 'XLK', 'XLY', 'XLI', 'XLE', 'XLB', 'XLC', 'XLP', 'XLU', 'XLV', 'XLRE')
CYCLICAL, DEFENSIVE = ('XLK', 'XLY', 'XLF', 'XLI'), ('XLU', 'XLP', 'XLV')


def moved(x: np.ndarray, k: int) -> np.ndarray:
    """Each bar's move over the last k bars."""
    out = np.full(x.shape, np.nan)
    out[:, k:] = x[:, k:] - x[:, :-k]
    return out


def ahead(c: np.ndarray, k: int) -> np.ndarray:
    """The next k bars from each close, less that clock bar's average."""
    r = np.full(c.shape, np.nan)
    r[:, :-k] = c[:, k:] - c[:, :-k]
    return r - np.nanmean(r, axis=0, keepdims=True)


def beta_by_day(x: np.ndarray, es: np.ndarray, days: int = BETA_DAYS) -> np.ndarray:
    """Each day's beta of x to es, from bar moves over the sessions before it."""
    dx, de = np.diff(x, axis=1), np.diff(es, axis=1)
    ok = np.isfinite(dx) & np.isfinite(de)
    cov = pd.Series(np.nansum(np.where(ok, dx * de, np.nan), axis=1))
    var = pd.Series(np.nansum(np.where(ok, de * de, np.nan), axis=1))
    return (cov.rolling(days, min_periods=days // 2).sum() / var.rolling(days, min_periods=days // 2).sum()).shift().values


def beyond_beta(x: np.ndarray, es: np.ndarray, k: int) -> np.ndarray:
    return moved(x, k) - beta_by_day(x, es)[:, None] * moved(es, k)


def rows(days: list, s: np.ndarray, r: np.ndarray) -> pd.DataFrame:
    i, j = np.nonzero(np.nan_to_num(s) * np.isfinite(r))
    return pd.DataFrame({'day': np.array(days)[i], 's': s[i, j], 'r': r[i, j]})


class Series:
    """The ES closes and every X on one days x bars grid."""

    def __init__(self, grain: int):
        p = I.sessions('ES')
        self.grain, self.days, self.level = grain, p.days, p.level
        self.es = p.c if grain == 1 else p.c[:, grain - 1::grain]
        self.es_points = self.es

    def load(self, sym: str, col: str = 'close') -> np.ndarray | None:
        try:
            g = I.grids(sym, self.grain)(col).ffill(axis=1).reindex(self.days)
        except (OSError, KeyError, ValueError):
            return None
        return g.values if g.notna().any().any() else None

    def logs(self, sym: str) -> np.ndarray | None:
        x = self.load(sym)
        return None if x is None else PCT * np.log(np.where(x > 0, x, np.nan))


def score(b, a, name, s, k):
    return b.direction(f'{name}, {k * a.grain} -> {k * a.grain} min', rows(a.days, s, ahead(a.es, k)))


def internals(a) -> dict:
    """{name: x whose change beyond beta is the signal} of ratios, plus raw TICK."""
    get = {s: a.load(s) for s in ('ADVN', 'DECN', 'UVOL', 'DVOL', 'TRIN')}
    out = {}
    if get['ADVN'] is not None and get['DECN'] is not None:
        out['advancers vs decliners'] = PCT * (get['ADVN'] - get['DECN']) / (get['ADVN'] + get['DECN'])
    if get['UVOL'] is not None and get['DVOL'] is not None:
        out['up vs down volume'] = PCT * (get['UVOL'] - get['DVOL']) / (get['UVOL'] + get['DVOL'])
    if get['TRIN'] is not None:
        out['TRIN falling'] = -PCT * np.log(np.where(get['TRIN'] > 0, get['TRIN'], np.nan))
    return out


def composites(x: dict, a, k: int) -> dict:
    """{name: signal} of baskets. x: {sym: logs}."""
    have = lambda names: [x[n] for n in names if n in x]
    out = {}
    each = lambda names: np.nanmean([beyond_beta(v, a.es, k) for v in have(names)], axis=0)
    if have(BIG):
        out['the seven big stocks'] = np.sign(each(BIG))
    if have(SECTORS):
        beat = np.array([np.sign(beyond_beta(v, a.es, k)) for v in have(SECTORS)])
        out['most sectors beat their beta'] = np.sign(np.nansum(beat, axis=0))
    if have(CYCLICAL) and have(DEFENSIVE):
        out['cyclicals beat defensives'] = np.sign(each(CYCLICAL) - each(DEFENSIVE))
    for name, top, bottom in (('VIX9D rising vs VIX', 'VIX9D', 'VIX'), ('VIX rising vs VIX3M', 'VIX', 'VIX3M'), ('VVIX rising vs VIX', 'VVIX', 'VIX')):
        if top in x and bottom in x:
            out[name] = -np.sign(beyond_beta(x[top] - x[bottom], a.es, k))
    return out


def signals(a, x: dict, k: int) -> dict:
    out = {}
    for sym, v in x.items():
        out[sym] = (1.0 if sym in RISK_ON else -1.0) * np.sign(beyond_beta(v, a.es, k))
    return out


def run(b, a, x: dict, looks, wrong_day: bool = False):
    roll = (lambda s: np.roll(s, 1, axis=0)) if wrong_day else (lambda s: s)
    extra = internals(a)
    tick, hi, lo = a.load('TICK'), a.load('TICK', 'high'), a.load('TICK', 'low')
    for k in looks:
        b.section(f'{k * a.grain} min look, {k * a.grain} min ahead: X beyond its beta -> ES')
        for name, s in signals(a, x, k).items():
            score(b, a, name, roll(s), k)
        for name, s in composites(x, a, k).items():
            score(b, a, name, roll(s), k)
        for name, v in extra.items():
            score(b, a, name, roll(np.sign(beyond_beta(v, a.es, k))), k)
        if tick is not None:
            score(b, a, 'TICK average above 0', roll(np.sign(pd.DataFrame(tick).T.rolling(k).mean().T.values)), k)
            score(b, a, f'TICK past +-{TICK_EXTREME}: with it', roll((hi >= TICK_EXTREME).astype(float) - (lo <= -TICK_EXTREME).astype(float)), k)


def main():
    b, q = I.Board(), I.Board(quiet=True)
    for grain, looks in ((5, LOOKS_5M), (1, LOOKS_1M)):
        a = Series(grain)
        x = {s: v for s, v in ((s, a.logs(s)) for s in RISK_ON + RISK_OFF) if v is not None}
        print(f'\n{grain} min bars: {len(x)} markets; ES {a.days[0]} .. {a.days[-1]}; ES points at {a.level:.0f}; typical days per market {int(np.median([np.isfinite(v).any(axis=1).sum() for v in x.values()]))}')
        run(b, a, x, looks)
        run(q, a, x, looks, wrong_day=True)
    print(f'\nX on the wrong day: {q.passes()} of {len(q.rows)} pass')
    b.finish('cross_asset_rows.csv')


if __name__ == '__main__':
    main()
