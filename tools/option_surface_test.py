"""
Do 0DTE option prices say where ES goes before ES does? People buying protection or chasing calls
reprice options, so vol, skew and the forward the options imply might move first. From the
per-minute option bars, the only place all of this exists, on the days recorded so far.

  vol        ATM IV rising faster than ES's own move says (the beta comes from days before)
  skew       25 delta puts vs calls, rising the same way
  forward    the forward from put-call parity vs ES: do the options reprice first?
  premium    call premium vs put premium traded, against today's norm so far
  center     where the last k min's volume sat, above or below price
  vanna      the dealers' hedge from vol moving, sized by open interest, long calls and short
             puts as GEX assumes: delta shifts by vanna * the vol change, the hedge is opposite
  size       the straddle dear for the clock: does the next 30 min beat what the last 30 says?
  implied    how far price really went from the strike vs what the straddle cost then

Few days, so only something large can show. Each signal uses bars up to its own. ES is scored
from there, each clock minute's drift out, one day one observation.

Run:  python tools/option_surface_test.py      (the .venv)
"""
import math
import sys
import warnings

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import cross_asset_test as C  # noqa: E402
import es_micro_test as M  # noqa: E402
import gex_stats  # noqa: E402
import idea_stats as I  # noqa: E402
import intraday_pattern_test as T  # noqa: E402
import predictions as P  # noqa: E402

warnings.filterwarnings('ignore', category=RuntimeWarning)

COLS = ('time', 'symbol', 'expiry', 'strike', 'side', 'mid_close', 'bid', 'ask', 'volume', 'iv', 'delta', 'oi', 'spot')
NAMES = ('atm', 'skew', 'straddle', 'strike', 'forward', 'spot', 'call', 'put', 'volume', 'strike_volume', 'vanna')
NEAR, WING = (0.4, 0.6), (0.2, 0.3)
IV_OK = (0.03, 3.0)
BETA_DAYS = 5
LOOKS = ((5, 5), (15, 15), (30, 30))
LEADS = (1, 5)
CENTER_LOOK = 30
YEAR_MIN = 525600.0
CHECKS = (1000, 1200, 1400)
TRAIL_DAYS = 5


def vanna(s: np.ndarray, k: np.ndarray, t: float, v: np.ndarray) -> np.ndarray:
    """bs._bs_vanna for arrays, no rates: nothing they change matters over hours."""
    root = v * math.sqrt(t)
    d1 = (np.log(s / k) + v * v * t / 2) / root
    return -np.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi) * (d1 - root) / v


def minute(g: pd.DataFrame, j: int) -> dict:
    """One minute's chain, one expiry: what it said by the end of that minute."""
    s = float(g['spot'].iloc[-1])
    a = g['delta'].abs()
    calls, puts = g[g['side'] == 'call'], g[g['side'] == 'put']
    wing_c, wing_p = calls[calls['delta'].abs().between(*WING)], puts[puts['delta'].abs().between(*WING)]
    both = calls.set_index('strike')['mid_close'].to_frame('c').join(puts.set_index('strike')['mid_close'].to_frame('p'), how='inner')
    out = {'spot': s, 'atm': g.loc[a.between(*NEAR), 'iv'].mean(), 'skew': wing_p['iv'].mean() - wing_c['iv'].mean()}
    if len(both):
        k = both.index[np.argmin(np.abs(both.index.values - s))]
        c, p = both.loc[k, 'c'], both.loc[k, 'p']
        out.update(strike=k, straddle=c + p, forward=k + c - p)
    dollars = g['dv'] * g['mid_close'] * 100
    out.update(call=dollars[g['side'] == 'call'].sum(), put=dollars[g['side'] == 'put'].sum(),
               volume=g['dv'].sum(), strike_volume=(g['dv'] * g['strike']).sum())
    t = (I.SESSION_MIN - j) / YEAR_MIN
    sign = np.where(g['side'] == 'call', 1.0, -1.0)
    out['vanna'] = float((sign * g['oi'].values * 100 * vanna(s, g['strike'].values, t, g['iv'].values)).sum())
    return out


def day_features(day: str) -> dict | None:
    path = gex_stats.day_file(f'option_bars_SPX_{day}.csv')
    if not path:
        return None
    b = pd.read_csv(path, usecols=COLS, dtype={'symbol': str, 'expiry': str})
    b = b[(b['expiry'] == day) & b['iv'].between(*IV_OK) & (b['bid'] > 0) & (b['ask'] >= b['bid'])].copy()
    if b.empty:
        return None
    b['j'] = (b['time'] - P._open_ts(day)) // 60
    b = b[(b['j'] >= 0) & (b['j'] < I.SESSION_MIN - 5)].sort_values(['symbol', 'j'])
    b['dv'] = b.groupby('symbol')['volume'].diff().clip(lower=0).fillna(0.0)
    out = {n: np.full(I.SESSION_MIN, np.nan) for n in NAMES}
    for j, g in b.groupby('j'):
        for n, v in minute(g, int(j)).items():
            out[n][int(j)] = v
    return out


def stack(days: list) -> dict:
    rows = [day_features(d) for d in days]
    return {n: np.array([r[n] if r else np.full(I.SESSION_MIN, np.nan) for r in rows]) for n in NAMES}


def beyond(x: np.ndarray, es: np.ndarray, k: int) -> np.ndarray:
    return C.moved(x, k) - C.beta_by_day(x, es, BETA_DAYS)[:, None] * C.moved(es, k)


def signals(f: dict, p, k: int) -> dict:
    """{name: signal} from the last k minutes, each +1 where it says ES rises."""
    call_less_put = f['call'] - f['put']
    norm = pd.DataFrame(call_less_put).T.expanding(min_periods=15).mean().shift().T.values
    center = M.summed(f['strike_volume'], k) / M.summed(f['volume'], k)
    return {'vol rising beyond ES: sell': -np.sign(beyond(f['atm'], p.c, k)),
            'skew rising beyond ES: sell': -np.sign(beyond(f['skew'], p.c, k)),
            'more call premium than the norm: buy': np.sign(M.summed(call_less_put - norm, k)),
            'volume sat above price: buy': np.sign(center - f['spot']),
            'dealers hedge by buying (vanna)': np.sign(-f['vanna'] * C.moved(f['atm'], k))}


def score(b, f: dict, p, wrong: bool = False):
    roll = (lambda s: np.roll(s, 1, axis=0)) if wrong else (lambda s: s)
    for k, h in LOOKS:
        r = T.ahead(p.c, h)
        b.section(f'the last {k} min -> ES over the next {h}')
        for name, s in signals(f, p, k).items():
            b.direction(f'{name}, {k} -> {h} min', T.rows(p, roll(s), r))
    b.section('the forward the options imply, beyond ES')
    gap = f['forward'] - p.raw
    for k in LEADS:
        b.direction(f'options forward rose vs ES, {k} -> {k} min', T.rows(p, roll(np.sign(C.moved(gap, k))), T.ahead(p.c, k)))


def score_size(b, f: dict, p):
    b.section('SIZE: the next 30 min range beyond what the last 30 says, % (s = bigger)')
    look = 30
    hi, lo = pd.DataFrame(p.h).T.rolling(look).max().T.values, pd.DataFrame(p.l).T.rolling(look).min().T.values
    last = hi - lo
    nxt = np.full(last.shape, np.nan)
    nxt[:, :-look] = last[:, look:]
    usual = lambda a: pd.DataFrame(a).rolling(TRAIL_DAYS, min_periods=3).median().shift().values
    e = T.beyond(np.log(nxt / usual(nxt)).ravel(), np.log(last / usual(last)).ravel()).reshape(last.shape)
    s = np.sign(f['straddle'] - usual(f['straddle']))
    s[:, np.arange(s.shape[1]) % 15 != 0] = 0.0
    i, j = np.nonzero(np.nan_to_num(s) * np.isfinite(e))
    v = pd.Series(s[i, j] * e[i, j])
    b.days('straddle dear for the clock', I.weighted(v, pd.Series(np.array(p.days)[i])), len(v))


def score_implied(b, f: dict, p):
    b.section("IMPLIED: distance from the strike at the close, less the straddle's price then, pts")
    close = pd.DataFrame(f['spot']).ffill(axis=1).iloc[:, -1].values
    for hhmm in CHECKS:
        j = T.hm(hhmm)
        v = np.abs(close - f['strike'][:, j]) - f['straddle'][:, j]
        ok = np.isfinite(v)
        b.days(f'bought at {hhmm // 100}:{hhmm % 100:02d} (minus: the straddle cost more)', pd.Series(v[ok], index=np.array(p.days)[ok]), int(ok.sum()))


def main():
    p = I.sessions('ES')
    keep = [i for i, d in enumerate(p.days) if gex_stats.day_file(f'option_bars_SPX_{d}.csv')]
    for k in ('o', 'h', 'l', 'c', 'raw', 'v'):
        setattr(p, k, getattr(p, k)[keep])
    p.days = [p.days[i] for i in keep]
    f = stack(p.days)
    print(f'{len(p.days)} days {p.days[0]} .. {p.days[-1]}; at 12:00 the straddle averaged {np.nanmean(f["straddle"][:, T.hm(1200)]):.1f} pts, ATM IV {100 * np.nanmean(f["atm"][:, T.hm(1200)]):.1f}%')
    b = I.Board()
    score(b, f, p)
    score_size(b, f, p)
    score_implied(b, f, p)
    q = I.Board(quiet=True)
    score(q, f, p, wrong=True)
    print(f'\nsignals on the wrong day: {q.passes()} of {len(q.rows)} pass')
    b.finish('option_surface_rows.csv')


if __name__ == '__main__':
    main()
