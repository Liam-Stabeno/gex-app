"""
option_history.py — Schwab's 1-minute trade bars for SPX option contracts, saved per
day to data/option_trade_bars_SPX_<date>.csv (time, symbol, expiry, strike, side,
open, high, low, close, volume; only minutes that traded).

Schwab serves this history only while a contract is listed (about 31 trading days of
1-minute bars); once it expires, it's gone. So today's 0DTE is pulled shortly before
the close, the other expirations after it (background.option_history_loop), and
tools/backfill_option_history.py pulls whatever is still listed.

Every pull looks at what is saved first and asks only for what is missing: a contract whose
saved bars add up to the day's volume isn't asked for again (saved_volumes, evening_list,
fill_missing).

Requests are paced (default 1 per second) so the live app keeps headroom under
Schwab's ~120 requests/minute; a 429 pauses a minute and retries.
"""
import bisect
import csv
import gzip
import json
import os
import time
from datetime import date, datetime, timedelta

import requests

from gex import SCHWAB_TIMEOUT, get_access_token

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(_SRC_DIR), 'data')
FIELDS = ['time', 'symbol', 'expiry', 'strike', 'side', 'open', 'high', 'low', 'close', 'volume']

from zoneinfo import ZoneInfo

import expiry

ET = ZoneInfo('America/New_York')


def contracts_from_chain(chain: dict, spot: float, band: float, expiries=None, traded_only=False,
                         volumes: dict | None = None) -> list:
    """[(symbol, expiry 'YYYY-MM-DD', strike, side)] within `band` pts of spot, for the
    given expiry dates (None = all), nearest expiry first. traded_only: totalVolume > 0.
    volumes: filled with {symbol: totalVolume} of the contracts returned."""
    out = []
    for side, key in (('call', 'callExpDateMap'), ('put', 'putExpDateMap')):
        for exp_key, strikes in (chain.get(key) or {}).items():
            for strike_s, opts in strikes.items():
                k = float(strike_s)
                if abs(k - spot) > band:
                    continue
                for o in opts or []:
                    exp = (expiry.of_symbol(o.get('symbol')) or (None, exp_key.split(':')[0]))[1]
                    if expiries is not None and exp not in expiries:
                        continue
                    if o.get('symbol') and (not traded_only or (o.get('totalVolume') or 0) > 0):
                        out.append((o['symbol'], exp, k, side))
                        if volumes is not None:
                            volumes[o['symbol']] = int(o.get('totalVolume') or 0)
    out.sort(key=lambda c: (c[1], abs(c[2] - spot), c[3]))
    return out


# bar size -> (Schwab frequency params, day-file prefix). Listed contracts keep ~31
# trading days of 1-minute bars, ~9 months of 5-minute and ~2 years of daily.
BAR_SIZES = {
    '1m': ({'frequencyType': 'minute', 'frequency': 1}, 'option_trade_bars_SPX'),
    '5m': ({'frequencyType': 'minute', 'frequency': 5}, 'option_trade_bars_5m_SPX'),
    # daily needs periodType=year with a date range (without it: 400 "Invalid frequency")
    '1d': ({'periodType': 'year', 'frequencyType': 'daily', 'frequency': 1}, 'option_daily_bars_SPX'),
}
_errors = {'n': 0}      # non-OK answers in this process (pull() reports them)


def _get(url: str, params: dict, tries: int = 3):
    """GET a Schwab market-data URL with the current token. A timeout or dropped
    connection is tried again after a short pause; None if every try failed.
    (2026-10-15 and 10-26: one 5 s read timeout ended the night's whole pull.)"""
    for i in range(tries):
        try:
            return requests.get(url, timeout=SCHWAB_TIMEOUT, params=params,
                                headers={'Authorization': f'Bearer {get_access_token()}'})
        except requests.RequestException as e:
            if i == tries - 1:
                print(f'[option_history] {url.rsplit("/", 1)[-1]} failed {tries}x: {type(e).__name__}', flush=True)
                return None
            time.sleep(2 * (i + 1))


def all_listed_contracts(band_pct: float = 10.0, traded_only: bool = False, pause: float = 0.7,
                         volumes: dict | None = None):
    """([(symbol, expiry, strike, side, expiration type)], spot) for every listed SPX
    expiration (one chain request each: a single all-dates chain is too large for
    Schwab) within band_pct of spot. traded_only: today's totalVolume > 0. volumes: filled
    with {symbol: today's totalVolume}."""
    r = _get('https://api.schwabapi.com/marketdata/v1/expirationchain', {'symbol': '$SPX'})
    if r is None or not r.ok:
        raise RuntimeError('SPX expiration list unavailable')
    exps = r.json().get('expirationList', [])
    out, spot = [], None
    for e in exps:
        d = e['expirationDate']
        r = _get('https://api.schwabapi.com/marketdata/v1/chains',
                 {'symbol': '$SPX', 'contractType': 'ALL', 'fromDate': d, 'toDate': d,
                  'range': 'ALL', 'strikeCount': 400})
        time.sleep(pause)
        if r is None:                     # the network failed it three times: say so, go on
            print(f'[option_history] {d}: chain unavailable, expiration skipped', flush=True)
            continue
        if not r.ok:                      # e.g. an expiration that ended today
            continue
        ch = r.json()
        spot = spot or ch.get('underlyingPrice')
        for c in contracts_from_chain(ch, spot, spot * band_pct / 100, traded_only=traded_only,
                                      **({} if volumes is None else {'volumes': volumes})):
            out.append((*c, e.get('expirationType', '')))
    return out, spot


def fetch_bars(symbol: str, start_ms: int, end_ms: int, token: str | None = None, size: str = '1m'):
    """Trade bars of `size` for one contract between start_ms and end_ms: [] if it
    didn't trade, None if the request failed (so a resumable run retries it)."""
    freq, _ = BAR_SIZES[size]
    for attempt in range(3):
        token = get_access_token()          # per request: picks up a refresh at once
        try:
            r = requests.get('https://api.schwabapi.com/marketdata/v1/pricehistory', timeout=SCHWAB_TIMEOUT,
                             headers={'Authorization': f'Bearer {token}'},
                             params={'symbol': symbol, **freq, 'startDate': int(start_ms), 'endDate': int(end_ms)})
        except requests.RequestException as e:
            # a timeout or dropped connection: try again shortly, then count it failed so
            # pull() retries it at the end (one 5 s read timeout used to end the whole pull)
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            _errors['n'] += 1
            if _errors['n'] <= 3:
                print(f'[option_history] {size} {symbol}: {type(e).__name__}', flush=True)
            return None
        if r.status_code == 401 and attempt == 0:
            get_access_token(force=True)    # superseded / expired token: get a new one, retry
            continue
        if r.status_code == 429:
            print(f'[option_history] rate limited: pausing 60 s ({symbol})')
            time.sleep(60)
            continue
        if not r.ok:
            # counted and the first few printed: a bad request must not look like "no trades"
            _errors['n'] += 1
            if _errors['n'] <= 3:
                print(f'[option_history] {size} {symbol}: HTTP {r.status_code} {r.text[:160]}', flush=True)
            return None
        try:
            return r.json().get('candles', []) or []
        except ValueError:                  # a cut-off response
            _errors['n'] += 1
            return None
    _errors['n'] += 1                       # still rate limited after 3 tries
    return None


def save_bars(rows_by_day: dict, data_dir: str | None = None, size: str = '1m') -> int:
    """Merge rows into each day's file (deduped on time + symbol; existing rows kept).
    Returns rows added."""
    added = 0
    prefix = BAR_SIZES[size][1]
    for day, rows in rows_by_day.items():
        path = os.path.join(data_dir or DATA_DIR, f'{prefix}_{day}.csv')
        have = {}
        # a finished day may already be gzipped (archive_old_files): merge its rows in,
        # so the plain file written here is a superset and re-gzipping it loses nothing
        sources = [p for p in (path + '.gz', path) if os.path.exists(p)]
        for src in sources:
            opener = gzip.open if src.endswith('.gz') else open
            with opener(src, 'rt', newline='', encoding='utf-8') as f:
                for r in csv.reader(f):
                    if r and r[0] != 'time':
                        have[(r[0], r[1])] = r
        for r in rows:
            key = (str(r[0]), r[1])
            if key not in have:
                have[key] = [str(x) for x in r]
                added += 1
        tmp = path + '.tmp'
        with open(tmp, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f, lineterminator='\n')
            w.writerow(FIELDS)
            w.writerows(sorted(have.values(), key=lambda r: (int(r[0]), r[1])))
        os.replace(tmp, path)
    return added


def pull(contracts: list, start_ms: int, end_ms: int, rate: float = 1.0, log_every: int = 100,
         data_dir: str | None = None, stop_at: float | None = None, size: str = '1m',
         on_saved=None, starts: dict | None = None) -> dict:
    """Fetch and save bars for each contract. Saves every `log_every` contracts so a
    stopped run keeps what it got; on_saved(symbols) is called after each save (a
    resumable run records its progress there). stop_at: epoch s to stop by. starts:
    {symbol: ms} for contracts to ask from another moment than start_ms."""
    starts = starts or {}
    token, token_at = get_access_token(), time.time()
    pending, stats, batch = {}, {'contracts': 0, 'with_bars': 0, 'bars': 0, 'added': 0}, []
    failed = []                             # retried once at the end
    gap = 1.0 / rate if rate > 0 else 0

    def flush():
        nonlocal pending, batch
        stats['added'] += save_bars(pending, data_dir, size)
        if on_saved and batch:
            on_saved(batch)
        pending, batch = {}, []

    for i, (sym, exp, k, side) in enumerate(contracts, 1):
        if stop_at and time.time() >= stop_at:
            print(f'[option_history] stopped at the deadline after {i - 1} contracts')
            break
        if time.time() - token_at > 600:
            token, token_at = get_access_token(), time.time()
        t0 = time.time()
        bars = fetch_bars(sym, starts.get(sym, start_ms), end_ms, token, size)
        stats['contracts'] += 1
        if bars is not None:                # failed requests aren't recorded as done
            batch.append(sym)
        else:
            failed.append((sym, exp, k, side))
        if bars:
            stats['with_bars'] += 1
            stats['bars'] += len(bars)
            for b in bars:
                day = datetime.fromtimestamp(b['datetime'] / 1000, ET).date().isoformat()
                pending.setdefault(day, []).append([int(b['datetime'] // 1000), sym, exp, k, side,
                                                    b['open'], b['high'], b['low'], b['close'], b['volume']])
        if i % log_every == 0:
            flush()
            print(f"[option_history] {size} {i}/{len(contracts)} contracts, {stats['bars']} bars", flush=True)
        time.sleep(max(0.0, gap - (time.time() - t0)))
    flush()
    still = list(failed)
    if failed and not (stop_at and time.time() >= stop_at):
        # one retry for failed requests (Schwab answers 503 now and then), after a pause
        time.sleep(30)
        still = []
        for sym, exp, k, side in failed:
            bars = fetch_bars(sym, starts.get(sym, start_ms), end_ms, None, size)
            if bars is None:
                still.append(sym)
                continue
            batch.append(sym)
            for b in bars:
                day = datetime.fromtimestamp(b['datetime'] / 1000, ET).date().isoformat()
                pending.setdefault(day, []).append([int(b['datetime'] // 1000), sym, exp, k, side,
                                                    b['open'], b['high'], b['low'], b['close'], b['volume']])
            if bars:
                stats['with_bars'] += 1
                stats['bars'] += len(bars)
            time.sleep(gap)
        flush()
    stats['errors'] = len(still)             # contracts that failed and failed their retry
    if stats['errors']:
        print(f"[option_history] {size}: {stats['errors']} requests failed (see the first above)", flush=True)
    return stats


LOCK_PATH = os.path.join(DATA_DIR, 'option_history.lock')
LOCK_STALE_SEC = 3 * 3600


def _pid_alive(pid: int) -> bool:
    """Is process `pid` running? (Windows API: os.kill(pid, 0) would send Ctrl+C there.)"""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259               # STILL_ACTIVE
    except Exception:
        return True                                          # can't tell: assume alive


class history_lock:
    """One writer at a time (the app's daily passes, backfill scripts): two copies
    merging the same day file at once could drop rows. `with history_lock(wait=...)`
    sets .ok; a lock older than LOCK_STALE_SEC (a crashed run) is taken over."""

    def __init__(self, wait: float = 3600, path: str | None = None):
        self.wait, self.path, self.ok = wait, path or LOCK_PATH, False

    def __enter__(self):
        deadline = time.time() + self.wait
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                self.ok = True
                return self
            except FileExistsError:
                try:
                    with open(self.path) as f:
                        holder = int(f.read().strip() or 0)
                except (OSError, ValueError):
                    holder = 0
                try:
                    # a killed holder (e.g. the app restarted mid-pass) frees it at once
                    if (holder and not _pid_alive(holder)) or \
                            time.time() - os.path.getmtime(self.path) > LOCK_STALE_SEC:
                        os.remove(self.path)
                        continue
                except OSError:
                    continue
                if time.time() >= deadline:
                    return self
                time.sleep(5)

    def __exit__(self, *exc):
        if self.ok:
            try:
                os.remove(self.path)
            except OSError:
                pass


def _rest_path(day: date, data_dir: str | None = None) -> str:
    return os.path.join(data_dir or DATA_DIR, f'history_rest_{day.isoformat()}.json')


def load_rest(day: date, data_dir: str | None = None) -> list | None:
    """Contracts the day's evening pass still has to ask for, or None if it never made its list."""
    try:
        with open(_rest_path(day, data_dir)) as f:
            return [tuple(c) for c in json.load(f)]
    except (OSError, ValueError):
        return None


def save_rest(day: date, contracts: list, data_dir: str | None = None):
    p = _rest_path(day, data_dir)
    with open(p + '.tmp', 'w') as f:
        json.dump(contracts, f)
    os.replace(p + '.tmp', p)


def pull_rest(day: date, contracts: list, end_ms: int, rate: float = 1.5, stop_at: float | None = None,
              data_dir: str | None = None, starts: dict | None = None) -> tuple:
    """Pull `day`'s bars for `contracts`, crossing each off the list on disk as it is saved,
    so an app closed part way goes on from there. (stats, True unless stop_at cut it short).
    starts: from when to ask for a contract that an earlier day is missing bars of too."""
    left = {c[0]: c for c in contracts}
    save_rest(day, list(left.values()), data_dir)

    def saved(symbols):
        for s in symbols:
            left.pop(s, None)
        save_rest(day, list(left.values()), data_dir)

    stats = pull(contracts, trading_day_ms(day)[0], end_ms, rate=rate, stop_at=stop_at,
                 data_dir=data_dir, on_saved=saved, starts=starts)
    return stats, not (stop_at and left and time.time() >= stop_at)


def _day_rows(prefix: str, day: date, data_dir: str | None = None):
    """Rows of a day file, gzipped part first, then the plain one."""
    for ext in ('.csv.gz', '.csv'):
        p = os.path.join(data_dir or DATA_DIR, f'{prefix}_{day.isoformat()}{ext}')
        if os.path.exists(p):
            with (gzip.open(p, 'rt', newline='') if ext.endswith('.gz') else open(p, newline='')) as f:
                yield from csv.DictReader(f)


def missed_contracts(day: date, data_dir: str | None = None) -> list:
    """The list for a finished day whose evening pass never made one (the app was closed at
    17:15): still listed within 10% of spot, with fewer trades saved than the app's minute
    chain saw that day. Contracts that chain doesn't reach are asked for when none are saved."""
    have = saved_volumes([day], data_dir)[day]
    vol = {}
    for r in _day_rows('option_chain_SPX', day, data_dir):
        k = (r['root'], r['expiry'], float(r['strike']), r['side'])
        vol[k] = max(vol.get(k, 0.0), float(r['volume'] or 0))
    listed, _ = all_listed_contracts(10.0)
    return [c[:4] for c in listed if c[1] > day.isoformat()
            and have.get(c[0], 0) < vol.get((c[0][:6].strip(), *c[1:4]), 0 if c[0] in have else 1)]


# ── What is missing, before anything is asked for ────────────────────────────────────────
def session_before(day: date) -> date:
    import key_dates
    day -= timedelta(days=1)
    while key_dates.session_on_or_after(day) != day:
        day -= timedelta(days=1)
    return day


def trading_day_ms(day: date) -> tuple:
    """(start, end) of a trading day as Schwab counts a contract's volume: from 20:00 ET the
    session before (the overnight session opens 20:15) to 18:00. Ask from the evening before:
    for one day alone, 0:00 to 24:00, Schwab leaves out the overnight trades, and the evening
    passes of 12/09-12/29/2026 lost them."""
    at = lambda d, h: int(datetime(d.year, d.month, d.day, h, tzinfo=ET).timestamp() * 1000)  # noqa: E731
    return at(session_before(day), 20), at(day, 18)


def saved_volumes(days: list, data_dir: str | None = None) -> dict:
    """{day: {contract: volume of its saved 1-minute bars}} for these trading days."""
    days = sorted(days)
    spans = [trading_day_ms(d) for d in days]
    starts, out, seen = [s for s, _ in spans], {d: {} for d in days}, set()
    d = session_before(days[0]) if days else None
    while days and d <= days[-1]:
        for r in _day_rows('option_trade_bars_SPX', d, data_dir):
            t, key = int(r['time']) * 1000, (r['time'], r['symbol'])
            i = bisect.bisect_right(starts, t) - 1
            if i < 0 or t >= spans[i][1] or key in seen:
                continue
            seen.add(key)                               # a day's .csv repeats its .csv.gz
            v = out[days[i]]
            v[r['symbol']] = v.get(r['symbol'], 0) + int(float(r['volume'] or 0))
        d += timedelta(days=1)
    return out


def _volumes_path(day: date, data_dir: str | None = None) -> str:
    return os.path.join(data_dir or DATA_DIR, f'option_volumes_SPX_{day.isoformat()}.json')


def save_volumes(day: date, volumes: dict, data_dir: str | None = None):
    """What each contract traded that day, by Schwab's own count: what the bars must add up to."""
    p = _volumes_path(day, data_dir)
    with open(p + '.tmp', 'w') as f:
        json.dump(volumes, f)
    os.replace(p + '.tmp', p)


def load_volumes(day: date, data_dir: str | None = None) -> dict:
    try:
        with open(_volumes_path(day, data_dir)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def contract_of(symbol: str) -> tuple | None:
    """(symbol, expiry, strike, side) from the contract's own symbol."""
    e = expiry.of_symbol(symbol)
    return (symbol, e[1], int(symbol[13:]) / 1000, 'call' if symbol[12] == 'C' else 'put') if e else None


def short_since(day: date, recheck=(), data_dir: str | None = None) -> dict:
    """{contract: ms to ask from} for contracts an earlier day (one of `recheck`) has too few
    bars of, still listed after `day`: the evening before the first such day."""
    have, out = saved_volumes(list(recheck), data_dir), {}
    for d in sorted(recheck):
        for sym, v in load_volumes(d, data_dir).items():
            e = expiry.of_symbol(sym)
            if sym not in out and e and e[1] > day.isoformat() and have[d].get(sym, 0) < v:
                out[sym] = trading_day_ms(d)[0]
    return out


def evening_list(day: date, recheck=(), data_dir: str | None = None) -> list:
    """What the evening pass has to ask for: contracts of every later expiration within 10%
    that traded today and whose saved bars don't add up to it yet, then those an earlier day is
    short of (the last trades of a day only come out overnight). Saves today's volumes."""
    volumes = {}
    listed, _ = all_listed_contracts(10.0, traded_only=True, volumes=volumes)
    save_volumes(day, volumes, data_dir)
    have = saved_volumes([day], data_dir)[day]
    out = [c[:4] for c in listed if c[1] > day.isoformat() and have.get(c[0], 0) < volumes.get(c[0], 1)]
    asked = {c[0] for c in out}
    return out + [contract_of(s) for s in short_since(day, recheck, data_dir) if s not in asked]


def still_short(day: date, contracts: list, starts=(), data_dir: str | None = None) -> list:
    """A saved list without the contracts whose bars add up by now (another pull saved them).
    Those in `starts` (short on an earlier day) stay."""
    have, vol = saved_volumes([day], data_dir)[day], load_volumes(day, data_dir)
    return [c for c in contracts if c[0] in starts or have.get(c[0], 0) < vol.get(c[0], have.get(c[0], 0) + 1)]


def fill_missing(contracts: list, days: list, rate: float = 1.5, stop_at: float | None = None,
                 data_dir: str | None = None, log_every: int = 400) -> dict:
    """Bring `days` (finished sessions) up to date for these contracts. Each one's daily bars
    are asked for once, for all the days: they are saved, and their volumes say which days the
    saved 1-minute bars fall short of. Only those days' minutes are asked for."""
    days = sorted(days)
    have, stats = saved_volumes(days, data_dir), {'checked': 0, 'short': 0, 'failed': 0, 'minutes added': 0, 'daily added': 0}
    rows, last = {'1d': {}, '1m': {}}, 0.0

    def ask(sym, a, b, size):
        nonlocal last
        time.sleep(max(0.0, last + (1 / rate if rate > 0 else 0) - time.time()))
        last = time.time()
        return fetch_bars(sym, a, b, None, size)

    def keep(c, bars, size):
        for x in bars:
            day = datetime.fromtimestamp(x['datetime'] / 1000, ET).date().isoformat()
            rows[size].setdefault(day, []).append([int(x['datetime'] // 1000), *c, x['open'], x['high'], x['low'], x['close'], x['volume']])

    def flush():
        stats['daily added'] += save_bars(rows['1d'], data_dir, '1d')
        stats['minutes added'] += save_bars(rows['1m'], data_dir, '1m')
        rows['1d'].clear(), rows['1m'].clear()

    for i, c in enumerate(contracts if days else [], 1):
        if stop_at and time.time() >= stop_at:
            print(f'[option_history] stopped at the deadline after {i - 1} contracts', flush=True)
            break
        c = tuple(c[:4])
        daily = ask(c[0], day_range_ms(days[0])[0], day_range_ms(days[-1])[1], '1d')
        if daily is None:
            stats['failed'] += 1
            continue
        keep(c, daily, '1d')
        stats['checked'] += 1
        traded = {datetime.fromtimestamp(x['datetime'] / 1000, ET).date(): x['volume'] for x in daily}
        short = [d for d in days if have[d].get(c[0], 0) < traded.get(d, 0)]
        if short:
            bars = ask(c[0], trading_day_ms(short[0])[0], trading_day_ms(short[-1])[1], '1m')
            stats['short' if bars is not None else 'failed'] += 1
            keep(c, bars or [], '1m')
        if i % log_every == 0:
            flush()
            print(f'[option_history] {i}/{len(contracts)} contracts: {stats}', flush=True)
    flush()
    return stats


def finished_sessions(days: int, now: datetime | None = None) -> list:
    """The sessions of the last `days` calendar days that are over (18:00 ET)."""
    now = now or datetime.now(ET)
    d, out = session_before((now.date() + timedelta(days=1)) if now.hour >= 18 else now.date()), []
    while d >= now.date() - timedelta(days=days):
        out.append(d)
        d = session_before(d)
    return out[::-1]


def day_range_ms(day: date) -> tuple:
    start = datetime(day.year, day.month, day.day, 0, 0, tzinfo=ET)
    return int(start.timestamp() * 1000), int(start.timestamp() * 1000) + 86_400_000
