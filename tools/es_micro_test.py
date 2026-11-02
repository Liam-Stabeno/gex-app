"""
Does the ES order book or tape say where ES goes next? The closest look at who's pushing right
now, on the days the recorders have run.

  the book     bid vs ask size, every second (es_ticks) and by minute (es_book)
  the tape     buy vs sell volume by the tick rule (volume_split), and when it disagrees with
               price: price up on selling, or down on buying
  big trades   a minute with large trades, with that minute's move
  size         how busy the market is (quotes, trades, spread) vs its usual for the clock:
               does the next 15 min run bigger than the last 15 would say?

Each signal uses data up to the end of its bar or second. ES is scored from there, each clock
minute's drift out, one day one observation. A tick is a quarter point, so anything under 0.25
pts is smaller than crossing the spread once.

Run:  python tools/es_micro_test.py      (the .venv)
"""
import os
import sys
import warnings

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

LOOKS = ((1, 1), (1, 5), (5, 5), (5, 15), (15, 15), (30, 30))   # minutes of signal, minutes ahead
SECONDS = (5, 15, 60)            # ahead, tick by tick
SAMPLE_SEC = 5                   # one book reading this often
LOPSIDED = 0.5                   # |bid - ask| / (bid + ask)
FIRST_MIN, LAST_MIN = 15, 385    # the ticks' window: clear of the open and the close
BUSY_LOOK = 15
TRAIL_DAYS = 10


def day_grid(days, name, cols) -> dict:
    """{col: days x minutes} of a per-minute day file with a `time` column, NaN where absent."""
    out = {c: np.full((len(days), I.SESSION_MIN), np.nan) for c in cols}
    for i, d in enumerate(days):
        path = gex_stats.day_file(f'{name}_{d}.csv')
        if not path:
            continue
        x = pd.read_csv(path)
        j = (x['time'] - P._open_ts(d)) // 60
        x = x[(j >= 0) & (j < I.SESSION_MIN)]
        k = ((x['time'] - P._open_ts(d)) // 60).astype(int).values
        for c in cols:
            out[c][i, k] = pd.to_numeric(x[c], errors='coerce').values
    return out


def summed(v: np.ndarray, k: int) -> np.ndarray:
    return pd.DataFrame(v).T.rolling(k, min_periods=k).sum().T.values


def averaged(v: np.ndarray, k: int) -> np.ndarray:
    return pd.DataFrame(v).T.rolling(k, min_periods=k).mean().T.values


def from_day_so_far(v: np.ndarray) -> np.ndarray:
    """v less its average so far today: a book that leans one way all day says nothing new."""
    seen = pd.DataFrame(v).T.expanding(min_periods=5).mean().shift().T.values
    return v - seen


def disagree(move: np.ndarray, delta: np.ndarray) -> np.ndarray:
    """The tape's side where it disagrees with price, else no call."""
    return np.where(np.sign(move) * np.sign(delta) < 0, np.sign(delta), 0.0)


def book_seconds(day: str) -> pd.DataFrame | None:
    """Every SAMPLE_SEC s: how lopsided the best bid and ask are, and the mid each horizon later."""
    path = gex_stats.day_file(f'es_ticks_{day}.csv')
    if not path:
        return None
    x = pd.read_csv(path, usecols=['ts_ms', 'bid', 'ask', 'bid_size', 'ask_size'])
    t0 = P._open_ts(day) * 1000
    x = x[(x['ts_ms'] >= t0 + FIRST_MIN * 60000) & (x['ts_ms'] < t0 + LAST_MIN * 60000) & (x['bid'] > 0) & (x['ask'] > x['bid'])]
    x = x[(x['bid_size'] + x['ask_size']) > 0].sort_values('ts_ms')
    if len(x) < 1000:
        return None
    x = x.assign(mid=(x['bid'] + x['ask']) / 2, lean=(x['bid_size'] - x['ask_size']) / (x['bid_size'] + x['ask_size']))
    s = x.groupby(x['ts_ms'] // (SAMPLE_SEC * 1000)).last().reset_index(drop=True)
    for h in SECONDS:
        later = pd.merge_asof(s[['ts_ms']].assign(ts_ms=s['ts_ms'] + h * 1000), x[['ts_ms', 'mid']], on='ts_ms', direction='backward', tolerance=3000)
        s[f'r{h}'] = later['mid'].values - s['mid'].values
    return s.assign(day=day)


def score_ticks(b, days):
    x = [v for v in (book_seconds(d) for d in days) if v is not None]
    if not x:
        return
    x = pd.concat(x, ignore_index=True)
    b.section(f'best bid vs ask size, one reading every {SAMPLE_SEC} s: with the bigger side')
    for h in SECONDS:
        r = x[f'r{h}'] - x[f'r{h}'].mean()
        b.direction(f'any lean, next {h} s', x.assign(s=np.sign(x['lean']), r=r))
        b.direction(f'lopsided {LOPSIDED}+, next {h} s', x.assign(s=np.sign(x['lean']) * (x['lean'].abs() >= LOPSIDED), r=r))


def score_size(b, p, book):
    hi = pd.DataFrame(p.h).T.rolling(BUSY_LOOK, min_periods=BUSY_LOOK).max().T.values
    lo = pd.DataFrame(p.l).T.rolling(BUSY_LOOK, min_periods=BUSY_LOOK).min().T.values
    last = hi - lo
    n = last.shape[1]
    nxt = np.full(last.shape, np.nan)
    nxt[:, :n - BUSY_LOOK] = last[:, BUSY_LOOK:]
    usual = lambda a: pd.DataFrame(a).rolling(TRAIL_DAYS, min_periods=TRAIL_DAYS // 2).median().shift().values
    y, x0 = np.log(nxt / usual(nxt)), np.log(last / usual(last))
    e = T.beyond(y.ravel(), x0.ravel()).reshape(y.shape)
    b.section('SIZE: the next 15 min range beyond what the last 15 min says, % (s = bigger)')
    for name, v in (('quotes', book['quotes']), ('trades', book['trades']), ('spread', book['spread_avg']), ('volume', book['volume'])):
        recent = averaged(v, BUSY_LOOK)
        s = np.sign(recent - usual(recent))
        s[:, np.arange(n) % 5 != 0] = 0.0
        i, j = np.nonzero(np.nan_to_num(s) * np.isfinite(e))
        v = pd.Series(s[i, j] * e[i, j])
        b.days(f'{name} above its usual for the clock', I.weighted(v, pd.Series(np.array(p.days)[i])), len(v))


def main():
    p = I.sessions('ES')
    split = [i for i, d in enumerate(p.days) if gex_stats.day_file(f'volume_split_ES_{d}.csv')]
    days = [p.days[i] for i in split]
    for k in ('o', 'h', 'l', 'c', 'raw', 'v'):
        setattr(p, k, getattr(p, k)[split])
    p.days = days
    book = day_grid(days, 'es_book', ('imbalance_avg', 'large_volume', 'quotes', 'trades', 'spread_avg', 'volume'))
    tape = day_grid(days, 'volume_split_ES', ('buy', 'sell'))
    print(f'{len(days)} days {days[0]} .. {days[-1]}: tape on {int(np.isfinite(tape["buy"]).any(axis=1).sum())}, book on {int(np.isfinite(book["quotes"]).any(axis=1).sum())}; '
          f'usual move 1 min +-{np.nanstd(T.ahead(p.c, 1)):.2f}, 5 min +-{np.nanstd(T.ahead(p.c, 5)):.2f}, 15 min +-{np.nanstd(T.ahead(p.c, 15)):.2f}')
    b = I.Board()
    score_ticks(b, days)
    lean = from_day_so_far(book['imbalance_avg'])
    delta = tape['buy'] - tape['sell']
    b.section('minute by minute: signal over the last k min -> ES over the next h')
    for k, h in LOOKS:
        r = T.ahead(p.c, h)
        move = np.full(p.c.shape, np.nan)
        move[:, k:] = p.c[:, k:] - p.c[:, :-k]
        b.direction(f'book leans bid, {k} -> {h} min', T.rows(p, np.sign(averaged(lean, k)), r))
        b.direction(f'more bought than sold, {k} -> {h} min', T.rows(p, np.sign(summed(delta, k)), r))
        b.direction(f'tape disagrees with price, with the tape, {k} -> {h} min', T.rows(p, disagree(move, summed(delta, k)), r))
    big = book['large_volume'] > 0
    step = np.diff(p.c, axis=1, prepend=np.nan)
    for h in (5, 15, 30):
        b.direction(f'large trades in the minute, with its move, next {h}', T.rows(p, np.sign(step) * big, T.ahead(p.c, h)))
    score_size(b, p, book)
    b.finish('es_micro_rows.csv')


if __name__ == '__main__':
    main()
