"""
Prediction scoreboard: does GEX, or options flow, call SPX's next move?

Every minute of the session the app writes down a few specific predictions from the GEX
and the flow in force at that moment, then grades each one once its time is up, against
SPX 1-minute bars. It runs back over every recorded day and on today live, so the page
shows a hit rate for each prediction next to what a guess without them would score.

SIZE · REGIME    net GEX (all expirations) negative -> the next 15 / 30 / 60 min range is
                 bigger than usual; positive -> smaller. Usual = the median range of that
                 same clock window over the previous BASE_SESSIONS sessions (price only, so
                 it was known at the time).
SIZE · AT PRICE  the same call from GEX at the price (the brakes reading) instead.
                 Both are compared with the better of two no-GEX guesses: the last 15 min
                 moved more than usual -> the next will too (volatility clusters, with or
                 without gamma); and VIX1D, the options' own price for the day's move, is
                 above its usual for that time of day -> so is the move. Against the usual
                 range alone, negative-GEX days ran 1.55x the positive ones from noon; against
                 VIX1D 1.2x (0.9 to 1.6, 35 days to 2026-11-11): most of what GEX says about
                 size the options already price, so it has to beat them to count.
LEVEL            price reaches a gamma level (support, resistance, trapdoor, squeeze, the 3
                 walls, call / put wall): a positive-GEX strike holds, a negative one breaks.
                 break = a 1-min close BREAK_PTS through it; hold = a close HOLD_PTS back on
                 the side price came from; whichever comes first.
RUN              after a negative-GEX level breaks, price runs RUN_PTS further (from the
                 breaking close) before closing back through the level. Compared with the
                 same after positive-GEX levels break.
PIN              14:00, 14:30, 15:00, 15:30 with 0DTE gamma positive: the close lands nearer
                 the pin (True Pin, 0DTE pin) than price is then. Compared with the same
                 when 0DTE gamma is negative.
TOUCH TRADE      price comes within 5 pts of a level (gold strike, 0DTE put wall, put wall,
                 pin, trapdoor, the open, the previous open and close): the 0DTE option
                 nearest the money, bought at the stream's ask, sold at its bid 15 / 30 / 60
                 min later, or at +25% if that comes first within 60 (take profit). bounce =
                 a call if price came down to the level, a put if it came up; break = the
                 other. Also whether SPX went 5 pts the trade's way before 5 the other way
                 within 30 min. Each level is graded on the trade tools/odte_level_test.py
                 found promising (2026-10-28), against the same trade every 15 min at no level.
DAY TYPE         12:00, one call a day: net GEX negative -> the rest of the day's range is
                 bigger than usual; positive -> smaller. Usual = the median of that stretch
                 over the sessions before. Against three guesses without GEX: the day so far ran
                 bigger than usual, yesterday did, and VIX1D at 12:00 is above its usual.
                 tools/day_type_test.py found it on the days to DAY_TYPE_FOUND, so only the days
                 after count as its score.
FLOW             customers net bought 0DTE delta over the last 1 / 5 / 15 min (the page's
                 Δ FLOW) -> SPX goes up over the next 1 / 5 / 15 min; net sold -> down.
                 Against SPX's own last 1 / 5 / 15 min carrying on.

SIZE and FLOW calls a minute apart overlap and say much the same thing, so their ± is
counted in days (_fair_days), and a card needs MIN_DAYS sessions before its colour counts.

No prediction looks ahead: each uses the latest snapshot at or before its time, and the
bars from its time on. Graded predictions of finished days are appended to
data/predictions_SPX.jsonl (never rewritten: a rules change saves the days again under a
new RULES_VERSION). Everything is recomputable from the recorded day files.
"""

import csv
import glob
import json
import os
import statistics
import threading
import time
from bisect import bisect_right
from datetime import date, datetime, time as dtime

import charm_map
import gex_stats
from gex_stats import ET, day_file, open_text
from price_history import load_candles

DATA_DIR = gex_stats._DATA_DIR
SAVE_FILE = os.path.join(DATA_DIR, 'predictions_SPX.jsonl')
RULES_VERSION = 6                # 2: touch trades; 3: charm drift; 4: day type; 5: SIZE every minute, flow;
                                 # 6: VIX1D as a no-GEX guess for SIZE and DAY TYPE

HORIZONS = (15, 30, 60)          # minutes
FIRST_CHECK_MIN = 15             # 9:45: the first 15 min trade the open's orders, not gamma
CHECK_EVERY_MIN = 1              # (7.5 until rules v5)
EVERY_MINUTE = ('size_regime', 'size_price', 'flow')
LIST_EVERY_MIN = 15              # today's list shows those this often: they'd bury the rest
MIN_DAYS = 10                    # sessions before a card counted in days means anything
GUESS_MIN = 15                   # the no-GEX guess looks at the 15 min before
VIX_SYM = '$VIX1D'               # the other no-GEX guess: what the options price for the day's move
VIX_BAR_MIN = 5                  # from its 5-minute bars (1-minute history is too short to grade on)
TRADE_BASE_EVERY_MIN = 15        # the touch trades' no-level baseline (as tools/odte_level_test.py)
SESSION_MIN = 390                # 9:30-16:00
BASE_SESSIONS = 20
SESSION_BARS = 300               # bars a session needs to count as one
MIN_USUAL = 10                   # sessions behind a day-long usual range
STALE_SEC = 900                  # a snapshot older than this isn't "in force"

TOUCH_PTS = 1.0                  # price within this of a level = it got there
ARM_PTS = 5.0                    # ...after being at least this far away (one event per approach)
BREAK_PTS = 3.0
HOLD_PTS = 5.0
RUN_PTS = 10.0
LABEL_MEMORY_SEC = 900           # a strike named in the last 15 min still counts as a level:
                                 # support / resist step aside within 7.5 pts of price
PIN_TIMES = (270, 300, 330, 360)  # minutes after 9:30: 14:00, 14:30, 15:00, 15:30
PIN_MIN_DIST = 3.0               # price already this close to the pin: nothing to predict
CHARM_MIN_MOVE = 2.0             # a close within this of the checkpoint price: undecided
DAY_TYPE_MIN = 150               # 12:00, the one reading that beat both guesses
DAY_TYPE_FOUND = '2026-10-30'    # the last day that found it: it can't also test it
FLOW_LOOKS = FLOW_HORIZONS = (1, 5, 15)     # minutes of flow, minutes ahead

NAMED = ('support', 'resistance', 'trapdoor', 'squeeze')

# touch trades (the rules tools/odte_level_test.py used, 5-pt zone)
TRADE_TOUCH_PTS = 5.0            # near the level, not only on it: within this many pts...
TRADE_APPROACH_PTS = 5.0         # ...after a close at least this much further out in the last
TRADE_LOOKBACK_MIN = 10          # this many minutes
TRADE_COOLDOWN_MIN = 15          # one touch per level per this long
TRADE_FIRST_MIN, TRADE_LAST_MIN = 5, 360    # entries 9:35-15:30
TRADE_HIT = 1.25                 # 'hit +25%': the bid reached this x the ask paid within 60 min,
                                 # and the take-profit sells there (else at the 60-min bid)
TRADE_MOVE_PTS, TRADE_MOVE_MIN = 5.0, 30    # SPX: 5 pts the trade's way before 5 pts the other, in 30 min
TRADE_LEVELS = {                 # level -> the trade it's graded on
    'gold': 'bounce', '0DTE put wall': 'bounce', 'put wall': 'bounce', 'pin': 'bounce',
    'trapdoor': 'break', 'open': 'bounce', 'prev open': 'bounce', 'prev close': 'bounce'}
MIDDAY = (150, 270)              # 12:00-14:00: bounces at any of them, graded together


# ── inputs ─────────────────────────────────────────────────────────────────────

_candles = {'sig': None, 'at': 0.0, 'sessions': {}}
_candles_lock = threading.Lock()


def sessions(sym: str = 'SPX', max_age: float = 60.0) -> dict:
    """{date iso: [(epoch s, open, high, low, close)] for 9:30-15:59 ET}, from the 1-min
    price history. Re-read when the file changes, at most every `max_age` s."""
    from price_history import csv_path
    path = csv_path(sym)
    try:
        st = os.stat(path)
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime)
    with _candles_lock:
        if _candles['sig'] == sig or time.time() - _candles['at'] < max_age and _candles['sig']:
            return _candles['sessions']
    out = {}
    for c in load_candles(sym):
        t = int(c['datetime']) // 1000
        dt = datetime.fromtimestamp(t, ET)
        if dt.weekday() < 5 and dtime(9, 30) <= dt.time() < dtime(16, 0):
            out.setdefault(dt.date().isoformat(), []).append(
                (t, float(c['open']), float(c['high']), float(c['low']), float(c['close'])))
    out = {d: sorted(v) for d, v in out.items()}
    with _candles_lock:
        _candles.update(sig=sig, at=time.time(), sessions=out)
    return out


def _open_ts(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), dtime(9, 30), ET).timestamp())


_vix = {'sig': None, 'at': 0.0, 'days': {}}


def vix_sessions(max_age: float = 60.0) -> dict:
    """{date iso: {bar: close}} from VIX1D's 5-minute history, bar 0 being 9:30-9:35.
    Only finished bars are ever saved (market_history._save). Re-read when the file
    changes, at most every `max_age` s."""
    from price_history import csv_path
    try:
        st = os.stat(csv_path(VIX_SYM, f'{VIX_BAR_MIN}m'))
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime)
    with _candles_lock:
        if _vix['sig'] == sig or time.time() - _vix['at'] < max_age and _vix['sig']:
            return _vix['days']
    out = {}
    for c in load_candles(VIX_SYM, f'{VIX_BAR_MIN}m'):
        dt = datetime.fromtimestamp(int(c['datetime']) // 1000, ET)
        m = dt.hour * 60 + dt.minute - 570
        if dt.weekday() < 5 and 0 <= m < SESSION_MIN:
            out.setdefault(dt.date().isoformat(), {})[m // VIX_BAR_MIN] = float(c['close'])
    with _candles_lock:
        _vix.update(sig=sig, at=time.time(), days=out)
    return out


def _vix_at(bars: dict | None, m: int) -> float | None:
    """VIX1D at minute m after 9:30: the close of the last bar finished by then, None if
    that one is older than STALE_SEC."""
    last = m // VIX_BAR_MIN - 1
    for j in range(last, last - STALE_SEC // (60 * VIX_BAR_MIN), -1):
        if bars and j in bars:
            return bars[j]
    return None


def vix_guess(day: str, by_day: dict, vix: dict | None = None):
    """A function of the minute after 9:30 giving [VIX1D then, its usual], or None when either
    is missing: the no-GEX guess "the options price a bigger move than usual". Usual = the
    median at that same time of day over the BASE_SESSIONS sessions before (MIN_USUAL of them
    at least), as the usual range is taken, so nothing from the day itself goes into it."""
    vix = vix_sessions() if vix is None else vix
    today = vix.get(day)
    prior = [vix[d] for d in full_sessions(by_day, day)[-BASE_SESSIONS:] if d in vix]
    usual = {}

    def at(m: int):
        v = _vix_at(today, m)
        if v is None:
            return None
        j = m // VIX_BAR_MIN
        if j not in usual:
            vals = [x for bars in prior if (x := _vix_at(bars, m)) is not None]
            usual[j] = statistics.median(vals) if len(vals) >= MIN_USUAL else None
        return None if usual[j] is None else [round(v, 2), round(usual[j], 2)]
    return at


def _window(bars: list, t0: int, minutes: int) -> list:
    times = [b[0] for b in bars]
    return bars[bisect_right(times, t0 - 1):bisect_right(times, t0 + 60 * minutes - 1)]


def _range(bars: list) -> float:
    return max(b[2] for b in bars) - min(b[3] for b in bars)


def _check_times(horizon: int, every: float = CHECK_EVERY_MIN) -> list:
    """Minutes after 9:30 to predict at: `every` apart from FIRST_CHECK_MIN, rounded to the
    minute, leaving room for `horizon`."""
    out, n = [], 0
    while (m := FIRST_CHECK_MIN + int(every * n + 0.5)) <= SESSION_MIN - horizon:
        out.append(m)
        n += 1
    return out


def _by_minute(day: str, bars: list) -> list:
    """[(high, low) or None] for each minute after 9:30."""
    out, t_open = [None] * SESSION_MIN, _open_ts(day)
    for t, _, hi, lo, _ in bars:
        m = (t - t_open) // 60
        if 0 <= m < SESSION_MIN:
            out[m] = (hi, lo)
    return out


_base_cache: dict = {}   # (day, the prior sessions used) -> baselines()


def baselines(day: str, by_day: dict) -> dict:
    """{(minute after 9:30, horizon): median range of that window} over the previous
    BASE_SESSIONS sessions with the window complete."""
    days = tuple(sorted(d for d in by_day if d < day)[-BASE_SESSIONS:])
    hit = _base_cache.get((day, days))                    # finished sessions: the same all day
    if hit is not None:
        return hit
    prior = [_by_minute(d, by_day[d]) for d in days]
    out = {}
    for h in HORIZONS:
        for m in range(0, SESSION_MIN - h + 1):    # every minute: predictions land on any of them,
                                                   # and the no-GEX guess looks at the 15 before
            vals = []
            for mins in prior:
                w = [x for x in mins[m:m + h] if x]
                if len(w) >= 0.9 * h:
                    vals.append(max(x[0] for x in w) - min(x[1] for x in w))
            if len(vals) >= 5:
                out[(m, h)] = statistics.median(vals)
    if len(_base_cache) > 64:
        _base_cache.clear()
    _base_cache[(day, days)] = out
    return out


def snapshots(day: str, zero_dte: bool = False, data_dir: str = DATA_DIR) -> list:
    """[(epoch s, row)] from gex_snapshots (or gex_0dte_snapshots) for the day, in order.
    Their timestamps are this machine's local time."""
    path = day_file(f'gex_{"0dte_" if zero_dte else ""}snapshots_SPX_{day}.csv', data_dir)
    if not path:
        return []
    rows = []
    with open_text(path) as f:
        for r in csv.DictReader(f):
            try:
                rows.append((gex_stats._to_et(r['timestamp']).timestamp(), r))
            except (KeyError, ValueError, TypeError):
                continue
    rows.sort(key=lambda x: x[0])
    return rows


def _at(rows: list, t: float, field: str):
    """`field` of the latest row at or before t (None if older than STALE_SEC or blank)."""
    i = bisect_right([r[0] for r in rows], t) - 1
    if i < 0 or t - rows[i][0] > STALE_SEC:
        return None
    try:
        v = float(rows[i][1].get(field) or '')
    except ValueError:
        return None
    return v if v == v else None


def level_timeline(heat: dict) -> list:
    """[(epoch, {strike: [names]}, {strike: gex}, gex at price)] per heatmap snapshot,
    with the levels each one names (sticky to the one before, as the chart draws them)."""
    out, prev = [], None
    for t, col, sp in zip(heat.get('times', []), heat.get('all', []), heat.get('spots', [])):
        if not sp:
            continue
        L = gex_stats.gamma_levels(heat['strikes'], col, float(sp), prev=prev)
        if not L:
            continue
        prev = {k: (L[k]['strike'] if L.get(k) else None) for k in NAMED}
        names = {}
        for k in NAMED:
            if L.get(k):
                names.setdefault(L[k]['strike'], []).append(k)
        for w in L['walls']:
            names.setdefault(w['strike'], []).append('wall')
        out.append((int(t), names, dict(zip(heat['strikes'], col)), L['brakes']['gex']))
    return out


# ── predictions for one day ────────────────────────────────────────────────────

def predict_size(day: str, bars: list, base: dict, snaps: list, timeline: list, now: float, vix=None) -> list:
    """vix: vix_guess(day, ...), for the VIX1D guess each call is also compared with."""
    rows, t_open = [], _open_ts(day)
    ttimes = [x[0] for x in timeline]
    for m in _check_times(min(HORIZONS)):
        t0 = t_open + 60 * m
        if t0 > now:
            break
        h_out = {}
        for h in HORIZONS:
            if m + h > SESSION_MIN or (m, h) not in base:
                continue
            if t0 + 60 * h > now:
                h_out[str(h)] = None                      # still to come
                continue
            w = _window(bars, t0, h)
            if len(w) >= 0.9 * h:
                h_out[str(h)] = [round(_range(w), 2), round(base[(m, h)], 2)]
        if not h_out:
            continue
        first = _window(bars, t0, 1)
        spot = first[0][1] if first else None
        w = _window(bars, t0 - 60 * GUESS_MIN, GUESS_MIN)                # the no-GEX guess's input
        b = base.get((m - GUESS_MIN, GUESS_MIN))
        prev = [round(_range(w), 2), round(b, 2)] if b and len(w) >= 0.9 * GUESS_MIN else None
        v = vix(m) if vix else None                                      # the VIX1D guess's
        g = _at(snaps, t0, 'total_gex')
        if g is not None:
            rows.append({'kind': 'size_regime', 't': t0, 'spot': spot, 'gex': round(g),
                         'predict': 'bigger' if g < 0 else 'smaller', 'h': h_out, 'prev': prev, 'vix': v})
        j = bisect_right(ttimes, t0) - 1
        if j >= 0 and t0 - ttimes[j] <= STALE_SEC:
            g = timeline[j][3]
            rows.append({'kind': 'size_price', 't': t0, 'spot': spot, 'gex': round(g),
                         'predict': 'bigger' if g < 0 else 'smaller', 'h': h_out, 'prev': prev, 'vix': v})
    return rows


def _first(bars: list, i: int, hit_a, hit_b, minutes: int = max(HORIZONS)):
    """('a' | 'b' | None, minutes taken) scanning bars i.. for `minutes`: whichever test
    passes first (both in one bar: 'b', the conservative side)."""
    t_i = bars[i][0]
    for j in range(i, len(bars)):
        if bars[j][0] - t_i >= 60 * minutes:
            break
        a, b = hit_a(bars[j]), hit_b(bars[j])
        if b:
            return 'b', j - i + 1
        if a:
            return 'a', j - i + 1
    return None, None


def predict_levels(day: str, bars: list, snaps: list, timeline: list) -> list:
    """LEVEL rows for each approach to a gamma level, and RUN rows for each break."""
    rows = []
    if not timeline or not bars:
        return rows
    ttimes = [x[0] for x in timeline]
    armed = {}                                            # strike -> +1 above / -1 below, 0 = spent
    prev_close = bars[0][1]
    for i, (t, o, hi, lo, c) in enumerate(bars):
        j = bisect_right(ttimes, t) - 1
        if j < 0 or t - ttimes[j] > STALE_SEC:
            prev_close = c
            continue
        by_k = timeline[j][2]
        names = {}
        k0 = j
        while k0 >= 0 and t - ttimes[k0] < LABEL_MEMORY_SEC:
            for k, ns in timeline[k0][1].items():
                names.setdefault(k, set()).update(ns)
            k0 -= 1
        for field, label in (('call_wall', 'call wall'), ('put_wall', 'put wall')):
            k = _at(snaps, t, field)
            if k is not None and k in by_k:
                names.setdefault(k, set()).add(label)
        for k, ns in names.items():
            side = armed.get(k)
            if not side:
                if abs(prev_close - k) >= ARM_PTS:
                    armed[k] = side = 1 if prev_close > k else -1
                else:
                    continue
            touched = lo <= k + TOUCH_PTS if side > 0 else hi >= k - TOUCH_PTS
            if not touched:
                continue
            armed[k] = 0
            g = by_k.get(k, 0.0)
            broke = (lambda b, k=k, s=side: b[4] <= k - BREAK_PTS if s > 0 else b[4] >= k + BREAK_PTS)
            held = (lambda b, k=k, s=side: b[4] >= k + HOLD_PTS if s > 0 else b[4] <= k - HOLD_PTS)
            first, mins = _first(bars, i, held, broke)
            outcome = {'a': 'hold', 'b': 'break'}.get(first)
            rows.append({'kind': 'level', 't': t, 'strike': k, 'names': sorted(ns),
                         'from': 'above' if side > 0 else 'below', 'gex': round(g),
                         'predict': 'hold' if g > 0 else 'break', 'first': outcome, 'min': mins,
                         'until': bars[-1][0]})
            if outcome == 'break':
                jb = i + mins - 1                         # the breaking bar
                cb, d = bars[jb][4], -side
                ran = (lambda b, cb=cb, d=d: b[3] <= cb - RUN_PTS if d < 0 else b[2] >= cb + RUN_PTS)
                back = (lambda b, k=k, d=d: b[4] >= k if d < 0 else b[4] <= k)
                r_first, r_mins = (None, None) if jb + 1 >= len(bars) else _first(bars, jb + 1, ran, back)
                rows.append({'kind': 'run', 't': bars[jb][0], 'strike': k, 'names': sorted(ns),
                             'dir': 'down' if d < 0 else 'up', 'gex': round(g),
                             'predict': 'run' if g < 0 else None,
                             'first': {'a': 'run', 'b': 'back'}.get(r_first), 'min': r_mins,
                             'until': bars[-1][0]})
        prev_close = c
    return rows


def predict_pin(day: str, bars: list, snaps: list, snaps0: list, now: float) -> list:
    rows, t_open = [], _open_ts(day)
    done = bars and bars[-1][0] >= t_open + 60 * (SESSION_MIN - 1)
    close = bars[-1][4] if done else None
    for m in PIN_TIMES:
        t0 = t_open + 60 * m
        if t0 > now:
            break
        before = _window(bars, t0 - 60, 1)
        g0 = _at(snaps0, t0, 'total_gex')
        if not before or g0 is None:
            continue
        spot = before[0][4]
        for kind, src, field in (('pin_true', snaps, 'true_pin'), ('pin_0dte', snaps0, 'pin')):
            p = _at(src, t0, field)
            if p is None or abs(spot - p) < PIN_MIN_DIST:
                continue
            rows.append({'kind': kind, 't': t0, 'spot': spot, 'pin': p, 'gex0': round(g0),
                         'predict': 'nearer' if g0 > 0 else None,
                         'close': close, 'nearer': None if close is None else abs(close - p) < abs(spot - p)})
    return rows


_charm_cache: dict = {}          # (day, checkpoint) -> its flow and pull, once that minute has passed


def predict_charm(day: str, bars: list, now: float, data_dir: str = DATA_DIR) -> list:
    """At the PIN times: the dealers' 0DTE charm flow at price (charm_map.py, from that
    minute's gex_watchlist snapshot, the vols backed out of its deltas) BUY → SPX closes
    higher, SELL → lower; and its PULL, the level the decay drifts price toward."""
    rows, t_open = [], _open_ts(day)
    done = bars and bars[-1][0] >= t_open + 60 * (SESSION_MIN - 1)
    close = bars[-1][4] if done else None
    for m in PIN_TIMES:
        t0 = t_open + 60 * m
        if t0 > now:
            break
        before = _window(bars, t0 - 60, 1)
        if not before:
            continue
        spot = before[0][4]
        key = (day, t0)
        got = _charm_cache.get(key)
        if got is None:
            snap = charm_map.watchlist_snapshot(day, t0, data_dir)
            c = charm_map.watchlist_contracts(snap[0], spot, snap[1]) if snap else []   # (rows, its time)
            m_ = charm_map.charm_map(c, spot) if c else None
            got = (charm_map.flow_at(c, spot) if c else None, (m_['pull'] or [None])[0] if m_ else None)
            if now - t0 > 120:                     # that minute's snapshot is complete
                _charm_cache[key] = got
        flow, pull = got
        if flow is None:
            continue
        move = None if close is None else close - spot
        rows.append({'kind': 'charm', 't': t0, 'spot': spot, 'flow': round(flow), 'pull': pull,
                     'predict': ('up' if flow > 0 else 'down') if flow else None, 'close': close,
                     'up': None if move is None or abs(move) < CHARM_MIN_MOVE else move > 0})
    return rows


def flow_minutes(day: str, data_dir: str = DATA_DIR) -> dict:
    """{minute epoch: 0DTE delta customers bought in it, $} from the day's Δ FLOW, which saves
    a running total (delta_flow.py; tools/rebuild_delta_flow.py for the days before it)."""
    path = day_file(f'delta_flow_ticks_{day}.json', data_dir)
    if not path:
        return {}
    with open_text(path) as f:
        points = json.load(f).get('points', {})
    out = {}
    for key in ('0dte_call', '0dte_put'):
        prev = 0.0
        for p in points.get(key, []):
            out[p['time']] = out.get(p['time'], 0.0) + p['value'] - prev
            prev = p['value']
    return out


def predict_flow(day: str, bars: list, flow: dict, now: float) -> list:
    """Every minute: the flow over FLOW_LOOKS finished minutes, SPX's own move over the same
    ones, and its move over FLOW_HORIZONS from there (None while still to come)."""
    rows, t_open = [], _open_ts(day)
    if not flow:
        return rows
    close = {b[0]: b[4] for b in bars}
    for m in _check_times(min(FLOW_HORIZONS)):
        t0 = t_open + 60 * m
        if t0 > now:
            break
        c0 = close.get(t0 - 60)                           # the last finished minute
        if c0 is None:
            continue
        got, past, h_out = {}, {}, {}
        for n in FLOW_LOOKS:
            got[str(n)] = round(sum(flow.get(t0 - 60 * i, 0.0) for i in range(1, n + 1)))
            c = close.get(t0 - 60 * (n + 1))
            past[str(n)] = None if c is None else round(c0 - c, 2)
        for h in FLOW_HORIZONS:
            c = close.get(t0 + 60 * (h - 1))
            h_out[str(h)] = None if c is None or t0 + 60 * h > now else round(c - c0, 2)
        f = got['5']
        rows.append({'kind': 'flow', 't': t0, 'spot': c0, 'flow': got, 'past': past, 'h': h_out,
                     'predict': ('up' if f > 0 else 'down') if f else None})
    return rows


def full_sessions(by_day: dict, before: str | None = None) -> list:
    """Session dates with enough bars to count, oldest first (only those before `before`)."""
    return sorted(d for d, b in by_day.items() if len(b) >= SESSION_BARS and (before is None or d < before))


def session_range(bars: list, t_open: int, lo: int, hi: int) -> float | None:
    """The range of minutes lo..hi after 9:30 (None if much of it is missing)."""
    w = [b for b in bars if t_open + 60 * lo <= b[0] < t_open + 60 * hi]
    return _range(w) if len(w) >= 0.8 * (hi - lo) else None


def usual_range(prior: list, by_day: dict, lo: int, hi: int) -> float | None:
    """The median of that stretch over the last BASE_SESSIONS of `prior`, oldest first."""
    vals = [v for d in prior[-BASE_SESSIONS:] if (v := session_range(by_day[d], _open_ts(d), lo, hi)) is not None]
    return statistics.median(vals) if len(vals) >= MIN_USUAL else None


def ran_big(prior: list, by_day: dict) -> bool | None:
    """Whether the last of `prior` ran bigger than usual, over its whole session."""
    if not prior:
        return None
    last = prior[-1]
    r, u = session_range(by_day[last], _open_ts(last), 0, SESSION_MIN), usual_range(prior[:-1], by_day, 0, SESSION_MIN)
    return None if r is None or u is None else r > u


def predict_day_type(day: str, bars: list, by_day: dict, snaps: list, now: float, vix=None) -> list:
    """The day's one call, at 12:00: all of it known by then, plus the rest of the day's
    range once the close has passed (it stays None on a half day). vix: vix_guess(day, ...)."""
    t_open = _open_ts(day)
    t0, g = t_open + 60 * DAY_TYPE_MIN, _at(snaps, t_open + 60 * DAY_TYPE_MIN, 'total_gex')
    if t0 > now or g is None:
        return []
    prior = full_sessions(by_day, day)
    so_far = session_range(bars, t_open, 0, DAY_TYPE_MIN)
    usual_far = usual_range(prior, by_day, 0, DAY_TYPE_MIN)
    usual = usual_range(prior, by_day, DAY_TYPE_MIN, SESSION_MIN)
    if None in (so_far, usual_far, usual):
        return []
    rest = session_range(bars, t_open, DAY_TYPE_MIN, SESSION_MIN) if now >= t_open + 60 * SESSION_MIN else None
    return [{'kind': 'day_type', 't': t0, 'spot': _window(bars, t_open, DAY_TYPE_MIN)[-1][4], 'gex': round(g),
             'predict': 'bigger' if g < 0 else 'smaller', 'usual': round(usual, 2),
             'range': None if rest is None else round(rest, 2),
             'so_far': so_far > usual_far, 'yesterday': ran_big(prior, by_day),
             'vix': vix(DAY_TYPE_MIN) if vix else None}]


_oq_today = {'path': None, 'offset': 0, 'tail': '', 'cols': None, 'q': {}}
_oq_lock = threading.Lock()


def _oq_parse(c: dict, text: str, day: str, final: bool = False):
    lines = text.split('\n')
    c['tail'] = '' if final else lines.pop()          # possibly still being written
    for line in lines:
        parts = line.strip().split(',')
        if len(parts) < 2:
            continue
        if c['cols'] is None:
            c['cols'] = {n: i for i, n in enumerate(parts)}
            continue
        ix = c['cols']
        try:
            if parts[ix['expiry']] != day:
                continue
            bid, ask = float(parts[ix['bid']] or 0), float(parts[ix['ask']] or 0)
            if bid > 0 and ask > bid:
                c['q'].setdefault((parts[ix['side']], float(parts[ix['strike']])), {})[int(float(parts[ix['time']]))] = (bid, ask)
        except (KeyError, IndexError, ValueError):
            continue


def option_quotes(day: str, data_dir: str = DATA_DIR, today: str | None = None) -> dict:
    """{(side, strike): {minute epoch: (bid, ask)}} for that day's 0DTE, from the stream's
    minute bars (option_bars_SPX_<day>, from 2026-10-14). Today's file is read
    incrementally (it grows all session); a finished day is read once, by save."""
    path = day_file(f'option_bars_SPX_{day}.csv', data_dir)
    if not path:
        return {}
    if day != (today or datetime.now(ET).date().isoformat()) or path.endswith('.gz'):
        c = {'tail': '', 'cols': None, 'q': {}}
        with open_text(path) as f:
            _oq_parse(c, f.read(), day, final=True)
        return c['q']
    with _oq_lock:
        c = _oq_today
        size = os.path.getsize(path)
        if c['path'] != path or size < c['offset']:
            c.update(path=path, offset=0, tail='', cols=None, q={})
        if size > c['offset']:
            with open(path, 'rb') as f:
                f.seek(c['offset'])
                chunk = f.read()
                c['offset'] = f.tell()
            _oq_parse(c, c['tail'] + chunk.decode('utf-8', 'replace'), day)
        return c['q']


def trade_levels(day: str, bars: list, by_day: dict, heat: dict, timeline: list, snaps: list, snaps0: list) -> dict:
    """{level: [strike or None per bar]}: each TRADE_LEVELS level as it stood at each bar."""
    times = [b[0] for b in bars]
    out = {k: [None] * len(bars) for k in TRADE_LEVELS}

    def asof(series_t, series_v, key):
        for i, t in enumerate(times):
            j = bisect_right(series_t, t) - 1
            if j >= 0 and t - series_t[j] <= STALE_SEC:
                out[key][i] = series_v[j]

    # gold: the biggest |GEX| strike of each heatmap snapshot (All)
    ht = [int(t) for t in heat.get('times', [])]
    gold = [heat['strikes'][max(range(len(col)), key=lambda n: abs(col[n]))] if col else None for col in heat.get('all', [])]
    asof(ht, gold, 'gold')
    asof([x[0] for x in timeline], [next((k for k, ns in x[1].items() if 'trapdoor' in ns), None) for x in timeline], 'trapdoor')
    for key, rows, field in (('0DTE put wall', snaps0, 'put_wall'), ('put wall', snaps, 'put_wall'), ('pin', snaps, 'pin')):
        out[key] = [_at(rows, t, field) for t in times]
    out['open'] = [bars[0][1]] * len(bars)
    prior = [d for d in by_day if d < day]
    if prior:
        prev = by_day[max(prior)]
        out['prev open'] = [prev[0][1]] * len(bars)
        out['prev close'] = [prev[-1][4]] * len(bars)
    return out


def _trade(q: dict, side: str, k: float, t: int, now: float) -> dict | None:
    """The option bought at the ask at minute t: P&L % at the bid 15 / 30 / 60 min later
    (None while still to come), whether the bid reached TRADE_HIT x paid within 60, and
    'tp': sold the first minute it did, else at the 60-min bid."""
    quotes = q.get((side, k))
    if not quotes:
        return None
    entry = quotes.get(t) or quotes.get(t - 60)
    if not entry:
        return None
    ask = entry[1]
    out = {'side': side, 'ask': ask}
    for h in HORIZONS:
        if t + 60 * h > now:
            out[str(h)] = None
            continue
        x = quotes.get(t + 60 * h) or quotes.get(t + 60 * (h - 1))
        out[str(h)] = round(100 * (x[0] - ask) / ask, 1) if x else None
    later = sorted((tt, b) for tt, (b, _) in quotes.items() if t < tt <= min(t + 3600, now))
    first = next((b for _, b in later if b >= TRADE_HIT * ask), None)
    done = t + 3600 <= now
    out['hit'] = True if first is not None else (False if done and later else None)
    out['tp'] = (round(100 * (first - ask) / ask, 1) if first is not None
                 else out['60'] if done else None)
    return out


def _first_move(closes: list, i: int, up: bool):
    """'bounce' / 'break': which SPX reached first within TRADE_MOVE_MIN, TRADE_MOVE_PTS
    the bounce way (up if `up`) or the same through. None: neither (or not yet known)."""
    c0, sign = closes[i], 1 if up else -1
    for j in range(i + 1, min(i + TRADE_MOVE_MIN + 1, len(closes))):
        d = sign * (closes[j] - c0)
        if d >= TRADE_MOVE_PTS:
            return 'bounce'
        if d <= -TRADE_MOVE_PTS:
            return 'break'
    return None


def predict_trades(day: str, bars: list, levels: dict, q: dict, now: float) -> list:
    """TOUCH TRADE rows at each level touch, and the no-level baseline every 15 min."""
    rows, t_open = [], _open_ts(day)
    if not q or not bars:
        return rows
    closes = [b[4] for b in bars]
    for name, L in list(levels.items()) + [(None, None)]:
        last = -10**9
        for i, (t, *_ohl, c) in enumerate(bars):
            m = (t - t_open) // 60
            if not TRADE_FIRST_MIN <= m <= TRADE_LAST_MIN or i < TRADE_LOOKBACK_MIN or t > now:
                continue
            if name is None:                              # baseline: 'from above' = fell over the lookback
                if m % TRADE_BASE_EVERY_MIN or closes[i - TRADE_LOOKBACK_MIN] == c:
                    continue
                at, from_above = None, closes[i - TRADE_LOOKBACK_MIN] > c
            else:
                at = L[i]
                if at is None or abs(c - at) > TRADE_TOUCH_PTS or i - last < TRADE_COOLDOWN_MIN:
                    continue
                far = [x - at for x in closes[i - TRADE_LOOKBACK_MIN:i]
                       if abs(x - at) >= TRADE_TOUCH_PTS + TRADE_APPROACH_PTS]
                if not far:
                    continue
                last, from_above = i, far[-1] > 0
            k = 5 * round(c / 5)
            r = {'kind': 'trade', 't': t, 'level': name or 'none', 'at': at, 'spot': c, 'k': k,
                 'from': 'above' if from_above else 'below', 'predict': TRADE_LEVELS.get(name),
                 'move': _first_move(closes, i, from_above),
                 'bounce': _trade(q, 'call' if from_above else 'put', k, t, now),
                 'break': _trade(q, 'put' if from_above else 'call', k, t, now)}
            if r['bounce'] or r['break']:
                rows.append(r)
    return rows


def day_rows(day: str, by_day: dict | None = None, now: float | None = None,
             data_dir: str = DATA_DIR) -> list:
    """Every prediction for one session, graded as far as the bars allow."""
    by_day = by_day if by_day is not None else sessions()
    bars = by_day.get(day) or []
    if len(bars) < 30:
        return []
    now = now or time.time()
    snaps = snapshots(day, data_dir=data_dir)
    snaps0 = snapshots(day, zero_dte=True, data_dir=data_dir)
    heat = gex_stats.load_heatmap('SPX', day=date.fromisoformat(day), data_dir=data_dir)
    timeline = level_timeline(heat)
    vix = vix_guess(day, by_day)
    rows = (predict_size(day, bars, baselines(day, by_day), snaps, timeline, now, vix)
            + predict_levels(day, bars, snaps, timeline)
            + predict_pin(day, bars, snaps, snaps0, now)
            + predict_charm(day, bars, now, data_dir)
            + predict_day_type(day, bars, by_day, snaps, now, vix)
            + predict_flow(day, bars, flow_minutes(day, data_dir), now)
            + predict_trades(day, bars, trade_levels(day, bars, by_day, heat, timeline, snaps, snaps0),
                             option_quotes(day, data_dir), now))
    for r in rows:
        r['day'] = day
    return rows


# ── grading ────────────────────────────────────────────────────────────────────

def grade(r: dict, h: int | None = None):
    """True / False once decided at horizon `h` minutes (PIN: at the close), None while
    pending or undecided, for rows that make a prediction."""
    k = r['kind']
    if not r.get('predict'):
        return None
    if k.startswith('size'):
        v = (r.get('h') or {}).get(str(h))
        return None if not v else (v[0] > v[1]) == (r['predict'] == 'bigger')
    if k in ('level', 'run'):
        if not r.get('first') or r['min'] > h:
            return None
        return r['first'] == r['predict']
    if k.startswith('pin'):
        return r.get('nearer')
    if k == 'charm':
        return None if r.get('up') is None else r['up'] == (r['predict'] == 'up')
    if k == 'day_type':
        return None if r.get('range') is None else (r['range'] > r['usual']) == (r['predict'] == 'bigger')
    if k == 'flow':
        v = (r.get('h') or {}).get(str(h))
        return None if not v else (v > 0) == (r['predict'] == 'up')
    return None


def status(r: dict, now: float) -> str:
    """'pending' / 'hit' / 'miss' / 'undecided' / 'comparison' for today's list (the
    middle horizon for SIZE, within 60 min for LEVEL / RUN, the close for PIN)."""
    if not r.get('predict'):
        return 'comparison'
    k = r['kind']
    if k == 'trade':                                      # its graded trade made money at 30 min
        v = (r.get(r['predict']) or {}).get('30')
        if v is None:
            return 'pending' if now - r['t'] < 60 * 32 else 'undecided'
        return 'hit' if v > 0 else 'miss'
    if k.startswith('size'):
        v = (r.get('h') or {}).get('30', (r.get('h') or {}).get('15'))
        if v is None:
            return 'pending'
        return 'hit' if grade(r, 30 if '30' in r['h'] else 15) else 'miss'
    if k in ('level', 'run'):
        if r.get('first'):
            return 'hit' if r['first'] == r['predict'] else 'miss'
        return 'pending' if r['until'] - r['t'] < 60 * (max(HORIZONS) - 1) and now - r['t'] < 3600 else 'undecided'
    if k == 'charm':
        if r.get('close') is None:
            return 'pending'
        return 'undecided' if r.get('up') is None else ('hit' if grade(r) else 'miss')
    if k == 'day_type':
        if r.get('range') is None:
            return 'pending' if now < r['t'] + 60 * (SESSION_MIN - DAY_TYPE_MIN) else 'undecided'
        return 'hit' if grade(r) else 'miss'
    if k == 'flow':                                       # the last 5 min, called on the next 5
        v = r['h'].get('5')
        if v is None:
            return 'pending' if now - r['t'] < 60 * 7 else 'undecided'
        return 'hit' if grade(r, 5) else 'miss' if v else 'undecided'
    return 'pending' if r.get('nearer') is None else ('hit' if r['nearer'] else 'miss')


def _rate(hits: int, n: int) -> dict:
    p = hits / n if n else None
    return {'n': n, 'hits': hits, 'rate': None if p is None else round(100 * p),
            'ci': None if p is None else round(196 * (p * (1 - p) / n) ** 0.5)}


def _fair(pairs: list) -> dict:
    """Fair score of (said bigger, was bigger) pairs: the hit rate on the bigger moves and on
    the smaller ones, averaged. Always saying "bigger" scores 50 however big a stretch runs
    (signed_gex_test.py: moves ran bigger ~70% of the time 10/14-10/30, which a plain hit
    rate pays for). No score until both kinds of move have happened."""
    big = [said for said, was in pairs if was]
    small = [not said for said, was in pairs if not was]
    if not big or not small:
        return {'rate': None, 'ci': None}
    a, b = sum(big) / len(big), sum(small) / len(small)
    return {'rate': round(50 * (a + b)),
            'ci': round(98 * (a * (1 - a) / len(big) + b * (1 - b) / len(small)) ** 0.5)}


def _fair_days(calls: list) -> dict:
    """_fair of (day, said, was) calls, with its ± counted in days: a minute apart they overlap,
    so a ± from the number of calls would shrink with no new information. It comes from the
    score leaving out each day in turn (a jackknife)."""
    tally = {}                                            # day -> [right, all] on each kind of move
    for day, said, was in calls:
        t = tally.setdefault(day, [0, 0, 0, 0])
        t[0 if was else 2] += said == was
        t[1 if was else 3] += 1
    score = lambda t: 50 * (t[0] / t[1] + t[2] / t[3]) if t[1] and t[3] else None
    total = [sum(x) for x in zip(*tally.values())] or [0, 0, 0, 0]
    out = {'rate': None, 'ci': None, 'days': len(tally), 'few': len(tally) < MIN_DAYS}
    full = score(total)
    if full is None:
        return out
    left = [s for t in tally.values() if (s := score([a - b for a, b in zip(total, t)])) is not None]
    out['rate'] = round(full)
    if len(left) > 1:
        mean = sum(left) / len(left)
        out['ci'] = round(1.96 * ((len(left) - 1) / len(left) * sum((s - mean) ** 2 for s in left)) ** 0.5)
    return out


def _majority(outcomes: list) -> int | None:
    """% a guess without GEX scores: always the more common outcome of these."""
    if not outcomes:
        return None
    share = sum(outcomes) / len(outcomes)
    return round(100 * max(share, 1 - share))


def summarize(rows: list) -> list:
    """One card per prediction: hit rate per horizon, the no-GEX comparison, details."""
    cards = []
    by = lambda kind: [r for r in rows if r['kind'] == kind]
    days = lambda rs: len({r['day'] for r in rs})
    pct = lambda a, b: f'{round(100 * a / b)}%' if b else '—'

    for kind, title, says in (
            ('size_regime', 'Size · regime',
             'Net GEX negative → the next move is bigger than usual; positive → smaller'),
            ('size_price', 'Size · GEX at price',
             'GEX at the price negative (accelerator) → bigger than usual; positive (brakes) → smaller')):
        rs, cols = by(kind), []
        # VIX1D joins the guesses once the app has it, and all three are scored on the same
        # calls: one it can't make (no VIX1D that day) is left out, as with the 15 min before
        use_vix = any(r.get('vix') for r in rs)
        if use_vix:
            rs = [r for r in rs if r.get('vix')]
        for h in HORIZONS:
            # graded rows the no-GEX guess can also call (it needs the 15 min before)
            g = [(r, r['h'][str(h)]) for r in rs if (r.get('h') or {}).get(str(h)) and r.get('prev')]
            hits = sum(1 for r, _ in g if grade(r, h))
            guess = [(r['prev'][0] > r['prev'][1]) == (v[0] > v[1]) for r, v in g]
            # where the two disagree, who was right
            split = [grade(r, h) for r, v in g if (r['prev'][0] > r['prev'][1]) != (r['predict'] == 'bigger')]
            split_vix = [grade(r, h) for r, v in g if use_vix and (r['vix'][0] > r['vix'][1]) != (r['predict'] == 'bigger')]
            fair = _fair_days([(r['day'], r['predict'] == 'bigger', v[0] > v[1]) for r, v in g])
            base_15 = _fair_days([(r['day'], r['prev'][0] > r['prev'][1], v[0] > v[1]) for r, v in g])['rate']
            base_vix = _fair_days([(r['day'], r['vix'][0] > r['vix'][1], v[0] > v[1]) for r, v in g])['rate'] if use_vix else None
            cols.append({'label': f'{h} min', **_rate(hits, len(g)), **fair,
                         'base': max((x for x in (base_15, base_vix) if x is not None), default=None),
                         'base_15': base_15, 'base_vix': base_vix,
                         'plain': _rate(hits, len(g))['rate'], 'plain_base': round(100 * sum(guess) / len(guess)) if guess else None,
                         'bigger': round(100 * sum(v[0] > v[1] for _, v in g) / len(g)) if g else None,
                         'split': _rate(sum(split), len(split)), 'split_vix': _rate(sum(split_vix), len(split_vix))})
        ratio = lambda neg: [v[0] / v[1] for r in rs for v in [(r.get('h') or {}).get('30')]
                             if v and v[1] and (r['gex'] < 0) == neg]
        neg, pos = ratio(True), ratio(False)
        detail = ' · '.join(x for x in (
            neg and f'negative: 30-min moves {statistics.median(neg):.2f}× usual (n {len(neg)})',
            pos and f'positive: {statistics.median(pos):.2f}× usual (n {len(pos)})') if x)
        sp = cols[1]['split']
        if sp['n']:
            detail += f' · when GEX and recent moves disagreed, GEX was right {sp["rate"]}% (n {sp["n"]}, 30 min)'
        c30 = cols[1]
        if c30['base_vix'] is not None:
            sv = c30['split_vix']
            detail += (f' · the two guesses, 30 min: last 15 min {c30["base_15"]}, VIX1D {c30["base_vix"]}'
                       + (f' · when GEX and VIX1D disagreed, GEX was right {sv["rate"]}% (n {sv["n"]})' if sv['n'] else ''))
        if c30['plain'] is not None:
            detail += f' · plain hit rate {c30["plain"]}% vs {c30["plain_base"]}% (30 min), with moves bigger than usual {c30["bigger"]}% of the time'
        vs = 'the last 15 min moved more than usual → the next 15 / 30 / 60 will too'
        cards.append({'key': kind, 'title': title, 'says': says,
                      'vs': f'no GEX, the better of: {vs}; VIX1D is above its usual for the time of day → so is the move'
                            if use_vix else f'no GEX: {vs}',
                      'cols': cols, 'detail': detail, 'days': days(rs)})

    # day type: one call a day, scored only on the days after it was found. As in
    # tools/day_type_test.py, a day counts once both guesses can call it too
    rs = [r for r in by('day_type') if r.get('range') is not None and r.get('yesterday') is not None]
    use_vix = any(r.get('vix') for r in rs)               # as on the Size cards
    if use_vix:
        rs = [r for r in rs if r.get('vix')]
    was = lambda r: r['range'] > r['usual']

    def day_score(sub):
        said = [r['predict'] == 'bigger' for r in sub]
        return {**_rate(sum(s == was(r) for s, r in zip(said, sub)), len(sub)),
                **_fair(list(zip(said, map(was, sub)))),
                'so_far': _fair([(r['so_far'], was(r)) for r in sub])['rate'],
                'yesterday': _fair([(r['yesterday'], was(r)) for r in sub])['rate'],
                'vix': _fair([(r['vix'][0] > r['vix'][1], was(r)) for r in sub])['rate'] if use_vix else None}

    def day_split(sub):
        neg, pos = [was(r) for r in sub if r['gex'] < 0], [was(r) for r in sub if r['gex'] >= 0]
        return (f'rest of day bigger {pct(sum(neg), len(neg))} of negative days (n {len(neg)}) '
                f'vs {pct(sum(pos), len(pos))} of positive (n {len(pos)})')

    new, found = [r for r in rs if r['day'] > DAY_TYPE_FOUND], [r for r in rs if r['day'] <= DAY_TYPE_FOUND]
    n_, f_ = day_score(new), day_score(found)
    detail = f'new days so far: {n_["hits"]} right of {n_["n"]}' + (f' · {day_split(new)}' if new else '')
    if n_['vix'] is not None:
        detail += f' · the guesses on them: day so far {n_["so_far"]}, yesterday {n_["yesterday"]}, VIX1D {n_["vix"]}'
    if f_['rate'] is not None:
        detail += (f' · the {f_["n"]} days it was found on, which can\'t test it: fair {f_["rate"]} ±{f_["ci"]} vs '
                   f'{f_["so_far"]} (day so far) and {f_["yesterday"]} (yesterday)'
                   + (f' and {f_["vix"]} (VIX1D)' if use_vix else '') + f', {day_split(found)}')
    cards.append({'key': 'day_type', 'title': 'Day type · noon net GEX',
                  'says': 'At 12:00 net GEX negative → the rest of the day runs bigger than usual; positive → smaller',
                  'vs': 'no GEX, the better of: the day so far ran bigger than usual → so will the rest; yesterday did → so will today'
                        + ('; VIX1D at 12:00 is above its usual → so is the rest' if use_vix else ''),
                  'cols': [{**n_, 'label': 'new days only',
                            'base': max((x for x in (n_['so_far'], n_['yesterday'], n_['vix']) if x is not None), default=None)}],
                  'detail': detail, 'days': days(new)})

    # flow: both kinds of move scored alike, so a falling market gives "sold" nothing
    rs = by('flow')
    for n in map(str, FLOW_LOOKS):
        cols = []
        for h in map(str, FLOW_HORIZONS):
            g = [(r['day'], r['flow'][n] > 0, r['past'][n] > 0, r['h'][h] > 0) for r in rs
                 if r['flow'][n] and r['past'][n] and r['h'][h]]
            cols.append({'label': f'next {h} min', 'named': True, 'n': len(g),
                         **_fair_days([(d, f, up) for d, f, _, up in g]),
                         'base': _fair_days([(d, p, up) for d, _, p, up in g])['rate']})
        cards.append({'key': f'flow_{n}', 'title': f'Flow · last {n} min',
                      'says': f'Customers net bought 0DTE delta over the last {n} min → SPX goes up next; net sold → down',
                      'vs': f"no flow: SPX's own last {n} min carries on", 'cols': cols, 'detail': '', 'days': days(rs)})

    rs = by('level')
    cols = []
    for h in HORIZONS:
        g = [r for r in rs if grade(r, h) is not None]
        cols.append({'label': f'{h} min', **_rate(sum(1 for r in g if grade(r, h)), len(g)),
                     'base': _majority([r['first'] == 'hold' for r in g])})
    dec = [r for r in rs if r.get('first')]
    pos = [r for r in dec if r['gex'] > 0]
    neg = [r for r in dec if r['gex'] <= 0]
    detail = (f'positive-GEX levels held {pct(sum(r["first"] == "hold" for r in pos), len(pos))} (n {len(pos)})'
              f' · negative-GEX levels broke {pct(sum(r["first"] == "break" for r in neg), len(neg))} (n {len(neg)})'
              f' · undecided after 60 min: {len(rs) - len(dec)}')
    cards.append({'key': 'level', 'title': 'Levels · hold or break',
                  'says': 'Price reaches a gamma level: a positive-GEX strike holds, a negative one breaks',
                  'vs': 'always guess the commoner outcome', 'cols': cols, 'detail': detail, 'days': days(rs)})

    rs = by('run')
    cols = []
    for h in HORIZONS:
        run = lambda sub: [r['first'] == 'run' for r in sub if r.get('first') and r['min'] <= h]
        n_ = run([r for r in rs if r['gex'] < 0])
        p_ = run([r for r in rs if r['gex'] >= 0])
        cols.append({'label': f'{h} min', **_rate(sum(n_), len(n_)),
                     'base': round(100 * sum(p_) / len(p_)) if p_ else None})
    cards.append({'key': 'run', 'title': 'Breaks · keep running',
                  'says': f'A negative-GEX level breaks → price runs {RUN_PTS:g} more points before reclaiming it',
                  'vs': 'the same after positive-GEX levels break', 'cols': cols,
                  'detail': f'breaks: {sum(r["gex"] < 0 for r in rs)} through negative-GEX levels, '
                            f'{sum(r["gex"] >= 0 for r in rs)} through positive', 'days': days(rs)})

    for kind, title in (('pin_true', 'Pin · True Pin'), ('pin_0dte', 'Pin · 0DTE pin')):
        rs = [r for r in by(kind) if r.get('nearer') is not None]
        yes = [r['nearer'] for r in rs if r['gex0'] > 0]
        no = [r['nearer'] for r in rs if r['gex0'] <= 0]
        move = [abs(r['spot'] - r['pin']) - abs(r['close'] - r['pin']) for r in rs if r['gex0'] > 0]
        cards.append({'key': kind, 'title': title,
                      'says': 'From 14:00 with 0DTE gamma positive → the close lands nearer the pin than price is then',
                      'vs': 'the same with 0DTE gamma negative',
                      'cols': [{'label': 'at the close', **_rate(sum(yes), len(yes)),
                                'base': round(100 * sum(no) / len(no)) if no else None}],
                      'detail': f'positive 0DTE gamma: the gap to the pin closed by a median '
                                f'{statistics.median(move):+.1f} pts (n {len(move)})' if move else '',
                      'days': days(rs)})

    # charm: the flow's sign at price vs always guessing the commoner direction
    rs = [r for r in by('charm') if r.get('up') is not None]
    hits = [r['up'] == (r['predict'] == 'up') for r in rs if r.get('predict')]
    toward = [r['up'] == (r['pull'] > r['spot']) for r in rs if r.get('pull') is not None and abs(r['pull'] - r['spot']) >= 1]
    cards.append({'key': 'charm', 'title': 'Charm · drift into the close',
                  'says': "From 14:00, the dealers' 0DTE charm flow at price BUY → SPX closes higher, SELL → lower",
                  'vs': 'always guess the commoner direction',
                  'cols': [{'label': 'at the close', **_rate(sum(hits), len(hits)), 'base': _majority([r['up'] for r in rs])}],
                  'detail': (f'toward the charm pull (the level the decay drifts price to, when one is within '
                             f'{charm_map.SPAN_PTS} pts): {_rate(sum(toward), len(toward))["rate"]}% (n {len(toward)}) · '
                             'experimental: the 2026-06..10 backtest was right in Oct, wrong Jun-Sep (tools/charm_map_test.py)')
                            if toward else 'experimental (tools/charm_map_test.py)',
                  'days': days(rs)})

    # touch trades: average P&L % (ask in, bid out) vs the same trade at no level
    rs = by('trade')
    base = [r for r in rs if r['level'] == 'none']
    pnl = lambda sub, trade, h: [x for r in sub for x in [(r.get(trade) or {}).get(str(h))] if x is not None]

    def pnl_cols(sub, base_sub, trade):
        cols = []
        for h in HORIZONS:
            v, b = pnl(sub, trade, h), pnl(base_sub, trade, h)
            cols.append({'label': f'{h} min', 'pnl': True, 'n': len(v),
                         'rate': round(sum(v) / len(v)) if v else None,
                         'ci': round(1.96 * statistics.stdev(v) / len(v) ** 0.5) if len(v) > 1 else 0,
                         'base': round(sum(b) / len(b)) if b else None})
        return cols

    def hit(sub, trade):
        h = [r[trade]['hit'] for r in sub if r.get(trade) and r[trade].get('hit') is not None]
        return f'{round(100 * sum(h) / len(h))}%' if h else '—'

    def moved(sub, trade):
        """% of decided touches where SPX went TRADE_MOVE_PTS the trade's way first."""
        m = [r['move'] == trade for r in sub if r.get('move')]
        return f'{round(100 * sum(m) / len(m))}% (n {len(m)})' if m else '—'

    def tp(sub, trade):
        v = [r[trade]['tp'] for r in sub if r.get(trade) and r[trade].get('tp') is not None]
        return f'{sum(v) / len(v):+.0f}% (n {len(v)})' if v else '—'

    def detail(sub, base_sub, trade):
        return (f'SPX {TRADE_MOVE_PTS:g} pts its way first {moved(sub, trade)} vs {moved(base_sub, trade)} at no level'
                f' · take profit at +{100 * (TRADE_HIT - 1):.0f}% (else out at 60 min) {tp(sub, trade)} vs {tp(base_sub, trade)}'
                f' · hit +{100 * (TRADE_HIT - 1):.0f}% within an hour {hit(sub, trade)} vs {hit(base_sub, trade)}')

    buys = {'bounce': 'a call if price came down to it, a put if it came up',
            'break': 'a put if price came down to it, a call if it came up'}
    for name, trade in TRADE_LEVELS.items():
        sub = [r for r in rs if r['level'] == name]
        other = 'break' if trade == 'bounce' else 'bounce'
        o30 = pnl(sub, other, 30)
        cards.append({'key': f'trade_{name}', 'title': f'Touch trade · {name}',
                      'says': f'Price comes within {TRADE_TOUCH_PTS:g} pts of the {name} → buy the 0DTE {trade} '
                              f'({buys[trade]}) at the ask, sell at the bid: average P&L % of what was paid',
                      'vs': f'the same {trade} trade every 15 min at no level',
                      'cols': pnl_cols(sub, base, trade),
                      'detail': detail(sub, base, trade)
                                + (f' · the {other} instead: {sum(o30) / len(o30):+.0f}% at 30 min (n {len(o30)})' if o30 else ''),
                      'days': days(sub)})
    minute = lambda r: (r['t'] - _open_ts(r['day'])) // 60
    mid = [r for r in rs if r['level'] != 'none' and MIDDAY[0] <= minute(r) < MIDDAY[1]]
    mid_base = [r for r in base if MIDDAY[0] <= minute(r) < MIDDAY[1]]
    cards.append({'key': 'trade_midday', 'title': 'Touch trade · midday',
                  'says': f'Any of those levels reached 12:00-14:00 → buy the 0DTE bounce ({buys["bounce"]}): average P&L %',
                  'vs': 'bounce trades every 15 min at no level, 12:00-14:00', 'cols': pnl_cols(mid, mid_base, 'bounce'),
                  'detail': detail(mid, mid_base, 'bounce'), 'days': days(mid)})
    return cards


# ── saving finished days, and the page's summary ───────────────────────────────

_saved = {'sig': None, 'rows': []}
_save_lock = threading.Lock()
_building = threading.Event()


def saved_rows(path: str = SAVE_FILE) -> list:
    """This rules version's saved rows (re-read when the file changes)."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    sig = (path, st.st_size, st.st_mtime, RULES_VERSION)
    if _saved['sig'] == sig:
        return _saved['rows']
    rows = []
    with open(path, encoding='utf-8') as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get('v') == RULES_VERSION:
                rows.append(r)
    _saved.update(sig=sig, rows=rows)
    return rows


def recorded_days(data_dir: str = DATA_DIR) -> list:
    """Sessions with GEX snapshots recorded."""
    days = set()
    for p in glob.glob(os.path.join(data_dir, 'gex_snapshots_SPX_2*.csv*')):
        days.add(os.path.basename(p)[len('gex_snapshots_SPX_'):][:10])
    return sorted(days)


def save_finished_days(data_dir: str = DATA_DIR, path: str = SAVE_FILE, today: str | None = None) -> int:
    """Grade and append every finished recorded day not saved under RULES_VERSION yet.
    A day with nothing to grade gets a marker row so it isn't redone."""
    today = today or datetime.now(ET).date().isoformat()
    with _save_lock:
        have = {r['day'] for r in saved_rows(path)}
        todo = [d for d in recorded_days(data_dir) if d < today and d not in have]
        if not todo:
            return 0
        by_day = sessions(max_age=0)
        n = 0
        with open(path, 'a', encoding='utf-8') as f:
            for d in todo:
                try:
                    rows = day_rows(d, by_day, now=time.time(), data_dir=data_dir)
                except Exception as e:  # one bad day must not stop the rest (or be redone each poll)
                    print(f'[predictions] {d}: {e}')
                    rows, err = [], str(e)
                else:
                    err = None
                for r in rows or [{'kind': 'none', 'day': d, **({'error': err} if err else {})}]:
                    f.write(json.dumps({'v': RULES_VERSION, **r}, separators=(',', ':')) + '\n')
                n += len(rows)
        print(f'[predictions] saved {len(todo)} day(s), {n} predictions')
        return n


def _save_in_background():
    if _building.is_set():
        return
    _building.set()

    def run():
        try:
            save_finished_days()
        except Exception as e:
            print(f'[predictions] save failed: {e}')
        finally:
            _building.clear()
    threading.Thread(target=run, daemon=True, name='predictions_save').start()


_today = {'at': 0.0, 'day': None, 'rows': []}


def _listed(rows: list, now: float) -> list:
    """Today's list, newest first: not the trades' baseline, and the calls made every minute
    only every LIST_EVERY_MIN, or they'd bury the levels and pins."""
    show = lambda r: not (r['kind'] == 'trade' and r['level'] == 'none') and (
        r['kind'] not in EVERY_MINUTE or not (r['t'] - _open_ts(r['day'])) % (60 * LIST_EVERY_MIN))
    return sorted((dict(r, status=status(r, now)) for r in rows if show(r)), key=lambda r: -r['t'])


def summary(now: float | None = None) -> dict:
    """The page's scoreboard: cards over saved days + today, and today's predictions."""
    now = now or time.time()
    today = datetime.fromtimestamp(now, ET).date().isoformat()
    saved = [r for r in saved_rows() if r['kind'] != 'none' and r['day'] != today]
    have = {r['day'] for r in saved_rows()}
    if any(d < today and d not in have for d in recorded_days()):
        _save_in_background()
    if _today['day'] != today or now - _today['at'] > 50:
        try:
            rows = day_rows(today, now=now)
        except Exception as e:
            print(f'[predictions] today: {e}')
            rows = []
        _today.update(at=now, day=today, rows=rows)
    live = _today['rows']
    return {'rules': RULES_VERSION, 'cards': summarize(saved + live),
            'days': len({r['day'] for r in saved + live}), 'building': _building.is_set(),
            'today': _listed(live, now)[:80],
            'settings': {'touch': TOUCH_PTS, 'arm': ARM_PTS, 'break': BREAK_PTS, 'hold': HOLD_PTS,
                         'run': RUN_PTS, 'base_sessions': BASE_SESSIONS}}
