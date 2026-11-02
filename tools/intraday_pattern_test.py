"""
Does price itself say where it goes next, inside the day? ES 1-minute bars, regular hours, every
session on file. Scored by idea_stats: each signal against what ES did next from the close of
the bar that gave it, with each clock minute's own drift out, one day one observation.

  windows   the morning's move and the rest of the day (the published "intraday momentum": the
            first half hour says the last), the 10:00 reversal, the afternoon into the close
  range     the first close outside the first 15 or 30 min range
  gap       fading it, from 9:35: by then the first minutes' catch-up is gone
  VWAP      stretched from it, and getting back across it
  levels    the first break of yesterday's high or low or the overnight's, and failed breaks
  shocks    a 5-min move past its usual 95th percentile, runs of bars, new highs and lows
  volume    a bar on 5x volume: small body (absorbed, against the move) or big (with it)
  clock     each half hour's own drift
  round     touches of round numbers, against the same touches of made-up levels
  size      what says the range to come beats its usual, beyond the range so far

Every signal uses bars up to its own only: tests/test_intraday_pattern.py changes the later bars
and checks nothing earlier moves. The whole battery then runs again with each day's bars in a
random order and each bar's direction a coin flip, which keeps how big and busy each day was
and leaves no direction to find: direction passes there are the method's or luck's. It runs
SHUFFLES times, because tests that share a signal pass together on one lucky draw.

Run:  python tools/intraday_pattern_test.py      (the .venv)
"""
import sys
import warnings
from types import SimpleNamespace

import numpy as np
import pandas as pd

sys.path.insert(0, r'C:\Productivity\TradingApp\tools')
import idea_stats as I  # noqa: E402

warnings.filterwarnings('ignore', category=RuntimeWarning)

HORIZONS = (15, 30, 60)
SHORT = (5, 15, 30)
ORB_LAST = 120                     # a first break after 11:30 isn't the open's
GAPS = (0.2, 0.5)                  # % of SPX
VWAP_FROM, VWAP_TO, VWAP_EVERY = 30, 360, 5
VWAP_Z = (1.5, 2.5)                # in sigmas of a 30 min move
RECLAIM_MIN = 30                   # minutes on the other side first
LAST_LEVEL = 330                   # no first break after 15:00
FAIL_MIN = 5                       # back inside within this long
SHOCK_LOOK = 5
SHOCK_PCT = 95
TRAIL_DAYS = 20
COOL_MIN = 15
SPIKE_X, SPIKE_FROM = 5.0, 30
SMALL_BODY, BIG_BODY = 0.25, 0.6
EXTREME_FROM = 90                  # 11:00
TOUCH_PTS, AWAY_PTS, AWAY_MIN = 1.0, 5.0, 10
ROUND = {'round 100s': (100, 0), 'round 50s': (50, 0)}
FAKE = {'round 100s': (100, 37), 'round 50s': (50, 17)}
TIGHT = 0.6                        # last hour's range vs usual: compressed
TIGHT_CHECKS = range(60, 331, 15)
SHUFFLES = 5

WINDOWS = (                        # (look from, to, then from, to): hhmm, 930 is the open
    ('first 30 min -> last 30', 930, 1000, 1530, 1600), ('first 30 min -> rest of day', 930, 1000, 1000, 1600),
    ('first hour -> rest of day', 930, 1030, 1030, 1600), ('morning -> afternoon', 930, 1200, 1200, 1600),
    ('open to 14:00 -> close', 930, 1400, 1400, 1600), ('open to 15:00 -> last hour', 930, 1500, 1500, 1600),
    ('open to 15:30 -> last 30', 930, 1530, 1530, 1600), ('15:00-15:30 -> last 30', 1500, 1530, 1530, 1600),
    ('first 30 min -> next 30 (10:00 reversal)', 930, 1000, 1000, 1030), ('open to 11:30 -> lunch', 930, 1130, 1130, 1300),
    ('14:00-15:00 -> last hour', 1400, 1500, 1500, 1600), ('first 5 min -> rest of first hour', 930, 935, 935, 1030),
)


def hm(hhmm: int) -> int:
    """The bar that closes at this time; 930, the open, gives -1."""
    return hhmm // 100 * 60 + hhmm % 100 - I.OPEN_MIN - 1


def at(p, j: int) -> np.ndarray:
    return p.o[:, 0] if j < 0 else p.c[:, j]


def ahead(c: np.ndarray, h: int) -> np.ndarray:
    """The next h minutes from each bar's close, less that clock minute's average."""
    r = np.full(c.shape, np.nan)
    r[:, :-h] = c[:, h:] - c[:, :-h]
    return r - np.nanmean(r, axis=0, keepdims=True)


def to_close(c: np.ndarray) -> np.ndarray:
    r = c[:, -1:] - c
    return r - np.nanmean(r, axis=0, keepdims=True)


def rows(p, s: np.ndarray, r: np.ndarray) -> pd.DataFrame:
    i, j = np.nonzero(np.nan_to_num(s) * np.isfinite(r))
    return pd.DataFrame({'day': np.array(p.days)[i], 's': s[i, j], 'r': r[i, j]})


def cool(s: np.ndarray, gap: int = COOL_MIN) -> np.ndarray:
    """Keep a call only if none came in the last `gap` minutes."""
    out = np.zeros(s.shape)
    for i in range(len(s)):
        last = -gap
        for j in np.nonzero(np.nan_to_num(s[i]))[0]:
            if j - last >= gap:
                out[i, j], last = s[i, j], j
    return out


def first(mask: np.ndarray, sign: float) -> np.ndarray:
    """A call at each row's first True."""
    out = np.zeros(mask.shape)
    hit = mask.any(axis=1)
    out[hit, mask[hit].argmax(axis=1)] = sign
    return out


def orb(p, minutes: int) -> np.ndarray:
    hi, lo = np.nanmax(p.h[:, :minutes], axis=1, keepdims=True), np.nanmin(p.l[:, :minutes], axis=1, keepdims=True)
    m = np.zeros(p.c.shape, bool)
    m[:, minutes:ORB_LAST + 1] = True
    up, dn = first(m & (p.c > hi), 1.0), first(m & (p.c < lo), -1.0)
    ju, jd = np.where(up.any(axis=1), np.abs(up).argmax(axis=1), 9999), np.where(dn.any(axis=1), np.abs(dn).argmax(axis=1), 9999)
    return up * (ju < jd)[:, None] + dn * (jd < ju)[:, None]


def vwap(p) -> np.ndarray:
    typ = np.nan_to_num((p.h + p.l + p.c) / 3, nan=0.0)
    v = np.where(np.isfinite(p.h), p.v, 0.0)
    return np.cumsum(typ * v, axis=1) / np.where(np.cumsum(v, axis=1) > 0, np.cumsum(v, axis=1), np.nan)


def stretched(p, z: float) -> np.ndarray:
    d = p.c - vwap(p)
    step = np.diff(p.c, axis=1, prepend=np.nan)
    n = np.arange(1, step.shape[1] + 1)
    mean = np.nancumsum(step, axis=1) / n
    sd = np.sqrt(np.maximum(np.nancumsum(step ** 2, axis=1) / n - mean ** 2, 0.0))
    s = -np.sign(d) * (np.abs(d) >= z * sd * 30 ** 0.5)
    keep = np.zeros(s.shape)
    keep[:, VWAP_FROM:VWAP_TO + 1:VWAP_EVERY] = 1.0
    return s * keep


def reclaim(p) -> np.ndarray:
    side = np.sign(p.c - vwap(p))
    out = np.zeros(side.shape)
    for i in range(len(side)):
        run = 0
        for j in range(1, side.shape[1]):
            if side[i, j] == side[i, j - 1]:
                run += 1
                continue
            if run >= RECLAIM_MIN and side[i, j] != 0:
                out[i, j] = side[i, j]
            run = 0
    return out


def broke(p, level: np.ndarray, sign: float) -> np.ndarray:
    """The first close through a level that the open was inside of."""
    inside = sign * (p.o[:, 0] - level) < 0
    m = (sign * (p.c - level[:, None]) > 0) & inside[:, None]
    m[:, LAST_LEVEL:] = False
    return first(m, sign)


def failed(p, level: np.ndarray, sign: float) -> np.ndarray:
    """Printed through a level, then closed back inside within FAIL_MIN: fade it, from that close."""
    wick = (sign * ((p.h if sign > 0 else p.l) - level[:, None]) > 0) & (sign * (p.o[:, 0] - level) < 0)[:, None]
    wick[:, LAST_LEVEL:] = False
    out = np.zeros(p.c.shape)
    for i in np.nonzero(wick.any(axis=1))[0]:
        j0 = int(wick[i].argmax())
        back = np.nonzero(sign * (p.c[i, j0:j0 + FAIL_MIN + 1] - level[i]) < 0)[0]
        if len(back):
            out[i, j0 + back[0]] = -sign
    return out


def shock(p) -> np.ndarray:
    r = np.full(p.c.shape, np.nan)
    r[:, SHOCK_LOOK:] = p.c[:, SHOCK_LOOK:] - p.c[:, :-SHOCK_LOOK]
    a = np.abs(r)
    thr = np.array([np.nanpercentile(a[max(0, i - TRAIL_DAYS):i], SHOCK_PCT) if i >= TRAIL_DAYS else np.nan for i in range(len(a))])
    s = np.sign(r) * (a >= thr[:, None])
    s[:, :SHOCK_LOOK + 10] = 0.0
    return cool(s)


def spikes(p) -> tuple:
    """(absorbed, thrust): bars on SPIKE_X the last half hour's volume, by the size of the body."""
    v = pd.DataFrame(p.v)
    usual = v.T.rolling(30, min_periods=20).mean().shift().T.values
    rng = p.h - p.l
    body = np.abs(p.c - p.o) / np.where(rng > 0, rng, np.nan)
    big = (p.v >= SPIKE_X * usual) & (np.arange(p.v.shape[1]) >= SPIKE_FROM)[None, :]
    before = np.zeros(p.c.shape)
    before[:, 6:] = p.c[:, 5:-1] - p.c[:, :-6]
    return cool(-np.sign(before) * (big & (body <= SMALL_BODY))), cool(np.sign(p.c - p.o) * (big & (body >= BIG_BODY)))


def run_1m(p, n: int = 5) -> np.ndarray:
    step = np.sign(np.diff(p.c, axis=1, prepend=np.nan))
    s = np.zeros(step.shape)
    for k in (1.0, -1.0):
        hits = pd.DataFrame(step == k).T.rolling(n).sum().T.values >= n
        s[hits] = k
    return cool(s)


def run_5m(p, n: int = 3) -> np.ndarray:
    s = np.zeros(p.c.shape)
    cols = np.arange(4, p.c.shape[1], 5)
    step = np.sign(np.diff(p.c[:, cols], axis=1, prepend=np.nan))
    for k in (1.0, -1.0):
        hits = pd.DataFrame(step == k).T.rolling(n).sum().T.values >= n
        s[:, cols] = np.where(hits, k, s[:, cols])
    return cool(s)


def extreme(p, sign: float) -> np.ndarray:
    best = np.fmax.accumulate(p.h, axis=1) if sign > 0 else np.fmin.accumulate(p.l, axis=1)
    prior = np.full(best.shape, np.nan)
    prior[:, 1:] = best[:, :-1]
    s = sign * (sign * (p.c - prior) > 0).astype(float)
    s[:, :EXTREME_FROM] = 0.0
    return cool(s)


def touches(raw: np.ndarray, step: float, offset: float) -> np.ndarray:
    """A close within TOUCH_PTS of a level after being AWAY_PTS off it: +1 came down to it, -1 up."""
    out = np.zeros(raw.shape)
    for i in range(len(raw)):
        for j in range(AWAY_MIN, raw.shape[1]):
            x = raw[i, j]
            k = round((x - offset) / step) * step + offset
            if abs(x - k) <= TOUCH_PTS:
                d = raw[i, j - AWAY_MIN:j] - k
                far = d[np.abs(d) >= AWAY_PTS]
                if len(far):
                    out[i, j] = np.sign(far[-1])
    return cool(out)


def shuffled(p, seed: int = 1) -> SimpleNamespace:
    """Each day's bars in a random order, each one up or down by coin: its size and volume
    stay, and so does the day's first close. The coin matters: order alone keeps the day's
    net move, and that drift looks like early moves continuing."""
    rng = np.random.default_rng(seed)
    c, o, h, l, v = p.c.copy(), p.o.copy(), p.h.copy(), p.l.copy(), p.v.copy()
    step = np.diff(p.c, axis=1, prepend=p.c[:, :1])
    for i in range(len(c)):
        order = np.r_[0, 1 + rng.permutation(c.shape[1] - 1)]
        up = rng.choice([-1.0, 1.0], len(order)) > 0
        c[i] = p.c[i, 0] + np.cumsum(step[i, order] * np.where(up, 1.0, -1.0))
        do, dh, dl = (p.o - p.c)[i, order], (p.h - p.c)[i, order], (p.l - p.c)[i, order]
        o[i], h[i], l[i] = c[i] + np.where(up, do, -do), c[i] + np.where(up, dh, -dl), c[i] + np.where(up, dl, -dh)
        v[i] = p.v[i, order]
    return SimpleNamespace(days=p.days, o=o, h=h, l=l, c=c, raw=np.exp(c / p.level), v=v, level=p.level, grain=p.grain)


def overnight(p) -> tuple:
    """(high, low) of 18:00 to 9:30 before each session, on p's scale."""
    x = I.history('ES', weekends=True)
    days = np.array(p.days)
    next_day = days[np.minimum(np.searchsorted(days, x['day'].values, side='right'), len(days) - 1)]
    x['on'] = np.where(x['m'] < 0, x['day'], np.where(x['m'] >= 510, next_day, ''))
    g = x[x['on'] != ''].groupby('on')
    hi, lo = g['high'].max().reindex(p.days), g['low'].min().reindex(p.days)
    return p.level * np.log(hi.values), p.level * np.log(lo.values)


def gap_pct(p) -> np.ndarray:
    """SPY's open vs its last close: a real trade, unlike SPX's first print."""
    x = I.history('SPY', '_1d').set_index('day')
    return (100 * (x['open'] / x['close'].shift() - 1)).reindex(p.days).values


def signals(p, on_hi: np.ndarray, on_lo: np.ndarray) -> dict:
    """{group: {name: (signal, horizons)}}, each signal a days x minutes array of +1, -1, 0."""
    pdh = np.r_[np.nan, np.nanmax(p.h, axis=1)[:-1]]
    pdl = np.r_[np.nan, np.nanmin(p.l, axis=1)[:-1]]
    absorbed, thrust = spikes(p)
    return {
        'first close outside the opening range: with it': {f'{m} min range': (orb(p, m), HORIZONS) for m in (15, 30)},
        'VWAP': {**{f'{z} sigma from it: back to it': (stretched(p, z), SHORT[1:]) for z in VWAP_Z},
                 "back across it after 30 min: with it": (reclaim(p), SHORT[1:])},
        'first break of a level: with it': {
            "yesterday's high": (broke(p, pdh, 1.0), HORIZONS), "yesterday's low": (broke(p, pdl, -1.0), HORIZONS),
            'overnight high': (broke(p, on_hi, 1.0), HORIZONS), 'overnight low': (broke(p, on_lo, -1.0), HORIZONS)},
        'failed break of a level: against it': {
            "yesterday's high": (failed(p, pdh, 1.0), HORIZONS), "yesterday's low": (failed(p, pdl, -1.0), HORIZONS),
            'overnight high': (failed(p, on_hi, 1.0), HORIZONS), 'overnight low': (failed(p, on_lo, -1.0), HORIZONS)},
        'shocks and runs: with them': {
            '5 min move past its 95th percentile': (shock(p), SHORT), '5 straight 1 min bars': (run_1m(p), SHORT),
            '3 straight 5 min bars': (run_5m(p), SHORT), 'new high after 11:00': (extreme(p, 1.0), HORIZONS),
            'new low after 11:00': (extreme(p, -1.0), HORIZONS)},
        'bars on 5x volume': {'small body: against the move': (absorbed, SHORT), 'big body: with it': (thrust, SHORT)},
    }


def score_windows(b, p):
    b.section('WINDOWS: the first move says the second, same way')
    for name, a0, a1, b0, b1 in WINDOWS:
        s = np.sign(p.c[:, hm(a1)] - at(p, hm(a0)))
        r = p.c[:, hm(b1)] - p.c[:, hm(b0)]
        x = pd.DataFrame({'day': p.days, 's': s, 'r': r})
        b.direction(name, x, float(np.nanmean(r)))


def score_gaps(b, p):
    g = gap_pct(p)
    b.section('GAP: fade it from 9:35')
    for size in GAPS:
        s = -np.sign(g) * (np.abs(g) >= size)
        for end in (1000, 1030, 1200, 1600):
            r = p.c[:, hm(end)] - p.c[:, hm(935)]
            b.direction(f'gap {size}%+: fade to {end // 100}:{end % 100:02d}', pd.DataFrame({'day': p.days, 's': s, 'r': r}), float(np.nanmean(r)))


def score_clock(b, p):
    b.section('CLOCK: each half hour against the average half hour, up')
    edges = [-1] + [29 + 30 * k for k in range(13)]
    all_r = np.column_stack([p.c[:, e1] - at(p, e0) for e0, e1 in zip(edges, edges[1:])])
    base = float(np.nanmean(all_r))
    for k in range(13):
        m0 = 30 * k + I.OPEN_MIN
        x = pd.DataFrame({'day': p.days, 's': 1.0, 'r': all_r[:, k]})
        b.direction(f'{m0 // 60}:{m0 % 60:02d} half hour', x, base)


def score_round(b, p):
    b.section('ROUND NUMBERS: bounces at them less bounces at made-up levels')
    for name, (step, off) in ROUND.items():
        real, fake = touches(p.raw, step, off), touches(p.raw, *FAKE[name][:2])
        for h in SHORT[1:]:
            r = ahead(p.c, h)
            a, c = rows(p, real, r), rows(p, fake, r)
            days = sorted(set(a['day']) | set(c['day']))
            pa, pc = I.weighted(a['s'] * a['r'], a['day'], days), I.weighted(c['s'] * c['r'], c['day'], days)
            b.days(f'{name}, next {h}', pa - pc, len(a))


def beyond(y: np.ndarray, x0: np.ndarray) -> np.ndarray:
    """y less what x0 says, by a least squares curve, in %."""
    ok = np.isfinite(y) & np.isfinite(x0)
    return 100 * (y - np.polyval(np.polyfit(x0[ok], y[ok], 2), x0))


def vs_usual(v: np.ndarray) -> np.ndarray:
    s = pd.Series(v)
    return np.log(s / s.rolling(TRAIL_DAYS, min_periods=10).median().shift()).values


def above_usual(x: np.ndarray) -> np.ndarray:
    return np.sign(x).astype(float)


def stretch(p, a: int, z: int) -> np.ndarray:
    return np.nanmax(p.h[:, a:z], axis=1) - np.nanmin(p.l[:, a:z], axis=1)


def score_size(b, p, on_hi, on_lo):
    b.section('SIZE: the range to come vs its usual, beyond the range so far, % (s = bigger)')
    day_r = vs_usual(stretch(p, 0, 390))
    y_day = np.r_[np.nan, day_r[:-1]]
    hour, rest5 = vs_usual(stretch(p, 0, 60)), vs_usual(stretch(p, 5, 390))
    days = np.array(p.days)

    def test(name, s, y, x0):
        e = beyond(y, x0)
        ok = np.isfinite(s) & (s != 0) & np.isfinite(e)
        b.days(name, pd.Series(s[ok] * e[ok], index=days[ok]), int(ok.sum()))
    test('overnight range high -> first hour', above_usual(vs_usual(on_hi - on_lo)), hour, y_day)
    test('first 5 min volume high -> rest of day', above_usual(vs_usual(p.v[:, :5].sum(axis=1))), rest5, vs_usual(stretch(p, 0, 5)))
    rng = pd.Series(stretch(p, 0, 390))
    nr7 = (rng <= rng.rolling(7).min()).shift().fillna(False).values.astype(float)
    test('yesterday narrowest of 7 -> today', nr7, day_r, y_day)
    hi, lo = np.nanmax(p.h, axis=1), np.nanmin(p.l, axis=1)
    inside = np.r_[0.0, ((hi[1:] < hi[:-1]) & (lo[1:] > lo[:-1])).astype(float)]
    test('yesterday inside the day before -> today', np.r_[0.0, inside[:-1]], day_r, y_day)
    g = np.abs(gap_pct(p))
    test('gap 0.5%+ -> first hour', (g >= 0.5).astype(float), hour, y_day)
    ys, xs, ss, dd = [], [], [], []
    for j in TIGHT_CHECKS:
        x0 = vs_usual(stretch(p, j - 60, j))
        ys.append(vs_usual(stretch(p, j, j + 30)))
        xs.append(x0)
        ss.append((x0 < np.log(TIGHT)).astype(float))
        dd.append(days)
    y, x0, s, d = map(np.concatenate, (ys, xs, ss, dd))
    e = beyond(y, x0)
    ok = (s != 0) & np.isfinite(e)
    b.days('last hour 40% under its usual -> next 30', I.weighted(pd.Series(s[ok] * e[ok]), pd.Series(d[ok])), int(ok.sum()))


def directions(b, p, on_hi, on_lo):
    score_windows(b, p)
    score_gaps(b, p)
    close = to_close(p.c)
    for group, sigs in signals(p, on_hi, on_lo).items():
        b.section(group)
        for name, (s, hs) in sigs.items():
            for h in hs:
                b.direction(f'{name}, next {h}', rows(p, s, ahead(p.c, h)))
            b.direction(f'{name}, to the close', rows(p, s, close))
    score_clock(b, p)
    score_round(b, p)


def main():
    p = I.sessions('ES')
    on_hi, on_lo = overnight(p)
    print(f'{len(p.days)} ES sessions {p.days[0]} .. {p.days[-1]}; points at {p.level:.0f}; a usual 15 min move is +-{np.nanstd(ahead(p.c, 15)):.1f}, 30 min +-{np.nanstd(ahead(p.c, 30)):.1f}')
    b = I.Board()
    directions(b, p, on_hi, on_lo)
    score_size(b, p, on_hi, on_lo)
    count = []
    for seed in range(SHUFFLES):
        q = I.Board(quiet=True)
        directions(q, shuffled(p, seed), on_hi, on_lo)
        count.append(q.passes())
    print(f'\nbars shuffled, directions by coin, {len(q.rows)} direction tests: passes {count}, average {np.mean(count):.1f}; about {0.05 * len(q.rows):.1f} by chance')
    b.finish('intraday_pattern_rows.csv')


if __name__ == '__main__':
    main()
