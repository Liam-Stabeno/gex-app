"""
flow_burst.py — Flags a burst of one-way 0DTE buying or selling, and grades every flag.

Each finished minute: the last 5 minutes of 0DTE direction flow (delta_flow: calls bought and
puts sold up, puts bought and calls sold down) against what 5 minutes of it has been like so far
today. 2.5 times that or more is a burst; then nothing for 10 minutes. `calm` = SPX hadn't moved
more than usual when it was flagged: the flow came before any move.

EXPERIMENTAL. 40 days, 10/14-12/28/2026 (tools/flow_burst_test.py, rerun weekly): 5-6 a day; SPX
had already gone ~8 pts the burst's way in 95%, and was further that way 15 min later in 60%
(+2.9 ±2.2 pts; +2.2 ±1.9 getting in a minute later). From a calm price: 23 flags, a coin flip.

Not announced, and off on the pages unless switched on: nearly all of a burst comes from trades whose
side is an estimate (30 days to 12/31/2026: 1 of 163 bursts had half its flow from trades with a
known side, and ~40% came in matching sizes, as the parts of one order do).

Saved per day in data/flow_bursts_SPX_<date>.json with SPX's move 5 / 15 / 30 min after each.
A day without a file (before 12/29/2026) is worked out from its saved flow and SPX's bars.
"""
import json
import math
import os
import threading
import time
from datetime import date, datetime, time as dtime, timedelta

import delta_flow

ET = delta_flow.ET
LOOK      = 5          # minutes of flow in a burst
MULT      = 2.5        # times what LOOK minutes have been like so far today
WARM      = 25         # minutes after 9:30 before the first flag: "so far today" needs some today
GAP       = 10         # minutes from one flag to the next
CALM      = 1.5        # calm: SPX's 5-minute move is under this many typical 1-minute moves
AFTER     = (5, 15, 30)
SESSION   = 390
ONE       = 0.5        # one trade making up this share of the burst is named
SHARE     = 0.25       # the smaller side is named too from this share of the burst

_lock = threading.Lock()
_state = {'day': None, 'flags': []}
_push = _closes = None


# ── the rule (the live flags, past days and the weekly test all use this) ────────────────
def per_minute(points: list, t_open: int) -> list:
    """{time, value} running totals -> what each minute of the session added"""
    out, prev = [0.0] * SESSION, 0.0
    for p in points:
        i = (p['time'] - t_open) // 60
        if 0 <= i < SESSION:
            out[i] += p['value'] - prev
        prev = p['value']
    return out


def _filled(close: dict, t_open: int, n: int) -> list:
    out, last = [], None
    for i in range(n):
        last = close.get(t_open + 60 * i, last)
        out.append(last)
    return out


def scan(call: list, put: list, close: dict, t_open: int, n: int) -> list:
    """The flags in the day's first n minutes. call / put: per_minute(); close: {minute: SPX}.
    A flag's `time` is when it could be known: the end of its last minute."""
    x = [call[i] + put[i] for i in range(n)]
    px = _filled(close, t_open, n)
    out, square, last = [], 0.0, -GAP
    for i in range(n):
        if i >= LOOK:
            square += x[i - LOOK] ** 2               # every minute before this burst's five
        if i < WARM or i - last < GAP or px[i] is None or px[i - LOOK] is None or not square:
            continue
        flow = sum(x[i - LOOK + 1:i + 1])
        mult = abs(flow) / math.sqrt(square / (i - LOOK + 1) * LOOK)
        if mult < MULT:
            continue
        steps = [abs(px[j] - px[j - 1]) for j in range(max(1, i - 29), i + 1) if px[j - 1] is not None]
        if len(steps) < 15:
            continue
        last, up = i, flow > 0
        moved = px[i] - px[i - LOOK]
        c, p = sum(call[i - LOOK + 1:i + 1]), sum(put[i - LOOK + 1:i + 1])
        out.append({'time': t_open + 60 * (i + 1), 'dir': 1 if up else -1, 'flow': round(flow), 'mult': round(mult, 1),
                    'call': round(c), 'put': round(p), 'what': what(c, p, up), 'spot': round(px[i], 2), 'moved': round(moved, 2),
                    'calm': abs(moved) <= CALM * sum(steps) / len(steps)})
    return out


def what(call: float, put: float, up: bool) -> str:
    """Which trades made it, the bigger first: 'calls bought', 'calls bought, puts sold' ..."""
    s = 1 if up else -1
    parts = [(s * call, 'calls bought' if up else 'calls sold'), (s * put, 'puts sold' if up else 'puts bought')]
    parts.sort(key=lambda a: -a[0])
    total = sum(max(a, 0) for a, _ in parts)
    return ', '.join(name for a, name in parts if a > 0 and a >= SHARE * total)


def one_trade(f: dict, biggest) -> dict:
    """Names the trade when a single one made most of the burst. It can be half of a two-part
    order, whose side can't be told: 12/29/2026's 5,250 of the 7450 puts, sold with the calls."""
    b = biggest(f['time'] - 60 * LOOK, f['time'])
    if b and b[0] * f['dir'] >= ONE * abs(f['flow']):
        sym = b[2]
        f['one'] = f"{int(b[1]):,} of the {int(sym[13:18])} {'calls' if sym[12] == 'C' else 'puts'}"
    return f


def grade(flags: list, close: dict, now: float) -> list:
    """Each flag's SPX move its way (+) or against it, AFTER minutes on; None until then."""
    for f in flags:
        f['after'] = {str(m): round((close[f['time'] + 60 * (m - 1)] - f['spot']) * f['dir'], 2)
                      if now >= f['time'] + 60 * m and f['time'] + 60 * (m - 1) in close else None for m in AFTER}
    return flags


# ── live ─────────────────────────────────────────────────────────────────────────────────
def _path(day: str, data_dir: str | None = None) -> str:
    return os.path.join(data_dir or delta_flow._DATA_DIR, f'flow_bursts_SPX_{day}.json')


def _open_ts(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), dtime(9, 30), ET).timestamp())


def _save(day: str, flags: list, data_dir: str | None = None):
    path = _path(day, data_dir)
    with open(path + '.tmp', 'w') as f:
        json.dump(flags, f)
    os.replace(path + '.tmp', path)


def check(now: float, series: dict, close: dict, data_dir: str | None = None, biggest=delta_flow.biggest) -> list:
    """Run once a minute: the new flags, saved with today's earlier ones. A flag once shown is
    never changed or dropped, and only the minute that just ended can raise one, so a restart
    doesn't announce old ones (they are filled in quietly)."""
    day = datetime.fromtimestamp(now, ET).date().isoformat()
    t_open = _open_ts(day)
    n = min(SESSION, int(now - t_open) // 60)
    if n <= WARM:
        return []
    found = scan(per_minute(series['call'], t_open), per_minute(series['put'], t_open), close, t_open, n)
    with _lock:
        if _state['day'] != day:
            _state.update(day=day, flags=_read(day, data_dir) or [])
        flags = _state['flags']
        new = [one_trade(f, biggest) for f in found if all(abs(f['time'] - g['time']) >= 60 * GAP for g in flags)]
        flags.extend(new)
        flags.sort(key=lambda f: f['time'])
        before = json.dumps(flags)
        grade(flags, close, now)
        if new or json.dumps(flags) != before:
            _save(day, flags, data_dir)
    return [f for f in new if f['time'] == t_open + 60 * n]


def text(f: dict) -> tuple:
    """(title, line) of the note on the page"""
    b = abs(f['flow']) / 1e9
    size = f'${b:.1f}B' if b >= 1 else f'${b * 1000:.0f}M'
    title = f"{'▲ BULLISH' if f['dir'] > 0 else '▼ BEARISH'} flow: {f['what']}"
    moved = 'price still calm' if f['calm'] else f"already {f['moved']:+.1f} pts in 5 min"
    one = f" Mostly ONE trade, {f['one']}: may be part of a two-part order." if f.get('one') else ''
    return title, f"0DTE {size} in 5 min, {f['mult']:.1f}x normal today. SPX {f['spot']:.2f}, {moved}.{one}"


def configure(push, closes):
    """push(dict): to the pages. closes(): {minute: SPX} today."""
    global _push, _closes
    _push, _closes = push, closes


def loop():
    while True:
        time.sleep(62 - time.time() % 60)             # 2 s into each minute: the last one is complete
        try:
            now = time.time()
            dt = datetime.fromtimestamp(now, ET)
            if dt.weekday() > 4 or not dtime(9, 30) <= dt.time() < dtime(16, 31):
                continue
            series = delta_flow.get_series_0dte(dt)
            if not series['call'] and not series['put']:
                continue
            for f in check(now, series, _closes()):
                title, line = text(f)
                _push({'type': 'flow_burst', **f, 'title': title, 'line': line})
                print(f"[flow_burst] {'UP' if f['dir'] > 0 else 'DOWN'}: {f['what']} | {line}")   # plain letters: any console can print it
        except Exception as e:
            print(f'[ERROR] flow_burst: {e}')


# ── any day ──────────────────────────────────────────────────────────────────────────────
def _read(day: str, data_dir: str | None = None) -> list | None:
    try:
        with open(_path(day, data_dir)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def closes_of(day: str) -> dict:
    from price_history import load_range
    t = _open_ts(day)
    return {c['datetime'] // 1000: c['close'] for c in load_range('$SPX', t * 1000, (t + 60 * SESSION) * 1000)}


def from_saved(day: str, data_dir: str | None = None, close: dict | None = None) -> list:
    """The day's flags worked out from its saved flow ([] without one)."""
    from gex_stats import day_file, open_text
    path = day_file(f'delta_flow_ticks_{day}.json', data_dir or delta_flow._DATA_DIR)
    close = closes_of(day) if close is None else close
    if not path or not close:
        return []
    with open_text(path) as f:
        pts = json.load(f)['points']
    t = _open_ts(day)
    n = min(SESSION, (max(close) - t) // 60 + 1)
    return grade(scan(per_minute(pts.get('0dte_call', []), t), per_minute(pts.get('0dte_put', []), t), close, t, n), close, max(close) + 60)


def get(day: str | None = None) -> list:
    """The day's flags (default today's)."""
    today = datetime.now(ET).date().isoformat()
    if (day or today) == today:
        with _lock:
            if _state['day'] == today:
                return [dict(f) for f in _state['flags']]
        return _read(today) or []
    saved = _read(day)
    return from_saved(day) if saved is None else saved
