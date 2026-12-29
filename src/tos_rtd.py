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
- A connection goes silent for good when a trading session ends (every day at 09:25-09:29 ET,
  12/21-12/23: still "connected", polled 10x a second, nothing arriving), while a new one gets
  quotes at once. So the feed counts as live only while quotes change (is_live), and a silent
  one is dropped and connected again while SPX options trade.
- The backup source: Schwab's stream is ahead of it, by 0.3-0.4 s on 2026-12-23 and about
  0.25 s on 12/29 (a minute each; the lead moves, 0.05 s in one half minute).

Option symbol format: .SPXW261216C6850
"""

import atexit
import sys
import threading
import time
import winreg
from datetime import datetime
from zoneinfo import ZoneInfo

if 'pythoncom' not in sys.modules:
    sys.coinit_flags = 0        # the importing (main) thread joins the MTA: see above
import pythoncom                # noqa: E402
import win32com.client          # noqa: E402
import win32com.server.util     # noqa: E402

import expiry                   # noqa: E402

_TYPELIB = ('{BA792DC8-807E-43E3-B484-47465D82C4D1}', 0, 1, 0)   # thinkorswim's RTDServerLib
_PROBE_TOPIC = 1               # topic ids are indexes into an array thinkorswim sizes 200,000
QUIET_SEC = 15.0               # no quote has changed for this long: the feed isn't live
RECONNECT_SEC = 20.0           # silent this long while options trade: connect again, waiting
RECONNECT_MAX_SEC = 600.0      # twice as long each time that brings nothing, up to this
_ET = ZoneInfo('America/New_York')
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

_quotes: dict[str, dict] = {}      # this connection's quotes: symbol -> {'bid', 'ask'}
_spx: tuple[float, float] = (0.0, 0.0)   # SPX last, time.time() of its last change
_quotes_lock = threading.Lock()

# ── Internal state ────────────────────────────────────────────────────────────

_thread: threading.Thread | None = None
_running   = False
_wanted: set[str] = set()          # every contract the live loop has asked for
_wanted_lock = threading.Lock()
_available: bool | None = None

# ── Toggle state ──────────────────────────────────────────────────────────────
_enabled     = True
_connected   = False
_last_change = 0.0       # time.time() a quote last changed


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


def is_live(now: float | None = None) -> bool:
    """Connected with quotes changing. Connected alone says nothing: a silent connection
    looks the same, and so does thinkorswim closed."""
    return _connected and (time.time() if now is None else now) - _last_change <= QUIET_SEC


def options_trading(now: float | None = None) -> bool:
    """Do SPX options trade now (Cboe, ET)? Overnight 20:15-09:25, Sunday evening to Friday
    morning; 09:30-16:15; curb session to 17:00. Holidays count as open: the reconnects
    just back off."""
    t = datetime.fromtimestamp(time.time() if now is None else now, _ET)
    wd, hm = t.weekday(), (t.hour, t.minute)
    if hm < (9, 25):
        return wd < 5
    if hm >= (20, 15):
        return wd in (6, 0, 1, 2, 3)
    return wd < 5 and (9, 30) <= hm < (17, 0)


def get_quote(tos_symbol: str, now: float | None = None) -> tuple[float, float]:
    """(bid, ask), or (0, 0) without one or while the feed isn't live, so a closed or silent
    thinkorswim can't hold the live GEX on old prices. A contract that hasn't changed while
    others do is current."""
    if not is_live(now):
        return 0.0, 0.0
    with _quotes_lock:
        q = _quotes.get(tos_symbol, {})
        return q.get('bid', 0.0), q.get('ask', 0.0)


def get_spot(now: float | None = None) -> float:
    """SPX last while it's ticking, else 0."""
    now = time.time() if now is None else now
    return _spx[0] if is_live(now) and now - _spx[1] <= QUIET_SEC else 0.0


def toggle() -> dict:
    global _enabled
    _enabled = not _enabled
    print(f'[RTD] {"Enabled" if _enabled else "Disabled"} by user')
    return get_status()


def get_status() -> dict:
    return {'registered': is_available(), 'connected': _connected, 'enabled': _enabled,
            'live': is_live(), 'trading': options_trading(), 'last_change': _last_change or None,
            'quote_count': len(_quotes)}


def add_symbols(tos_symbols: list[str]):
    with _wanted_lock:
        _wanted.update(tos_symbols)


def _unexpired(symbols, now: float) -> set[str]:
    """The symbols whose contract hasn't expired at `now`, by the date in the symbol."""
    at = datetime.fromtimestamp(now, _ET)
    return {s for s in symbols if (c := expiry.of_symbol(s)) and not expiry.is_expired(c[1], at, c[0])}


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


def _pump(seconds: float):
    """Wait, pumping COM messages, or until stop()."""
    end = time.time() + seconds
    while _running and time.time() < end:
        pythoncom.PumpWaitingMessages()
        time.sleep(0.1)


def _rtd_thread_main():
    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    global _connected

    wait = RECONNECT_SEC
    while _running:
        rtd = _try_connect()
        if rtd is None:
            print('[RTD] not connected: retrying in 15 s')
            _pump(15)
            continue
        _connected = True
        print('[RTD] Connected — starting quote polling')
        pause = 1
        try:
            changed = _poll(rtd, wait)
        except Exception as e:
            print(f'[RTD] RefreshData error: {e}')
            changed, pause = False, 15
        _connected = False
        try:
            rtd.ServerTerminate()
        except Exception:
            pass
        wait = RECONNECT_SEC if changed else min(wait * 2, RECONNECT_MAX_SEC)
        _pump(pause)
    # no CoUninitialize: it unloads RTDService.dll while thinkorswim's own threads in it are
    # still winding down, and the process dies in an R6025 'pure virtual function call' dialog
    print('[RTD] Thread stopped')


def _poll(rtd, wait: float) -> bool:
    """Subscribe the wanted contracts and keep _quotes current until stop(), or until no
    quote has changed for `wait` seconds while options trade. Did any change?"""
    global _spx
    with _quotes_lock:
        _quotes.clear()
        _spx = (0.0, 0.0)

    topics: dict[int, tuple[str, str]] = {_PROBE_TOPIC: ('SPX', 'last')}
    seen: dict[int, float] = {}
    subscribed: set[str] = set()
    since = time.time()
    changed = full = False

    def take(tid: int, val):
        """One answer: the first value of a topic is a snapshot, a different one a live
        change (thinkorswim repeats unchanged values). A zero bid is a real quote."""
        nonlocal changed
        global _spx, _last_change
        if tid not in topics or val is None or val == '':
            return
        sym, field = topics[tid]
        try:
            fval = float(val)
        except (TypeError, ValueError):          # 'N/A': no quote (any more)
            fval = -1.0
        ok = fval > 0 or (fval == 0 and field == 'bid')
        now = time.time()
        moved = ok and tid in seen and seen[tid] != fval
        if field == 'last':
            if ok:
                _spx = (fval, now if moved else _spx[1])
        else:
            with _quotes_lock:
                if ok:
                    _quotes.setdefault(sym, {})[field] = fval
                else:
                    _quotes.get(sym, {}).pop(field, None)
        if ok:
            seen[tid] = fval
        if moved and field != 'last':            # the SPX price alone isn't live option quotes
            _last_change, changed = now, True

    while _running:
        pythoncom.PumpWaitingMessages()

        with _wanted_lock:
            new = _wanted - subscribed
        if new and not full:
            for sym in _unexpired(new, time.time()):
                if len(topics) + 2 > _MAX_TOPIC:
                    print('[RTD] topic ids used up: no more symbols on this connection')
                    full = True
                    break
                for field, fname in (('bid', 'BID'), ('ask', 'ASK')):
                    tid = _PROBE_TOPIC + len(topics)
                    topics[tid] = (sym, field)
                    try:
                        take(tid, _value(rtd.ConnectData(tid, [fname, sym], True)))
                    except Exception as e:
                        print(f'[RTD] ConnectData {sym}/{fname}: {e}')
            subscribed |= new

        for tid, val in _refresh_pairs(rtd.RefreshData(0)):
            take(tid, val)

        now = time.time()
        silent = now - max(since, _last_change)
        if subscribed and silent >= wait and options_trading(now):
            print(f'[RTD] no quote has changed for {silent:.0f} s: connecting again')
            break
        time.sleep(0.1)
    return changed
