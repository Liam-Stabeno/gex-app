"""
strike_flow.py — Today's 0DTE flow by strike, for the /flow page: contracts bought and sold
at each strike, with the minute-by-minute price, ATM IV and calls / puts sold %.

Read from the recorder's own day files, so a past day replays the same way it ran live:

  option_ticks_SPX_<date>.csv   every streamed quote. A trade is a rise in a contract's day
                                volume between two of its ticks, classed against the tick
                                before it exactly as delta_flow.classify does: at or through
                                the ask bought, at or through the bid sold, inside by the side
                                of the mid, at the mid by the tick test; prints more than a
                                spread outside the quote (multi-leg legs) are skipped.
  option_bars_SPX_<date>.csv    a row a minute per contract: IV (the live loop's per-strike
                                vol), OI, gamma, mid, spot.

The live day's files grow every second (market_recorder.flush_loop); each call reads only
the rows added since the last one. A finished day (.csv.gz) is read once and kept.

Bought / sold is the customer's side. Each day's open interest is yesterday's: today's
trades are not in it (see tools/signed_gex_test.py for why GEX stays on open interest).
"""

import gzip
import io
import os
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from delta_flow import EPS

ET = ZoneInfo('America/New_York')

_SRC_DIR  = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.path.join(os.path.dirname(_SRC_DIR), 'data')

SESSION    = (dtime(9, 30), dtime(16, 0))
RECENT_MIN = 5          # the "last N minutes" boxes
CHUNK      = 400_000    # rows per read of a big file
KEEP_DAYS  = 3          # finished days kept in memory
TICK_COLS  = ['ts_ms', 'symbol', 'bid', 'ask', 'last', 'volume']
BAR_COLS   = ['time', 'expiry', 'strike', 'side', 'mid_close', 'volume', 'iv', 'gamma', 'oi', 'spot']


# ── trades from ticks ────────────────────────────────────────────────────────────

def classify_frame(bid, ask, prev_last, last) -> np.ndarray:
    """delta_flow.classify over arrays (the quote standing before each trade): +1 bought,
    -1 sold, 0 unknown, NaN skipped (no usable quote, or a print more than a spread outside
    it)."""
    bid, ask, prev_last, last = (np.asarray(x, dtype=float) for x in (bid, ask, prev_last, last))
    with np.errstate(invalid='ignore'):
        spread = ask - bid
        valid = (last > 0) & (ask > 0) & (bid >= 0) & (bid <= ask)
        valid &= ~((last > ask + spread + EPS) | (last < bid - spread - EPS))
        mid = (bid + ask) / 2
        tick = np.where(np.isnan(prev_last) | (last == prev_last), 0.0, np.sign(last - prev_last))
        out = np.select([last >= ask, last <= bid, np.abs(last - mid) > EPS], [1.0, -1.0, np.sign(last - mid)], tick)
    return np.where(valid, out, np.nan)


def trades(ticks: pd.DataFrame, prev: pd.DataFrame | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The trades in `ticks` (rows in time order, any contracts), each against the tick
    before it of the same contract: the last row of `prev` when the contract's first tick
    here continues an earlier read. Returns (trades: symbol, ts_ms, contracts, sign;
    the new last row per contract, for the next call)."""
    cols = TICK_COLS
    t = ticks[cols]
    n_prev = 0
    if prev is not None and len(prev):
        p = prev[prev['symbol'].isin(t['symbol'].unique())][cols]
        n_prev = len(p)
        t = pd.concat([p, t], ignore_index=True)
    else:
        t = t.reset_index(drop=True)
    order = np.argsort(t['symbol'].to_numpy(), kind='stable')   # each contract's rows, in time order
    t = t.iloc[order]
    g = t.groupby('symbol', sort=False)
    pb, pa, pl, pv = (g[c].shift() for c in ('bid', 'ask', 'last', 'volume'))
    is_trade = (t['volume'] > pv).to_numpy() & (t.index.to_numpy() >= n_prev)
    sign = classify_frame(pb, pa, pl, t['last'])
    out = pd.DataFrame({'symbol': t['symbol'].to_numpy(), 'ts_ms': t['ts_ms'].to_numpy(),
                        'contracts': (t['volume'] - pv).to_numpy(), 'sign': sign})[is_trade]
    last_rows = t.groupby('symbol', sort=False).tail(1)
    if prev is not None and len(prev):
        last_rows = pd.concat([prev[~prev['symbol'].isin(last_rows['symbol'])], last_rows], ignore_index=True)
    return out.sort_values('ts_ms', kind='stable').reset_index(drop=True), last_rows.reset_index(drop=True)


# ── reading a day file a piece at a time ────────────────────────────────────────

class _Upto(io.RawIOBase):
    """A file read no further than `n` bytes from where it stands: a growing file's
    complete lines only."""

    def __init__(self, f, n: int):
        self.f, self.n = f, n

    def readable(self):
        return True

    def readinto(self, b):
        if self.n <= 0:
            return 0
        k = self.f.readinto(memoryview(b)[:min(len(b), self.n)])
        self.n -= k or 0
        return k


class _Tail:
    """A day CSV read from where the last call stopped (the live file grows every second),
    complete lines only, streamed in chunks; a finished day's .csv.gz is read whole, once."""

    def __init__(self, path: str, cols: list):
        self.path, self.cols = path, cols
        self.offset = 0
        self.names = None
        self.done = False

    def _end(self) -> int:
        """Byte offset just past the file's last complete line."""
        size = os.path.getsize(self.path)
        with open(self.path, 'rb') as f:
            pos = size
            while pos > self.offset:
                start = max(self.offset, pos - 65536)
                f.seek(start)
                i = f.read(pos - start).rfind(b'\n')
                if i >= 0:
                    return start + i + 1
                pos = start
        return self.offset

    def chunks(self):
        if self.done:
            return
        if os.path.exists(self.path):
            end = self._end()
            if end <= self.offset:
                return
            start, self.offset = self.offset, end
            with open(self.path, 'rb') as f:
                f.seek(start)
                src = io.BufferedReader(_Upto(f, end - start))
                if start == 0:
                    reader = pd.read_csv(src, usecols=self.cols, chunksize=CHUNK)
                    self.names = list(pd.read_csv(self.path, nrows=0).columns)
                else:
                    reader = pd.read_csv(src, names=self.names, header=None, usecols=self.cols, chunksize=CHUNK)
                yield from reader
        elif os.path.exists(self.path + '.gz') and self.offset == 0:
            self.done = True
            with gzip.open(self.path + '.gz', 'rb') as f:
                yield from pd.read_csv(f, usecols=self.cols, chunksize=CHUNK)


def _parse_symbol(sym: pd.Series) -> pd.DataFrame:
    """'SPXW  261209C07125000' -> yymmdd, side ('call'/'put'), strike."""
    return pd.DataFrame({'ymd': sym.str.slice(6, 12),
                         'side': np.where(sym.str.slice(12, 13) == 'C', 'call', 'put'),
                         'strike': sym.str.slice(13, 21).astype(float) / 1000.0})


# ── one day's state ──────────────────────────────────────────────────────────────

class _Day:
    def __init__(self, day: date, data_dir: str):
        self.day = day
        self.data_dir = data_dir
        self.ymd = day.strftime('%y%m%d')
        self.ticks = _Tail(os.path.join(data_dir, f'option_ticks_SPX_{day.isoformat()}.csv'), TICK_COLS)
        self.bars = _Tail(os.path.join(data_dir, f'option_bars_SPX_{day.isoformat()}.csv'), BAR_COLS)
        self.prev = None                 # last tick per 0DTE contract
        self.per = {}                    # symbol -> [bought, sold, unknown] contracts, the day so far
        self.by_minute = {}              # minute (epoch s) -> {symbol: [bought, sold, unknown]}
        self.vol = {}                    # symbol -> day volume at its latest tick
        self.last_ts = None              # newest tick, epoch s
        self.latest = {}                 # (strike, side) -> latest bar row (dict)
        self.bar_parts = []              # the 0DTE bars read so far, for a past minute's view
        self.bar_frame = None            # bar_parts joined (made when a past minute is asked for)
        self.series = {}                 # minute -> (spot, atm_iv, straddle)
        self.gamma_until = None          # newest minute whose bars carry gamma (none in the last minute)
        self.lock = threading.Lock()
        lo, hi = (datetime.combine(day, t, ET).timestamp() for t in SESSION)
        self.session = (lo * 1000, hi * 1000)

    # ticks -> trades -> totals
    def _add_ticks(self, df: pd.DataFrame):
        df = df[df['symbol'].str.slice(6, 12) == self.ymd]
        if df.empty:
            return
        self.vol.update(df.groupby('symbol', sort=False)['volume'].last().to_dict())
        self.last_ts = max(self.last_ts or 0, float(df['ts_ms'].iloc[-1]) / 1000)
        tr, self.prev = trades(df, self.prev)
        tr = tr[(tr['ts_ms'] >= self.session[0]) & (tr['ts_ms'] < self.session[1]) & tr['sign'].notna()]
        if tr.empty:
            return
        frame = pd.DataFrame({'symbol': tr['symbol'].to_numpy(),
                              'b': np.where(tr['sign'] > 0, tr['contracts'], 0.0),
                              's': np.where(tr['sign'] < 0, tr['contracts'], 0.0),
                              'u': np.where(tr['sign'] == 0, tr['contracts'], 0.0),
                              'minute': (tr['ts_ms'].to_numpy() // 60000) * 60})
        for (m, sym), r in frame.groupby(['minute', 'symbol'])[['b', 's', 'u']].sum().iterrows():
            acc = self.by_minute.setdefault(int(m), {}).setdefault(sym, [0.0, 0.0, 0.0])
            tot = self.per.setdefault(sym, [0.0, 0.0, 0.0])
            for i, c in enumerate(('b', 's', 'u')):
                acc[i] += r[c]
                tot[i] += r[c]

    # minute bars -> IV, OI, gamma, spot; ATM IV and straddle per minute
    def _add_bars(self, df: pd.DataFrame):
        df = df[df['expiry'] == self.day.isoformat()]
        if df.empty:
            return
        self.bar_parts.append(df)
        self.bar_frame = None
        for r in df.groupby(['strike', 'side'], sort=False).tail(1).itertuples(index=False):
            self.latest[(float(r.strike), r.side)] = r._asdict()
        g_ok = df.loc[df['gamma'].notna() & (df['gamma'] > 0), 'time']
        if len(g_ok):
            self.gamma_until = max(self.gamma_until or 0, int(g_ok.max()))
        q = df[df['iv'].notna() & df['spot'].notna()].copy()
        if q.empty:
            return
        q['dist'] = (q['strike'] - q['spot']).abs()
        q = q[q['dist'] == q.groupby('time')['dist'].transform('min')]
        q = q[q['strike'] == q.groupby('time')['strike'].transform('min')]
        for t, g in q.groupby('time'):
            mids = g.groupby('side')['mid_close'].last()
            strad = float(mids.get('call', np.nan)) + float(mids.get('put', np.nan))
            self.series[int(t)] = (float(g['spot'].iloc[0]), float(g['iv'].mean()),
                                   strad if np.isfinite(strad) else None)

    def update(self):
        with self.lock:
            for df in self.ticks.chunks():
                self._add_ticks(df)
            for df in self.bars.chunks():
                self._add_bars(df)

    def _bars_at(self, at: int) -> dict:
        """(strike, side) -> the contract's latest bar at or before minute `at`."""
        if self.bar_frame is None:
            self.bar_frame = pd.concat(self.bar_parts, ignore_index=True) if self.bar_parts else None
        if self.bar_frame is None:
            return {}
        f = self.bar_frame[self.bar_frame['time'] <= at]
        return {(float(r.strike), r.side): r._asdict()
                for r in f.groupby(['strike', 'side'], sort=False).tail(1).itertuples(index=False)}

    # the reply
    def snapshot(self, spot: float | None = None, band: float = 80.0, at: int | None = None) -> dict:
        """The page's data for the day so far, or as it stood at minute `at` (epoch s)."""
        with self.lock:
            minutes = sorted(set(self.by_minute) | set(self.series))
            if at is not None:
                minutes = [m for m in minutes if m <= at]
                per = {}
                for m in minutes:
                    for sym, v in self.by_minute.get(m, {}).items():
                        acc = per.setdefault(sym, [0.0, 0.0, 0.0])
                        for i in range(3):
                            acc[i] += v[i]
                latest = self._bars_at(at)
                vol = {}                 # a past minute: the day volume its bars had
                spot = None
            else:
                per, latest, vol = self.per, self.latest, self.vol
            ref = at if at is not None else (max(self.by_minute) if self.by_minute else None)
            rec = {}
            if ref is not None:
                for m in range(ref - 60 * (RECENT_MIN - 1), ref + 60, 60):
                    for sym, v in self.by_minute.get(m, {}).items():
                        acc = rec.setdefault(sym, [0.0, 0.0])
                        acc[0] += v[0]; acc[1] += v[1]
            last = next((self.series[m] for m in reversed(minutes) if m in self.series), (None, None, None))
            spot = spot or last[0]
            by = {(_strike(sym), 'call' if sym[12] == 'C' else 'put'): sym for sym in set(per) | set(vol)}
            strikes = sorted({k for k, _ in by} | {k for k, _ in latest})
            rows, gamma_total = [], 0.0
            for k in strikes:
                row = {'strike': k}
                for side in ('call', 'put'):
                    sym = by.get((k, side))
                    b, s, u = per.get(sym, (0.0, 0.0, 0.0)) if sym else (0.0, 0.0, 0.0)
                    rb, rs = rec.get(sym, (0.0, 0.0)) if sym else (0.0, 0.0)
                    bar = latest.get((k, side)) or {}
                    gex = None
                    if spot and _num(bar.get('gamma')) is not None and _num(bar.get('oi')) is not None:
                        gex = bar['gamma'] * bar['oi'] * 100 * spot * spot * 0.01 * (1 if side == 'call' else -1)
                        gamma_total += gex
                    v = _num(vol.get(sym)) if sym in vol else _num(bar.get('volume'))
                    row[side] = {'volume': v, 'bought': b, 'sold': s, 'unknown': u,
                                 'sold_pct': round(100 * s / (b + s), 1) if b + s > 0 else None,
                                 'recent_bought': rb, 'recent_sold': rs,
                                 'iv': _num(bar.get('iv')), 'oi': _num(bar.get('oi')),
                                 'mid': _num(bar.get('mid_close')), 'gex_1pct': gex}
                rows.append(row)
            shown = [r for r in rows if spot is None or abs(r['strike'] - spot) <= band]
            skew = [{'strike': r['strike'], 'iv': (r['call'] if r['strike'] >= spot else r['put'])['iv']}
                    for r in rows if spot and abs(r['strike'] - spot) <= 2 * band]
            cb = cs = pb = ps = 0.0
            series = []
            for m in minutes:
                for sym, v in self.by_minute.get(m, {}).items():
                    if sym[12] == 'C':
                        cb += v[0]; cs += v[1]
                    else:
                        pb += v[0]; ps += v[1]
                sp, iv, _ = self.series.get(m, (None, None, None))
                series.append({'time': m, 'spot': sp, 'atm_iv': iv,
                               'call_sold_pct': round(100 * cs / (cb + cs), 2) if cb + cs > 0 else None,
                               'put_sold_pct': round(100 * ps / (pb + ps), 2) if pb + ps > 0 else None})
            strad = last[2]
            return {
                'day': self.day.isoformat(), 'as_of': self.last_ts, 'at': at, 'spot': spot,
                'first': min(self.series) if self.series else None, 'last': max(self.series) if self.series else None,
                'gamma_until': self.gamma_until,
                'header': {
                    'atm_iv': last[1],
                    'calls_sold_pct': round(100 * cs / (cb + cs), 1) if cb + cs > 0 else None,
                    'puts_sold_pct': round(100 * ps / (pb + ps), 1) if pb + ps > 0 else None,
                    'calls_bought': cb, 'calls_sold': cs, 'puts_bought': pb, 'puts_sold': ps,
                    'gamma_1pct': gamma_total if latest else None,
                    'straddle': strad,
                    'em_top': spot + strad if spot and strad else None,
                    'em_bot': spot - strad if spot and strad else None,
                },
                'recent_min': RECENT_MIN,
                'strikes': shown,
                'skew': skew,
                'series': series,
            }


def _strike(sym: str) -> float:
    return int(sym[13:21]) / 1000.0


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) else None


# ── public ───────────────────────────────────────────────────────────────────────

def _today() -> date:
    return datetime.now(ET).date()


def warm(delay: float = 60.0):
    """Read today's files once, a minute after startup: the first read of a full session
    takes several seconds, and the page's first load shouldn't wait for it."""
    time.sleep(delay)
    try:
        get()
    except Exception as e:
        print(f'[strike_flow] warm-up failed: {e}')


_days: 'OrderedDict[date, _Day]' = OrderedDict()
_days_lock = threading.Lock()


def get(day: date | None = None, spot: float | None = None, band: float = 80.0,
        at: str | None = None, data_dir: str | None = None) -> dict | None:
    """The /flow page's data for `day` (default today, ET), as it stood at `at` ('HH:MM' ET)
    or now. A past day without `at` opens at its last minute with gamma: at 15:59 the expiring
    contracts have none and the straddle is pennies. None when the day has no ticks."""
    day = day or _today()
    data_dir = data_dir or _DATA_DIR
    with _days_lock:
        d = _days.get(day)
        if d is None or d.data_dir != data_dir:
            d = _days[day] = _Day(day, data_dir)
        _days.move_to_end(day)
        while len(_days) > KEEP_DAYS + 1:
            _days.popitem(last=False)
    d.update()
    if not d.per and not d.latest:
        return None
    live = day == _today()
    minute = None
    if at:
        h, m = (int(x) for x in at.split(':'))
        minute = int(datetime.combine(day, dtime(h, m), ET).timestamp())
    elif not live:
        minute = d.gamma_until
    return d.snapshot(spot if live and minute is None else None, band, minute)
