"""
market_history.py — as much price history as Schwab gives for SPX, ES, the volatility
indexes and internals, merged into data/price_history_<SYM>[_<interval>].csv
(deduped, finished bars only, kept forever):

  1-minute  ~10 trading days (Schwab's limit)   price_history_<SYM>.csv      (not SPX/ES:
            the running app owns those files and keeps them current itself)
  5-minute  ~9 months                            price_history_<SYM>_5m.csv
  daily     ~20 years                            price_history_<SYM>_1d.csv

backfill() pulls everything (tools/backfill_all.py); refresh_recent() tops it up after
each close (background.option_history_loop). Both look at the saved bars first (missing_since)
and ask only for the intervals that are missing something, from where it starts.
"""
import bisect
import statistics
import time
from datetime import datetime, timedelta

import requests

import price_history as ph
from gex import SCHWAB_TIMEOUT, get_access_token

SYMBOLS = ['$SPX', '/ES', '$VIX', '$VIX9D', '$VIX3M', '$VVIX', '$TICK', '$TRIN', 'SPY', 'QQQ', '$NDX', '$RUT',
           # volatility: 1-day VIX (0DTE), skew, other indexes' vol
           '$VIX1D', '$SKEW', '$VXN', '$RVX', '$VXD', '$OVX', '$GVZ', '$VXEEM', '$VIXEQ',
           # breadth (Schwab has no live $ADD / put-call ratios)
           '$ADVN', '$DECN', '$UVOL', '$DVOL',
           # indexes and Treasury yields
           '$DJI', '$COMPX', '$SPXEW', '$OEX', '$XSP', '$TNX', '$TYX', '$FVX', '$IRX',
           # ETFs: size, bonds, credit, commodities, dollar, sectors, vol products
           'IWM', 'DIA', 'RSP', 'TLT', 'IEF', 'HYG', 'LQD', 'GLD', 'SLV', 'USO', 'UUP',
           'XLK', 'XLF', 'XLE', 'XLV', 'XLY', 'XLP', 'XLI', 'XLU', 'XLB', 'XLRE', 'XLC', 'SMH', 'KRE',
           'VXX', 'UVXY', 'SVXY',
           # the stocks that move SPX most
           'AAPL', 'MSFT', 'NVDA', 'AMZN', 'GOOGL', 'META', 'TSLA', 'AVGO', 'JPM', 'LLY', 'NFLX',
           # other index / rate / commodity futures (front month; see FUTURES_FALLBACK)
           '/NQ', '/RTY', '/YM', '/ZN', '/ZB', '/CL', '/GC']
DAILY_CHECK = 60    # days: a daily bar missing in these is asked for (older holes are Schwab's own)
TAIL_MIN = 10       # minutes: bars this close to a day's usual first or last one count as it
LATE_SESSIONS = 5   # sessions whose first and last bars are checked: Schwab hands some out days later
APP_OWNED_1M = {'$SPX', '/ES'}          # price_history_SPX/ES.csv: written by the running app
# Schwab's quotes need a contract month for these; if the front-month name returns no
# history either, the named contract is pulled and saved under its own symbol (a single
# contract, not a continuous series)
FUTURES_FALLBACK = {'/NQ': '/NQZ26', '/RTY': '/RTYZ26', '/YM': '/YMZ26', '/ZN': '/ZNZ26',
                    '/ZB': '/ZBZ26', '/CL': '/CLX26', '/GC': '/GCZ26'}


def _get(symbol: str, params: dict, token: str | None = None) -> list:
    for attempt in range(3):
        r = requests.get('https://api.schwabapi.com/marketdata/v1/pricehistory', timeout=SCHWAB_TIMEOUT,
                         headers={'Authorization': f'Bearer {get_access_token()}'},
                         params={'symbol': symbol, 'needExtendedHoursData': True, **params})
        if r.status_code == 401 and attempt == 0:
            get_access_token(force=True)    # superseded / expired token
            continue
        if r.status_code == 429:
            time.sleep(60)
            continue
        if not r.ok:
            return []
        return [{k: c[k] for k in ph.CANDLE_FIELDS} for c in r.json().get('candles', []) or []]
    return []


def _save(symbol: str, candles: list, interval: str, interval_ms: int) -> int:
    done = ph.finished(candles, interval_ms)            # never a bar still in progress
    return len(ph.append_new(symbol, done, interval)) if done else 0


def _sessions(first, last) -> list:
    import key_dates
    return [d for d in (first + timedelta(days=i) for i in range((last - first).days + 1))
            if key_dates.session_on_or_after(d) == d]


def missing_since(symbol: str, interval: str, days: int, now: datetime | None = None) -> int | None:
    """From when (ms) to ask for a symbol's bars, None when nothing finished is missing in the
    last `days` days. A session is short when it has under 90% of the symbol's usual bars, or
    (the latest LATE_SESSIONS of them) begins later or ends earlier than usual: Schwab gives out
    the bars after 16:00 up to two days late, and those before 7:00 the next day. Asks from the
    session before the first short one, as Schwab leaves the overnight and early bars out of the
    first day of an answer."""
    import key_dates
    now = now or datetime.now(ph.ET)
    first = now - timedelta(days=days)
    ask_all = int(first.timestamp() * 1000)
    with ph._idx_lock:
        dts = ph._saved_index(ph.csv_path(symbol, interval))['dts']
        saved = dts[bisect.bisect_left(dts, ask_all - 40 * 86_400_000):].tolist()
    if not saved:
        return ask_all
    today, sessions = now.date(), _sessions(first.date(), now.date())
    count, begin, end = {}, {}, {}
    for t in saved:
        x = datetime.fromtimestamp(t / 1000, ph.ET)
        d, m = x.date(), x.hour * 60 + x.minute
        count[d], end[d] = count.get(d, 0) + 1, m
        begin.setdefault(d, m)
    if interval == '1d':                                # stamped 1:00, finished at 1:00 the next day
        done = [d for d in sessions if datetime(d.year, d.month, d.day, 1, tzinfo=ph.ET) + timedelta(days=1) <= now]
        return ask_all if any(d not in count for d in done) else None
    whole = [d for d in _sessions(min(count), today) if d < today and d in count]
    if not whole or not sessions:
        return ask_all if sessions else None
    minute, a_day = now.hour * 60 + now.minute, timedelta(days=1)
    full = lambda d: key_dates.stock_close(d.isoformat()) == '16:00'                # noqa: E731
    eve = lambda d: bool(_sessions(d + a_day, d + a_day))   # trades on past 20:00?   # noqa: E731
    usual_begin = statistics.median(begin[d] for d in whole)

    def usual(of, d):                                   # of days like it: a Friday has no evening session
        return statistics.median([of[x] for x in whole if eve(x) == eve(d) and full(x)] or [of[x] for x in whole])

    def short(d) -> bool:
        if d == today:                                  # its early bars come out tomorrow
            return minute >= 9 * 60 + 35 and end.get(d, 0) < min(usual(end, d), minute, 1440 if full(d) else 780) - TAIL_MIN
        if count.get(d, 0) < (0.9 * usual(count, d) if full(d) else 1):
            return True
        return d in sessions[-LATE_SESSIONS:] and (
            begin[d] > usual_begin + TAIL_MIN or end[d] < min(usual(end, d), 1440 if full(d) else 780) - TAIL_MIN)

    lacking = next((d for d in sessions if short(d)), None)
    if lacking is None:
        return None
    before = lacking - a_day
    while key_dates.session_on_or_after(before) != before:
        before -= a_day
    return int(datetime(before.year, before.month, before.day, 20, tzinfo=ph.ET).timestamp() * 1000)


def pull_symbol(symbol: str, token: str, minute_days: int = 60, five_min_days: int = 280,
                daily_years: int = 20, one_minute: bool = True) -> dict:
    """{interval: rows added}, 0 without a request where nothing is missing."""
    end = int(datetime.now().timestamp() * 1000)
    out = {}
    for name, n, days in (('1m', 1, minute_days), ('5m', 5, five_min_days)):
        if name == '1m' and not (one_minute and symbol not in APP_OWNED_1M):
            continue
        since = missing_since(symbol, name, days)
        c = [] if since is None else _get(symbol, {'frequencyType': 'minute', 'frequency': n, 'startDate': since, 'endDate': end}, token)
        out[name] = _save(symbol, c, name, n * 60_000)
    c = [] if missing_since(symbol, '1d', DAILY_CHECK) is None else _get(
        symbol, {'periodType': 'year', 'period': daily_years, 'frequencyType': 'daily', 'frequency': 1}, token)
    out['1d'] = _save(symbol, c, '1d', 86_400_000)
    return out


def backfill(symbols=None, pause: float = 1.0) -> dict:
    """Everything Schwab has, for every symbol. Returns {symbol: {interval: rows added}}."""
    token, res = get_access_token(), {}
    for s in symbols or SYMBOLS:
        res[s] = pull_symbol(s, token)
        if s in FUTURES_FALLBACK and ph.last_saved_ms(s, '5m') is None:      # nothing ever came under this name
            alt = FUTURES_FALLBACK[s]
            res[alt] = pull_symbol(alt, token)
            print(f'[market_history] {s}: nothing under the front-month name; {alt}: {res[alt]}', flush=True)
        else:
            print(f'[market_history] {s}: {res[s]}', flush=True)
        time.sleep(pause)
    return res


def refresh_recent(symbols=None, pause: float = 1.0, days: int = 7) -> dict:
    """After the close: what is missing in the last week at every interval (1-minute only for
    symbols the app doesn't already record). A week: late bars come out two days on, and a long
    weekend can lie between."""
    token, res = get_access_token(), {}
    for s in symbols or SYMBOLS:
        res[s] = pull_symbol(s, token, minute_days=days, five_min_days=days, daily_years=1)
        time.sleep(pause)
    return res


# Schwab serves these for the current day only, so a day refresh_recent missed was gone
# (8 of 20 sessions to 2026-11-11, later filled from Yahoo: tools/backfill_yahoo.py). The
# scoreboard also reads VIX1D as the session goes (predictions.vix_guess).
LIVE = ['$VIX1D', '$VIXEQ']


def refresh_live(symbols=None, pause: float = 0.5) -> dict:
    """During the session: today's finished 1- and 5-minute bars so far. Returns
    {symbol: {interval: rows added}}."""
    now, res = datetime.now(), {}
    span = {'startDate': int((now - timedelta(days=1)).timestamp() * 1000), 'endDate': int(now.timestamp() * 1000)}
    for s in symbols or LIVE:
        res[s] = {name: _save(s, _get(s, {'frequencyType': 'minute', 'frequency': n, **span}), name, n * 60_000)
                  for name, n in (('1m', 1), ('5m', 5))}
        time.sleep(pause)
    return res
