"""
Rolling volume profile — 0DTE call/put volume traded per strike over the last N minutes.

How it works
------------
Schwab's chain gives `totalVolume` per contract = cumulative volume since the open.
Each GEX refresh we snapshot {strike: [call_vol, put_vol]} for 0DTE contracts.
Rolling volume for a window = latest snapshot − the snapshot taken `window` seconds ago.

Resolution is set by how often the chain is fetched. At a 30s GEX poll a "1m" window
really spans 60–90s; the API returns `covered_sec` so the UI shows the true span.

Persistence
-----------
Every snapshot is appended to data/rolling_profile_<SYM>_<YYYY-MM-DD>.jsonl.
On the first request after a restart, today's file is reloaded, so the 30m / 1h
windows survive a restart. Corrupt lines (e.g. a write cut off by a crash) are skipped.
The daily files double as a full-session record for later replay.

Wiring (dashboard.py)
---------------------
    from rolling_profile import rolling_bp, record_chain
    app.register_blueprint(rolling_bp)

    # in the GEX loop, right after the raw chain JSON is fetched:
    record_chain(api_symbol, chain)

Endpoint
--------
    GET /api/rolling_profile/SPX?window=300
    GET /api/rolling_profile/SPX?windows=180,900,1800,session   -> {"windows": {"180": {...}, ...}}

"session" = cumulative volume since the open. Each result carries `gamma` per strike
(today's 0DTE, from background.zero_dte_gamma) so the UI can show Flow GEX.

Bought / Sold
-------------
Each streamed 0DTE trade is classed by delta_flow (at the ask = bought, at the bid = sold) and
counted here per strike: `call_bought`, `call_sold`, `put_bought`, `put_sold`, and `net_delta`,
the $ of delta customers bought (Δ FLOW's number, by strike). Saved in the same snapshots
(key "b"), so a restart carries on from the last one. What the volume has beyond bought + sold
is unclear: mid prints, legs of packages, trades while the app was down.
"""

import json
import threading
import time
from collections import deque
from datetime import datetime, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request

try:
    ET = ZoneInfo("America/New_York")
except Exception as e:  # Windows has no system tz database
    raise ImportError("rolling_profile needs time zone data on Windows: pip install tzdata") from e
MAX_WINDOW_SEC = 3600            # longest selectable window (1h)
KEEP_SEC = MAX_WINDOW_SEC + 300  # keep a little extra so a full 1h base snapshot exists
# Chain fetches are snapshotted (gex.py hook) only when the dashboard turns this on:
# a script's 10-strike chain check wrote a partial snapshot on 2026-10-13.
RECORD_CHAINS = False
ALLOWED_WINDOWS = {60, 120, 180, 300, 600, 900, 1800, 3600}
SESSION_OPEN = dtime(9, 30)      # snapshots outside this ET window are ignored: Schwab still
SESSION_CLOSE = dtime(16, 15)    # lists today's 0DTE after the close, which would evict the session

PERSIST = True
DATA_DIR = Path(__file__).resolve().parent.parent / "data"   # <project>/data
KEEP_DAYS = None                 # keep forever (finished days are gzipped by gex_stats.archive_old_files)

STREAM_SNAPSHOT_SEC = 5          # snapshot cadence while streamed volume is arriving

_lock = threading.Lock()
_buffers: dict[str, deque] = {}  # sym -> deque[(ts, {strike: [call, put]}, spot, {strike: SIDES row})]
_loaded: set[str] = set()        # symbols whose day file has been read back

# Live per-contract cumulative 0DTE volume, fed by chain fetches (full book, every
# contract) and by streamer ticks (fast, one contract per strike/side). Snapshots
# are built from this, so both sources land in one consistent series.
_contracts: dict[str, dict[str, list]] = {}  # sym -> {contract: [strike, side_idx, vol]}
_contracts_day: dict[str, object] = {}       # sym -> ET date the contract state belongs to
SIDES = ("call_bought", "call_sold", "put_bought", "put_sold", "net_delta")
_signed: dict[str, dict[float, list]] = {}   # sym -> {strike: SIDES row}, the day so far
_signed_day: dict[str, object] = {}          # sym -> ET date it belongs to
_seeded: set[str] = set()                    # symbols with a chain fetch today (stream needs it)
_spot: dict[str, float] = {}                 # sym -> latest underlying price
_dirty: set[str] = set()                     # symbols with stream updates since last snapshot
_stream_thread = None


# ── helpers ──────────────────────────────────────────────────────────

def _norm(symbol: str) -> str:
    """'$SPX' / '/ES' / 'spx' -> 'SPX'"""
    return symbol.lstrip("$/").upper()


def _et_date(ts: float):
    return datetime.fromtimestamp(ts, ET).date()


def _in_session(ts: float) -> bool:
    t = datetime.fromtimestamp(ts, ET)
    return t.weekday() < 5 and SESSION_OPEN <= t.time() < SESSION_CLOSE


def _to_int(v) -> int:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0
    return int(f) if f == f and f > 0 else 0       # NaN / negative -> 0


def _extract_0dte_volume(chain: dict) -> dict[float, list[int]]:
    """Sum 0DTE totalVolume per strike for calls and puts (SPX + SPXW both counted)."""
    out: dict[float, list[int]] = {}
    for side_idx, map_key in ((0, "callExpDateMap"), (1, "putExpDateMap")):
        for exp_key, strikes in (chain.get(map_key) or {}).items():
            if not str(exp_key).endswith(":0"):     # ":0" = expires today
                continue
            for strike_str, contracts in (strikes or {}).items():
                try:
                    strike = float(strike_str)
                except ValueError:
                    continue
                vol = sum(_to_int(c.get("totalVolume")) for c in (contracts or []))
                out.setdefault(strike, [0, 0])[side_idx] += vol
    return out


def _chain_contracts(chain: dict):
    """(contract_key, strike, side_idx, totalVolume) for every 0DTE contract in the chain."""
    for side_idx, map_key in ((0, "callExpDateMap"), (1, "putExpDateMap")):
        for exp_key, strikes in (chain.get(map_key) or {}).items():
            if not str(exp_key).endswith(":0"):
                continue
            for strike_str, contracts in (strikes or {}).items():
                try:
                    strike = float(strike_str)
                except ValueError:
                    continue
                for i, c in enumerate(contracts or []):
                    key = c.get("symbol") or f"{exp_key}|{strike_str}|{side_idx}|{i}"
                    yield key, strike, side_idx, _to_int(c.get("totalVolume"))


def _chain_spot(chain: dict):
    spot = chain.get("underlyingPrice")
    if not spot:
        spot = (chain.get("underlying") or {}).get("last")
    try:
        return float(spot) if spot else None
    except (TypeError, ValueError):
        return None


# ── persistence ──────────────────────────────────────────────────────

def _day_file(sym: str, ts: float) -> Path:
    return DATA_DIR / f"rolling_profile_{sym}_{_et_date(ts).isoformat()}.jsonl"


def _append_line(sym: str, ts: float, snap: dict, spot, signed: dict) -> None:
    if not PERSIST:
        return
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        row = {"ts": ts, "spot": spot, "v": {f"{k:g}": cp for k, cp in snap.items()}}
        if signed:
            row["b"] = {f"{k:g}": [*r[:4], round(r[4])] for k, r in signed.items()}
        line = json.dumps(row, separators=(",", ":"))
        with open(_day_file(sym, ts), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as e:
        print(f"[rolling_profile] persist failed: {e}")


def _cleanup_old(sym: str, now: float) -> None:
    if not PERSIST or KEEP_DAYS is None:
        return
    today = _et_date(now)
    for f in DATA_DIR.glob(f"rolling_profile_{sym}_*.jsonl"):
        try:
            d = datetime.strptime(f.stem.rsplit("_", 1)[1], "%Y-%m-%d").date()
            if (today - d).days > KEEP_DAYS:
                f.unlink()
        except (ValueError, OSError):
            continue


def _load_today(sym: str, now: float) -> deque:
    """Read back today's snapshots within KEEP_SEC. Skips corrupt/partial lines."""
    buf: deque = deque()
    if not PERSIST:
        return buf
    path = _day_file(sym, now)
    if not path.exists():
        return buf
    bad = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip().replace("\x00", "")
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                    ts = float(row["ts"])
                    snap = {float(k): [int(cp[0]), int(cp[1])] for k, cp in row["v"].items()}
                    signed = {float(k): (*(int(x) for x in r[:4]), float(r[4])) for k, r in row.get("b", {}).items()}
                except (ValueError, KeyError, TypeError, IndexError):
                    bad += 1
                    continue
                if not buf or ts > buf[-1][0]:
                    buf.append((ts, snap, row.get("spot"), signed))
    except OSError as e:
        print(f"[rolling_profile] reload failed: {e}")
    # keep the last KEEP_SEC of the session (relative to the last saved snapshot,
    # so an after-hours restart still shows the final hour of the day)
    while buf and buf[0][0] < buf[-1][0] - KEEP_SEC:
        buf.popleft()
    if buf or bad:
        print(f"[rolling_profile] {sym}: reloaded {len(buf)} snapshots"
              + (f", skipped {bad} bad lines" if bad else ""))
    return buf


_NO_TRADES = (0, 0, 0, 0, 0.0)


def _signed_today(sym: str, day) -> dict[float, list]:
    """Caller holds _lock. The day's bought / sold per strike; a new day starts empty."""
    if _signed_day.get(sym) != day:
        _signed_day[sym] = day
        _signed[sym] = {}
    return _signed[sym]


def _ensure_loaded(sym: str, now: float) -> None:
    """Caller holds _lock."""
    if sym in _loaded:
        return
    _loaded.add(sym)
    _cleanup_old(sym, now)
    disk = _load_today(sym, now)
    saved = next((r for r in reversed(disk) if r[3]), None)
    if saved and _signed_day.get(sym) in (None, _et_date(saved[0])):   # carry on from the last run's counts
        mine = _signed_today(sym, _et_date(saved[0]))
        for k, row in saved[3].items():
            mine[k] = [a + b for a, b in zip(row, mine.get(k, _NO_TRADES))]
    mem = _buffers.get(sym)
    if mem:                      # keep anything recorded before the reload, newest wins
        cutoff = mem[0][0]
        disk = deque(r for r in disk if r[0] < cutoff)
        disk.extend(mem)
    _buffers[sym] = disk


# ── public API ───────────────────────────────────────────────────────

def record_chain(symbol: str, chain: dict, ts: float | None = None) -> None:
    """Snapshot 0DTE per-strike volume from a raw Schwab chain response."""
    if not isinstance(chain, dict) or not chain:
        return
    snap = _extract_0dte_volume(chain)
    if not snap:                                   # after hours / no 0DTE listed
        return
    ts = ts or time.time()
    if not _in_session(ts):
        return
    sym = _norm(symbol)
    spot = _chain_spot(chain)
    with _lock:
        _set_contracts_day(sym, ts)
        state = _contracts.setdefault(sym, {})
        for key, strike, side_idx, vol in _chain_contracts(chain):
            prev = state.get(key)
            # cumulative volume never falls; a chain response can be older than the stream
            state[key] = [strike, side_idx, max(vol, prev[2]) if prev else vol]
        _seeded.add(sym)
        if spot:
            _spot[sym] = spot
        _append_snapshot(sym, ts, _state_snapshot(sym), _spot.get(sym))


def record_stream_volume(symbol: str, contract: str, strike: float, side: str,
                         volume, ts: float | None = None) -> None:
    """Update one contract's cumulative volume from a streamer tick.

    Ignored until a chain fetch has seeded today's full book, so a snapshot never
    covers only the handful of contracts that happened to tick first.
    """
    ts = ts or time.time()
    vol = _to_int(volume)
    if vol <= 0 or not _in_session(ts):
        return
    sym = _norm(symbol)
    with _lock:
        _set_contracts_day(sym, ts)
        if sym not in _seeded:
            return
        state = _contracts[sym]
        prev = state.get(contract)
        if prev and vol <= prev[2]:
            return
        state[contract] = [float(strike), 0 if side == "call" else 1, vol]
        _dirty.add(sym)
    _ensure_stream_thread()


def record_trade(symbol: str, strike: float, side: str, sign: int, contracts, net_delta: float = 0.0,
                 ts: float | None = None) -> None:
    """Count one streamed 0DTE trade as bought (sign > 0) or sold at its strike."""
    ts = ts or time.time()
    if not _in_session(ts):
        return
    sym = _norm(symbol)
    with _lock:
        row = _signed_today(sym, _et_date(ts)).setdefault(float(strike), list(_NO_TRADES))
        row[(0 if side == "call" else 2) + (0 if sign > 0 else 1)] += _to_int(contracts)
        row[4] += net_delta
        _dirty.add(sym)


def update_spot(symbol: str, price) -> None:
    try:
        p = float(price)
    except (TypeError, ValueError):
        return
    if p > 0:
        _spot[_norm(symbol)] = p


def flush_stream(now: float | None = None) -> None:
    """Snapshot every symbol that received stream updates since the last flush."""
    now = now or time.time()
    with _lock:
        syms = list(_dirty)
        _dirty.clear()
        for sym in syms:
            _append_snapshot(sym, now, _state_snapshot(sym), _spot.get(sym))


def _stream_loop() -> None:
    while True:
        time.sleep(STREAM_SNAPSHOT_SEC)
        try:
            flush_stream()
        except Exception as e:  # never kill the thread
            print(f"[rolling_profile] stream snapshot failed: {e}")


def _ensure_stream_thread() -> None:
    global _stream_thread
    if _stream_thread is None:
        with _lock:
            if _stream_thread is None:
                _stream_thread = threading.Thread(target=_stream_loop, daemon=True,
                                                  name="rolling_profile_stream")
                _stream_thread.start()


def _set_contracts_day(sym: str, ts: float) -> None:
    """Caller holds _lock. Cumulative volume resets each session."""
    day = _et_date(ts)
    if _contracts_day.get(sym) != day:
        _contracts_day[sym] = day
        _contracts[sym] = {}
        _seeded.discard(sym)


def _state_snapshot(sym: str) -> dict[float, list[int]]:
    """Caller holds _lock. Per-strike call/put totals from the contract state."""
    snap: dict[float, list[int]] = {}
    for strike, side_idx, vol in _contracts.get(sym, {}).values():
        snap.setdefault(strike, [0, 0])[side_idx] += vol
    return snap


def _append_snapshot(sym: str, ts: float, snap: dict, spot) -> None:
    """Caller holds _lock."""
    if not snap:
        return
    _ensure_loaded(sym, ts)
    buf = _buffers.setdefault(sym, deque())
    if buf and _et_date(buf[-1][0]) != _et_date(ts):
        buf.clear()                                # new session — cumulative volume reset
    if buf and ts <= buf[-1][0]:
        return                                     # out-of-order / duplicate
    signed = {k: tuple(r) for k, r in _signed_today(sym, _et_date(ts)).items()}
    buf.append((ts, snap, spot, signed))
    while buf and buf[0][0] < ts - KEEP_SEC:
        buf.popleft()
    _append_line(sym, ts, snap, spot, signed)


SESSION = 0                      # window_sec meaning "since the open"
_gamma_fn = None                 # () -> {strike: gamma} for today's 0DTE (background.py)


def set_gamma_provider(fn) -> None:
    """Per-strike 0DTE gamma for the API's `gamma` (the UI's Flow GEX = volume x gamma)."""
    global _gamma_fn
    _gamma_fn = fn


def _gamma_now() -> dict:
    if not _gamma_fn:
        return {}
    try:
        return _gamma_fn() or {}
    except Exception as e:
        print(f"[rolling_profile] gamma provider failed: {e}")
        return {}


def _with_gamma(out: dict, gamma: dict) -> dict:
    out["gamma"] = [gamma.get(float(k)) for k in out["strikes"]]
    return out


def _sides(strikes: list, latest: dict, base: dict) -> dict:
    """{SIDES name: [per strike]} between two snapshots' counts."""
    rows = [[a - b for a, b in zip(latest.get(k, _NO_TRADES), base.get(k, _NO_TRADES))] for k in strikes]
    return {name: [r[i] for r in rows] for i, name in enumerate(SIDES)}


def rolling(symbol: str, window_sec: int, now: float | None = None) -> dict:
    """Call/put volume per strike traded in the last `window_sec` seconds; SESSION (0):
    since the open (the snapshots hold cumulative volume, so that's the latest one)."""
    sym = _norm(symbol)
    with _lock:
        _ensure_loaded(sym, now or time.time())
        buf = list(_buffers.get(sym) or [])

    if window_sec == SESSION and buf:
        latest_ts, latest, spot, signed = buf[-1]
        open_ts = datetime.combine(datetime.fromtimestamp(latest_ts, ET).date(), SESSION_OPEN, ET).timestamp()
        strikes = sorted(latest)
        return {
            "symbol": sym, "window_sec": SESSION, "covered_sec": int(max(0, latest_ts - open_ts)),
            "partial": False, "spot": spot,
            "updated": datetime.fromtimestamp(latest_ts, ET).strftime("%H:%M:%S"),
            "strikes": strikes, "call": [latest[k][0] for k in strikes], "put": [latest[k][1] for k in strikes],
            **_sides(strikes, signed, {}),
        }

    if len(buf) < 2:
        return {"symbol": sym, "window_sec": window_sec, "covered_sec": 0,
                "partial": True, "spot": buf[-1][2] if buf else None,
                "updated": None, "strikes": [], "call": [], "put": [], **_sides([], {}, {})}

    latest_ts, latest, spot, signed = buf[-1]
    target = latest_ts - window_sec

    base = next((r for r in reversed(buf[:-1]) if r[0] <= target), None)   # newest snapshot at/before target
    partial = base is None
    if partial:                                    # not enough history yet — use oldest
        base = buf[0]
    base_ts, base_snap, _, base_signed = base

    strikes, call, put = [], [], []
    for k in sorted(latest):
        if k not in base_snap:                     # strike entered the chain mid-window:
            c = p = 0                              # unknown base, don't fake a spike
        else:
            c = max(0, latest[k][0] - base_snap[k][0])
            p = max(0, latest[k][1] - base_snap[k][1])
        strikes.append(k)
        call.append(c)
        put.append(p)

    return {
        "symbol": sym,
        "window_sec": window_sec,
        "covered_sec": int(latest_ts - base_ts),
        "partial": partial,
        "spot": spot,
        "updated": datetime.fromtimestamp(latest_ts, ET).strftime("%H:%M:%S"),
        "strikes": strikes,
        "call": call,
        "put": put,
        **_sides(strikes, signed, base_signed),
    }


def _reset_for_tests() -> None:
    with _lock:
        _buffers.clear()
        _loaded.clear()
        _contracts.clear()
        _contracts_day.clear()
        _seeded.clear()
        _spot.clear()
        _dirty.clear()
        _signed.clear()
        _signed_day.clear()


rolling_bp = Blueprint("rolling_profile", __name__)


def _window_arg(v) -> int:
    if str(v).lower() == "session":
        return SESSION
    try:
        w = int(v)
    except (TypeError, ValueError):
        return 300
    return w if w in ALLOWED_WINDOWS or w == SESSION else 300


@rolling_bp.route("/api/rolling_profile/<symbol>")
def api_rolling_profile(symbol):
    """?window=300 (one window) or ?windows=180,900,1800,session (several in one call:
    {"windows": {"180": {...}, ...}})."""
    gamma = _gamma_now()
    many = request.args.get("windows")
    if many:
        return jsonify({"windows": {w: _with_gamma(rolling(symbol, _window_arg(w)), gamma)
                                    for w in many.split(",")[:8]}})
    return jsonify(_with_gamma(rolling(symbol, _window_arg(request.args.get("window", 300))), gamma))
