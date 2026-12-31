"""
Schwab WebSocket streamer — real-time candle updates + options flow monitoring.

Subscriptions:
  CHART_EQUITY      → (none — $SPX is a cash index; CHART_EQUITY returns bad bars for indexes)
  CHART_FUTURES     → /ES             (1-min OHLCV candles, bar boundaries)
  LEVELONE_EQUITIES → $SPX            (tick-by-tick last price — animates live candle)
  LEVELONE_FUTURES  → /ES             (tick-by-tick last price — animates current candle)
  LEVELONE_OPTIONS  → call-wall strikes (volume spike / flow alerts)

Callbacks:
  on_candle(dict)      — new/updated 1-min price candle (fires on every tick)
  on_flow_alert(dict)  — weighted options volume spike detected

Usage:
    streamer = SchwabStreamer(on_candle=cb, on_flow_alert=flow_cb)
    streamer.start()
    streamer.update_options_watch(contracts)   # call after each GEX refresh
    streamer.stop()
"""

import json
import time
import threading
from collections import deque
import requests
import websocket
from datetime import datetime
from zoneinfo import ZoneInfo

from delta_flow import EPS
from gex import get_access_token, SCHWAB_TIMEOUT

_ET = ZoneInfo('America/New_York')

# ── Price streaming ─────────────────────────────────────────────────────────────
# STREAM_CHART_EQUITY: symbols that get CHART_EQUITY bars (tradeable ETFs only).
# Cash indexes like $SPX must NOT be in this list — Schwab's CHART_EQUITY service
# returns a sequence counter instead of open price for index symbols, corrupting
# the CSV.  $SPX gets historical bars via the REST price history API instead.
STREAM_CHART_EQUITY = []       # no CHART_EQUITY subscriptions needed right now
STREAM_LEVELONE_EQUITY = ['$SPX']  # LEVELONE — real-time last price if available
STREAM_FUTURES = ['/ES']
# Recorded for model training only (market_recorder.internal_quote), never charted:
# volatility indexes, NYSE TICK / TRIN, and related index ETFs. ($ADD and $TICKQ come
# back as 0 from Schwab, so they're left out.)
STREAM_INTERNALS = ['$VIX', '$VIX9D', '$VIX3M', '$VVIX', '$TICK', '$TRIN', 'SPY', 'QQQ', '$NDX', '$RUT']
# more of the same, added with separate ADD requests so a rejected symbol can't take
# down the $SPX / /ES subscriptions the dashboard runs on
STREAM_INTERNALS_EXTRA = ['$VIX1D', '$SKEW', '$ADVN', '$DECN', '$UVOL', '$DVOL', '$TNX', '$DJI', '$COMPX',
                          '$SPXEW', 'IWM', 'DIA', 'RSP', 'TLT', 'HYG', 'XLK', 'XLF', 'SMH',
                          'AAPL', 'MSFT', 'NVDA', 'AMZN', 'GOOGL', 'META', 'TSLA', 'AVGO']
STREAM_FUTURES_INTERNALS = ['/NQ', '/RTY', '/ZN', '/CL', '/GC']
_INTERNALS = set(STREAM_INTERNALS + STREAM_INTERNALS_EXTRA + STREAM_FUTURES_INTERNALS)
CHART_FIELDS        = '0,1,2,3,4,5,6,7,8'
LEVELONE_FIELDS     = '0,3,8'  # 0 = symbol, 3 = last price, 8 = total volume
# /ES also: 1 = bid, 2 = ask, 4 = bid size, 5 = ask size, 9 = last (trade) size, for
# the order-book / trade recording (market_recorder.es_quote)
FUTURES_FIELDS      = '0,1,2,3,4,5,8,9'
_FUTURES_KEYS       = {'1': ('bid', float), '2': ('ask', float), '3': ('last', float),
                       '4': ('bid_size', int), '5': ('ask_size', int),
                       '8': ('volume', int), '9': ('last_size', int)}

# ── Options flow ────────────────────────────────────────────────────────────────
# LEVELONE_OPTIONS fields we care about:
#   0 = key (contract symbol)   2 = bid   3 = ask   4 = last   8 = total volume
#   16 = bid size   17 = ask size   18 = last (trade) size: how much of a volume jump the
#   last trade was (Schwab sends about one update a second, so a jump can hold several)
OPTIONS_FIELDS   = '0,2,3,4,8,16,17,18'
ALERT_THRESHOLD  = 300    # weighted contracts to trigger a flow alert
PART_SEC   = 2.0          # parts of one multi-part order come through within this many seconds
PART_SHARE = 0.3          # another contract trading this share of an alert's size then may be a part
                          # 0DTE weight=1.0 → 300 raw contracts
                          # MULTI weight=0.15 → ~2000 raw contracts


def get_streamer_info(access_token: str) -> dict:
    """Fetch WebSocket URL and session credentials from Schwab user preferences."""
    resp = requests.get(
        'https://api.schwabapi.com/trader/v1/userPreference',
        timeout=SCHWAB_TIMEOUT,
        headers={'Authorization': f'Bearer {access_token}'}
    )
    if not resp.ok:
        print(f'[STREAMER] userPreference {resp.status_code}: {resp.text}')
    resp.raise_for_status()
    info = resp.json()['streamerInfo'][0]
    return {
        'url':         info['streamerSocketUrl'],
        'customer_id': info['schwabClientCustomerId'],
        'correl_id':   info['schwabClientCorrelId'],
        'channel':     info.get('schwabClientChannel',    'N9'),
        'function_id': info.get('schwabClientFunctionId', 'APIAPP'),
    }


def _make_request(service, command, req_id, customer_id, correl_id, parameters):
    return json.dumps({
        'requests': [{
            'service':                service,
            'command':                command,
            'requestid':              str(req_id),
            'SchwabClientCustomerId': customer_id,
            'SchwabClientCorrelId':   correl_id,
            'parameters':             parameters,
        }]
    })


def _parse_chart(msg: dict) -> list:
    """Parse CHART_EQUITY / CHART_FUTURES content into candle dicts.
    These are completed bars — is_final=True."""
    candles = []
    for item in msg.get('content', []):
        ts_ms = item.get('7')
        if ts_ms is None:
            continue
        candles.append({
            'symbol':   item.get('key', ''),
            'datetime': int(ts_ms),
            'open':     float(item.get('1', 0)),
            'high':     float(item.get('2', 0)),
            'low':      float(item.get('3', 0)),
            'close':    float(item.get('4', 0)),
            'volume':   int(item.get('5', 0)),
            'is_final': True,   # completed bar — safe to persist to CSV
        })
    return candles


def _floor_minute_ms() -> int:
    """Return the current minute boundary as a Unix millisecond timestamp."""
    return int(time.time() // 60) * 60 * 1000


def _parse_levelone(msg: dict) -> list:
    """Parse LEVELONE_EQUITIES / LEVELONE_FUTURES into tick dicts.

    Schwab sends only changed fields: a trade at an unchanged price carries
    volume but no last. Missing fields are None; the streamer fills them in.
    """
    ticks = []
    for item in msg.get('content', []):
        key = item.get('key', '')
        if not key or ('3' not in item and '8' not in item):
            continue
        ticks.append({
            'symbol': key,
            'last':   float(item['3']) if '3' in item else None,
            'volume': int(item['8'])   if '8' in item else None,
        })
    return ticks


def _num(v, whole: bool = False):
    """A stream field as a number (None if missing / unparseable). Some symbols send
    volume as a decimal ($DVOL: 92233720368.54776), so whole numbers go via float."""
    if v is None:
        return None
    try:
        return int(float(v)) if whole else float(v)
    except (TypeError, ValueError):
        return None


def _parse_futures_book(msg: dict) -> list:
    """LEVELONE_FUTURES updates as {'symbol', and whichever of bid, ask, last,
    bid_size, ask_size, volume, last_size changed}. Book-only updates included."""
    out = []
    for item in msg.get('content', []):
        key = item.get('key', '')
        if not key:
            continue
        q = {'symbol': key}
        for f, (name, cast) in _FUTURES_KEYS.items():
            if f in item:
                try:
                    q[name] = cast(item[f])
                except (TypeError, ValueError):
                    pass
        if len(q) > 1:
            out.append(q)
    return out


def _parse_options(msg: dict) -> list:
    """Parse LEVELONE_OPTIONS content into quote dicts.

    Schwab only sends the fields that changed, so a field missing from this tick
    is None here; the streamer fills it from the contract's last known value.
    """
    quotes = []
    for item in msg.get('content', []):
        symbol = item.get('key', '')
        if not symbol:
            continue
        quotes.append({
            'symbol': symbol,
            'bid':    float(item['2']) if '2' in item else None,
            'ask':    float(item['3']) if '3' in item else None,
            'last':   float(item['4']) if '4' in item else None,
            'volume': int(item['8'])   if '8' in item else None,
            'bid_size':  int(float(item['16'])) if '16' in item else None,
            'ask_size':  int(float(item['17'])) if '17' in item else None,
            'last_size': int(float(item['18'])) if '18' in item else None,
        })
    return quotes


def side_known(last, bid, ask, last_size, contracts) -> bool:
    """Whether one trade's side can be read off the tape at all: a single print, exactly at the bid
    or the ask that stood before it. Not known: several trades in one update (`last` is only the
    newest), a price inside or outside the quote, or one between the exchange's steps ($0.05 under
    $3, else $0.10), where no quote ever stands: a part of a multi-part order or an auction fill.
    None of the 672 alerts of 10/29-12/31/2026 passed this and had no other part near them."""
    if not last or bid is None or ask is None or not 0 < bid < ask or not last_size:
        return False
    return (round(last * 100) % (5 if last < 3 else 10) == 0 and last_size >= 0.9 * contracts
            and min(abs(last - bid), abs(last - ask)) < EPS)


class SchwabStreamer:
    """
    Persistent Schwab WebSocket streamer with automatic reconnection.
    Handles price candles and options flow monitoring in a single connection.
    """

    def __init__(self, on_candle, on_flow_alert=None, on_options_quote=None, on_volume_split=None,
                 on_futures_quote=None, on_internal_quote=None):
        self.on_internal_quote = on_internal_quote  # (symbol, last, volume) for STREAM_INTERNALS
        self.on_candle         = on_candle
        self.on_flow_alert     = on_flow_alert
        self.on_options_quote  = on_options_quote  # called on every bid/ask tick
        self.on_volume_split   = on_volume_split   # (symbol, minute_ms, buy, sell) for futures
        self.on_futures_quote  = on_futures_quote  # every /ES level-one update (book + trades)

        # Last known last/volume/tick direction per price symbol (ticks are partial)
        self._tick_mem   = {}   # symbol -> {'last', 'volume', 'dir'}
        self._vol_split  = {}   # symbol -> {minute_ms: [buy, sell]}

        self._running  = False
        self._ws       = None
        self._thread   = None

        # Live candle state — one per symbol, updated on every tick
        # Used to animate the current 1-min bar between CHART_EQUITY bar boundaries
        self._live_candles   = {}    # symbol -> { symbol, datetime (ms), open, high, low, close, volume }

        # Per-minute volume tracking — LEVELONE field 8 is cumulative DAY volume,
        # not per-bar volume.  We record the day-volume at the start of each minute
        # and compute an incremental delta so the volume histogram stays reasonable.
        self._minute_vol_start = {}  # symbol -> day volume at the start of this minute

        # Options watch list — set via update_options_watch()
        # contract_info: symbol -> { strike, side, expiry_label, weight, underlying }
        self._watch_lock     = threading.Lock()
        self._contract_info  = {}    # symbol -> metadata dict
        self._volume_cache   = {}    # symbol -> last known day volume
        self._pending_update = False # flag: watch list changed, need re-subscribe

        # Last known bid/ask/last/volume per contract. Ticks carry only the fields
        # that changed; missing ones are filled from here. Kept across watch-list
        # updates (contracts persist), cleared when the ET date changes.
        self._last_quote     = {}    # symbol -> {'bid', 'ask', 'last', 'volume'}
        self._recent_trades  = deque(maxlen=5000)    # (time, symbol, contracts): other parts of an order
        self._last_quote_day = None

    # ── Public API ──────────────────────────────────────────────────────────────

    def start(self):
        self._running = True
        self._thread  = threading.Thread(target=self._run_loop, daemon=True,
                                         name='schwab-streamer')
        self._thread.start()
        print('[STREAMER] Background thread started.')

    def stop(self):
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def update_options_watch(self, contracts: list):
        """
        Replace the options watch list with a new set of contracts.
        Contracts is a list of dicts from get_watch_contracts():
          { symbol, strike, side, expiry_label, weight, is_0dte, underlying? }
        Thread-safe — safe to call from any thread.
        """
        with self._watch_lock:
            self._contract_info = {
                c['symbol']: c for c in contracts
            }
            self._volume_cache   = {}   # reset volume baseline on new watch list
            self._pending_update = True

        syms = [c['symbol'] for c in contracts]
        print(f'[STREAMER] Options watch updated: {len(syms)} contracts')

    # ── Internal ────────────────────────────────────────────────────────────────

    def _run_loop(self):
        backoff = 5
        while self._running:
            try:
                self._connect()
                backoff = 5
            except Exception as exc:
                if not self._running:
                    break
                print(f'[STREAMER] Error: {exc}. Retrying in {backoff}s...')
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)

    def _connect(self):
        print('[STREAMER] Fetching access token...')
        token = get_access_token()
        info  = get_streamer_info(token)
        cid, corr = info['customer_id'], info['correl_id']
        print(f"[STREAMER] Connecting → {info['url']}")

        def on_open(ws):
            print('[STREAMER] Connected. Sending LOGIN...')
            ws.send(_make_request('ADMIN', 'LOGIN', 0, cid, corr, {
                'Authorization':          token,
                'SchwabClientChannel':    info['channel'],
                'SchwabClientFunctionId': info['function_id'],
            }))

        def on_message(ws, raw):
            try:
                data = json.loads(raw)
            except Exception:
                return

            # LOGIN response → subscribe after success
            for resp in data.get('response', []):
                if resp.get('service') == 'ADMIN' and resp.get('command') == 'LOGIN':
                    code = resp.get('content', {}).get('code', -1)
                    if code == 0:
                        print('[STREAMER] Login OK. Subscribing...')
                        self._subscribe_price(ws, cid, corr)
                        self._subscribe_options(ws, cid, corr)
                        self._pending_update = False
                    else:
                        print(f'[STREAMER] Login FAILED code={code}')
                elif resp.get('command') in ('SUBS', 'ADD'):
                    code = resp.get('content', {}).get('code', 0)
                    if code != 0:   # a rejected subscription used to fail silently
                        print(f"[STREAMER] {resp.get('service')} {resp.get('command')} rejected "
                              f"code={code}: {resp.get('content', {}).get('msg', '')}")

            self._handle_data(data)

            # Re-subscribe options if watch list changed while connected
            if self._pending_update and self._ws:
                self._subscribe_options(ws, cid, corr)
                self._pending_update = False

        def on_error(ws, error):
            print(f'[STREAMER] WS error: {error}')

        def on_close(ws, code, msg):
            print(f'[STREAMER] Connection closed (code={code})')

        self._ws = websocket.WebSocketApp(
            info['url'],
            on_open=on_open, on_message=on_message,
            on_error=on_error, on_close=on_close,
        )
        self._ws.run_forever(ping_interval=25, ping_timeout=10)

    def _subscribe_price(self, ws, cid, corr):
        # CHART_EQUITY — tradeable ETFs only (not cash indexes like $SPX)
        if STREAM_CHART_EQUITY:
            ws.send(_make_request('CHART_EQUITY', 'SUBS', 1, cid, corr,
                                  {'keys': ','.join(STREAM_CHART_EQUITY), 'fields': CHART_FIELDS}))

        # CHART_FUTURES — completed 1-min bars with proper OHLCV
        ws.send(_make_request('CHART_FUTURES',     'SUBS', 2, cid, corr,
                              {'keys': ','.join(STREAM_FUTURES), 'fields': CHART_FIELDS}))

        # LEVELONE — tick-by-tick last price to animate the live candle
        # one SUBS per service (a second SUBS would replace the first)
        ws.send(_make_request('LEVELONE_EQUITIES', 'SUBS', 4, cid, corr,
                              {'keys': ','.join(STREAM_LEVELONE_EQUITY + STREAM_INTERNALS),
                               'fields': LEVELONE_FIELDS}))
        ws.send(_make_request('LEVELONE_FUTURES',  'SUBS', 5, cid, corr,
                              {'keys': ','.join(STREAM_FUTURES), 'fields': FUTURES_FIELDS}))
        # recorder-only symbols, added separately (a rejection here leaves the above alone)
        ws.send(_make_request('LEVELONE_EQUITIES', 'ADD', 14, cid, corr,
                              {'keys': ','.join(STREAM_INTERNALS_EXTRA), 'fields': LEVELONE_FIELDS}))
        ws.send(_make_request('LEVELONE_FUTURES', 'ADD', 15, cid, corr,
                              {'keys': ','.join(STREAM_FUTURES_INTERNALS), 'fields': LEVELONE_FIELDS}))
        print(f'[STREAMER] Subscribed LEVELONE equities: {STREAM_LEVELONE_EQUITY}')
        print(f'[STREAMER] Subscribed CHART+LEVELONE futures: {STREAM_FUTURES}')

    def _subscribe_options(self, ws, cid, corr):
        with self._watch_lock:
            symbols = list(self._contract_info.keys())
        if not symbols:
            return
        ws.send(_make_request('LEVELONE_OPTIONS', 'SUBS', 3, cid, corr,
                              {'keys': ','.join(symbols), 'fields': OPTIONS_FIELDS}))
        print(f'[STREAMER] Subscribed LEVELONE_OPTIONS: {len(symbols)} contracts')

    def _handle_tick(self, tick: dict):
        """
        Update the live in-progress candle for a symbol on each price tick.
        Fires on_candle so the browser updates the current bar in real time.

        SPY ticks are scaled by SPY_TO_SPX_SCALE and used to animate the $SPX
        live candle between 60s REST updates. Completed SPX bars still come from
        the real REST price history — SPY is only used for intraday animation.

        LEVELONE field 8 is cumulative DAY volume, not per-minute volume.
        We track the baseline at the start of each minute and send only the
        incremental delta — otherwise the volume histogram spikes to millions
        and collapses the chart's Y-axis.
        """
        symbol   = tick['symbol']
        last     = tick['last']
        day_vol  = tick['volume']   # cumulative total for the day
        now_ms   = _floor_minute_ms()


        live = self._live_candles.get(symbol)

        if live is None or live['datetime'] != now_ms:
            # New minute — record day-volume baseline so we can compute the delta
            self._minute_vol_start[symbol] = day_vol
            open_price = live['close'] if live else last
            self._live_candles[symbol] = {
                'symbol':   symbol,
                'datetime': now_ms,
                'open':     open_price,
                'high':     last,
                'low':      last,
                'close':    last,
                'volume':   0,      # no trades yet in this new minute
                'is_final': False,
            }
        else:
            # Compute per-minute volume as delta from the start of this minute.
            # No known day volume at the minute's start (0: e.g. the first tick after a
            # reconnect carried no volume) or a lower one (session reset): count from
            # here. Otherwise the whole day's volume landed in one bar (a ~50M SPX bar
            # at 14:57 on 2026-10-12).
            baseline = self._minute_vol_start.get(symbol)
            if not baseline or day_vol < baseline:
                self._minute_vol_start[symbol] = baseline = day_vol
            min_volume = max(0, day_vol - baseline)
            live['close']  = last
            live['high']   = max(live['high'], last)
            live['low']    = min(live['low'],  last)
            live['volume'] = min_volume
            # is_final stays False — still in progress

        try:
            self.on_candle(dict(self._live_candles[symbol]))
        except Exception as exc:
            print(f'[STREAMER] on_candle error: {exc}')

    def _handle_data(self, data: dict):
        """Route one stream message's data: chart bars, level-one ticks (recorder-only
        internals split off first) and option quotes."""
        # Price candle data
        for notify in data.get('data', []):
            service = notify.get('service', '')
            if service in ('CHART_EQUITY', 'CHART_FUTURES'):
                # Official completed bar — sync live candle and fire callback
                for candle in _parse_chart(notify):
                    self._live_candles[candle['symbol']] = dict(candle)
                    try:
                        self.on_candle(candle)
                    except Exception as exc:
                        print(f'[STREAMER] on_candle error: {exc}')

            elif service in ('LEVELONE_EQUITIES', 'LEVELONE_FUTURES'):
                # internals go to the recorder only, never into candles / the chart / the ES book
                rest = []
                for item in notify.get('content', []):
                    if item.get('key') not in _INTERNALS:
                        rest.append(item)
                    elif self.on_internal_quote and ('3' in item or '8' in item):
                        try:
                            self.on_internal_quote(item['key'], _num(item.get('3')),
                                                   _num(item.get('8'), whole=True))
                        except Exception as exc:
                            print(f'[STREAMER] on_internal_quote error: {exc}')
                notify = {**notify, 'content': rest}
                if service == 'LEVELONE_FUTURES' and self.on_futures_quote:
                    for q in _parse_futures_book(notify):
                        try:
                            self.on_futures_quote(q)
                        except Exception as exc:
                            print(f'[STREAMER] on_futures_quote error: {exc}')
                for tick in _parse_levelone(notify):
                    try:
                        tick = self._merge_tick(tick)
                        if tick:
                            self._handle_tick(tick)
                    except Exception as exc:
                        print(f'[STREAMER] tick error: {exc}')

            elif service == 'LEVELONE_OPTIONS':
                for quote in _parse_options(notify):
                    try:
                        self._handle_options_quote(quote)
                    except Exception as exc:
                        print(f'[STREAMER] flow error: {exc}')

    def _merge_tick(self, tick: dict):
        """Fill a partial price tick from memory and, for futures, split each
        volume increment into buy/sell by the tick rule: an uptick is a buy, a
        downtick a sell, an unchanged price keeps the last direction."""
        sym = tick['symbol']
        m = self._tick_mem.setdefault(sym, {'last': None, 'volume': None, 'dir': 0})
        prev_last, prev_vol = m['last'], m['volume']
        last = tick['last'] if tick['last'] is not None else prev_last
        vol  = tick['volume'] if tick['volume'] is not None else prev_vol
        if last is None:
            return None
        if prev_last is not None and last != prev_last:
            m['dir'] = 1 if last > prev_last else -1
        if (sym in STREAM_FUTURES and self.on_volume_split and vol is not None
                and prev_vol is not None and vol > prev_vol):
            dv     = vol - prev_vol
            minute = _floor_minute_ms()
            acc    = self._vol_split.setdefault(sym, {})
            b      = acc.setdefault(minute, [0.0, 0.0])
            if m['dir'] > 0:
                b[0] += dv
            elif m['dir'] < 0:
                b[1] += dv
            else:                       # no direction yet: split evenly
                b[0] += dv / 2
                b[1] += dv / 2
            for k in [k for k in acc if k < minute - 3_600_000]:
                del acc[k]
            try:
                self.on_volume_split(sym, minute, b[0], b[1])
            except Exception as exc:
                print(f'[STREAMER] on_volume_split error: {exc}')
        m['last'], m['volume'] = last, vol      # volume drops at the session reset: no split then
        return {'symbol': sym, 'last': last, 'volume': vol if vol is not None else 0}

    def _handle_options_quote(self, quote: dict):
        """
        Called on every LEVELONE_OPTIONS tick.
        1. Fires on_options_quote for live GEX computation (every tick).
        2. Compares volume to baseline and fires on_flow_alert when threshold crossed.
        """
        symbol  = quote['symbol']
        traded  = quote['volume'] is not None   # volume only arrives when it changed

        with self._watch_lock:
            meta = self._contract_info.get(symbol)
            if meta is None:
                return   # not in our watch list

            today = datetime.now(_ET).date()
            if self._last_quote_day != today:
                self._last_quote_day = today
                self._last_quote     = {}
            known = self._last_quote.setdefault(symbol, {})
            before = (known.get('bid'), known.get('ask'))   # the quote a trade on this tick hit
            for field in ('bid', 'ask', 'last', 'volume', 'bid_size', 'ask_size', 'last_size'):
                if quote.get(field) is not None:
                    known[field] = quote[field]
            quote = {'symbol': symbol,
                     'bid':    known.get('bid', 0.0),
                     'ask':    known.get('ask', 0.0),
                     'last':   known.get('last', 0.0),
                     'volume': known.get('volume'),
                     'bid_size':  known.get('bid_size'),
                     'ask_size':  known.get('ask_size'),
                     'last_size': known.get('last_size')}

            prev_vol = self._volume_cache.get(symbol)
            if traded:
                self._volume_cache[symbol] = quote['volume']

        # ── Live GEX: fire on every tick, with gaps filled from memory ───────
        if self.on_options_quote:
            try:
                self.on_options_quote(dict(quote))
            except Exception as exc:
                print(f'[STREAMER] on_options_quote error: {exc}')

        if not traded or prev_vol is None:
            return   # quote-only tick, or first data point — establish baseline, don't alert yet

        delta = quote['volume'] - prev_vol
        if delta <= 0:
            return
        now = time.time()
        self._recent_trades.append((now, symbol, delta))

        weighted = delta * meta['weight']
        if weighted < ALERT_THRESHOLD:
            return

        # Direction with confidence tier, against the quote standing BEFORE the trade (the
        # quote on this tick has often moved already: tested on 10 days of ticks, judging
        # by it lost all link with SPX, -0.05 same-minute corr vs +0.63):
        #   certain  — last at/outside bid-ask
        #   likely   — last within 20% of spread from bid or ask
        #   unknown  — true mid print, or more than a spread outside the quote (usually
        #              one leg of a multi-leg order, priced as a package), omit
        bid, ask = before
        last = quote['last']
        direction          = None
        direction_certain  = False
        if bid is not None and ask is not None and last > 0 and ask > 0 and bid < ask:
            spread = ask - bid
            if last > ask + spread + EPS or last < bid - spread - EPS:
                pass                                   # a package leg: leave as None
            elif last >= ask:
                direction, direction_certain = 'BUY',  True
            elif last <= bid:
                direction, direction_certain = 'SELL', True
            elif last >= ask - spread * 0.20:
                direction, direction_certain = 'BUY',  False
            elif last <= bid + spread * 0.20:
                direction, direction_certain = 'SELL', False
            # else: true mid — leave as None

        # Underlying symbol — strip option suffix (e.g. "SPY   260522C..." → "SPY")
        underlying = meta.get('underlying') or symbol[:3].strip()
        if self.on_flow_alert:
            alert = {
                'time':              int(now),
                'symbol':            symbol,
                'underlying':        underlying,
                'strike':            meta['strike'],
                'side':              meta['side'],
                'expiry_label':      meta['expiry_label'],
                'is_0dte':           meta.get('is_0dte', False),
                'volume_delta':      delta,
                'weighted_delta':    weighted,
                'last':              quote['last'],
                'bid':               bid if bid is not None else quote['bid'],   # the quote it was judged on
                'ask':               ask if ask is not None else quote['ask'],
                'direction':         direction,
                'direction_certain': direction_certain,
                'delta':             meta.get('delta', 0.50),
                'oi':                meta.get('oi', 0),
                'last_size':         quote['last_size'],
                'known':             False,      # the pages show a direction only when this is True
            }
            if direction_certain and side_known(last, bid, ask, quote['last_size'], delta) and not self._other_part(now, symbol, delta):
                # nothing else so far: its other part may still come through
                threading.Timer(PART_SEC, self._send_alert, (alert, now)).start()
            else:
                self._send_alert(alert)

    def _other_part(self, at: float, symbol: str, contracts: int) -> bool:
        """Did another contract trade a like size (PART_SHARE of it or more) within PART_SEC of `at`?"""
        return any(abs(t - at) <= PART_SEC and s != symbol and n >= PART_SHARE * contracts
                   for t, s, n in list(self._recent_trades))

    def _send_alert(self, alert: dict, at: float | None = None):
        if at is not None:
            alert['known'] = not self._other_part(at, alert['symbol'], alert['volume_delta'])
        try:
            self.on_flow_alert(alert)
        except Exception as exc:
            print(f'[STREAMER] on_flow_alert error: {exc}')
