"""
Daily rules from trading books (619 searched 12/31/2026), on 20 years of SPX bars, each against
what the same measure says without the rule:

  TRIN        closes over 2.0: 80% up the next day; under 0.60: 80% down (Carter)
  close       in the top / bottom 10% of the range: 80-90% follow through (Taylor, Street Smarts)
  80-20's     opened at one end of the range, closed at the other: reverses the next day (Street Smarts)
  RSI dips    RSI(2) < 5, RSI(4) < 30 above the 200 average, out on a bounce: right 84-91% (Connors).
              Against buying ANY other day above the 200 average with the same way out
              3-day low (over the 200, under the 5-day average, three lower highs and lows), R3
              (RSI(2) down three days from under 60 to under 10), %b under 0.2 three days (Connors & Alvarez)
  9 count     nine closes in a row under (over) the close 4 days before: turns back (DeMark)
  VIX         5% under its 10-day average: the next 5 days lose; 5% over: they gain (Connors)
  narrow      NR4, NR7, inside day: the next day is bigger (Crabel, Raschke)
  open        how often the day closes past a move from the open once it was made, S&P 1982-88: his table
              (Crabel), then the trade: in at that move, out at the close, on any day and after a
              narrow, inside or hook day
  pivot range a narrow daily pivot range after a day of usual size: a bigger next day (Fisher)
  expiration  the morning of monthly expiration is marked up 85% of the time; the week is strong
  pinning     the close sits near a big strike: 25s, 50s, 100s

SPY where the open matters (SPX's first print understates a gap). Scored by idea_stats.
Run:  python tools/book_rules_daily_test.py      (the .venv; seconds)
"""
import numpy as np
import pandas as pd

import idea_stats as I


def rsi(c, n):
    d = c.diff()
    up, dn = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean(), (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, 1e-12))


def load(sym):
    return I.history(sym, '_1d', weekends=True).drop_duplicates('day').set_index('day')[['open', 'high', 'low', 'close']]


def trades(c, enter, leave):
    """[(entry index, days held, % made)], one at a time, in and out at the close"""
    out, i, n = [], 0, len(c)
    while i < n - 1:
        if enter[i]:
            j = i + 1
            while j < n - 1 and not leave[j]:
                j += 1
            out.append((i, j - i, 100 * (c[j] / c[i] - 1)))
            i = j
        else:
            i += 1
    return out


def main():
    x, spy = load('SPX'), load('SPY')
    trin, vix = load('TRIN').close.reindex(x.index), load('VIX').close.reindex(x.index)
    c, h, lo = x.close, x.high, x.low
    r1 = 100 * (c.shift(-1) / c - 1)
    day = pd.Series(x.index, x.index)
    print(f'{len(x)} days, {x.index[0]} to {x.index[-1]}; up the next day after any day: {(r1 > 0).mean():.0%}')
    B = I.Board(unit='%')

    def rule(name, on, s, r, base):
        on = on & r.notna()
        B.direction(name, pd.DataFrame({'day': day[on], 's': float(s), 'r': r[on]}), base)
        print(f'      right {((r[on] * s) > 0).mean():.0%} of {on.sum()}; any day {((r * s) > 0)[r.notna()].mean():.0%}')

    B.section('the next day')
    rule('TRIN over 2.0: up', trin > 2, 1, r1, r1.mean())
    rule('TRIN under 0.60: down', trin < .6, -1, r1, r1.mean())
    w = (c - lo) / (h - lo)
    rule('close in the top 10% of the range: up', w >= .9, 1, r1, r1.mean())
    rule('close in the bottom 10%: down', w <= .1, -1, r1, r1.mean())
    for name, on, hit in (('top 10%: trades higher the next day', w >= .9, h.shift(-1) > h), ('bottom 10%: trades lower the next day', w <= .1, lo.shift(-1) < lo)):
        print(f'      close in the {name} {hit[on].mean():.0%}; after any day {hit.mean():.0%}')
    so = (spy.open - spy.low) / (spy.high - spy.low)
    sc = (spy.close - spy.low) / (spy.high - spy.low)
    oc = (100 * (spy.close / spy.open - 1)).shift(-1).reindex(x.index)
    so, sc = so.reindex(x.index), sc.reindex(x.index)
    rule('80-20 up day: next open to close down', (so <= .2) & (sc >= .8), -1, oc, oc.mean())
    rule('80-20 down day: next open to close up', (so >= .8) & (sc <= .2), 1, oc, oc.mean())

    B.section('the next 5 days')
    r5 = 100 * (c.shift(-5) / c - 1)
    m = vix.rolling(10).mean()
    # every fifth day only, so no two results share days
    fifth = pd.Series(np.arange(len(x)) % 5 == 0, x.index)
    rule('VIX 5% under its 10-day average: down', (vix < .95 * m) & fifth, -1, r5, r5.mean())
    rule('VIX 5% over its 10-day average: up', (vix > 1.05 * m) & fifth, 1, r5, r5.mean())

    for s_, tag in ((1, 'down: up'), (-1, 'up: down')):
        run = (s_ * (c - c.shift(4)) < 0).astype(int)
        run = run.groupby((run == 0).cumsum()).cumsum()
        rule(f'9 count {tag} over 5 days', run == 9, s_, r5, r5.mean())

    print('\n== buying dips above the 200 average, out on the bounce')
    up = (c > c.rolling(200).mean()).values
    ma5, r2, r4 = c.rolling(5).mean().values, rsi(c, 2).values, rsi(c, 4).values
    every = 100 * (c.values[-1] / c.values[200]) ** (1 / (len(c) - 200)) - 100
    lower = (h < h.shift()) & (lo < lo.shift())
    R2 = pd.Series(r2, x.index)
    pb = (c - c.rolling(5).mean() + c.rolling(5).std(ddof=0)) / (2 * c.rolling(5).std(ddof=0))      # their %b: 5 days, 1 deviation
    for name, enter, leave in (('RSI(2) < 5, out above the 5-day average', up & (r2 < 5), c.values > ma5),
                               ('RSI(4) < 30, out above 55', up & (r4 < 30), r4 > 55),
                               ('RSI(4) < 25, out above 55', up & (r4 < 25), r4 > 55),
                               ('3-day low, out above the 5-day average', up & (c.values < ma5) & (lower & lower.shift(1, fill_value=False) & lower.shift(2, fill_value=False)).values, c.values > ma5),
                               ('R3, out above 70', up & ((R2 < 10) & (R2 < R2.shift()) & (R2.shift() < R2.shift(2)) & (R2.shift(2) < R2.shift(3)) & (R2.shift(3) < 60)).values, r2 > 70),
                               ('%b < 0.2 three days, out above 0.8', up & ((pb < .2).rolling(3).sum() == 3).values, (pb > .8).values)):
        for tag, on in ((name, enter), ('   any other day above the 200, same way out', up & ~enter)):
            t = trades(c.values, on, leave)
            g, d = np.array([a[2] for a in t]), np.array([a[1] for a in t])
            print(f'  {tag:48} right {np.mean(g > 0):.0%} of {len(t):4} | {g.mean():+.2f}% a trade, {d.mean():.1f} days, {g.sum() / d.sum():+.3f}% a day held | worst {g.min():+.1f}%')
            B.days(f'{tag.strip()}: beyond just holding', pd.Series(g - every * d, [x.index[a[0]] for a in t]), len(t)) if tag == name else None
    print(f'  just holding SPX: {every:+.3f}% a day')

    B.section('where the bounce after a selloff happens: SPY, the night, then the open to the close')
    night = (100 * (spy.open.shift(-1) / spy.close - 1)).reindex(x.index)
    r2s, r4s = pd.Series(up & (r2 < 5), x.index), pd.Series(up & (r4 < 30), x.index)
    for name, on in (('TRIN over 2.0', trin > 2), ('close in the bottom 10%', w <= .1), ('RSI(2) < 5 over the 200', r2s), ('RSI(4) < 30 over the 200', r4s),
                     ('down 1%+ and close in the bottom 10%', (w <= .1) & (c / c.shift() < .99))):
        rule(f'{name}, the night: up', on, 1, night, night.mean())
        rule(f'{name}, open to close: up', on, 1, oc, oc.mean())

    B.section('size: the next day\'s range against the last 20 days\', beyond what the last 1, 5 and 20 days say')
    pc = c.shift()
    tr = pd.concat([h, pc], axis=1).max(axis=1) - pd.concat([lo, pc], axis=1).min(axis=1)
    tr = tr.where(tr > 0)                       # a bar with no range is a bad bar
    l = np.log(tr / c)
    X = pd.DataFrame({'a': l, 'b': np.log((tr / c).rolling(5).mean()), 'c': np.log((tr / c).rolling(20).mean()), 'k': 1.0})
    y = l.shift(-1)
    ok = X.notna().all(axis=1) & y.notna()
    beta = np.linalg.lstsq(X[ok].values, y[ok].values, rcond=None)[0]
    beyond = 100 * (np.exp(y - X @ beta) - 1)
    ratio = (tr.shift(-1) / tr.rolling(20).mean())
    ins = (h < h.shift()) & (lo > lo.shift())
    for name, on in (('NR4', tr == tr.rolling(4).min()), ('NR7', tr == tr.rolling(7).min()), ('inside day', ins), ('NR7 and inside', ins & (tr == tr.rolling(7).min()))):
        on = on & ok
        v = beyond[on] - beyond[ok].mean()
        B.days(f'{name}: the next range is bigger', v, int(on.sum()))
        print(f'      next range {ratio[on].mean():.2f}x the 20-day average; after any day {ratio[ok].mean():.2f}x')

    w_ = 2 * ((h + lo + c) / 3 - (h + lo) / 2).abs() / tr
    usual_size = (tr / tr.rolling(20).mean()).between(.8, 1.2)
    on = usual_size & (w_ <= w_[usual_size].quantile(.2)) & ok
    B.days('narrow pivot range after a usual day: bigger', beyond[on] - beyond[ok].mean(), int(on.sum()))
    print(f'      next range {ratio[on].mean():.2f}x the 20-day average; after any usual day {ratio[usual_size & ok].mean():.2f}x')

    B.section('moves from the open: SPY')
    s0 = spy[(spy.high >= spy[['open', 'close']].max(axis=1)) & (spy.low <= spy[['open', 'close']].min(axis=1))]
    book = {(.8, 1): (76, 68, 55), (1.6, 1): (88, 79, 58), (3, 1): (93, 86, 63), (6, 1): (92, 88, 65),
            (.8, -1): (73, 64, 49), (1.6, -1): (84, 72, 49), (3, -1): (91, 76, 49), (6, -1): (98, 89, 55)}
    sh, sl = s0.high.shift(), s0.low.shift()
    ry = (s0.high - s0.low).shift()
    inside = (sh < s0.high.shift(2)) & (sl > s0.low.shift(2))
    nr = lambda k: ry == ry.rolling(k).min()                                           # noqa: E731
    so1, sc1, sc2 = s0.open.shift(), s0.close.shift(), s0.close.shift(2)
    hook = ((so1 > s0.high.shift(2)) & (sc1 < sc2) | (so1 < s0.low.shift(2)) & (sc1 > sc2)) & (ry < ry.shift())
    for (pts, s), (b1, b2, b3) in book.items():
        k = pts / 210                                                                   # the S&P's average then
        level = s0.open * (1 + s * k)
        hit = (s0.high >= level) if s > 0 else (s0.low <= level)
        past = lambda f: 100 * (s * (s0.close - s0.open * (1 + s * k * f)) > 0)[hit].mean()    # noqa: E731
        print(f'  {100 * s * k:+.2f}% from the open, {hit.sum():4} days: closes past the open {past(0):.0f}% (book {b1}), half of it {past(.5):.0f}% ({b2}), all of it {past(1):.0f}% ({b3})')
        if pts <= 1.6:
            r = 100 * (s0.close / level - 1)
            for tag, on in (('any day', hit), ('after an inside day', hit & inside), ('after inside + narrowest of 4', hit & inside & nr(4)), ('after an NR7', hit & nr(7)), ('after a hook day', hit & hook)):
                B.direction(f'in at {100 * s * k:+.2f}%, out at the close, {tag}', pd.DataFrame({'day': s0.index[on], 's': float(s), 'r': r[on].values}))

    B.section('expiration')
    dt = pd.to_datetime(x.index)
    third = pd.Series((dt.weekday == 4) & (dt.day >= 15) & (dt.day <= 21), x.index)
    s = I.history('SPY')
    s = s[(s.m >= 0) & (s.m < 390)]
    g = s.pivot_table(index='day', columns='m', values='close').ffill(axis=1)
    o = s[s.m == 0].set_index('day').open
    for lab, k in (('10:30', 59), ('noon', 149)):
        r = (100 * (g[k] / o - 1)).dropna()
        on = third.reindex(r.index, fill_value=False)
        B.direction(f'expiration Friday, the open to {lab}: up', pd.DataFrame({'day': r.index[on], 's': 1.0, 'r': r[on].values}), r[~on].mean())
        print(f'      up {(r[on] > 0).mean():.0%} of {on.sum()}; other days {(r[~on] > 0).mean():.0%}')
    wk = 100 * (c / c.shift(5) - 1)
    fr = pd.Series(dt.weekday == 4, x.index)
    rule('expiration week: up', third, 1, wk, wk[fr & ~third].mean())
    at = np.flatnonzero(third.values)
    for a, b, s_ in ((-6, -1, 1), (-1, 2, -1), (2, 5, 1)):
        i = np.array([k for k in at if k + a >= 0 and k + b < len(c)])
        r = 100 * (c.values[i + b] / c.values[i + a] - 1)
        B.direction(f'expiration {a:+} to {b:+} days: {"up" if s_ > 0 else "down"}', pd.DataFrame({'day': x.index[i], 's': float(s_), 'r': r}), (b - a) * every)
    B.section('pinning: how far the close is from the nearest, 50 = anywhere, less = nearer')
    for since, tag in (('2022-05-11', 'since daily expirations'), (x.index[0], 'monthly expirations, 20 years')):
        for step in (25, 50, 100):
            z = c[(c.index >= since) & (third if 'monthly' in tag else True)]
            q = (z % step) / step
            B.days(f'{step}s, {tag}', 200 * np.minimum(q, 1 - q) - 50, len(z))
    B.finish()


if __name__ == '__main__':
    main()
