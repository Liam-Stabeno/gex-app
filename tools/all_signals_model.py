"""
Do all the small leads add up? cross_asset_test finds real leads far smaller than a tick. A
model can only be worth anything if many of them point the same way at once, so this gives
them all to one, walking forward: it trains on days before and is scored only on days after,
retrained every RETRAIN_DAYS. 5 minute bars, ES over the next 15 and 30 min, up or down.

  ES only      ES's own moves, range, distance from the open and VWAP, the clock
  everything   those, plus every market beyond its beta, the baskets, the internals, the
               VIX family and their levels (cross_asset_test, all from data before the bar)
  linear       everything, through a ridge regression, in case the trees overfit

Scored on the points its calls made, every call and the 10% it's surest of, one day one
observation. Not AUC inside each day: on one day's path any input like the distance from the
open looks mean-reverting just from sharing the path, and on random walks that scored -16
where the truth is 0. The same run with ES's moves on the wrong day says what nothing real
looks like.

Run:  python tools/all_signals_model.py      (system python: it has lightgbm)
"""
import sys
import warnings

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, r'C:\Productivity\TradingApp\tools')
import cross_asset_test as C  # noqa: E402
import idea_stats as I  # noqa: E402

warnings.filterwarnings('ignore')

HORIZONS = (3, 6)                # bars of 5 min
LOOKS = (1, 3, 6)
FROM_BAR, EVERY = 6, 1
MIN_TRAIN_DAYS, RETRAIN_DAYS = 60, 10
TOP = 0.10
MIN_COVER = 0.5                  # of the days, for a market to go in
THREADS = 4                      # the live server keeps the rest
TREES = dict(n_estimators=120, learning_rate=0.02, num_leaves=7, min_child_samples=300, subsample=0.7, subsample_freq=1,
             colsample_bytree=0.4, reg_lambda=20.0, n_jobs=THREADS, verbose=-1, random_state=1)


def es_features(a) -> dict:
    c = a.es
    out = {f'es_{k}': C.moved(c, k) for k in (1, 3, 6, 12)}
    out['es_open'] = c - c[:, :1]
    best, worst = np.fmax.accumulate(c, axis=1), np.fmin.accumulate(c, axis=1)
    out['es_place'] = (c - worst) / np.where(best > worst, best - worst, np.nan)
    out['es_range'] = best - worst
    out['clock'] = np.tile(np.arange(c.shape[1], dtype=float), (len(c), 1))
    return out


def all_features(a, x: dict) -> dict:
    out = es_features(a)
    for k in LOOKS:
        for sym, v in x.items():
            out[f'{sym}_{k}'] = C.beyond_beta(v, a.es, k)
        for name, s in C.composites(x, a, k).items():
            out[f'{name}_{k}'] = s
        for name, v in C.internals(a).items():
            out[f'{name}_{k}'] = C.beyond_beta(v, a.es, k)
    for sym in ('VIX', 'VIX9D', 'VIX3M', 'VVIX'):
        if sym in x:
            out[sym] = x[sym]
    if 'VIX' in x and 'VIX3M' in x:
        out['vix_curve'] = x['VIX'] - x['VIX3M']
    tick = a.load('TICK')
    if tick is not None:
        out['tick'] = tick
        out['tick_6'] = pd.DataFrame(tick).T.rolling(6).mean().T.values
    return out


def panel(a, feats: dict, r: np.ndarray) -> tuple:
    cols = np.arange(FROM_BAR, a.es.shape[1], EVERY)
    n, m = len(a.days), len(cols)
    day = np.repeat(np.arange(n), m)
    bar = np.tile(cols, n)
    y = r[day, bar]
    X = np.column_stack([feats[k][day, bar] for k in feats])
    ok = np.isfinite(y)
    return X[ok], y[ok], day[ok], list(feats)


def walk(X, y, day, make, first: int) -> np.ndarray:
    """Out of sample scores, NaN for the days before `first`."""
    pred = np.full(len(y), np.nan)
    for start in range(first, int(day.max()) + 1, RETRAIN_DAYS):
        tr, te = day < start, (day >= start) & (day < start + RETRAIN_DAYS)
        if te.any():
            pred[te] = make(X[tr], y[tr], X[te])
    return pred


def trees(xa, ya, xb):
    m = lgb.LGBMClassifier(**TREES).fit(xa, ya > 0)
    return m.predict_proba(xb)[:, 1] - 0.5


def linear(xa, ya, xb):
    keep = np.isfinite(xa).mean(axis=0) > 0.2
    fill = np.nanmedian(xa[:, keep], axis=0)
    a = np.where(np.isfinite(xa[:, keep]), xa[:, keep], fill)
    b = np.where(np.isfinite(xb[:, keep]), xb[:, keep], fill)
    sc = StandardScaler().fit(a)
    return Ridge(alpha=3000.0).fit(sc.transform(a), ya).predict(sc.transform(b))


def score(b, name, pred, y, day, days):
    ok = np.isfinite(pred)
    lean = pred - np.nanmedian(pred[ok])
    cut = np.nanquantile(np.abs(lean[ok]), 1 - TOP)
    for label, pick in (('every call', ok), (f'surest {100 * TOP:.0f}%', ok & (np.abs(lean) >= cut))):
        x = pd.DataFrame({'day': np.array(days)[day[pick]], 's': np.sign(lean[pick]), 'r': y[pick]})
        b.direction(f'{name}: {label}', x)


def run(b, a, full: dict, es: dict, wrong: bool):
    first = None
    for h in HORIZONS:
        r = C.ahead(a.es, h)
        if wrong:
            r = np.roll(r, 1, axis=0)
        X, y, day, names = panel(a, full, r)
        Xe = X[:, [names.index(k) for k in es]]
        first = first or MIN_TRAIN_DAYS + int(day.min())
        b.section(f'next {h * a.grain} min')
        score(b, f'{h * a.grain} min, ES only', walk(Xe, y, day, trees, first), y, day, a.days)
        score(b, f'{h * a.grain} min, everything', walk(X, y, day, trees, first), y, day, a.days)
        score(b, f'{h * a.grain} min, everything, linear', walk(X, y, day, linear, first), y, day, a.days)


def main():
    a = C.Series(5)
    x = {s: v for s, v in ((s, a.logs(s)) for s in C.RISK_ON + C.RISK_OFF) if v is not None}
    keep = [i for i, d in enumerate(a.days) if d >= '2026-01-26']
    a.days = [a.days[i] for i in keep]
    a.es = a.es[keep]
    x = {s: v[keep] for s, v in x.items()}
    x = {s: v for s, v in x.items() if np.isfinite(v).any(axis=1).mean() >= MIN_COVER}
    es, full = es_features(a), all_features(a, x)
    print(f'{len(a.days)} days {a.days[0]} .. {a.days[-1]}; {len(x)} markets, {len(full)} inputs; first {MIN_TRAIN_DAYS} days train only')
    b = I.Board()
    run(b, a, full, es, False)
    q = I.Board(quiet=True)
    run(q, a, full, es, True)
    print(f'\nES on the wrong day: {q.passes()} of {len(q.rows)} pass')
    b.finish('all_signals_rows.csv')


if __name__ == '__main__':
    main()
