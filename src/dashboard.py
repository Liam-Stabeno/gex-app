"""
dashboard.py — GEX Dashboard entry point.

Orchestrates startup: syncs price history, loads persisted state, fetches
initial GEX data, starts background threads and WebSocket streamer, then
serves the Flask app.

Modules:
    sse           — SSE client broadcasting
    flow_alerts   — daily flow alert persistence
    delta_flow    — cumulative dealer delta tracking
    background    — GEX/price refresh loops + streamer callbacks
    routes        — Flask API route handlers
"""

import logging
import os
import sys
import threading
import time
from flask import Flask
from gex import get_access_token, SchwabAuthError
from price_history import sync_symbol
from streamer import SchwabStreamer
from log_setup import setup_logging
import delta_flow
import flow_alerts
import flow_burst
import sse
import background
import key_dates
import market_recorder
import rolling_profile
import routes
import strike_flow
import tos_rtd

# ── App ───────────────────────────────────────────────────────────────────────

app = Flask(__name__, template_folder='../templates')
# Re-read templates when they change: a page fix shows on a browser refresh instead
# of needing an app restart mid-session (the check is one file stat per page load).
app.config['TEMPLATES_AUTO_RELOAD'] = True
from rolling_profile import rolling_bp  # rolling profile (install_rolling_profile.py)
app.register_blueprint(rolling_bp)  # rolling profile (install_rolling_profile.py)

# ── Constants ─────────────────────────────────────────────────────────────────

SYMBOLS              = ['$SPX']                    # GEX symbols
PRICE_SYMBOLS        = ['$SPX', '/ES']   # price symbols synced from REST (VIX removed: Schwab
                                         # returned no candles and nothing displayed it)
REFRESH_INTERVAL     = 60               # GEX refresh cadence (seconds)
PRICE_SYNC_INTERVAL  = 60              # price sync cadence (seconds)

# ── Shared state ──────────────────────────────────────────────────────────────

cache                = {}
candle_cache         = {}
cache_lock           = threading.Lock()
csv_lock             = threading.Lock()
_gex_watch_by_symbol = {}
_gex_watch_lock      = threading.Lock()

# ── Route registration ────────────────────────────────────────────────────────

routes.init(cache, candle_cache, cache_lock)
routes.register(app)

# ── Startup ───────────────────────────────────────────────────────────────────

def _log_console_event(event: int) -> bool:
    """Record why Windows is ending the app (it exited 0xC000013A with nothing in the
    log on 2026-10-10). False lets the default handler go on and end the process."""
    names = {0: 'Ctrl+C', 1: 'Ctrl+Break', 2: 'console window closed',
             5: 'user logged off', 6: 'system shutdown'}
    print(f"[EXIT] Windows console event: {names.get(event, event)} — app stopping", flush=True)
    return False


def _hide_console() -> bool:
    """Hide this app's console window unless GEX_SHOW_CONSOLE=1 (start.bat sets it).
    Closing that window ends the app: on 2026-10-10 it stopped 3 times, each logged as
    'console window closed'. Output still goes to logs/app_<date>.log."""
    if os.environ.get('GEX_SHOW_CONSOLE') == '1':
        return False
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
            return True
    except Exception:
        pass
    return False


def _alert(message: str):
    """A Windows message box: with the console hidden, nobody would see a printed
    banner or answer an 'input()' prompt (it would wait forever, invisibly)."""
    print(message)
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, message, 'GEX Dashboard', 0x10 | 0x10000 | 0x40000)
    except Exception:
        pass


def _keep_awake() -> bool:
    """Ask Windows not to sleep from idleness while the dashboard runs (this thread holds
    the request; it ends with the process). The evening history pull takes ~2 h: on
    2026-10-20 the PC slept at 18:12 ET in the middle of it. A manual sleep, closing the
    lid or the power button still work."""
    if sys.platform != 'win32':
        return False
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))


if __name__ == '__main__':
    import single_instance
    if not single_instance.acquire():
        # e.g. start.bat while the hidden scheduled copy runs: just show the dashboard
        print("GEX Dashboard is already running — opening it in the browser.\n"
              "To restart it, run restart.bat.")
        import webbrowser
        webbrowser.open('http://127.0.0.1:5000')
        sys.exit(0)
    setup_logging()
    rolling_profile.RECORD_CHAINS = True     # only the dashboard snapshots chains (not scripts)
    console_hidden = _hide_console()
    try:
        import win32api
        win32api.SetConsoleCtrlHandler(_log_console_event, True)
    except Exception as e:   # pywin32 missing: just no exit reason in the log
        print(f"[EXIT] console event logging unavailable: {e}")
    print("Starting GEX Dashboard..." + (" (console hidden; output in logs/)" if console_hidden else ""))
    print("Keeping the PC awake while the dashboard runs" if _keep_awake() else "[warn] couldn't ask Windows to stay awake")

    # Sync price history from Schwab REST API
    print("\nSyncing price history...")
    # Login expired: gex.py has opened the Schwab login window. Wait for it, then carry
    # on (it used to exit and leave you to find reauth.bat and restart by hand).
    token = None
    while token is None:
        try:
            token = get_access_token()
        except SchwabAuthError:
            print("Waiting for the Schwab login (log in in the window that opened)...")
            time.sleep(15)
    background.renew_login_if_old()     # e.g. the after-close prompt was missed
    for symbol in PRICE_SYMBOLS:
        try:
            # Memory holds only recent days (all of /ES was 780k candles, ~300 MB);
            # replay of older days reads the file (routes.api_price).
            candles = background.recent_candles(sync_symbol(symbol, token))
            with cache_lock:
                candle_cache[symbol] = candles
            print(f"  {symbol}: {len(candles)} candles loaded")
        except Exception as e:
            print(f"  [ERROR] {symbol} sync failed: {e}")

    # Restore persisted state
    delta_flow.set_sse_push(sse.push)
    delta_flow.load_today()
    flow_alerts.load_today()

    # Wire background module with shared state
    _streamer_ref = [None]
    background.init(
        cache=cache, candle_cache=candle_cache, cache_lock=cache_lock,
        csv_lock=csv_lock, streamer_ref=_streamer_ref,
        gex_watch=_gex_watch_by_symbol, gex_watch_lock=_gex_watch_lock,
        symbols=SYMBOLS, price_symbols=PRICE_SYMBOLS,
        refresh_interval=REFRESH_INTERVAL, price_sync_interval=PRICE_SYNC_INTERVAL,
    )

    # Initial GEX fetch
    print("\nFetching initial GEX data...")
    for symbol in SYMBOLS:
        background.refresh_gex(symbol)

    # Start TOS RTD if available (backup option quotes for the live GEX)
    tos_rtd.start()

    # Start background threads
    threading.Thread(target=background.gex_loop,      daemon=True).start()
    threading.Thread(target=background.price_loop,    daemon=True).start()
    threading.Thread(target=background.live_gex_loop, daemon=True).start()
    threading.Thread(target=background.daily_jobs_loop, daemon=True).start()
    threading.Thread(target=flow_burst.loop, daemon=True).start()                # flags bursts of 0DTE flow
    threading.Thread(target=market_recorder.flush_loop, daemon=True).start()   # model-training data
    threading.Thread(target=market_recorder.full_chain_loop, daemon=True).start()  # every expiration, 15 min
    threading.Thread(target=background.option_history_loop, daemon=True).start()  # Schwab option/price history
    threading.Thread(target=background.live_history_loop, daemon=True).start()    # VIX1D through the session
    threading.Thread(target=strike_flow.warm, daemon=True).start()                # the /flow page's first read
    threading.Thread(target=key_dates.warm, daemon=True).start()                  # the GEX panel's red days, built once

    # Start WebSocket streamer
    _streamer = SchwabStreamer(
        on_candle=background.on_streamer_candle,
        on_flow_alert=background.on_flow_alert,
        on_options_quote=background.on_options_quote,
        on_volume_split=background.on_volume_split,
        on_futures_quote=background.on_futures_quote,
        on_internal_quote=background.on_internal_quote,
    )
    _streamer_ref[0] = _streamer
    _streamer.start()

    # Open Chrome once Flask is ready
    import threading as _t
    def _open_browser():
        time.sleep(1.5)
        import webbrowser
        try:
            webbrowser.get('chrome').open('http://127.0.0.1:5000')
        except webbrowser.Error:
            webbrowser.open('http://127.0.0.1:5000')
    _t.Thread(target=_open_browser, daemon=True).start()

    print("\nDashboard running at http://127.0.0.1:5000")
    # Request lines (~14k a day, mostly the browser polling) only when they fail
    logging.getLogger('werkzeug').setLevel(logging.WARNING)
    try:
        app.run(debug=False, port=5000, threaded=True)
    except Exception as e:
        import traceback
        print(f"[FATAL] Flask crashed: {e}")
        traceback.print_exc()
        if console_hidden:
            _alert(f'GEX Dashboard stopped: {e}\n\nDetails are in logs\\app_<date>.log. '
                   'restart.bat starts it again.')
        else:
            input("Press Enter to exit...")
