"""
Do the GEX heatmap patterns traders teach (Skylit's Heatseeker docs, read 2026-12-29) say anything
about SPX? Each rule was written down here before any result was seen. Boards: the 0DTE column
(what those docs read on an index) and All (this app's heatmap), one snapshot a minute.

  king       the biggest |GEX| within BAND pts of price        big    |GEX| of BIG of the king or more
  small      every other 5 pt strike: the control, so 'bounce' means more than any strike gives
  touch      price within TOUCH pts of a strike after being ARM pts away; scored from that bar's
             close, bounce = pts back the way it came. From the board known before the bar.

   1 fresh       a big strike's first touch of the day bounces more than its later ones
   2 gatekeeper  a big strike between price and the king turns price back
   3 king        reached before 11:00 pushes price away; after 14:30 holds it (smaller moves), and
                 from 15:00 / 15:30 price is drawn to it by the close
   4 rolling     the floor (biggest strike below) moving up is bullish, the ceiling down bearish
   5 3:30        the last half hour is sharper than the one before, and to the downside (SPY, 2024 on)
   6 whipsaw     two big strikes RANGE pts apart, nothing big between: the edges turn price back
   7 trend       the king FAR pts or more away, little on the other side: price goes to it
   8 rug         positive over negative above price, no positive floor: down. The mirror below: up
   9 air pocket  a run of AIR_PTS or more with |GEX| under 5% (the chart's rule) or 10% of the king:
                 price moves faster in it (against the same half hour of the same day), and carries on
                 once it enters
  10 growing     a big strike that grew GROW times in 15 min without price nearing it pulls price

One day is one observation (idea_stats). Controls: the same tests with each day's prices against
another day's board (--wrong-day n), lined up on the open; whatever passes there passes by luck.

Run:  python tools/gex_pattern_test.py [--wrong-day N] [--big 0.25] [--fresh]      (the .venv)
The boards are read once, in parallel, and kept in %TEMP%\\gex_pattern_boards.pkl until there's a new day; --fresh rereads them.
"""
import glob
import os
import pickle
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import idea_stats as I  # noqa: E402

BAND, BIG = 150.0, 0.40
TOUCH, ARM = 2.0, 8.0
HORIZONS = (15, 30, 60)
RANGE, FAR, LITTLE = (20.0, 80.0), 25.0, 0.40
RUG_NEAR, RUG_GAP, RUG_FLOOR = 15.0, 10.0, 40.0
AIR_PTS, AIRS = 10.0, (0.05, 0.10)
GROW, LOOK = 1.5, 15
COOLDOWN = 30
EARLY, LATE = 90, 300                      # minutes from 9:30: before 11:00, after 14:30
FLOOR_SHARE = 0.25
STALE_SEC = 360                            # a board older than this isn't known
MIN_BOARDS = 100                           # a day with fewer snapshots is left out (every 5 min before 10/08)
CACHE = os.path.join(os.environ.get('TEMP', '.'), 'gex_pattern_boards.pkl')


def _read(job):
    """One day's bars and boards, with the snapshot in force at each bar's open and close (-1: none)."""
    day, bars = job
    import gex_stats
    h = gex_stats.load_heatmap('SPX', day=date.fromisoformat(day), rebuilt=True)
    if len(h['times']) < MIN_BOARDS:
        return day, None
    t, b = np.array(h['times']), np.array(bars)

    def at(when):
        j = np.searchsorted(t, when, side='right') - 1
        return np.where((j >= 0) & (when - t[np.clip(j, 0, None)] <= STALE_SEC), j, -1)
    return day, dict(bars=b, K=np.array(h['strikes'], float), odte=np.array(h['odte'], float), all=np.array(h['all'], float),
                     jo=at(b[:, 0]), jc=at(b[:, 0] + 60))


def load(fresh: bool = False) -> dict:
    import predictions as P
    by = P.sessions(max_age=0)
    days = sorted({re.search(r'\d{4}-\d\d-\d\d', f).group() for f in glob.glob(os.path.join(I.DATA, 'gex_grid*SPX*'))})
    days = [d for d in days if len(by.get(d, [])) >= 300 and d <= I.finished()]
    if not fresh and os.path.exists(CACHE):
        with open(CACHE, 'rb') as f:
            out = pickle.load(f)
        if out and days and max(out) == days[-1]:           # nothing new since
            return out
    with ProcessPoolExecutor(6) as ex:
        out = {d: v for d, v in ex.map(_read, [(d, by[d]) for d in days]) if v}
    with open(CACHE, 'wb') as f:
        pickle.dump(out, f)
    return out


class Day:
    """One day: closes, and the board (strikes x minutes) known at each bar's open and close."""

    def __init__(self, name, d, col, board=None):
        self.name = name
        b = d['bars']
        self.o, self.h, self.l, self.c = b[:, 1], b[:, 2], b[:, 3], b[:, 4]
        self.n = len(b)
        src, shift = (d, 0.0) if board is None else (board, 5 * round((b[0, 1] - board['bars'][0, 1]) / 5))
        five = np.isclose(src['K'] % 5, 0)
        self.K = src['K'][five] + shift
        G = src[col][:, five]
        m = min(self.n, len(src['jo']))
        take = lambda j: np.vstack([np.where((j[:m, None] >= 0), G[np.clip(j[:m], 0, None)], np.nan),
                                    np.full((self.n - m, G.shape[1]), np.nan)])
        self.at_open, self.at_close = take(src['jo']), take(src['jc'])

    def board(self, i, close=True):
        """(strikes, GEX) near price at bar i's close, or at its open; None without a fresh snapshot."""
        g = (self.at_close if close else self.at_open)[i]
        p = self.c[i] if close else self.o[i]
        ok = np.abs(self.K - p) <= BAND
        if not ok.any() or np.isnan(g[ok]).any() or not np.abs(g[ok]).max() > 0:
            return None
        return self.K[ok], g[ok]

    def after(self, i, h):
        return self.c[i + h] - self.c[i] if i + h < self.n else np.nan


# ── events ───────────────────────────────────────────────────────────────────────────────
def touches(D: Day) -> list:
    """Every approach to every 5 pt strike, with what the board said just before."""
    rows, armed, seen = [], {}, {}
    for i in range(1, D.n - 1):
        pc = D.c[i - 1]
        ks = D.K[np.abs(D.K - pc) <= 60]
        b = None
        for k in ks:
            side = armed.get(k, 0)
            if not side and abs(pc - k) >= ARM:
                armed[k] = side = 1 if pc > k else -1
            inside = D.l[i] <= k + TOUCH and D.h[i] >= k - TOUCH
            if not inside:
                continue
            nth = seen.get(k, 0)
            if not side:
                seen.setdefault(k, 1)               # opened on it: not fresh any more
                continue
            armed[k] = 0
            seen[k] = nth + 1
            b = b or D.board(i, close=False)
            if b is None:
                continue
            K, g = b
            top = np.abs(g).max()
            king = K[np.abs(g).argmax()]
            at = np.nonzero(K == k)[0]
            if not len(at):
                continue
            share = abs(g[at[0]]) / top
            r = dict(day=D.name, i=i, k=k, side=side, nth=nth + 1, share=share, big=share >= BIG, king=k == king,
                     beyond=(king - k) * -side)     # pts from this strike on to the king, the way price was going
            strong = K[np.abs(g) >= BIG * top]
            other = strong[(strong - k) * side > 0]  # big strikes back the way price came: the range's far edge
            r['range'] = False
            if share >= BIG and len(other):
                w = np.abs(other - k).min()
                r['range'] = RANGE[0] <= w <= RANGE[1]
            for h in HORIZONS:
                a = D.after(i, h)
                r[f'b{h}'], r[f'a{h}'] = side * a, abs(a)
            rows.append(r)
    return rows


def spaced(D: Day, start=15):
    """Bars to look at for the states below."""
    return range(start, D.n - 1)


def states(D: Day) -> list:
    """Moments a pattern is on the board, one per COOLDOWN minutes, with the way it says to go."""
    rows, last = [], {}

    def add(kind, i, s, **kw):
        if i - last.get(kind, -999) < COOLDOWN:
            return
        last[kind] = i
        rows.append(dict(day=D.name, i=i, kind=kind, s=s, **{f'r{h}': D.after(i, h) for h in HORIZONS}, rc=D.c[-1] - D.c[i], **kw))

    for i in spaced(D):
        b = D.board(i)
        if b is None:
            continue
        K, g = b
        a, p = np.abs(g), D.c[i]
        top, king = a.max(), K[a.argmax()]
        up, dn = K > p, K < p
        if not up.any() or not dn.any():
            continue
        # 6 whipsaw: nearest big strike each side, nothing big between by construction
        big = a >= BIG * top
        hi, lo = K[big & up], K[big & dn]
        if len(hi) and len(lo):
            hi, lo = hi.min(), lo.max()
            if RANGE[0] <= hi - lo <= RANGE[1]:
                x = (p - lo) / (hi - lo)
                if x >= 0.75 or x <= 0.25:
                    add('whipsaw: fade the edge', i, -1 if x >= 0.75 else 1)
        # 7 trend
        s = 1 if king > p else -1
        if abs(king - p) >= FAR and a[dn if s > 0 else up].max() <= LITTLE * top:
            add('trend: toward the king', i, s)
        # 8 rug, reverse rug
        pos, neg = (g > 0) & big, (g < 0) & big
        for s, near in ((-1, up), (1, dn)):
            for k in K[pos & near & (np.abs(K - p) <= RUG_NEAR + RUG_GAP)]:
                stacked = neg & ((K - k) * s > 0) & (np.abs(K - k) <= RUG_GAP) & (np.abs(K - p) <= RUG_NEAR)
                floor = pos & ((K - p) * s > 0) & (np.abs(K - p) <= RUG_FLOOR)
                if stacked.any() and not floor.any():
                    add('rug: away from it', i, s)
        # 4 rolling, 10 growing: against the board LOOK / 30 min ago
        b0 = D.board(i - 30) if i >= 45 else None
        if b0 is not None:
            K0, g0 = b0
            a0, p0 = np.abs(g0), D.c[i - 30]
            for s, side, side0 in ((1, dn, K0 < p0), (-1, up, K0 > p0)):
                if not side0.any():
                    continue
                f, f0 = K[side][a[side].argmax()], K0[side0][a0[side0].argmax()]
                was, now = a0[K0 == f0], a[K == f0]
                if ((f - f0) * s > 0 and len(now) and now[0] < was[0] and a[side].max() >= FLOOR_SHARE * top):
                    add('rolling: floor up / ceiling down', i, s, came=(p - p0) * s)
        b1 = D.board(i - LOOK) if i >= 30 else None
        if b1 is not None:
            K1, g1 = b1
            p1 = D.c[i - LOOK]
            for k in K[big & (np.abs(K - p) >= 5) & (np.abs(K - p) <= 40)]:
                was = np.abs(g1[K1 == k])
                if len(was) and a[K == k][0] >= GROW * was[0] and abs(k - p) >= abs(k - p1):
                    add('growing: toward the strike', i, 1 if k > p else -1)
    return rows


def king_pull(D: Day) -> list:
    """3: the king 5 to 40 pts away at 15:00 and 15:30, and the way price went into the close."""
    rows = []
    for m, tag in ((329, '15:00'), (359, '15:30')):
        b = D.board(m) if m < D.n else None
        if b is None or D.n < 385:
            continue
        K, g = b
        d = K[np.abs(g).argmax()] - D.c[m]
        if 5 <= abs(d) <= 40:
            rows.append(dict(day=D.name, tag=tag, s=np.sign(d), r=D.c[-1] - D.c[m]))
    return rows


def pockets(D: Day, share: float) -> tuple:
    """9: (each minute: in a pocket?, the next 5 min's move), (each entry: pts on through the pocket)."""
    mins, entries, was = [], [], None
    for i in range(1, D.n - 1):
        b = D.board(i)
        if b is None:
            was = None
            continue
        K, g = b
        low = np.abs(g) < share * np.abs(g).max()
        p, inside, runs, run = D.c[i], False, [], []
        for k, z in zip(K, low):
            if z:
                run.append(k)
                continue
            if run:
                runs.append((run[0], run[-1]))
            run = []
        if run:
            runs.append((run[0], run[-1]))
        runs = [r for r in runs if r[1] - r[0] >= AIR_PTS]
        inside = any(lo <= p <= hi for lo, hi in runs)
        mins.append((D.name, i // 30, inside, abs(D.after(i, 5))))
        if inside and was is False:
            entries.append(dict(day=D.name, i=i, s=np.sign(D.c[i] - D.c[i - 1]), r15=D.after(i, 15), r30=D.after(i, 30)))
        was = inside
    return mins, entries


# ── scoring ──────────────────────────────────────────────────────────────────────────────
def versus(B, name, x, y, col, days):
    """Per call mean of x less that of y, one value a day."""
    x, y = x[['day', col]].dropna(), y[['day', col]].dropna()
    if len(x) < 30 or len(y) < 30 or x['day'].nunique() < I.MIN_DAYS:
        print(f'  {name:52s} too few ({len(x)} vs {len(y)})')
        return
    B.days(name, I.weighted(x[col], x['day'], days) - I.weighted(y[col], y['day'], days), len(x))


def score(B, col, data):
    days = sorted(data['days'])
    t, s = data['touch'], data['state']
    small = t[~t['big']]
    big = t[t['big']]
    B.section(f'{col}: touches, pts of bounce over the control')
    for h in (15, 30, 60):
        versus(B, f'{col} any big strike vs small, {h} min', big, small, f'b{h}', days)
    f1, f2 = big[big['nth'] == 1], big[big['nth'] >= 2]
    s1, s2 = small[small['nth'] == 1], small[small['nth'] >= 2]
    versus(B, f'{col} 1 fresh: first touch vs small first, 30 min', f1, s1, 'b30', days)
    versus(B, f'{col} 1 fresh: later touch vs small later, 30 min', f2, s2, 'b30', days)
    for h in (15, 30, 60):
        versus(B, f'{col} 1 fresh: first vs later touch, {h} min', f1, f2, f'b{h}', days)
    gate = big[~big['king'] & (big['beyond'] >= 10)]
    free = small[small['beyond'] >= 10]
    for h in (15, 30, 60):
        versus(B, f'{col} 2 gatekeeper vs small on the way, {h} min', gate, free, f'b{h}', days)
    K = t[t['king']]
    versus(B, f'{col} 3 king before 11:00 bounce, 30 min', K[K['i'] < EARLY], small[small['i'] < EARLY], 'b30', days)
    versus(B, f'{col} 3 king after 14:30 bounce, 30 min', K[K['i'] >= LATE], small[small['i'] >= LATE], 'b30', days)
    versus(B, f'{col} 3 king after 14:30 size of move, 30 min', K[K['i'] >= LATE], small[small['i'] >= LATE], 'a30', days)
    for h in (15, 30, 60):
        versus(B, f'{col} 6 whipsaw edge vs small, {h} min', big[big['range']], small, f'b{h}', days)
    B.section(f'{col}: the way the pattern says')
    for tag in ('15:00', '15:30'):
        k = data['king']
        k = k[k['tag'] == tag] if len(k) else k
        if len(k):
            B.direction(f'{col} 3 king pull {tag} to the close', k)
    for kind, num in (('rolling: floor up / ceiling down', 4), ('whipsaw: fade the edge', 6), ('trend: toward the king', 7),
                      ('rug: away from it', 8), ('growing: toward the strike', 10)):
        x = s[s['kind'] == kind] if len(s) else s
        for h in ('30', '60', 'c'):
            if len(x) and B.direction(f'{col} {num} {kind}, {"to the close" if h == "c" else h + " min"}', x.assign(r=x[f'r{h}'])) is None:
                print(f'  {col} {num} {kind}, {h}: too few ({x["day"].nunique()} days, {len(x)} calls)')
    B.section(f'{col}: air pockets')
    for share in AIRS:
        m, e = data[f'air{share}']
        m = pd.DataFrame(m, columns=['day', 'half', 'in', 'move']).dropna()
        g = m.groupby(['day', 'half', 'in'])['move'].agg(['mean', 'size']).unstack('in')
        g = g[(g['size'].min(axis=1) >= 5) & g['size'].notna().all(axis=1)]
        ratio = 100 * np.log(g['mean'][True] / g['mean'][False]).replace([np.inf, -np.inf], np.nan).dropna()
        print(f'  {col} {share:.0%}: price was in a pocket {100 * m["in"].mean():.1f}% of minutes, on {m[m["in"]]["day"].nunique()} days')
        B.days(f'{col} 9 air pocket {share:.0%}: speed, % over outside it', ratio.groupby('day').mean(), len(ratio), float((ratio > 0).mean()))
        for h in (15, 30):
            if e:
                x = pd.DataFrame(e)
                B.direction(f'{col} 9 air pocket {share:.0%}: carries on, {h} min', x.assign(r=x[f'r{h}']))


def last_half_hour(B):
    """5: SPY 1-min since 2024, no GEX needed. In SPX points."""
    s = I.sessions('SPY')
    k = I.sessions('SPX').level / s.level
    c = s.c * k
    rng = lambda a, b: k * (np.nanmax(s.h[:, a:b], axis=1) - np.nanmin(s.l[:, a:b], axis=1))
    idx = pd.Index(s.days)
    a, b0, b1 = rng(360, 390), rng(330, 360), rng(300, 330)
    B.section('5 the last half hour (SPY, in SPX points)')
    B.days('5 range 15:30-16:00 less 15:00-15:30', pd.Series(a - b0, idx), len(idx), float(np.nanmean(a > b0)))
    B.days('5 range 15:00-15:30 less 14:30-15:00', pd.Series(b0 - b1, idx), len(idx), float(np.nanmean(b0 > b1)))
    move = pd.Series(c[:, 389] - c[:, 359], idx)
    B.days('5 the 15:30 move is down', -move, len(idx), float((move < 0).mean()))
    sharp = move[np.abs(move) >= np.nanquantile(np.abs(move), 0.8)]
    B.days('5 the sharpest fifth are down', -sharp, len(sharp), float((sharp < 0).mean()))
    day = pd.Series(np.sign(c[:, 359] - c[:, 0]), idx)
    B.days('5 runs on with the day so far', day * move, len(idx), float((day * move > 0).mean()))
    print(f'  median range: 14:30 {np.nanmedian(b1):.1f}, 15:00 {np.nanmedian(b0):.1f}, 15:30 {np.nanmedian(a):.1f} pts')


def main():
    global BIG
    arg = lambda name, default: type(default)(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default
    BIG = arg('--big', BIG)
    raw = load('--fresh' in sys.argv)
    raw = {d: v for d, v in raw.items() if (v['jo'] >= 0).mean() >= 0.5}
    names = sorted(raw)
    off = arg('--wrong-day', 0)
    B = I.Board(quiet=bool(off))
    if not off:
        print(f'{len(names)} days {names[0]} .. {names[-1]}')
    for col in ('odte', 'all'):
        D = [Day(d, raw[d], col, raw[names[(n + off) % len(names)]] if off else None) for n, d in enumerate(names)]
        data = {'days': names, 'touch': pd.DataFrame([r for x in D for r in touches(x)]), 'state': pd.DataFrame([r for x in D for r in states(x)]),
                'king': pd.DataFrame([r for x in D for r in king_pull(x)])}
        for share in AIRS:
            got = [pockets(x, share) for x in D]
            data[f'air{share}'] = ([m for g in got for m in g[0]], [e for g in got for e in g[1]])
        score(B, col, data)
        if not off:
            t, s = data['touch'], data['state']
            print(f'\n  {col}: {len(t)} touches, {int(t["big"].sum())} at big strikes; ' + ', '.join(f'{k} {v}' for k, v in s['kind'].value_counts().items()))
    if off:
        print(f'WRONG DAY {off}: {B.passes()} of {len(B.rows)} pass: ' + ' | '.join(f'{r["name"]} {r["mean"]:+.1f}' for r in B.rows if r['pass']))
        return
    last_half_hour(B)
    B.finish('gex_pattern_rows.csv')


if __name__ == '__main__':
    main()
