"""
routes.py — Flask API route handlers.

All @app.route endpoints. Registered on the app via register(app) called
from dashboard.py at startup. Reads from shared cache dicts injected via init().

Public API:
    init(cache, candle_cache, cache_lock)  — inject shared state at startup
    register(app)                          — register all routes on the Flask app
"""

import os
import time
from datetime import datetime
from queue import Queue, Empty
from zoneinfo import ZoneInfo
from flask import g, request, jsonify, render_template, Response, stream_with_context

import delta_flow
import flow_alerts
import flow_burst
import sse
import tos_rtd

ET = ZoneInfo('America/New_York')

# Shared state — injected via init()
_cache        = None
_candle_cache = None
_cache_lock   = None


def init(cache, candle_cache, cache_lock):
    global _cache, _candle_cache, _cache_lock
    _cache        = cache
    _candle_cache = candle_cache
    _cache_lock   = cache_lock


SLOW_REQUEST_SEC = 0.5


def _thread_cpu(tid) -> float | None:
    """A thread's kernel + user CPU seconds (Windows GetThreadTimes), None elsewhere."""
    if os.name != 'nt' or not tid:
        return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenThread(0x0800, False, tid)          # THREAD_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetThreadTimes(h, *(ctypes.byref(x) for x in ft)):
            return None
        sec = lambda x: ((x.dwHighDateTime << 32) | x.dwLowDateTime) / 1e7
        return round(sec(ft[2]) + sec(ft[3]), 3)
    finally:
        k32.CloseHandle(h)


def register(app):
    """Attach all routes to the Flask app instance."""

    @app.before_request
    def _clock_in():
        g.t0 = time.perf_counter()

    @app.after_request
    def _log_slow(resp):
        """A request that held a server thread SLOW_REQUEST_SEC or more goes in the log: the
        Python work behind it slows every other thread (the stream, the 2 s GEX pushes)."""
        dt = time.perf_counter() - g.get('t0', time.perf_counter())
        if dt >= SLOW_REQUEST_SEC and request.path != '/api/stream':
            print(f'[slow request] {request.full_path.rstrip("?")} {dt:.2f} s')
        return resp

    def _req_day():
        """?date=YYYY-MM-DD -> date, None when absent; raises ValueError when malformed."""
        d = request.args.get('date')
        return datetime.strptime(d, '%Y-%m-%d').date() if d else None

    @app.route('/api/history_days')
    def api_history_days():
        """Days with saved data for replay, newest first."""
        import gex_stats
        return jsonify(gex_stats.history_days('SPX'))

    @app.route('/research')
    def research_report():
        """The latest weekly research report (research.py), or ?date=<its Friday>."""
        import research
        try:
            text = research.report_text(_req_day())
        except ValueError:
            return 'date must be YYYY-MM-DD', 400
        return Response(text or 'No weekly research report yet.', mimetype='text/plain')

    @app.route('/api/charm_map/<symbol>')
    def api_charm_map(symbol):
        """A saved day's charm maps (default today): per minute the flow at price, the nearest
        pull and split, and with &full=1 the whole map and its 0DTE book."""
        import charm_map
        try:
            day = _req_day() or datetime.now(ET).date()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        lines = charm_map.load_day(day.isoformat(), symbol.upper().replace('$', ''))
        if request.args.get('full'):
            return jsonify(lines)
        at = lambda x: x['flow'][len(x['flow']) // 2] if x.get('flow') else None
        return jsonify([{'ts': x['ts'], 'src': x.get('src'), 'spot': x['spot'], 'flow': at(x),
                         'pull': (x['pull'] or [None])[0], 'split': (x['split'] or [None])[0]} for x in lines])

    @app.route('/api/heatmap_reliability/<symbol>')
    def api_heatmap_reliability(symbol):
        """How the heatmap's bright bands did per gamma regime, from the scorecard."""
        import gex_stats
        return jsonify(gex_stats.heatmap_reliability(symbol.upper().replace('$', '')))

    @app.route('/')
    def index():
        return render_template('dashboard.html')

    @app.route('/flow')
    def flow_page():
        """Today's 0DTE flow by strike: bought vs sold, IV, price (strike_flow.py)."""
        return render_template('flow.html')

    @app.route('/big_picture')
    def big_picture_page():
        """SPX's daily candles with the areas where past days line up (big_picture.py)."""
        return render_template('big_picture.html')

    @app.route('/api/big_picture/<symbol>')
    def api_big_picture(symbol):
        """Every session's [date, open, high, low, close] and the newest saved areas; with
        ?intraday=1 the sessions in 15-minute candles instead; with ?last=1 only today so far:
        both ways, what it adds to the areas, and their date (asked every second in a session)."""
        import big_picture
        symbol = symbol.upper().replace('$', '')
        if symbol != 'SPX':
            return jsonify({'error': 'SPX only'}), 404
        with _cache_lock:
            minutes = list(_candle_cache.get('$SPX', []))
        now = datetime.now(ET)
        today = now.date()
        if request.args.get('intraday'):
            return jsonify(big_picture.intraday('$SPX', minutes, today))
        areas = big_picture.latest_areas(symbol)
        if request.args.get('last'):
            return jsonify({'bar': big_picture.today_bar(minutes, today), 'steps': big_picture.today_steps(minutes, today),
                            'asof': areas and areas['asof'], 'live': big_picture.in_session(now),
                            'areas_today': big_picture.today_in_areas(areas, minutes, today)})
        return jsonify({'bars': big_picture.daily('$SPX', minutes, today), 'areas': areas})

    @app.route('/api/strike_flow/<symbol>')
    def api_strike_flow(symbol):
        """0DTE contracts bought / sold by strike, IV and price by minute, for today or ?date=,
        as of ?at=HH:MM (ET) or now. ?band= points either side of spot (default 80)."""
        import strike_flow
        if symbol.upper().replace('$', '') != 'SPX':
            return jsonify({'error': 'SPX only'}), 404
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        at = request.args.get('at')
        try:
            if at:
                datetime.strptime(at, '%H:%M')
        except ValueError:
            return jsonify({'error': 'at must be HH:MM (ET)'}), 400
        band = min(max(request.args.get('band', 80.0, type=float), 20.0), 300.0)
        with _cache_lock:
            spot = (_cache.get('$SPX') or {}).get('spot')
        return jsonify(strike_flow.get(day, spot=spot, band=band, at=at))

    @app.route('/api/gex/<symbol>')
    def api_gex(symbol):
        key = f'${symbol}' if symbol == 'SPX' else f'/{symbol}' if symbol == 'ES' else symbol
        with _cache_lock:
            data = _cache.get(key) or _cache.get(symbol)
        if not data:
            return jsonify({'error': 'No data yet'}), 202
        return jsonify(data)

    @app.route('/api/volume_split/<symbol>')
    def api_volume_split(symbol):
        """Futures buy/sell volume per minute (tick rule), today and the previous day."""
        from background import load_volume_split
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        return jsonify(load_volume_split(symbol.upper().replace('/', ''), day=day))

    @app.route('/api/reauth', methods=['POST'])
    def api_reauth():
        """The Schwab login buttons (the dashboard's login banner, the desktop control panel):
        open the login window, as reauth.bat does."""
        from gex import request_reauth
        return jsonify({'opened': request_reauth(manual=True)})

    @app.route('/api/gex_heatmap/<symbol>')
    def api_gex_heatmap(symbol):
        """A day's net GEX by strike over time (default today) for the gamma-zone heatmap,
        with any minutes tools/rebuild_gex_grid.py rebuilt for when the app wasn't running."""
        import gex_stats
        day = None
        if request.args.get('date'):
            try:
                day = datetime.strptime(request.args['date'], '%Y-%m-%d').date()
            except ValueError:
                return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        return jsonify(gex_stats.load_heatmap(symbol.upper().replace('$', ''), day=day, rebuilt=True, red=2))

    @app.route('/api/gex_by_expiry/<symbol>')
    def api_gex_by_expiry(symbol):
        """GEX per strike for each expiration after today's (60 s chain refresh), for the
        horizon panel: it adds up the expirations through the one picked, plus live 0DTE."""
        import background
        sym = symbol.upper().replace('$', '')
        return jsonify(background._gex_by_exp.get(sym) or {'exp': [], 'strikes': [], 'gex': []})

    @app.route('/api/login_warning')
    def api_login_warning():
        """The banner's text while the Schwab login needs renewing, else null."""
        import background
        return jsonify({'text': background.login_warning()})

    @app.route('/api/key_dates/<symbol>')
    def api_key_dates(symbol):
        """Red days (opex, month / quarter end, FOMC, CPI, jobs) for the next ~4 months,
        and dealer positioning into the next two of them (key_dates.py)."""
        import key_dates
        return jsonify(key_dates.summary(n=2))

    @app.route('/api/predictions/<symbol>')
    def api_predictions(symbol):
        """Prediction scoreboard: what GEX predicted every 15 min, graded against SPX over
        every recorded day and today live (predictions.py)."""
        import predictions
        return jsonify(predictions.summary())

    @app.route('/api/gamma_levels/<symbol>')
    def api_gamma_levels(symbol):
        """Walls, trapdoor, squeeze, support/resistance, air pockets, brakes at spot.
        ?date=&steps=1: a list of them at every snapshot of that day, for the replay."""
        import gex_stats
        mode = request.args.get('mode', 'all')
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        if request.args.get('steps'):
            return jsonify(gex_stats.gamma_level_steps(mode, symbol.upper().replace('$', ''), day=day))
        if day is not None and day != datetime.now(ET).date():      # replay: that day's own spot
            return jsonify(gex_stats.current_gamma_levels(None, mode, symbol.upper().replace('$', ''), day=day))
        key = f'${symbol}' if symbol == 'SPX' else symbol
        with _cache_lock:
            spot = (_cache.get(key) or {}).get('spot')
        if not spot:
            return jsonify(None)
        from background import live_0dte
        sym = symbol.upper().replace('$', '')
        return jsonify(gex_stats.current_gamma_levels(float(spot), mode, sym, live=live_0dte(sym)))

    @app.route('/api/expected_move/<symbol>')
    def api_expected_move(symbol):
        """Typical distance to the close for the current GEX regime, from saved history."""
        import gex_stats
        key = f'${symbol}' if symbol == 'SPX' else symbol
        with _cache_lock:
            data = _cache.get(key) or {}
        if data.get('total_gex') is None or data.get('last_session'):
            return jsonify(None)
        return jsonify(gex_stats.expected_move_now(data['total_gex']))

    @app.route('/api/gex_levels/<symbol>')
    def api_gex_levels(symbol):
        """Today's level history (flip, walls, pin, true pin) for the trail charts."""
        from background import load_level_history
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        return jsonify(load_level_history(symbol.upper().replace('$', ''), day))

    @app.route('/api/price/<symbol>')
    def api_price(symbol):
        from datetime import time as dtime
        key = f'${symbol}' if symbol == 'SPX' else f'/{symbol}' if symbol == 'ES' else symbol
        with _cache_lock:
            candles = list(_candle_cache.get(key, []))

        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        if day is not None:
            from datetime import timedelta
            start_ms = int(datetime.combine(day, dtime(0, 0), ET).timestamp() * 1000)
            if not candles or candles[0]['datetime'] > start_ms:
                # older than the in-memory window: read just that day from the file
                from price_history import load_range
                end_ms = int(datetime.combine(day + timedelta(days=1), dtime(0, 0), ET).timestamp() * 1000)
                candles = load_range(key, start_ms, end_ms)
            sel = []
            for c in candles:
                dt = datetime.fromtimestamp(c['datetime'] / 1000, tz=ET)
                if dt.date() == day and (symbol == 'ES' or dtime(9, 30) <= dt.time() <= dtime(16, 0)):
                    sel.append(c)
            candles = sel
        elif symbol == 'ES':
            cutoff_ms = (time.time() - 2 * 86400) * 1000
            candles = [c for c in candles if c['datetime'] >= cutoff_ms]
        else:
            market_open  = dtime(9, 30)
            market_close = dtime(16, 0)
            by_date: dict = {}
            for c in candles:
                dt = datetime.fromtimestamp(c['datetime'] / 1000, tz=ET)
                if market_open <= dt.time() <= market_close:
                    by_date.setdefault(dt.date(), []).append(c)
            if by_date:
                recent_dates = sorted(by_date.keys())[-2:]
                candles = []
                for d in recent_dates:
                    candles.extend(by_date[d])
            else:
                candles = []

        return jsonify([{
            'time':   int(c['datetime'] / 1000),
            'open':   c['open'],
            'high':   c['high'],
            'low':    c['low'],
            'close':  c['close'],
            'volume': c['volume'],
        } for c in candles])

    @app.route('/api/saty/<symbol>')
    def api_saty(symbol):
        """For the chart's Saty indicators: the bars before its first candle (?minutes= the
        timeframe, ?before= that candle's epoch second), and the ATR levels' previous close
        and ATR in every mode, for each day from that candle's through today."""
        import saty
        key = '$SPX' if symbol == 'SPX' else f'/{symbol}' if symbol == 'ES' else symbol
        try:
            minutes, before = int(request.args['minutes']), int(request.args['before'])
            first = datetime.fromtimestamp(before, tz=ET).date()
        except (KeyError, ValueError, OverflowError, OSError):
            return jsonify({'error': 'minutes and before (epoch seconds) are needed'}), 400
        if minutes not in saty.MINUTES:
            return jsonify({'error': f'minutes must be one of {saty.MINUTES}'}), 400
        return jsonify({'bars': saty.warmup_bars(key, minutes, before * 1000),
                        'days': saty.prior_periods(key, first, datetime.now(ET).date())})

    @app.route('/api/all')
    def api_all():
        with _cache_lock:
            return jsonify(list(_cache.values()))

    def rtd_status(status: dict) -> dict:
        """The thinkorswim link plus the source the live GEX runs on (None: neither is live)."""
        import background
        return {**status, 'source': background.live_quote_source()}

    @app.route('/api/rtd/status')
    def api_rtd_status():
        return jsonify(rtd_status(tos_rtd.get_status()))

    @app.route('/api/rtd/toggle', methods=['POST'])
    def api_rtd_toggle():
        return jsonify(rtd_status(tos_rtd.toggle()))

    @app.route('/api/wake', methods=['GET', 'POST'])
    def api_wake():
        """The WAKE PC switch: the 'GEXDashboard Wake' task that wakes the PC before the
        app's daily start (wake_task.py). POST takes JSON {"on": true|false} only (a page on
        another site can't send that without the browser asking first)."""
        import wake_task
        try:
            if request.method == 'POST':
                body = request.get_json(silent=True) if request.is_json else None
                if not isinstance(body, dict) or not isinstance(body.get('on'), bool):
                    return jsonify({'error': 'send JSON {"on": true or false}'}), 400
                return jsonify(wake_task.set_wake(body['on']))
            return jsonify(wake_task.status())
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/rtd/quotes')
    def api_rtd_quotes():
        """Debug: show all live RTD quotes (bid/ask per TOS symbol)."""
        with tos_rtd._quotes_lock:
            snapshot = dict(tos_rtd._quotes)
        rows = []
        for sym in sorted(snapshot):
            q = snapshot[sym]
            bid = q.get('bid', 0.0)
            ask = q.get('ask', 0.0)
            rows.append({'symbol': sym, 'bid': bid, 'ask': ask,
                         'mid': round((bid + ask) / 2, 4) if bid and ask else None})
        return jsonify({'count': len(rows), 'quotes': rows,
                        'status': tos_rtd.get_status()})

    @app.route('/api/debug/chain')
    def api_debug_chain():
        """Fetch a fresh SPX chain and report gamma stats — for diagnosing GEX=0."""
        from gex import get_access_token, fetch_option_chain
        token = get_access_token()
        chain = fetch_option_chain('$SPX', token, strike_count=10)
        spot  = chain.get('underlyingPrice')
        # Sample first 3 options from first expiration in callExpDateMap
        samples = []
        for exp_key, strikes in list(chain.get('callExpDateMap', {}).items())[:2]:
            for strike_str, opts in list(strikes.items())[:3]:
                if opts:
                    o = opts[0]
                    samples.append({
                        'exp': exp_key,
                        'strike': strike_str,
                        'gamma': o.get('gamma'),
                        'delta': o.get('delta'),
                        'oi':    o.get('openInterest'),
                        'bid':   o.get('bid'),
                        'ask':   o.get('ask'),
                    })
        return jsonify({'spot': spot, 'samples': samples,
                        'exp_keys': list(chain.get('callExpDateMap', {}).keys())[:10]})

    @app.route('/api/debug/price/<symbol>')
    def api_debug_price(symbol):
        """Diagnostic — returns raw candle_cache sample."""
        key = f'${symbol}' if symbol == 'SPX' else f'/{symbol}' if symbol == 'ES' else symbol
        with _cache_lock:
            candles = list(_candle_cache.get(key, []))
        if not candles:
            return jsonify({'error': 'no data', 'key': key})

        def fmt(c):
            dt = datetime.fromtimestamp(c['datetime'] / 1000, tz=ET)
            return {
                'dt_et':    dt.strftime('%Y-%m-%d %H:%M'),
                'datetime': c['datetime'],
                'time_s':   c['datetime'] // 1000,
                'open':     c['open'],  'high': c['high'],
                'low':      c['low'],   'close': c['close'],
                'volume':   c['volume'],
            }

        bodies = [abs(c['close'] - c['open']) for c in candles]
        ranges = [c['high'] - c['low'] for c in candles]
        return jsonify({
            'key':           key,
            'total_candles': len(candles),
            'first_3':       [fmt(c) for c in candles[:3]],
            'last_3':        [fmt(c) for c in candles[-3:]],
            'stats': {
                'avg_body':  round(sum(bodies) / len(bodies), 4) if bodies else 0,
                'max_body':  round(max(bodies), 4) if bodies else 0,
                'avg_range': round(sum(ranges) / len(ranges), 4) if ranges else 0,
                'price_min': round(min(c['low']  for c in candles), 2),
                'price_max': round(max(c['high'] for c in candles), 2),
                'vol_min':   min(c['volume'] for c in candles),
                'vol_max':   max(c['volume'] for c in candles),
            },
        })

    @app.route('/api/flow_alerts')
    def api_flow_alerts():
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        if day is None or day == datetime.now(ET).date():
            return jsonify(flow_alerts.get_all())
        import json as _json
        path = flow_alerts._path(day.isoformat())
        if not os.path.exists(path):
            return jsonify([])
        with open(path) as f:
            return jsonify(_json.load(f))

    @app.route('/api/flow_bursts')
    def api_flow_bursts():
        """The day's flagged bursts of 0DTE flow (flow_burst.py), today's by default."""
        try:
            day = _req_day()
        except ValueError:
            return jsonify({'error': 'date must be YYYY-MM-DD'}), 400
        return jsonify(flow_burst.get(day.isoformat() if day else None))

    @app.route('/api/delta_flow')
    def api_delta_flow():
        return jsonify(delta_flow.get_series())

    @app.route('/api/delta_flow/0dte')
    def api_delta_flow_0dte():
        return jsonify(delta_flow.get_series_0dte())

    @app.route('/api/threads')
    def api_threads():
        """CPU seconds used so far by the whole server and by each of its threads (named after
        their loops), for a sampler: the difference between two reads is each one's load."""
        import threading
        tm = os.times()
        return jsonify({'t': time.time(), 'process_cpu': round(tm.user + tm.system, 3),
                        'threads': [{'name': t.name, 'id': t.native_id, 'cpu': _thread_cpu(t.native_id)}
                                    for t in threading.enumerate()]})

    @app.route('/api/stream')
    def api_stream():
        q = Queue(maxsize=200)
        with sse.lock:
            sse.clients.append(q)

        def generate():
            try:
                yield 'data: {"type":"connected"}\n\n'
                while True:
                    try:
                        msg = q.get(timeout=25)
                        yield msg
                    except Empty:
                        yield ': keepalive\n\n'
            finally:
                with sse.lock:
                    if q in sse.clients:
                        sse.clients.remove(q)

        return Response(
            stream_with_context(generate()),
            content_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )
