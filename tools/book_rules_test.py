"""
Rules from trading books (619 searched 12/31/2026) that hadn't been tested here yet, inside the day.
Each was written down before any result was seen, as its book states it:

  squeeze     Bollinger bands (20, 2) inside Keltner (20, 1.5 ATR), then out again: go with the
              12-bar momentum (Carter). The chart's "compression"
  pullback    ADX(14) over 30, back to the 20 average: go with the trend (Raschke & Connors)
  60% move    price 60% of yesterday's range away from the open stays that way (Hill, Pruitt & Hill)
  stretch     price goes further from the open than the 10-day average of its smaller side (Crabel's
              opening range breakout), on every day and after a narrow or inside day: with it
  ORB         his own rules (read from the scan): the first 10 minutes' high / low plus the stretch, the
              first side to trade; after an inside day that is also the narrowest of 4, an NR7 or a
              hook day; an entry by 10:00 against a later one
  ACD         the first 15 minutes' high / low plus an A value (2.00 S&P points in 2001: 0.148%), held
              for half of the 15 minutes; also when it went through the daily pivot range (Fisher)
  range used  the day's range reaches the 14-day ATR: the move is spent, fade it (Person and others)
  first bars  the first 5 / 30 min say the rest of the hour / day
  pivots      P, R1, S1, R2, S2 turn price (Carter, Ochoa), against the same levels moved
  value area  opened outside yesterday's, two half hours back in: it crosses to the far side
              (Dalton's 80% rule), against other days' areas put in the same place
  naked POC   yesterday's busiest price draws price back within a week, against the price as far
              away on the other side
  9 count     nine closes in a row under the close 4 bars before (over it): turns back (DeMark's setup)
  TICK        2 standard deviations out of its last 2 hours: carries on that way (Steenbarger).
              +-1000 on a 5 min bar: fade it (Carter); a half hour never above -50: buy (Altucher)
  extremes    how often the day's high or low is made early, against coin-flip days

SPX 1-minute bars; where there are none, SPY's matched to SPX's own hour. Points at today's price,
each clock minute's drift out, scored by idea_stats. The same battery then runs on days whose
minutes keep their size and get a coin-flip direction: what passes there is luck or the method.

Run:  python tools/book_rules_test.py [seeds]      (the .venv; about a minute)
"""
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

import idea_stats as I

LEVEL, N = 7240.0, 390
SHIFTS = (-31, -23, -17, 17, 23, 31)         # points a made-up level is from the real one


def minutes() -> tuple:
    """(days, O, H, L, C) in points at today's price: LEVEL * log(price)"""
    one = I.history('SPX')
    one = one[(one.m >= 0) & (one.m < N)]
    spy = I.history('SPY')
    spy = spy[(spy.m >= 0) & (spy.m < N)]
    hr = I.history('SPX', '_60m')
    hr = hr[(hr.m >= 0) & (hr.m < N)].assign(h=lambda x: x.m // 60)
    spy = spy.assign(h=spy.m // 60)
    a = spy.groupby(['day', 'h']).agg(H=('high', 'max'), L=('low', 'min'), C=('close', 'last')).join(
        hr.set_index(['day', 'h'])[['high', 'low', 'close']], how='inner')
    a['r'] = np.median(np.c_[a.high / a.H, a.low / a.L, a.close / a.C], axis=1)
    spy = spy.join(a[['r', 'high', 'low']].rename(columns={'high': 'hh', 'low': 'll'}), on=['day', 'h'], how='inner')
    for k in ('open', 'high', 'low', 'close'):
        spy[k] = (spy[k] * spy.r).clip(spy.ll, spy.hh)
    n = one.groupby('day').size()
    own = set(n[n >= 380].index)
    x = pd.concat([spy[~spy.day.isin(own)], one[one.day.isin(own)]])
    n = x.groupby('day').size()
    days = sorted(n[n >= 380].index)
    g = {k: x.pivot(index='day', columns='m', values=k).reindex(index=days, columns=range(N)) for k in ('open', 'high', 'low', 'close')}
    c = g['close'].ffill(axis=1).bfill(axis=1).values
    o = g['open'].values
    o = np.where(np.isnan(o), np.c_[c[:, :1], c[:, :-1]], o)
    h, lo = np.fmax(g['high'].values, np.maximum(o, c)), np.fmin(g['low'].values, np.minimum(o, c))
    f = lambda z: LEVEL * np.log(z)                                                    # noqa: E731
    return days, f(o), f(h), f(lo), f(c), len(own)


def coin(o, h, lo, c, seed: int) -> tuple:
    """The same minutes, each one's direction a coin flip (gaps too)."""
    s = np.where(np.random.default_rng(seed).random(c.shape) < .5, -1.0, 1.0)
    before = np.r_[c[0, 0], c.ravel()[:-1]].reshape(c.shape)
    end = np.cumsum((s * (c - before)).ravel()).reshape(c.shape)
    start = end - s * (c - before)
    a, b = s * (h - before), s * (lo - before)
    return start + s * (o - before), start + np.maximum(a, b), start + np.minimum(a, b), end


def bars(z: tuple, f: int) -> tuple:
    o, h, lo, c = z
    r = lambda x: x[:, :N // f * f].reshape(len(x), -1, f)                             # noqa: E731
    return r(o)[:, :, 0], r(h).max(2), r(lo).min(2), r(c)[:, :, -1]


def ewm(x, n):
    return pd.Series(x).ewm(alpha=1 / n, adjust=False).mean().values


def profile(h, lo) -> tuple:
    """(value area low, high, busiest price) of a day: half hours that traded each price, as Dalton counts"""
    H, L = h.reshape(13, 30).max(1), lo.reshape(13, 30).min(1)
    p = np.arange(np.floor(L.min()), np.ceil(H.max()) + 1)
    n = ((p[:, None] >= L) & (p[:, None] <= H)).sum(1)
    top = np.flatnonzero(n == n.max())
    k = i = j = top[np.argmin(abs(top - len(p) / 2))]
    tot, got = n.sum(), n[k]
    while got < .7 * tot:
        up, dn = n[j + 1:j + 3].sum(), n[max(i - 2, 0):i].sum()
        if up >= dn and j < len(p) - 1:
            j = min(j + 2, len(p) - 1)
        else:
            i = max(i - 2, 0)
        got = n[i:j + 1].sum()
    return p[i], p[j], p[k]


def battery(days, z, tick=None, quiet=True) -> tuple:
    o, h, lo, c = z
    D, n = np.array(days), len(days)
    B = I.Board(quiet=quiet)
    facts = {}
    H, L, C, O = h.max(1), lo.min(1), c[:, -1], o[:, 0]
    tr = np.r_[np.nan, np.maximum(H[1:], C[:-1]) - np.minimum(L[1:], C[:-1])]
    atr = pd.Series(tr).rolling(14).mean().shift().values

    def ahead(q, m, k):
        """What price did in the k minutes after minute m closed (k None: to the close), drift out"""
        t = np.full(len(m), N - 1) if k is None else m + k
        ok = (t < N) & (m < N - 1)
        r = np.full(len(m), np.nan)
        r[ok] = c[q[ok], t[ok]] - c[q[ok], m[ok]] - (c[:, t[ok]] - c[:, m[ok]]).mean(0)
        return r

    def score(name, q, m, s, ks):
        q, m, s = np.asarray(q, int), np.asarray(m, int), np.asarray(s, float)
        for k in ks:
            B.direction(f'{name}, {"to the close" if k is None else f"next {k} min"}', pd.DataFrame({'day': D[q], 's': s, 'r': ahead(q, m, k)}))

    # squeeze and pullback, on bars run together across days
    for f in (5, 15):
        bo, bh, bl, bc = (x.ravel() for x in bars(z, f))
        per = N // f
        q, m = np.repeat(np.arange(n), per), np.tile(np.arange(1, per + 1) * f - 1, n)
        prev = np.r_[bc[0], bc[:-1]]
        t = np.maximum(bh, prev) - np.minimum(bl, prev)
        s = pd.Series(bc)
        inside = 2 * s.rolling(20).std(ddof=0).values < 1.5 * pd.Series(t).rolling(20).mean().values
        fire = np.r_[False, inside[:-1] & ~inside[1:]]
        mom = np.sign(bc - np.r_[np.full(12, np.nan), bc[:-12]])
        i = np.flatnonzero(fire & (mom != 0) & (np.arange(len(bc)) > 40))
        score(f'squeeze ends, {f} min', q[i], m[i], mom[i], (30, 60, None))
        up, dn = np.maximum(np.diff(bh, prepend=bh[0]), 0), np.maximum(-np.diff(bl, prepend=bl[0]), 0)
        up, dn = np.where(up > dn, up, 0), np.where(dn > up, dn, 0)
        a = ewm(t, 14)
        pdi, mdi = ewm(up, 14) / a, ewm(dn, 14) / a
        adx = ewm(abs(pdi - mdi) / np.maximum(pdi + mdi, 1e-9), 14) * 100
        e = s.ewm(span=20, adjust=False).mean().values
        above = pd.Series(bl > e).rolling(5).sum().shift().values == 5
        below = pd.Series(bh < e).rolling(5).sum().shift().values == 5
        sg = np.where(above & (bl <= e) & (pdi > mdi), 1, np.where(below & (bh >= e) & (mdi > pdi), -1, 0))
        i = np.flatnonzero((sg != 0) & (adx > 30) & (np.arange(len(bc)) > 100))
        score(f'pullback to the 20 average, {f} min', q[i], m[i], sg[i], (30, 60, None))

    for f in (5, 15, 60):
        bc = bars(z, f)[3].ravel()
        per = N // f
        sg = np.zeros(len(bc))
        for s_ in (1, -1):
            run = 0
            for i in range(4, len(bc)):
                run = run + 1 if s_ * (bc[i] - bc[i - 4]) < 0 else 0
                if run == 9:
                    sg[i] = s_
        i = np.flatnonzero(sg)
        score(f'9 count, {f} min', i // per, (i % per + 1) * f - 1, sg[i], (30, 60, None))

    # the day's own moves
    ev = {'60% of yesterday\'s range from the open: with it': [], 'range = 14-day ATR: fade': []}
    for d in range(15, n):
        w = .6 * (H[d - 1] - L[d - 1])
        i = np.flatnonzero(abs(c[d] - O[d]) >= w)
        if len(i):
            ev['60% of yesterday\'s range from the open: with it'].append((d, i[0], np.sign(c[d, i[0]] - O[d])))
        run = np.maximum.accumulate(h[d]) - np.minimum.accumulate(lo[d])
        i = np.flatnonzero(run >= atr[d])
        if len(i):
            k = i[0]
            ev['range = 14-day ATR: fade'].append((d, k, -1 if h[d, k] >= h[d, :k + 1].max() else 1))
    small = np.minimum(H - O, O - L)
    for d in range(11, n):
        i = np.flatnonzero(abs(c[d, :60] - O[d]) >= small[d - 10:d].mean())             # in the first hour, as he says
        if len(i):
            x = (d, i[0], np.sign(c[d, i[0]] - O[d]))
            ev.setdefault('opening breakout past the stretch: with it', []).append(x)
            wide = H[d - 7:d] - L[d - 7:d]
            if wide[-1] == wide.min() or (H[d - 1] < H[d - 2] and L[d - 1] > L[d - 2]):
                ev.setdefault('the same after an NR7 or inside day', []).append(x)
    A = LEVEL * np.log(1 + 2 / 1350)
    for d in range(11, n):
        st, wide = small[d - 10:d].mean(), H[d - 7:d] - L[d - 7:d]
        up, dn = h[d, 10:] >= h[d, :10].max() + st, lo[d, 10:] <= lo[d, :10].min() - st
        i = np.flatnonzero(up | dn)
        if len(i) and up[i[0]] != dn[i[0]]:
            x = (d, i[0] + 10, 1 if up[i[0]] else -1)
            y, z_ = d - 1, d - 2
            hook = (O[y] > H[z_] and C[y] < C[z_] or O[y] < L[z_] and C[y] > C[z_]) and wide[-1] < wide[-2]
            names = ['ORB: first side past the stretch', 'ORB by 10:00' if x[1] < 30 else 'ORB after 10:00']
            if H[y] < H[z_] and L[y] > L[z_] and wide[-1] == wide[-4:].min():
                names.append('ORB after an inside day, narrowest of 4')
            names += ['ORB after an NR7'] * bool(wide[-1] == wide.min()) + ['ORB after a hook day'] * bool(hook)
            for k in names:
                ev.setdefault(k, []).append(x)
        top, low = h[d, :15].max() + A, lo[d, :15].min() - A
        run = lambda on: np.flatnonzero(np.convolve(on, np.ones(8), 'valid') == 8)          # noqa: E731
        a, b = run(c[d, 15:] >= top), run(c[d, 15:] <= low)
        if len(a) or len(b):
            s_ = 1 if len(a) and (not len(b) or a[0] < b[0]) else -1
            m_ = 15 + 7 + (a if s_ > 0 else b)[0]
            ev.setdefault('ACD: A up / A down', []).append((d, m_, s_))
            p_, q_ = (H[d - 1] + L[d - 1] + C[d - 1]) / 3, (H[d - 1] + L[d - 1]) / 2
            p_lo, p_hi = p_ - abs(p_ - q_), p_ + abs(p_ - q_)
            if (lo[d, :15].min() <= p_lo and top >= p_hi) if s_ > 0 else (h[d, :15].max() >= p_hi and low <= p_lo):
                ev.setdefault('ACD through the pivot range', []).append((d, m_, s_))
    for name, x in ev.items():
        score(name, *zip(*x), (30, 60, None))
    q = np.arange(n)
    score('first 5 min say', q, np.full(n, 4), np.sign(c[:, 4] - O), (55, None))
    score('first 30 min say', q, np.full(n, 29), np.sign(c[:, 29] - O), (30, None))

    # levels against made-up ones
    def touches(d, lv):
        """first minute each level trades after price has been 3 points away: (minute, side it came from)"""
        side = np.sign(O[d] - lv)
        i = np.flatnonzero((lo[d] <= lv) & (h[d] >= lv))
        return (i[0], side) if len(i) and i[0] > 0 and abs(O[d] - lv) >= 3 else None

    rows = []
    P, prevC = (H + L + C) / 3, C
    for d in range(1, n):
        p, r = P[d - 1], H[d - 1] - L[d - 1]
        for name, lv in (('P', p), ('R1 / S1', 2 * p - L[d - 1]), ('R1 / S1', 2 * p - H[d - 1]), ('R2 / S2', p + r), ('R2 / S2', p - r)):
            for sh in (0,) + SHIFTS:
                x = touches(d, lv + sh)
                if x:
                    rows.append((name, sh == 0, d, x[0], x[1]))
    T = pd.DataFrame(rows, columns=['lv', 'real', 'd', 'm', 's'])
    for k in (15, 60):
        T['r'] = T.s * ahead(T.d.values, T.m.values, k)
        U = T.dropna(subset=['r'])
        for name, g in U.groupby('lv'):
            a, b = g[g.real], g[~g.real]
            dd = sorted(set(D[g.d]))
            B.days(f'pivot {name} turns price vs moved ones, next {k} min', I.weighted(a.r, pd.Series(D[a.d], a.index), dd) - I.weighted(b.r, pd.Series(D[b.d], b.index), dd), len(a))
    hit = np.array([lo[d].min() <= P[d - 1] <= h[d].max() for d in range(1, n)])
    out1 = np.array([C[d] > 2 * P[d - 1] - L[d - 1] or C[d] < 2 * P[d - 1] - H[d - 1] for d in range(1, n)])
    out2 = np.array([abs(C[d] - P[d - 1]) > H[d - 1] - L[d - 1] for d in range(1, n)])
    facts['pivot P traded during the day'] = hit.mean()
    facts['P not traded -> closes beyond R1 / S1'] = out1[~hit].mean()
    facts['closes beyond R2 / S2'] = out2.mean()

    # value area and busiest price
    va = np.array([profile(h[d], lo[d]) for d in range(n)])
    rng = np.random.default_rng(5)

    def crosses(d, a, b):
        """opened outside [a, b], then two half hours in a row closed inside: did it reach the far side?"""
        if a <= O[d] <= b:
            return None
        e = c[d, 29::30]
        i = np.flatnonzero((e[:-1] >= a) & (e[:-1] <= b) & (e[1:] >= a) & (e[1:] <= b))
        if not len(i) or i[0] + 2 >= 13:
            return None
        m = (i[0] + 2) * 30
        if O[d] > b:
            return None if lo[d, :m].min() <= a else float(lo[d, m:].min() <= a)
        return None if h[d, :m].max() >= b else float(h[d, m:].max() >= b)
    real, fake = [], []
    for d in range(1, n):
        a, b = va[d - 1, 0], va[d - 1, 1]
        x = crosses(d, a, b)
        if x is None:
            continue
        real.append((d, x))
        for e in rng.integers(0, n, 12):                  # another day's width, its near edge in the same place
            w = va[e, 1] - va[e, 0]
            y = crosses(d, b - w, b) if O[d] > b else crosses(d, a, a + w)
            if y is not None:
                fake.append((d, y))
    facts['value area: opened outside, back in for an hour -> reached the far side'] = np.mean([x for _, x in real])
    facts['  the same with other days\' areas'] = np.mean([x for _, x in fake])
    facts['  times it happened'] = len(real)
    near, far = [], []
    for d in range(1, n - 5):
        k, gap = va[d - 1, 2], O[d] - va[d - 1, 2]
        if abs(gap) < 5:
            continue
        lo5, hi5 = lo[d:d + 5].min(), h[d:d + 5].max()
        near.append(lo5 <= k <= hi5)
        far.append(lo5 <= O[d] + gap <= hi5)
    facts['busiest price of yesterday traded within a week'] = np.mean(near)
    facts['  the price as far away on the other side'] = np.mean(far)
    x = pd.Series(np.array(near, float) - np.array(far, float)) * 100
    B.days('naked busiest price vs its mirror (percentage points)', pd.Series(x.values, D[1:n - 5][[abs(O[d] - va[d - 1, 2]) >= 5 for d in range(1, n - 5)]]), len(x))

    # when the extremes come
    ih, il = h.argmax(1), lo.argmin(1)
    for k in (5, 15, 30, 60, 120):
        facts[f'high or low of the day in the first {k} min'] = ((ih < k) | (il < k)).mean()
    w = (O - L) / np.maximum(H - L, 1e-9)
    facts['opens within 20% of the day\'s high or low'] = ((w <= .2) | (w >= .8)).mean()
    ib = (h[:, :60].max(1) - lo[:, :60].min(1)) / atr
    rest = (h[:, 60:].max(1) - lo[:, 60:].min(1)) / atr
    ok = ~np.isnan(ib)
    small = ok & (ib <= np.nanquantile(ib, .25))
    big = ok & (ib >= np.nanquantile(ib, .75))
    facts['rest-of-day range / ATR after the narrowest quarter of first hours'] = rest[small].mean()
    facts['  after the widest quarter'] = rest[big].mean()

    if tick is not None:
        th, tl = tick
        i = [(d, b * 5 + 4, -1 if th[d, b] >= 1000 else 1) for d in range(n) for b in range(77) if (th[d, b] >= 1000) != (tl[d, b] <= -1000)]
        score('TICK +-1000 on a 5 min bar: fade', *zip(*i), (15, 30, 60))
        mid, ev2 = (th + tl) / 2, []
        for d in range(n):
            last = -99
            for b in range(24, 77):
                w_ = mid[d, b - 24:b]
                if b - last >= 6 and np.isfinite(w_).all() and w_.std() > 0 and abs(mid[d, b] - w_.mean()) >= 2 * w_.std():
                    ev2.append((d, b * 5 + 4, np.sign(mid[d, b] - w_.mean())))
                    last = b
        score('TICK out of its 2 hour range: with it', *zip(*ev2), (30, 60, 120))
        i = [(d, b * 30 + 29, 1) for d in range(n) for b in range(12) if np.nanmax(th[d, b * 6:b * 6 + 6]) <= -50 and np.isfinite(th[d, b * 6:b * 6 + 6]).all()]
        facts['half hours with TICK never above -50'] = len(i)
        if len(i) >= 10:
            score('TICK never above -50 for a half hour: buy', *zip(*i), (30, None))
    return B, facts


def ticks(days):
    x = I.history('TICK', '_5m')
    x = x[(x.m >= 0) & (x.m < N)]
    bad = x.groupby('day').high.apply(lambda v: (v == 0).mean() > .2)
    x = x[~x.day.isin(bad[bad].index)]
    g = lambda k: x.pivot(index='day', columns='m', values=k).reindex(index=days, columns=range(0, N, 5)).values     # noqa: E731
    return g('high'), g('low')


def luck(a):
    seed, days, z = a
    B, facts = battery(days, coin(*z, seed))
    return B.passes(), facts


def main():
    t0, seeds = time.time(), int(sys.argv[1]) if len(sys.argv) > 1 else 10
    days, *z, own = minutes()
    print(f'{len(days)} days, {days[0]} to {days[-1]}, SPX\'s own minutes on {own}\n')
    with ProcessPoolExecutor(5) as ex:
        coins = ex.map(luck, [(s, days, tuple(z)) for s in range(seeds)])
        B, facts = battery(days, tuple(z), ticks(days), quiet=False)
        B.finish()
        coins = list(coins)
    print(f'\npasses on coin-flip days: {[p for p, _ in coins]}\n')
    for k, v in facts.items():
        c = [f[k] for _, f in coins if k in f]
        show = (lambda q: f'{q:.0%}') if v <= 1 and 'range / ATR' not in k and 'widest' not in k else (lambda q: f'{q:.2f}')
        print(f'{k:76} {show(v):>7}   coin-flip days {show(np.mean(c)) if c else "-"}')
    print(f'\n{time.time() - t0:.0f} s')


if __name__ == '__main__':
    main()
