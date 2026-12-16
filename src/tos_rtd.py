"""
thinkorswim RTD (Real-Time Data) client: bid / ask for the option contracts the live GEX loop
watches, read from the running thinkorswim (the feed Excel's =RTD("tos.rtd", ...) uses).

- tos.rtd is an in-process COM server (thinkorswim\\lib64\\RTDService.dll) registered with no
  ThreadingModel, and COM creates such an object only in the process's main single-threaded
  apartment: the first thread to enter one. Importing pythoncom puts the importing thread in
  one, here the main thread, which runs Flask and never pumps messages, so the RTD thread's
  Dispatch was handed to it and blocked forever (every log 9/11-12/15 stops at "[RTD] Thread
  started"). So this module puts the main thread in the multithreaded apartment
  (sys.coinit_flags = 0, before pythoncom is first imported), and the RTD thread's own
  apartment becomes the main one.
- Late-bound calls don't reach thinkorswim's methods ('NoneType' object is not callable); its
  type library (RTDServerLib) gives them their DISPIDs.
- ServerStart gets a Python IRTDUpdateEvent; quotes are polled with RefreshData every ~100 ms
  (thinkorswim doesn't call UpdateNotify on it). Thread-safe _quotes, read via get_quote().

Option symbol format: .SPXW261216C6850
"""

import atexit
import sys
import threading
import time
import winreg

if 'pythoncom' not in sys.modules:
    sys.coinit_flags = 0        # the importing (main) thread joins the MTA: see above
import pythoncom                # noqa: E402
import win32com.client          # noqa: E402
import win32com.server.util     # noqa: E402

_TYPELIB = ('{BA792DC8-807E-43E3-B484-47465D82C4D1}', 0, 1, 0)   # thinkorswim's RTDServerLib
_PROBE_TOPIC = 1               # topic ids are indexes into an array thinkorswim sizes 200,000
STALE_SEC = 5.0                # a quote unchanged this long is left to Schwab's
_MAX_TOPIC = 199_000           # (2,000,000,000 made it throw ArrayIndexOutOfBounds in a dialog)


class _UpdateEvent:
    """IRTDUpdateEvent for ServerStart (thinkorswim doesn't call it: quotes are polled)."""
    _public_methods_ = ['UpdateNotify', 'Disconnect']
    _public_attrs_ = ['HeartbeatInterval']
    HeartbeatInterval = -1

    def UpdateNotify(self):
        pass

    def Disconnect(self):
        pass


def _value(v):
    """ConnectData's answer through the type library is (value, new values?): the value."""
    return v[0] if isinstance(v, tuple) and v else v


def _refresh_pairs(r) -> list:
    """RefreshData's answer as [(topic id, value)]: a 2 x n array (ids, values), alone or
    followed by the topic count, as pywin32 returns it."""
    if isinstance(r, tuple) and len(r) == 2 and isinstance(r[1], int):
        r = r[0]
    if not r or len(r) != 2:
        return []
    return list(zip(r[0], r[1]))


# ── Public quote store ────────────────────────────────────────────────────────

_quotes: dict[str, dict] = {}
_quotes_lock = threading.Lock()

# ── Internal state ────────────────────────────────────────────────────────────

_thread: threading.Thread | None = None
_running   = False
_pending_symbols: set[str] = set()
_pending_lock    = threading.Lock()
_available: bool | None = None

# ── Toggle state ──────────────────────────────────────────────────────────────
_enabled     = True
_connected   = False
_quote_count = 0


# ── Symbol conversion ─────────────────────────────────────────────────────────

def _tos_symbol(expiry_date: str, side: str, strike: float,
                underlying: str = 'SPX') -> str:
    y, m, d = expiry_date.split('-')
    yymmdd  = y[2:] + m + d
    cp      = 'C' if side == 'call' else 'P'
    k       = int(strike) if strike == int(strike) else strike
    return f'.{underlying}{yymmdd}{cp}{k}'


def contract_to_tos(contract: dict) -> str:
    occ        = contract.get('symbol', '')
    underlying = occ[:6].strip() if occ else contract.get('underlying', 'SPX')
    return _tos_symbol(
        expiry_date=contract['expiry_date'],
        side=contract['side'],
        strike=contract['strike'],
        underlying=underlying,
    )


# ── Public API ────────────────────────────────────────────────────────────────

def is_available() -> bool:
    global _available
    if _available is not None:
        return _available
    try:
        winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, 'tos.rtd')
        _available = True
    except (FileNotFoundError, OSError):
        _available = False
    return _available


def is_enabled() -> bool:   return _enabled
def get_quote(tos_symbol: str, now: float | None = None) -> tuple[float, float]:
    """(bid, ask), or (0, 0) when thinkorswim hasn't changed it for STALE_SEC: the caller
    falls back to Schwab's quote, so a closed or frozen thinkorswim can't hold the live GEX
    on old prices (RefreshData only reports changes, so a quiet contract falls back too)."""
    with _quotes_lock:
        q = _quotes.get(tos_symbol, {})
        if (now or time.time()) - q.get('t', 0.0) > STALE_SEC:
            return 0.0, 0.0
        return q.get('bid', 0.0), q.get('ask', 0.0)

def toggle() -> dict:
    global _enabled
    _enabled = not _enabled
    print(f'[RTD] {"Enabled" if _enabled else "Disabled"} by user')
    return get_status()

def get_status() -> dict:
    return {'registered': is_available(), 'connected': _connected,
            'enabled': _enabled, 'quote_count': _quote_count}

def add_symbols(tos_symbols: list[str]):
    with _pending_lock:
        for s in tos_symbols:
            if s not in _quotes:
                _pending_symbols.add(s)

def start():
    global _thread, _running
    if not is_available():
        print('[RTD] tos.rtd not in registry')
        return
    if _thread and _thread.is_alive():
        return
    _running = True
    _thread = threading.Thread(target=_rtd_thread_main, name='tos-rtd', daemon=True)
    _thread.start()
    print('[RTD] Thread started')

def stop(wait: float = 0.0):
    """Stop polling; with wait, let the thread disconnect from thinkorswim first (a process
    that exits while the thread is inside ServerTerminate / CoUninitialize dies in the RTD
    DLL with an R6025 'pure virtual function call' dialog, which also blocks the exit)."""
    global _running
    _running = False
    if wait and _thread is not None and _thread.is_alive():
        _thread.join(wait)


atexit.register(stop, 5.0)


# ── COM thread ────────────────────────────────────────────────────────────────

def _try_connect():
    """thinkorswim's RTD server, started, or None (logged). Runs on the RTD thread."""
    try:
        from win32com.client import gencache
        lib = gencache.EnsureModule(*_TYPELIB)
        raw = win32com.client.Dispatch('tos.rtd')
        rtd = lib.IRtdServer(raw._oleobj_.QueryInterface(pythoncom.IID_IDispatch)) if lib else raw
        rtd.ServerStart(win32com.server.util.wrap(_UpdateEvent()))
        probe = _value(rtd.ConnectData(_PROBE_TOPIC, ['LAST', 'SPX'], True))   # kept: disconnecting it stalled the feed
        print(f'[RTD] thinkorswim RTD started (SPX last {probe!r} on connect)')
        return rtd
    except Exception as e:
        print(f'[RTD] connect failed: {e}')
        return None


def _rtd_thread_main():
    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    global _connected, _running

    rtd = None
    while _running and rtd is None:
        rtd = _try_connect()
        if rtd:
            _connected = True
            print('[RTD] Connected — starting quote polling')
        else:
            _connected = False
            print('[RTD] not connected: retrying in 15 s')
            for _ in range(150):
                if not _running: break
                pythoncom.PumpWaitingMessages()
                time.sleep(0.1)

    if rtd is None:
        return

    topic_id  = _PROBE_TOPIC + 1
    topic_map: dict[int, tuple[str, str]] = {}
    subscribed: set[str] = set()

    def _subscribe_batch(symbols):
        nonlocal topic_id
        for sym in symbols:
            if sym in subscribed:
                continue
            if topic_id + 2 > _MAX_TOPIC:
                print('[RTD] topic ids used up: no more symbols this run')
                return
            for field, fname in [('bid', 'BID'), ('ask', 'ASK')]:
                try:
                    val = _value(rtd.ConnectData(topic_id, [fname, sym], True))
                    topic_map[topic_id] = (sym, field)
                    topic_id += 1
                    if val is not None:
                        try:
                            fval = float(val)
                            if fval > 0:
                                with _quotes_lock:
                                    q = _quotes.setdefault(sym, {})
                                    q[field], q['t'] = fval, time.time()
                        except (TypeError, ValueError):
                            pass
                except Exception as e:
                    print(f'[RTD] ConnectData {sym}/{fname}: {e}')
            subscribed.add(sym)

    while _running:
        pythoncom.PumpWaitingMessages()

        with _pending_lock:
            new_syms = list(_pending_symbols - subscribed)
            _pending_symbols.clear()
        if new_syms:
            _subscribe_batch(new_syms)

        if not topic_map:
            time.sleep(0.1)
            continue

        try:
            pairs = _refresh_pairs(rtd.RefreshData(0))
            if pairs:
                with _quotes_lock:
                    for tid, val in pairs:
                        if tid not in topic_map or val is None:
                            continue
                        sym, field = topic_map[tid]
                        try:
                            fval = float(val)
                            if fval > 0:
                                q = _quotes.setdefault(sym, {})
                                q[field], q['t'] = fval, time.time()
                        except (TypeError, ValueError):
                            pass
                    global _quote_count
                    _quote_count = sum(1 for q in _quotes.values() if q)
        except Exception as e:
            print(f'[RTD] RefreshData error: {e}')
            _connected = False
            break

        time.sleep(0.1)

    _connected = False
    try:
        rtd.ServerTerminate()
    except Exception:
        pass
    # no CoUninitialize: it unloads RTDService.dll while thinkorswim's own threads in it are
    # still winding down, and the process dies in an R6025 'pure virtual function call' dialog
    print('[RTD] Thread stopped')
