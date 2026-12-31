"""
background.py — Background loops and streamer callbacks.

All functions that run in background threads or are called by the WebSocket
streamer. Initialized at startup via init() to receive shared state references
from dashboard.py without circular imports.

Public API:
    init(...)             — inject shared state at startup
    refresh_gex(symbol)   — fetch and cache one GEX symbol
    refresh_price(symbol) — fetch and cache price candles for one symbol
    gex_loop()            — runs in a daemon thread
    price_loop()          — runs in a daemon thread
    on_streamer_candle(c) — WebSocket candle callback
    on_flow_alert(a)      — WebSocket flow alert callback
"""

import csv
import json
import os
import time
import threading
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from gex import (get_access_token, fetch_option_chain, parse_gex, find_key_levels, get_watch_contracts,
                 TRUE_PIN_WEIGHTS, pick_with_hysteresis, confirmed_pick, sticky_levels, drop_expired,
                 login_lapses_at, request_reauth)
from price_history import fetch_candles, append_candles, append_new, replace_candles, CACHE_DAYS
import bs
import charm_map
import research
import delta_flow
import flow_alerts
import flow_burst
import market_recorder
import rolling_profile
import sse
import expiry
import tos_rtd

_SRC_DIR     = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DIR = os.path.dirname(_SRC_DIR)
_DATA_DIR    = os.path.join(_PROJECT_DIR, 'data')

_GEX_SNAPSHOT_FIELDS  = ['timestamp', 'spot', 'total_gex', 'regime',
                          'flip_level', 'put_wall', 'call_wall', 'pin',
                          'strike_min', 'strike_max', 'true_pin', 'charm_flow']
_last_true_pin: dict = {}   # display symbol -> latest TRUE PIN from the live loop
_gex_by_exp: dict = {}      # display symbol -> gex_by_expiry() from the latest chain refresh
_true_pin_pending: dict = {}  # challenger strike waiting out TRUE_PIN_CONFIRM_SEC
_last_charm_flow: dict = {} # display symbol -> latest charm hedge flow, $/hr
_charm_map: dict = {}       # display symbol -> (time, the 0DTE charm map: charm_map.charm_map)
CHARM_MAP_EVERY_SEC = 10    # ~80 prices x the 0DTE contracts: not every 2 s loop
CHARM_RECORD_EVERY_SEC = 60 # the map and its book, saved per day (charm_map.py)
_charm_recorded: dict = {}  # display symbol -> time.time() of the last saved line
_live_0dte: dict = {}       # display symbol -> (time.time(), {strike: net GEX}) from the live loop
LIVE_FRESH_SEC = 15         # older than this (stream down, after the close): not live
_level_state: dict = {}     # (display symbol, 'multi'|'0dte') -> last published levels (sticky)
_level_seeded: set = set()


def _seed_level_state(sym: str):
    """After a restart, continue from the last saved levels instead of starting
    fresh (a fresh start re-picks between near-equal strikes and the trail jumps)."""
    if sym in _level_seeded:
        return
    _level_seeded.add(sym)
    day = datetime.now().strftime('%Y-%m-%d')
    for tag, kind in (('snapshots', 'multi'), ('0dte_snapshots', '0dte')):
        path = os.path.join(_DATA_DIR, f'gex_{tag}_{sym}_{day}.csv')
        if not os.path.exists(path):
            continue
        try:
            with open(path, newline='') as f:
                rows = list(csv.DictReader(f))
        except OSError:
            continue
        if not rows:
            continue
        last = rows[-1]
        num = lambda v: float(v) if v not in (None, '') else None
        _level_state[(sym, kind)] = {k: num(last.get(k)) for k in ('put_wall', 'call_wall', 'pin')}
        if kind == 'multi' and num(last.get('true_pin')) is not None:
            _last_true_pin.setdefault(sym, num(last.get('true_pin')))
_WATCHLIST_FIELDS     = ['timestamp', 'symbol', 'strike', 'side',
                          'expiry_label', 'delta', 'oi']


def _append_gex_snapshot(sym: str, tag: str, row: dict):
    """Append one row to gex_{tag}_{sym}_{date}.csv, writing header if new."""
    date  = datetime.now().strftime('%Y-%m-%d')
    path  = os.path.join(_DATA_DIR, f'gex_{tag}_{sym}_{date}.csv')
    fields = _GEX_SNAPSHOT_FIELDS
    new_file = not os.path.exists(path)
    if not new_file:
        _upgrade_snapshot_header(path, fields)
    with open(path, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            writer.writeheader()
        writer.writerow(row)


# ── Strike × expiration GEX history ──────────────────────────────────────────
# One JSONL file per ET day, one line per snapshot:
#   {"ts", "spot", "exp": [expiries], "rows": [[strike, exp_idx, call_oi, put_oi, net_gex], ...],
#    "live0": [[strike, net_gex], ...]}   (live0: the live loop's 0DTE, when fresh)
# Cells with no OI on either side are left out. The first line of each day
# records the opening OI (it only changes overnight).
_ET               = ZoneInfo('America/New_York')
GRID_INTERVAL_SEC = 50       # snapshot every chain refresh (~60 s); was 300 before 2026-10-07
GRID_KEEP_DAYS    = None     # keep forever (finished days are gzipped by gex_stats.archive_old_files)
_grid_last_ts: dict = {}     # sym -> time.time() of last snapshot
_grid_cleaned_day: dict = {} # sym -> ET date of last cleanup


def live_0dte(sym: str = 'SPX') -> dict | None:
    """Today's 0DTE net GEX per strike from the live loop (gamma solved from streamed
    quotes, every ~2 s), or None when it's older than LIVE_FRESH_SEC."""
    hit = _live_0dte.get(sym)
    return dict(hit[1]) if hit and time.time() - hit[0] <= LIVE_FRESH_SEC else None


def _record_charm(sym: str, spot: float, cmap: dict, contracts: list, flow_all: float):
    """A line a minute of the session in data/charm_map_<sym>_<date>.jsonl."""
    now = time.time()
    et = datetime.now(_ET)
    if (now - _charm_recorded.get(sym, 0) < CHARM_RECORD_EVERY_SEC or et.weekday() >= 5
            or et.time() < dtime(9, 30) or expiry.is_expired(et.date().isoformat(), et)):
        return
    _charm_recorded[sym] = now
    path = os.path.join(_DATA_DIR, f'charm_map_{sym}_{et.date().isoformat()}.jsonl')
    try:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(charm_map.record_line(et, spot, cmap, contracts, flow_all), separators=(',', ':')) + '\n')
    except OSError as e:
        print(f'[charm map] {sym}: write failed: {e}')


def _record_gex_grid(sym: str, raw_df, spot: float):
    now = time.time()
    if now - _grid_last_ts.get(sym, 0) < GRID_INTERVAL_SEC:
        return
    et = datetime.now(_ET)
    if et.weekday() >= 5 or et.time() < dtime(9, 30) or expiry.is_expired(et.date().isoformat(), et):
        return
    if raw_df is None or raw_df.empty:
        return
    _grid_last_ts[sym] = now

    df   = raw_df.assign(call_oi=raw_df['oi'].where(raw_df['type'] == 'call', 0),
                         put_oi=raw_df['oi'].where(raw_df['type'] == 'put', 0))
    cell = (df.groupby(['expiration', 'strike'])[['call_oi', 'put_oi', 'gex']]
              .sum().reset_index())
    cell = cell[(cell['call_oi'] > 0) | (cell['put_oi'] > 0)]
    exps = sorted(cell['expiration'].unique())
    idx  = {e: i for i, e in enumerate(exps)}
    rows = [[float(r.strike), idx[r.expiration], int(r.call_oi), int(r.put_oi), round(float(r.gex))]
            for r in cell.itertuples(index=False)]

    snap = {'ts': et.isoformat(timespec='seconds'), 'spot': float(spot), 'exp': exps, 'rows': rows}
    # the live 0DTE beside the chain's (from 2026-10-29): the heatmap and levels read it
    # in place of the chain's 0DTE, so history matches what the page showed live
    live = live_0dte(sym)
    if live:
        snap['live0'] = [[float(k), round(g)] for k, g in sorted(live.items())]

    day  = et.date().isoformat()
    path = os.path.join(_DATA_DIR, f'gex_grid_{sym}_{day}.jsonl')
    try:
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(snap, separators=(',', ':')) + '\n')
    except OSError as e:
        print(f'[GEX grid] {sym}: write failed: {e}')

    if GRID_KEEP_DAYS is not None and _grid_cleaned_day.get(sym) != day:
        _grid_cleaned_day[sym] = day
        prefix = f'gex_grid_{sym}_'
        for name in os.listdir(_DATA_DIR):
            if not (name.startswith(prefix) and name.endswith('.jsonl')):
                continue
            try:
                d = datetime.strptime(name[len(prefix):-len('.jsonl')], '%Y-%m-%d').date()
                if (et.date() - d).days > GRID_KEEP_DAYS:
                    os.remove(os.path.join(_DATA_DIR, name))
            except (ValueError, OSError):
                continue


def _upgrade_snapshot_header(path: str, fields: list):
    """Add columns introduced after the file was started (e.g. true_pin) so
    appended rows line up with the header. Existing rows get blanks."""
    with open(path, newline='') as f:
        header = next(csv.reader(f), [])
    if header == fields or not header:
        return
    with open(path, newline='') as f:
        rows = list(csv.DictReader(f))
    tmp = path + '.tmp'
    with open(tmp, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def load_level_history(sym: str, day=None) -> list:
    """A day's GEX level history (default today) for the price trail charts.

    Rows come from gex_snapshots_<sym>_<date>.csv, written once per chain refresh
    during market hours. Timestamps there are naive local time; returned 'time'
    is epoch seconds to match the candle data.
    """
    date = day.isoformat() if day else datetime.now().strftime('%Y-%m-%d')
    path = os.path.join(_DATA_DIR, f'gex_snapshots_{sym}_{date}.csv')
    if not os.path.exists(path):
        return []

    def num(v):
        try:
            f = float(v)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    def total(v):                      # net GEX: either sign (the replay's gamma regime)
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out = []
    with open(path, newline='') as f:
        for r in csv.DictReader(f):
            try:
                t = int(datetime.strptime(r['timestamp'], '%Y-%m-%d %H:%M:%S').timestamp())
            except (KeyError, ValueError):
                continue
            out.append({'time': t, 'spot': num(r.get('spot')),
                        'flip_level': num(r.get('flip_level')), 'put_wall': num(r.get('put_wall')),
                        'call_wall': num(r.get('call_wall')), 'pin': num(r.get('pin')),
                        'pin_enhanced': num(r.get('true_pin')),
                        'total_gex': total(r.get('total_gex'))})
    return out


def _history_jobs_path(day: str) -> str:
    return os.path.join(_DATA_DIR, f'history_jobs_{day}.json')


def _history_done(day: str) -> set:
    """Daily history steps already run today. Kept on disk: kept in memory, every app
    restart after 17:15 re-ran the whole pass (and a restart mid-pass left its lock)."""
    try:
        with open(_history_jobs_path(day)) as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def _history_mark(day: str, step: str):
    done = _history_done(day) | {step}
    with open(_history_jobs_path(day), 'w') as f:
        json.dump(sorted(done), f)


def _history_pending(done: set, step: str) -> bool:
    """Whether a history step should run: it hasn't started, or it started and was cut off
    (no 'step:done': a restart, a crash, a lock it never got) and hasn't been retried. One
    retry, so a restart loop can't redo a 2.5 h pass each time. A step used to count as done
    when it started: the 16:02 restart on 2026-11-11 lost the after-close 0DTE bars, and the
    app dying at 17:33 left most of that night's later-expiration bars unpulled."""
    return step not in done or (f'{step}:done' not in done and f'{step}:retry' not in done)


def _history_start(day: str, step: str):
    """Mark a step started, or retried when it already had been."""
    _history_mark(day, f'{step}:retry' if step in _history_done(day) else step)


def zero_dte_windows(close_hm: str) -> tuple:
    """(before from, before to, after from, after to) 'HH:MM' for the 0DTE bar pulls around
    an options close: 8 to 1 minutes before it, then 1 to 15 minutes after (16:00 -> 15:52,
    15:59, 16:01, 16:15; the 13:15 close of an early-close day -> 13:07, 13:14, 13:16, 13:30)."""
    h, m = map(int, close_hm.split(':'))
    c = h * 60 + m
    return tuple(f'{x // 60:02d}:{x % 60:02d}' for x in (c - 8, c - 1, c + 1, c + 15))


CATCH_UP_SESSIONS = 5              # how far back an unfinished evening pass is still finished


def _is_session(day) -> bool:
    import key_dates
    return key_dates.session_on_or_after(day) == day


def _catch_up_day(now: datetime):
    """The latest recent session whose 17:15 pass never finished, when there is time to finish
    it: before 8:55 on a session day or after that day's own pass, any time on other days."""
    today = now.date()
    if _is_session(today) and now.strftime('%H:%M') >= '08:55' and 'rest:done' not in _history_done(today.isoformat()):
        return None
    back = [today - timedelta(days=i) for i in range(1, 15)]
    for d in [d for d in back if _is_session(d)][:CATCH_UP_SESSIONS]:
        if 'rest:done' not in _history_done(d.isoformat()):
            return d
    return None


def _next_session_9am(now: datetime) -> float:
    at = now.replace(hour=9, minute=0, second=0, microsecond=0)
    while at <= now or not _is_session(at.date()):
        at += timedelta(days=1)
    return at.timestamp()


def _refresh_prices(day: str, **kw):
    """The price-history refresh for `day`, once. It takes 3 minutes, so it goes before the
    option bars: after them it was lost each evening the app was closed during that pass."""
    import market_history
    if 'prices:done' in _history_done(day):
        return
    try:
        print(f'[history] price history: {market_history.refresh_recent(**kw)}')
        _history_mark(day, 'prices:done')
    except Exception as e:          # the option bars still go ahead
        print(f'[history] price history failed: {e}')


def _finish_evening_pass(day, now: datetime) -> bool:
    """Finish an earlier session's 17:15 pass, by 9:00 of the next session. True when done."""
    import option_history as oh
    _refresh_prices(day.isoformat(), days=max(7, (now.date() - day).days + 2))
    with oh.history_lock(wait=60) as lock:
        if not lock.ok:
            return False
        todo = oh.load_rest(day, _DATA_DIR)
        todo = oh.missed_contracts(day, _DATA_DIR) if todo is None else oh.still_short(day, todo, data_dir=_DATA_DIR)
        todo = [c for c in todo if c[1] >= now.date().isoformat()]      # expired ones are gone
        print(f'[history] finishing the {day} evening pass: {len(todo)} contracts left')
        s, finished = oh.pull_rest(day, todo, oh.trading_day_ms(day)[1], stop_at=_next_session_9am(now), data_dir=_DATA_DIR)
        print(f'[history] later-expiration bars for {day}: {s}')
        if finished:
            _history_mark(day.isoformat(), 'rest:done')
        return finished


def _recheck_days(day) -> list:
    """Earlier sessions whose bars are compared once more with what traded: their last trades
    (16:15-17:00) weren't out yet when their own evening pass ran."""
    import option_history as oh
    out = []
    for i in range(1, 15):
        d = day - timedelta(days=i)
        if not _is_session(d):
            continue
        done = _history_done(d.isoformat())
        if 'rest:done' in done and 'recheck:done' not in done and oh.load_volumes(d, _DATA_DIR):
            out.append(d)
        if len(out) == CATCH_UP_SESSIONS:
            break
    return out


def option_history_loop():
    """Save Schwab's 1-minute trade bars for SPX option contracts while Schwab still has
    them (option_history.py): today's 0DTE 8 minutes before the options close (contracts
    vanish at expiry; 15:52, or 13:07 on an early-close day), again just after the close
    if still served, then at 17:15 every later-expiration contract within
    +-10% (all listed expirations) whose saved bars fall short of what it traded today, or on
    an earlier day not yet rechecked, after the latest SPX / ES / VIX / internals
    history at every interval (market_history.refresh_recent). Session days only. An evening
    pass cut off (the app closed) goes on where it stopped at the next start: _catch_up_day."""
    import key_dates
    import option_history as oh
    zero, retry_at = [], 0.0
    while True:
        time.sleep(30)
        now = datetime.now(_ET)
        d, hm, today = now.date(), now.strftime('%H:%M'), now.date().isoformat()
        done, session = _history_done(today), _is_session(d)
        close = key_dates.options_close(today)
        pre_from, pre_to, fin_from, fin_to = zero_dte_windows(close)
        try:
            if session and pre_from <= hm < pre_to and _history_pending(done, '0dte'):
                _history_start(today, '0dte')
                chain = fetch_option_chain('$SPX', get_access_token(), strike_count=150)
                spot = chain.get('underlyingPrice') or current_spot()
                zero = oh.contracts_from_chain(chain, spot, spot * 0.05, expiries={today})
                with oh.history_lock(wait=300) as lock:
                    if lock.ok and zero:
                        ch, cm = map(int, pre_to.split(':'))
                        stop = now.replace(hour=ch, minute=cm, second=50).timestamp()
                        # yesterday's trades after 16:15 are out by now, and gone with today's close
                        prev = oh.session_before(d)
                        starts = oh.short_since(prev, [prev], _DATA_DIR)
                        s = oh.pull(zero, oh.trading_day_ms(d)[0], int(time.time() * 1000), rate=1.6, stop_at=stop, starts=starts)
                        print(f'[history] 0DTE bars before expiry: {s}')
                        _history_mark(today, '0dte:done')
            elif session and fin_from <= hm < fin_to and _history_pending(done, '0dte_final'):
                _history_start(today, '0dte_final')
                if not zero:        # the app restarted since 15:52: the list went with the old process
                    chain = fetch_option_chain('$SPX', get_access_token(), strike_count=150)
                    zero = oh.contracts_from_chain(chain, chain.get('underlyingPrice') or current_spot(),
                                                   (chain.get('underlyingPrice') or current_spot()) * 0.05, expiries={today})
                if not (zero and oh.fetch_bars(zero[0][0], int((time.time() - 600) * 1000), int(time.time() * 1000))):
                    _history_mark(today, '0dte_final:done')         # nothing left to pull: not a cut-off step
                else:
                    with oh.history_lock(wait=600) as lock:
                        if lock.ok:
                            s = oh.pull(zero, int((time.time() - 1200) * 1000), int(time.time() * 1000), rate=1.6)
                            print(f'[history] 0DTE bars after the close: {s}')
                            _history_mark(today, '0dte_final:done')
            elif session and hm >= '17:15' and 'rest:done' not in done and (
                    _history_pending(done, 'rest') or oh.load_rest(d, _DATA_DIR) is not None):
                _history_start(today, 'rest')
                _refresh_prices(today)
                # every listed expiration within +-10% that traded today (+-300 pts / 30 days
                # missed far strikes and the December / LEAPS contracts)
                rest, recheck = oh.load_rest(d, _DATA_DIR), _recheck_days(d)
                if rest is None:
                    rest = oh.evening_list(d, recheck, _DATA_DIR)
                    oh.save_rest(d, rest, _DATA_DIR)
                with oh.history_lock(wait=1800) as lock:
                    if lock.ok:         # up to 30 minutes later: the pull that held it may have saved some
                        starts = oh.short_since(d, recheck, _DATA_DIR)
                        rest = oh.still_short(d, oh.load_rest(d, _DATA_DIR) or [], starts, _DATA_DIR)
                        s, _ = oh.pull_rest(d, rest, int(time.time() * 1000), data_dir=_DATA_DIR, starts=starts)
                        print(f'[history] later-expiration bars for today: {s}')
                        _history_mark(today, 'rest:done')
                        for r in recheck:
                            _history_mark(r.isoformat(), 'recheck:done')
            elif time.time() >= retry_at and (missed := _catch_up_day(now)):
                retry_at = time.time() + 600            # a failure waits; a finished day doesn't
                if _finish_evening_pass(missed, now):
                    retry_at = 0.0
        except Exception as e:      # never kill the thread
            print(f'[history] failed: {e}')


LIVE_HISTORY_MIN = 5              # VIX1D's bars are read every this many minutes
LIVE_HISTORY_LAG = 20             # seconds after a bar ends before asking for it


def live_history_due(now: datetime, last) -> int | None:
    """The 5-minute slot to fetch for at `now`, or None: one fetch per slot, weekdays
    9:35-16:10 ET, once the bar that just ended has had LIVE_HISTORY_LAG s to arrive."""
    m = now.hour * 60 + now.minute
    slot = m // LIVE_HISTORY_MIN
    into = (m % LIVE_HISTORY_MIN) * 60 + now.second
    if now.weekday() >= 5 or not 9 * 60 + 35 <= m <= 16 * 60 + 10 or into < LIVE_HISTORY_LAG:
        return None
    return slot if (now.date(), slot) != last else None


def live_history_loop():
    """Through the session: today's bars for the symbols Schwab serves for the current day
    only (market_history.LIVE). The scoreboard compares GEX with VIX1D as the day goes, and
    until 2026-11-11 these came once, at 17:15, so a day that pass missed was lost."""
    import market_history
    last = None
    while True:
        time.sleep(15)
        now = datetime.now(_ET)
        slot = live_history_due(now, last)
        if slot is None:
            continue
        last = (now.date(), slot)
        try:
            market_history.refresh_live()
        except Exception as e:      # never kill the thread
            print(f'[live history] failed: {e}')


SESSION_JOBS_END = dtime(20, 0)   # the REST passes after the close: 17:15 runs ~2.5 h


def login_needed_until(now: datetime) -> datetime:
    """The end of the next session, which a login must outlast: today's until its 16:00
    close, then the next trading day's (after Friday's close, Monday's or the Tuesday
    after a Monday holiday). It runs past the close so that a login renewed at the
    after-close prompt doesn't lapse a week later, minutes after that day's prompt,
    with the 17:15 pass still to come."""
    import key_dates
    day = now.date() if now.time() < dtime(16, 0) else now.date() + timedelta(days=1)
    return datetime.combine(key_dates.session_on_or_after(day), SESSION_JOBS_END, _ET)


def login_warning(now: datetime | None = None) -> str | None:
    """Why the Schwab login needs renewing, or None while it outlasts the next session.
    The dashboard shows this until the new login: a window alone is too easy to miss
    (2026-11-02: one sat unanswered from 9:14 through the 10:04 lapse until 12:57)."""
    now = now or datetime.now(_ET)
    lapses = login_lapses_at()
    if lapses is None or lapses >= login_needed_until(now).timestamp():
        return None
    when = datetime.fromtimestamp(lapses, _ET).strftime('%a %m/%d %H:%M ET')
    what = (f'Schwab login lapsed {when}: GEX and option chains have stopped.' if lapses <= now.timestamp()
            else f'Schwab login lapses {when}, before the next session ends.')
    return f'{what} Log in in the Schwab login window or run reauth.bat.'


def renew_login_if_old(now: datetime | None = None):
    """Open the Schwab login window when the login won't outlast the next session: run
    after the close and at startup. A fixed age can't do this, as the checks' times
    don't line up with the login's (the 10/26 login was 5.97 days old on Sunday's check,
    under the 6 day limit then, so the first prompt came 50 min before Monday's lapse)."""
    warning = login_warning(now)
    if warning and request_reauth(renew=True):
        print(f'[auth] opened the login window: {warning}')


def daily_jobs_loop():
    """Once a day after the close: write the summary row, then gzip finished days.
    On startup it also backfills summaries for past days and archives old files."""
    import gex_stats
    def run(write_today: bool):
        if write_today:
            # since the previous run (Friday's on a Monday), before the summary reads the bars
            hours = 72 if datetime.now(_ET).weekday() == 0 else 24
            for sym in _price_symbols:
                try:
                    reconcile_recent(sym, hours)
                except Exception as e:
                    print(f'[daily] {sym}: reconcile failed: {e}')
            renew_login_if_old()
        try:
            for d in gex_stats.summary_days_missing('SPX'):
                gex_stats.write_daily_summary(d, 'SPX')
            gex_stats.fix_charm_scores('SPX')       # rows from before the charm sign fix (once each)
            for d in gex_stats.scorecard_days_missing('SPX'):
                gex_stats.write_scorecard(d, 'SPX')
            if write_today:
                gex_stats.write_daily_summary(datetime.now(_ET).date(), 'SPX')
                gex_stats.write_scorecard(datetime.now(_ET).date(), 'SPX')
            # grade and save every finished day's GEX predictions (after the close, today's too).
            # Saved rows are never rewritten, so today's last VIX1D bars go in first
            import predictions
            if write_today:
                try:
                    import market_history
                    market_history.refresh_live()
                except Exception as e:
                    print(f'[daily] VIX1D refresh failed: {e}')
            tomorrow = (datetime.now(_ET).date() + timedelta(days=1)).isoformat()
            predictions.save_finished_days(today=tomorrow if write_today else None)
            done = gex_stats.archive_old_files('SPX')
            if done:
                print(f'[daily] archived {len(done)} file(s)')
        except Exception as e:  # never kill the thread
            print(f'[daily] job failed: {e}')

    run(write_today=False)
    written_for, areas_retry = None, 0.0
    while True:
        time.sleep(600)
        now = datetime.now(_ET)
        if now.weekday() < 5 and now.time() >= dtime(16, 20) and written_for != now.date():
            run(write_today=True)
            written_for = now.date()
        try:
            import big_picture              # the Big Picture areas with the finished day in them
            day = big_picture.areas_due(now)
            if day and time.time() >= areas_retry:
                areas_retry = time.time() + 3600        # not saved (that day's bars aren't in yet): again in an hour
                big_picture.start_areas(day)
                print(f'[areas] finding the Big Picture areas up to {day}')
        except Exception as e:  # never kill the thread
            print(f'[areas] failed to start: {e}')
        try:
            if research.due(now):           # weekly, in its own process: see research.py
                print(f'[research] weekly rerun started, week ending {research.start(now)}')
        except Exception as e:  # never kill the thread
            print(f'[research] failed to start: {e}')


# ── Futures buy/sell volume (tick rule, from the streamer) ────────────────────
_vol_split: dict = {}        # display sym -> {minute_ms: (buy, sell)} for the live session
_vol_split_last: dict = {}   # display sym -> latest minute seen (to persist on rollover)
_vol_split_lock = threading.Lock()


def _vol_split_path(sym: str, minute_ms: int) -> str:
    day = datetime.fromtimestamp(minute_ms / 1000, _ET).date().isoformat()
    return os.path.join(_DATA_DIR, f'volume_split_{sym}_{day}.csv')


def on_volume_split(symbol: str, minute_ms: int, buy: float, sell: float):
    """Streamer callback: running buy/sell volume for the current minute."""
    sym = symbol.replace('/', '').replace('$', '')
    with _vol_split_lock:
        prev = _vol_split_last.get(sym)
        book = _vol_split.setdefault(sym, {})
        if prev is not None and minute_ms > prev and prev in book:
            b, s = book[prev]
            path = _vol_split_path(sym, prev)
            new = not os.path.exists(path)
            try:
                with open(path, 'a', newline='') as f:
                    if new:
                        f.write('time,buy,sell\n')
                    f.write(f'{prev // 1000},{round(b)},{round(s)}\n')
            except OSError as e:
                print(f'[volume split] write failed: {e}')
        book[minute_ms] = (buy, sell)
        _vol_split_last[sym] = max(prev or 0, minute_ms)
        for k in [k for k in book if k < minute_ms - 6 * 3_600_000]:
            del book[k]


def load_volume_split(sym: str = 'ES', days: int = 2, day=None) -> dict:
    """{epoch_sec: [buy, sell]} from the saved day files plus the live minute.
    With `day`, only that day's file (for replay)."""
    import glob as _glob
    out = {}
    paths = ([os.path.join(_DATA_DIR, f'volume_split_{sym}_{day.isoformat()}.csv')] if day else
             sorted(_glob.glob(os.path.join(_DATA_DIR, f'volume_split_{sym}_*.csv')))[-days:])
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, newline='') as f:
                for r in csv.DictReader(f):
                    out[int(r['time'])] = [float(r['buy']), float(r['sell'])]
        except (OSError, ValueError, KeyError):
            continue
    if day is None:
        with _vol_split_lock:
            for m, (b, s) in _vol_split.get(sym, {}).items():
                out[m // 1000] = [b, s]
    return out


def _last_session_path(sym: str) -> str:
    return os.path.join(_DATA_DIR, f'gex_last_session_{sym}.json')


def _save_last_session(sym: str, data: dict):
    """Keep the latest in-session GEX/DDOI result so it can be shown after the close."""
    path = _last_session_path(sym)
    tmp  = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, default=float)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError) as e:
        print(f'[GEX] {sym}: could not save last session: {e}')


def _local_to_et(stamp):
    """'YYYY-MM-DD HH:MM:SS' in this PC's local time (Pacific) -> the same in ET, as the
    dashboard shows ET everywhere ('last session 15:09' was really 18:09 ET)."""
    try:
        return (datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S').astimezone(_ET)
                .strftime('%Y-%m-%d %H:%M:%S'))
    except (TypeError, ValueError):
        return stamp


def _load_last_session(sym: str):
    try:
        with open(_last_session_path(sym), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _without_expired(last: dict, now: datetime | None = None) -> dict:
    """A saved session without its 0DTE once that has expired, taken out of the total too.
    (12/24/2026's was saved at 15:24 with contracts that expired at 13:00, +697M.)"""
    if not last.get('odte_date') or not expiry.is_expired(last['odte_date'], now):
        return last
    gone = sum((last.get('zero') or {}).get('net_gex') or [])
    return {**last, 'total_gex': (last.get('total_gex') or 0) - gone, 'has_0dte': False,
            'zero': {'strikes': [], 'net_gex': [], 'strike_min': None, 'strike_max': None},
            'levels_0dte': {k: None for k in last.get('levels_0dte') or {}}}


def _append_watchlist(sym: str, ts: str, contracts: list):
    """Append all watched contracts for this refresh to gex_watchlist_{sym}_{date}.csv."""
    date  = datetime.now().strftime('%Y-%m-%d')
    path  = os.path.join(_DATA_DIR, f'gex_watchlist_{sym}_{date}.csv')
    new_file = not os.path.exists(path)
    with open(path, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=_WATCHLIST_FIELDS)
        if new_file:
            writer.writeheader()
        for c in contracts:
            writer.writerow({
                'timestamp':    ts,
                'symbol':       c['symbol'],
                'strike':       c['strike'],
                'side':         c['side'],
                'expiry_label': c['expiry_label'],
                'delta':        c['delta'],
                'oi':           c['oi'],
            })

ET = ZoneInfo('America/New_York')

# ── Shared state — injected via init() ───────────────────────────────────────

_cache          = None
_candle_cache   = None
_cache_lock     = None
_csv_lock       = None
_streamer_ref   = None   # list of length 1 so we can mutate from outside
_gex_watch      = None
_gex_watch_lock = None
_symbols        = None
_price_symbols  = None
_refresh_interval      = 60
_price_sync_interval   = 60

# ── Live GEX state ────────────────────────────────────────────────────────────
# Populated from chain (OI doesn't change tick-to-tick).
_oi_cache      = {}   # contract_symbol -> oi (int)
_contract_meta = {}   # contract_symbol -> {strike, side, expiry_date, is_0dte}
# Updated on every LEVELONE_OPTIONS tick from the streamer.
_quote_cache   = {}   # contract_symbol -> (bid, ask)
_gex_dirty     = threading.Event()   # set when any quote updates
_RISK_FREE     = 0.05                # annualised risk-free rate for BS


def init(cache, candle_cache, cache_lock, csv_lock,
         streamer_ref, gex_watch, gex_watch_lock,
         symbols, price_symbols,
         refresh_interval=60, price_sync_interval=60):
    """Inject shared state. Call once at startup before starting threads."""
    global _cache, _candle_cache, _cache_lock, _csv_lock
    global _streamer_ref, _gex_watch, _gex_watch_lock
    global _symbols, _price_symbols
    global _refresh_interval, _price_sync_interval

    _cache               = cache
    _candle_cache        = candle_cache
    _cache_lock          = cache_lock
    _csv_lock            = csv_lock
    _streamer_ref        = streamer_ref
    _gex_watch           = gex_watch
    _gex_watch_lock      = gex_watch_lock
    _symbols             = symbols
    _price_symbols       = price_symbols
    _refresh_interval    = refresh_interval
    _price_sync_interval = price_sync_interval
    market_recorder.configure(meta_fn=_contract_meta_tuple, greeks_fn=_contract_greeks,
                              oi_fn=_oi_cache.get, spot_fn=current_spot)
    rolling_profile.set_gamma_provider(zero_dte_gamma)
    flow_burst.configure(push=sse.push, closes=spx_closes)


# ── GEX ──────────────────────────────────────────────────────────────────────

def _gex_to_dict(gex_df, spot):
    """Serialize strikes to lists, trimmed to the active range.

    Active range = min/max strike where net_gex != 0.
    All strikes within that range are included (zeros too), so the
    chart shows a continuous bar span with no phantom gaps at the edges.
    """
    if gex_df.empty:
        return {'strikes': [], 'net_gex': [], 'strike_min': None, 'strike_max': None}
    gex_df = gex_df.sort_values('strike')
    active = gex_df[gex_df['net_gex'] != 0]
    if active.empty:
        return {'strikes': [], 'net_gex': [], 'strike_min': None, 'strike_max': None}
    lo = active['strike'].min()
    hi = active['strike'].max()
    trimmed = gex_df[(gex_df['strike'] >= lo) & (gex_df['strike'] <= hi)]
    return {
        'strikes':    trimmed['strike'].tolist(),
        'net_gex':    trimmed['net_gex'].tolist(),
        'strike_min': float(lo),
        'strike_max': float(hi),
    }


def gex_by_expiry(raw_df) -> dict:
    """GEX per strike for each expiration after today's, from one chain refresh (the
    horizon panel sums the expirations up to the one picked and adds the live 0DTE).
    Strikes run continuously between the first and last with any GEX."""
    empty = {'exp': [], 'strikes': [], 'gex': []}
    if raw_df is None or raw_df.empty:
        return empty
    df = raw_df[~raw_df['is_0dte']]
    if df.empty:
        return empty
    piv = df.groupby(['expiration', 'strike'])['gex'].sum().unstack(fill_value=0.0).sort_index()
    piv = piv.reindex(sorted(piv.columns), axis=1)
    live = [k for k in piv.columns if (piv[k] != 0).any()]
    if not live:
        return empty
    piv = piv.loc[:, live[0]:live[-1]]
    return {'exp': [str(e) for e in piv.index], 'strikes': [float(k) for k in piv.columns],
            'gex': [[round(float(v)) for v in row] for row in piv.to_numpy()]}


def refresh_gex(symbol: str):
    try:
        token        = get_access_token()
        strike_count = 150 if symbol in ('$SPX', 'SPX') else 200
        raw_chain    = fetch_option_chain(symbol, token, strike_count=strike_count)
        chain        = drop_expired(raw_chain)   # after the close the day's expiry is gone
        gex_all, gex_0dte, gex_multi, spot, raw_df = parse_gex(chain)
        display_sym  = symbol.replace('$', '').replace('/', '')
        _gex_by_exp[display_sym] = gex_by_expiry(raw_df)
        _seed_level_state(display_sym)
        levels       = find_key_levels(gex_all, spot)
        total_gex    = float(gex_all['net_gex'].sum())

        levels_multi = find_key_levels(gex_multi, spot) if not gex_multi.empty else levels
        levels_0dte  = find_key_levels(gex_0dte,  spot) if not gex_0dte.empty  else {}
        # sticky: near-equal strikes don't swap every refresh
        levels_multi = sticky_levels(levels_multi, _level_state.get((display_sym, 'multi')), gex_multi, spot)
        _level_state[(display_sym, 'multi')] = dict(levels_multi)
        if levels_0dte:
            levels_0dte = sticky_levels(levels_0dte, _level_state.get((display_sym, '0dte')), gex_0dte, spot)
            _level_state[(display_sym, '0dte')] = dict(levels_0dte)

        def serialize_levels(lvl):
            return {k: (float(v) if v is not None else None) for k, v in lvl.items()}

        odte_date = None
        for exp_key in chain.get('callExpDateMap', {}).keys():
            if exp_key.endswith(':0'):
                odte_date = exp_key.split(':')[0]
                break

        multi_dict = _gex_to_dict(gex_multi, spot)
        zero_dict  = _gex_to_dict(gex_0dte,  spot)

        # ── DDOI: per-strike call/put OI across all expiries ─────────────────
        # Assumes dealers are net short options (standard for SPX market makers).
        # Call DDOI = call OI per strike → dealer short calls → buy pressure above spot
        # Put  DDOI = put  OI per strike → dealer short puts  → sell pressure below spot
        ddoi_calls = {}   # strike -> total call OI
        ddoi_puts  = {}   # strike -> total put OI
        lo_ddoi = spot * 0.94
        hi_ddoi = spot * 1.06
        for exp_key, strikes in chain.get('callExpDateMap', {}).items():
            for strike_str, opts in strikes.items():
                strike = float(strike_str)
                if not (lo_ddoi <= strike <= hi_ddoi):
                    continue
                oi = int(opts[0].get('openInterest') or 0) if opts else 0
                ddoi_calls[strike] = ddoi_calls.get(strike, 0) + oi
        for exp_key, strikes in chain.get('putExpDateMap', {}).items():
            for strike_str, opts in strikes.items():
                strike = float(strike_str)
                if not (lo_ddoi <= strike <= hi_ddoi):
                    continue
                oi = int(opts[0].get('openInterest') or 0) if opts else 0
                ddoi_puts[strike] = ddoi_puts.get(strike, 0) + oi
        all_ddoi_strikes = sorted(set(ddoi_calls) | set(ddoi_puts))
        ddoi_dict = {
            'strikes':  all_ddoi_strikes,
            'call_oi':  [ddoi_calls.get(k, 0) for k in all_ddoi_strikes],
            'put_oi':   [ddoi_puts.get(k, 0)  for k in all_ddoi_strikes],
        }

        data = {
            'symbol':       symbol.replace('$', '').replace('/', ''),
            'spot':         spot,
            'total_gex':    total_gex,
            'regime':       'POSITIVE' if total_gex > 0 else 'NEGATIVE',
            # keep the live loop's TRUE PIN through the chain refresh (it isn't recomputed here)
            'levels_multi': {**serialize_levels(levels_multi),
                             'pin_enhanced': _last_true_pin.get(symbol.replace('$', '').replace('/', ''))},
            'levels_0dte':  serialize_levels(levels_0dte),
            'multi':        multi_dict,
            'zero':         zero_dict,
            'has_0dte':     not gex_0dte.empty,
            'odte_date':    odte_date,
            # when today's contracts expire (epoch s): the page's countdown
            'odte_expires': expiry.expires_at(odte_date or datetime.now(_ET).date().isoformat()).timestamp(),
            'ddoi':         ddoi_dict,
            'updated':      datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }

        display_sym = symbol.replace('$', '').replace('/', '')
        call_wall   = levels_multi.get('call_wall')
        watch       = get_watch_contracts(chain, call_wall, underlying=display_sym)

        # ── Populate OI + contract meta for live GEX loop ───────────────────
        new_oi   = {c['symbol']: c['oi'] for c in watch}
        new_meta = {c['symbol']: {
            'strike':      c['strike'],
            'side':        c['side'],
            'expiry_date': c.get('expiry_date', ''),
            'is_0dte':     c.get('is_0dte', False),
            'underlying':  c.get('underlying') or display_sym,
            'gamma':       c.get('gamma', 0.0),
            'delta':       c.get('delta'),
        } for c in watch}
        _oi_cache.update(new_oi)
        _contract_meta.update(new_meta)

        # ── Subscribe contracts to TOS RTD, the live loop's backup (always when
        #    registered, so quotes are ready the moment they're needed) ───────
        if tos_rtd.is_available():
            tos_syms = [tos_rtd.contract_to_tos(c) for c in watch
                        if c.get('expiry_date')]
            tos_rtd.add_symbols(tos_syms)
            # Store TOS symbol on meta so live_gex_loop can look it up
            for c in watch:
                if c.get('expiry_date') and c['symbol'] in _contract_meta:
                    _contract_meta[c['symbol']]['tos_symbol'] = tos_rtd.contract_to_tos(c)

        # ── Detect post-market CLOSED state (OI zeroed after expiry) ────────
        # Schwab zeroes SPX open interest after the close. OI only changes
        # overnight, so fall back to the last in-session result instead.
        all_oi_zero = all(c['oi'] == 0 for c in watch) and             not any(ddoi_dict['call_oi']) and not any(ddoi_dict['put_oi'])
        if all_oi_zero:
            last = _load_last_session(display_sym)
            if last:
                data = {**_without_expired(last), 'spot': spot, 'regime': 'CLOSED',
                        'odte_date': data['odte_date'], 'odte_expires': data['odte_expires'],
                        'last_session': _local_to_et(last.get('updated'))}
            else:
                data['regime'] = 'CLOSED'
        else:
            _save_last_session(display_sym, data)

        with _cache_lock:
            _cache[symbol] = data

        # ── Persist snapshots ────────────────────────────────────────────────
        # Skipped after the close: zero-OI refreshes would log GEX as 0, and
        # until then the rows only repeat tomorrow's book (OI changes overnight).
        after_close = expiry.is_expired(datetime.now(_ET).date().isoformat())
        if not all_oi_zero and not after_close:
            ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

            def _lvl(lvl_dict, key):
                v = lvl_dict.get(key)
                return float(v) if v is not None else ''

            _append_gex_snapshot(display_sym, 'snapshots', {
                'timestamp':  ts,
                'spot':       spot,
                'total_gex':  total_gex,
                'regime':     'POSITIVE' if total_gex > 0 else 'NEGATIVE',
                'flip_level': _lvl(levels_multi, 'flip_level'),
                'put_wall':   _lvl(levels_multi, 'put_wall'),
                'call_wall':  _lvl(levels_multi, 'call_wall'),
                'pin':        _lvl(levels_multi, 'pin'),
                'strike_min': multi_dict.get('strike_min', ''),
                'strike_max': multi_dict.get('strike_max', ''),
                'true_pin':   _last_true_pin.get(display_sym, ''),
                'charm_flow': round(_last_charm_flow[display_sym]) if display_sym in _last_charm_flow else '',
            })

            if not gex_0dte.empty:
                total_0dte = float(gex_0dte['net_gex'].sum())
                _append_gex_snapshot(display_sym, '0dte_snapshots', {
                    'timestamp':  ts,
                    'spot':       spot,
                    'total_gex':  total_0dte,
                    'regime':     'POSITIVE' if total_0dte > 0 else 'NEGATIVE',
                    'flip_level': _lvl(levels_0dte, 'flip_level'),
                    'put_wall':   _lvl(levels_0dte, 'put_wall'),
                    'call_wall':  _lvl(levels_0dte, 'call_wall'),
                    'pin':        _lvl(levels_0dte, 'pin'),
                    'strike_min': zero_dict.get('strike_min', ''),
                    'strike_max': zero_dict.get('strike_max', ''),
                    'true_pin':   '',
                })

            _append_watchlist(display_sym, ts, watch)
            _record_gex_grid(display_sym, raw_df, spot)
        # ─────────────────────────────────────────────────────────────────────

        if display_sym == 'SPX':
            # the expirations the stream doesn't cover, for model training
            try:
                market_recorder.record_chain(chain, spot, {c['symbol'] for c in watch})
            except Exception as e:
                print(f'[recorder] chain: {e}')

            with _gex_watch_lock:
                _gex_watch['SPX'] = watch
                all_contracts = list(_gex_watch.get('SPX', []))

            streamer = _streamer_ref[0] if _streamer_ref else None
            if all_contracts and streamer:
                n_0dte       = sum(1 for c in all_contracts if c.get('is_0dte'))
                n_multi      = len(all_contracts) - n_0dte
                strikes_0dte = sorted(set(c['strike'] for c in all_contracts if c.get('is_0dte')))
                ts           = datetime.now().strftime('%H:%M:%S')
                print(f'[{ts}] Watch list: {len(all_contracts)} contracts  '
                      f'(0DTE={n_0dte}  MULTI={n_multi})  '
                      f'0DTE range {int(strikes_0dte[0]) if strikes_0dte else "?"}'
                      f'–{int(strikes_0dte[-1]) if strikes_0dte else "?"}')
                streamer.update_options_watch(all_contracts)

        gex_b      = total_gex / 1e9
        regime_str = 'POS' if total_gex > 0 else 'NEG'
        flip       = levels_multi.get('flip_level')
        pw         = levels_multi.get('put_wall')
        cw         = levels_multi.get('call_wall')
        pin        = levels_multi.get('pin')
        gex_0dte_b = float(gex_0dte['net_gex'].sum()) / 1e9 if not gex_0dte.empty else 0.0
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] GEX  {display_sym:4s}"
            f"  spot={spot:>8.2f}"
            f"  total={gex_b:+.2f}B ({regime_str})"
            f"  0dte={gex_0dte_b:+.2f}B"
            f"  flip={flip}  pw={pw}  cw={cw}  pin={pin}"
            f"  |  {len(watch)} contracts watched"
        )

    except Exception as e:
        print(f"[ERROR] GEX {symbol}: {e}")


# ── Price ─────────────────────────────────────────────────────────────────────

def recent_candles(candles: list) -> list:
    """The last CACHE_DAYS of candles: what the live chart keeps in memory."""
    cutoff = (time.time() - CACHE_DAYS * 86400) * 1000
    return [c for c in candles if c['datetime'] >= cutoff]


def _merge_candles(cached: list, rows: list) -> list:
    """Cached candles with `rows` replacing or adding their minutes, sorted, recent only."""
    by_dt = {c['datetime']: c for c in cached}
    by_dt.update({c['datetime']: c for c in rows})
    return recent_candles([by_dt[k] for k in sorted(by_dt)])


def reconcile_recent(symbol: str, hours: float) -> int:
    """Replace the last `hours` of saved 1-min bars with Schwab's history. A streamed
    final bar can miss trades reported late (23 of 975 /ES minutes differed on
    2026-10-08); REST history has them. Runs once after the close. Only replaces or
    adds minutes, never removes any."""
    token = get_access_token()
    now_ms = int(time.time() * 1000)
    rest = fetch_candles(symbol, token, frequency=1,
                         start_ms=now_ms - int(hours * 3600_000), end_ms=now_ms)
    if not rest:
        return 0
    with _csv_lock:
        changed = replace_candles(symbol, rest)
    if changed:
        with _cache_lock:
            _candle_cache[symbol] = _merge_candles(_candle_cache.get(symbol, []),
                                                   [c for c in rest if c['datetime'] + 60_000 <= now_ms])
    print(f'[daily] {symbol}: {changed} saved minute(s) corrected from Schwab history')
    return changed


def refresh_price(symbol: str):
    try:
        token       = get_access_token()
        total_added = 0

        new_rows = []
        historical = fetch_candles(symbol, token, days=2, frequency=1)
        if historical:
            with _csv_lock:
                new_rows += append_new(symbol, historical)

        today_midnight = datetime.now(tz=ET).replace(hour=0, minute=0, second=0, microsecond=0)
        start_ms = int(today_midnight.timestamp() * 1000)
        end_ms   = int((time.time() + 3600) * 1000)
        live = fetch_candles(symbol, token, frequency=1, start_ms=start_ms, end_ms=end_ms)
        if live:
            with _csv_lock:
                added = append_new(symbol, live)
            new_rows += added
            if added:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] Price live: {symbol} +{len(added)} candles today")
        total_added = len(new_rows)

        if new_rows:
            with _cache_lock:
                # Newly saved bars replace whatever the cache had for those minutes (a
                # partial tick-built candle); streamed candles newer than them stay.
                _candle_cache[symbol] = _merge_candles(_candle_cache.get(symbol, []), new_rows)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Price updated: {symbol} +{total_added} total")

            # Push the latest candle to the browser so it updates without a reload.
            # Map raw CSV symbol → browser chart key (same as on_streamer_candle).
            _SYM_MAP = {'/ES': 'ES', '$SPX': 'SPX'}
            browser_sym = _SYM_MAP.get(symbol, symbol)
            if new_rows:
                last = max(new_rows, key=lambda c: c['datetime'])
                sse.push({
                    'type':     'candle',
                    'symbol':   browser_sym,
                    'datetime': last['datetime'],
                    'open':     last['open'],
                    'high':     last['high'],
                    'low':      last['low'],
                    'close':    last['close'],
                    'volume':   last.get('volume', 0),
                    'is_final': True,
                })

    except Exception as e:
        print(f"[ERROR] Price {symbol}: {e}")


# ── Background loops ──────────────────────────────────────────────────────────

def gex_loop():
    while True:
        for symbol in _symbols:
            refresh_gex(symbol)
            time.sleep(2)
        time.sleep(_refresh_interval)


def price_loop():
    while True:
        time.sleep(_price_sync_interval)
        for symbol in _price_symbols:
            refresh_price(symbol)
            time.sleep(2)


# ── Live GEX (BS gamma from streamer quotes) ──────────────────────────────────

_last_option_quote = 0.0     # time.time() of the last streamed option quote
OPTION_STREAM_QUIET_SEC = 15 # no option quote for this long: the stream is down. The live
                             # 0DTE pauses (its quotes would be frozen) and the page falls
                             # back to the chain refresh (~66 s) and the heatmap poll


def option_stream_fresh(now: float | None = None) -> bool:
    """Has a streamed option quote come in the last OPTION_STREAM_QUIET_SEC?"""
    return (time.time() if now is None else now) - _last_option_quote <= OPTION_STREAM_QUIET_SEC


def live_quote_source(now: float | None = None) -> str | None:
    """Whose option quotes the live GEX runs on: 'schwab' while its stream is fresh (0.3-0.4 s
    ahead of thinkorswim, measured 2026-12-23), 'tos' when only thinkorswim's are changing,
    None when neither is live."""
    if option_stream_fresh(now):
        return 'schwab'
    return 'tos' if tos_rtd.is_enabled() and tos_rtd.is_live(now) else None


def on_options_quote(quote: dict):
    """
    Called on every LEVELONE_OPTIONS bid/ask tick from the streamer.
    Caches the quote and marks GEX as dirty for recompute.
    """
    global _last_option_quote
    _last_option_quote = time.time()
    sym = quote['symbol']
    bid = quote.get('bid', 0.0)
    ask = quote.get('ask', 0.0)
    if ask > 0.0:
        _quote_cache[sym] = (bid, ask)
        _gex_dirty.set()

    # Streamed cumulative volume feeds the rolling 0DTE profile in near real time
    meta = _contract_meta.get(sym)
    if meta and meta.get('is_0dte') and quote.get('volume') is not None:
        rolling_profile.record_stream_volume(meta.get('underlying') or 'SPX', sym,
                                             meta['strike'], meta['side'], quote['volume'])

    # Every quote is saved (ticks + minute bars) for model training
    market_recorder.option_quote(sym, bid, ask, quote.get('last'), quote.get('volume'),
                                 bid_size=quote.get('bid_size'), ask_size=quote.get('ask_size'),
                                 last_size=quote.get('last_size'))
    # Δ FLOW: each trade classed against the quote before it, weighted by delta
    trade = delta_flow.record_tick(sym, bid, ask, quote.get('last'), quote.get('volume'), lambda: _flow_contract(sym))
    if trade and meta and meta.get('is_0dte'):       # the rolling profile's Bought / Sold
        rolling_profile.record_trade(meta.get('underlying') or 'SPX', meta['strike'], meta['side'], *trade)


def _flow_contract(sym: str):
    """(side, is_0dte, delta, spot, gamma) for delta_flow: the greeks from the live loop's
    solved vol, else the chain's."""
    m = _contract_meta.get(sym)
    if not m:
        return None
    _, dl, gm = _contract_greeks(sym)
    if dl is None:
        dl = m.get('delta')
    if gm is None:
        gm = m.get('gamma')
    return m['side'], bool(m.get('is_0dte')), dl, current_spot(), gm


def on_futures_quote(q: dict):
    """Every /ES level-one update (book and trades), for market_recorder."""
    if q.get('symbol') == '/ES':
        market_recorder.es_quote({k: v for k, v in q.items() if k != 'symbol'})


def on_internal_quote(symbol: str, last, volume):
    """VIX / TICK / TRIN / SPY ... updates, for market_recorder (never charted)."""
    market_recorder.internal_quote(symbol, last, volume)


# ── Providers for market_recorder ─────────────────────────────────────────────
_live_iv: dict = {}   # (expiry 'YYYY-MM-DD', strike) -> vol solved by live_gex_loop (None: didn't invert)


def current_spot() -> float:
    """The streamed SPX price while current (ticks ~1 s), else the chain's underlying."""
    spot = 0.0
    with _cache_lock:
        spx_data = _cache.get('$SPX') or _cache.get('SPX')
        if spx_data:
            spot = spx_data.get('spot', 0.0) or 0.0
        bars = _candle_cache.get('$SPX') if _candle_cache is not None else None
        if bars and time.time() * 1000 - bars[-1]['datetime'] < 120_000:
            spot = float(bars[-1].get('close') or 0.0) or spot
    return spot


def spx_closes() -> dict:
    """{minute (epoch s): SPX's close} from the candles in memory, the running one included."""
    with _cache_lock:
        return {c['datetime'] // 1000: c['close'] for c in _candle_cache.get('$SPX', [])}


def zero_dte_gamma() -> dict:
    """{strike: gamma} for today's 0DTE, from the live loop's solved vol (else Schwab's
    chain gamma): the rolling profile's Flow GEX = traded volume x gamma."""
    spot, out = current_spot(), {}
    for m in list(_contract_meta.values()):
        if not m.get('is_0dte') or not m.get('expiry_date'):
            continue
        k = float(m['strike'])
        if k in out:
            continue
        sigma = _live_iv.get((m['expiry_date'], m['strike']))
        try:
            T = bs.t_to_close(m['expiry_date'])
        except ValueError:
            T = 0.0
        if sigma and spot and T > 0:
            out[k] = bs._bs_gamma(spot, k, T, _RISK_FREE, sigma)
        elif m.get('gamma'):
            out[k] = float(m['gamma'])
    return out


def _contract_meta_tuple(sym: str):
    m = _contract_meta.get(sym)
    if not m or not m.get('expiry_date'):
        return None
    return m['expiry_date'], m['strike'], m['side']


def _contract_greeks(sym: str):
    """(iv, delta, gamma) for a streamed contract from the live loop's solved vol."""
    m = _contract_meta.get(sym)
    if not m or not m.get('expiry_date'):
        return None, None, None
    sigma = _live_iv.get((m['expiry_date'], m['strike']))
    spot = current_spot()
    try:
        T = bs.t_to_close(m['expiry_date'])
    except ValueError:
        T = 0.0
    if not sigma or not spot or T <= 0:
        return sigma, None, None
    k = float(m['strike'])
    return (sigma, bs.delta(spot, k, T, _RISK_FREE, sigma, m['side'][0]),
            bs._bs_gamma(spot, k, T, _RISK_FREE, sigma))


def _sticky_0dte(levels: dict, df, spot: float) -> dict:
    """Live 0DTE levels share stickiness with the chain refresh's 0DTE levels."""
    out = sticky_levels(levels, _level_state.get(('SPX', '0dte')), df, spot)
    _level_state[('SPX', '0dte')] = dict(out)
    return out


def live_gex_loop():
    """
    Recomputes GEX from live streamer bid/ask every ~2 s when quotes change.
    Replaces chain-gamma with BS gamma derived from the current bid/ask mid.
    """
    MIN_INTERVAL = 2.0
    last_push    = 0.0

    while True:
        _gex_dirty.wait(timeout=MIN_INTERVAL)
        _gex_dirty.clear()

        now = time.time()
        if now - last_push < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - (now - last_push))

        if live_gex_once():
            last_push = time.time()


_live_log = {'at': 0.0, 'source': 'schwab'}   # live_gex_once's last source log, the source it ran on


def live_gex_once() -> bool:
    """One pass of the live loop: today's 0DTE GEX per strike from the streamed quotes
    (open interest from the latest chain, gamma from the vol solved from each strike's
    bid/ask mid and the streamed SPX price), cached for the levels and the heatmap
    recorder (live_0dte) and pushed over SSE as a 'gex' message. The page draws the
    heatmap's newest column from it. True when it pushed.

    Runs on one source at a time (live_quote_source). Paused while neither is live: the
    quotes would be frozen, so nothing is called live and the chain refresh stands in."""
    import pandas as pd

    source = live_quote_source()
    if source != _live_log['source']:
        print('[GEX live] ' + {
            None: 'no live option quotes: live 0DTE paused, chain refresh only',
            'schwab': 'Schwab option stream back: live 0DTE resumed on it',
            'tos': "Schwab option stream quiet: live 0DTE on thinkorswim's quotes"}[source])
        _live_log['source'] = source
    if source is None:
        return False

    # Spot: the streamed SPX price (ticks ~1 s) while it's current, else the chain's
    # underlying from the 60 s refresh. With only the chain's, spot was up to 60 s
    # old: IVs were solved from live option quotes against a stale price, and each
    # push dragged the dashboard's spot line and price back (seen 2026-10-09).
    # On thinkorswim's quotes the Schwab stream is down, its price too: thinkorswim's SPX.
    spot = (tos_rtd.get_spot() if source == 'tos' else 0.0) or current_spot()
    if spot <= 0.0:
        return False

    # Snapshot caches (avoid holding lock during BS computation)
    meta_snap  = dict(_contract_meta)
    oi_snap    = dict(_oi_cache)
    quote_snap = dict(_quote_cache)

    if not meta_snap or (source == 'schwab' and not quote_snap):
        return False

    # ── Quotes per (expiry, strike) ──────────────────────────────────
    n_quoted = 0
    cells = {}       # (expiry, strike) -> {'call': (sym, meta, bid, ask), 'put': ...}
    for sym, meta in meta_snap.items():
        # A contract thinkorswim has no quote for gets none (the chain's gamma below), not
        # Schwab's: that stream is quiet, its quotes are old
        bid, ask = (tos_rtd.get_quote(meta.get('tos_symbol') or '') if source == 'tos'
                    else quote_snap.get(sym, (0.0, 0.0)))
        n_quoted += ask > 0.0
        if not meta.get('expiry_date'):
            continue
        cells.setdefault((meta['expiry_date'], meta['strike']), {})[meta['side']] = (sym, meta, bid, ask)

    # ── Per-contract GEX, charm, vanna ───────────────────────────────
    # One vol per strike, solved from the OTM side (calls above spot, puts
    # below): OTM quotes are liquid and all time value, ITM ones are mostly
    # intrinsic and often fail to invert. Calls and puts at a strike share
    # gamma, so the same vol serves both. If neither side inverts, fall back
    # to Schwab's chain gamma (charm/vanna 0) rather than dropping the strike.
    gex_0dte  = {}   # strike -> net_gex (signed: calls+, puts-)
    gex_watch = {}   # all watched contracts (0DTE + nearest expiry) — TRUE PIN input
    charm_abs = {}   # strike -> sum(|charm| * oi * 100 * spot)
    vanna_abs = {}   # strike -> sum(|vanna| * oi * 100 * spot)
    charm_flow = 0.0  # signed dealer charm exposure, $ of delta per year (+ = dealers buy)
    map_contracts = []  # 0DTE (strike, side, oi, vol, T) for the charm map
    n_solved = n_fallback = 0
    T_by_exp = {}

    for (expiry_str, k), sides in cells.items():
        if expiry_str not in T_by_exp:
            try:
                T_by_exp[expiry_str] = bs.t_to_close(expiry_str)
            except Exception:
                T_by_exp[expiry_str] = 0.0
        T = T_by_exp[expiry_str]
        if T <= 0.0:
            continue

        sigma = None
        otm, itm = ('call', 'put') if k >= spot else ('put', 'call')
        for side in (otm, itm):
            q = sides.get(side)
            if not q or q[3] <= 0.0:
                continue
            bid, ask = q[2], q[3]
            mid = (bid + ask) * 0.5 if bid > 0.0 else ask * 0.5
            sigma = bs.iv(mid, spot, k, T, _RISK_FREE, side[0])
            if sigma is not None:
                break

        _live_iv[(expiry_str, k)] = sigma     # for the recorder's minute bars
        if sigma is not None:
            g, c, v = bs.greeks(spot, k, T, _RISK_FREE, sigma)
            n_solved += 1
        else:
            g = c = v = None
            n_fallback += 1

        for side, (sym, meta, _, _) in sides.items():
            oi = oi_snap.get(sym, 0)
            if oi == 0:
                continue
            gamma = g if g is not None else float(meta.get('gamma') or 0.0)
            sign  = 1 if side == 'call' else -1
            gex   = gamma * oi * 100 * spot * sign
            gex_watch[k] = gex_watch.get(k, 0.0) + gex
            if meta.get('is_0dte'):
                gex_0dte[k] = gex_0dte.get(k, 0.0) + gex
            # Charm and vanna: absolute value — both calls and puts drive
            # rehedging flows toward the pinned strike regardless of sign.
            charm_abs[k] = charm_abs.get(k, 0.0) + abs(c or 0.0) * oi * 100 * spot
            # Dealers long calls / short puts (bs.dealer_charm_flow). Until 2026-10-29
            # this was +sign*charm, the opposite sign: gex_stats.CHARM_FIXED_FROM.
            charm_flow  += bs.dealer_charm_flow(c or 0.0, oi, spot, side)
            vanna_abs[k] = vanna_abs.get(k, 0.0) + abs(v or 0.0) * oi * 100 * spot
            if meta.get('is_0dte') and sigma is not None:
                map_contracts.append((k, side, oi, sigma, T))

    if not gex_0dte:
        return False
    _live_0dte['SPX'] = (time.time(), dict(gex_0dte))

    def _to_df(d):
        if not d:
            return pd.DataFrame(columns=['strike', 'net_gex'])
        df = pd.DataFrame(list(d.items()), columns=['strike', 'net_gex'])
        return df.sort_values('strike').reset_index(drop=True)

    df_0dte = _to_df(gex_0dte)

    def _ser(lvl):
        return {k: (float(v) if v is not None else None) for k, v in lvl.items()}

    zero_dict = _gex_to_dict(df_0dte, spot)

    # ── TRUE PIN — charm + vanna weighted composite ───────────────────
    # Normalize each greek to [0,1] by dividing by its total across
    # all strikes, then combine with TRUE_PIN_WEIGHTS (gex.py; backtested,
    # see tools/pin_backtest.py).
    gamma_total = sum(abs(v) for v in gex_watch.values()) or 1.0
    charm_total = sum(charm_abs.values()) or 1.0
    vanna_total = sum(vanna_abs.values()) or 1.0
    scores = {
        k: (TRUE_PIN_WEIGHTS['gamma'] * abs(gex_watch.get(k, 0.0)) / gamma_total
            + TRUE_PIN_WEIGHTS['charm'] * charm_abs.get(k, 0.0) / charm_total
            + TRUE_PIN_WEIGHTS['vanna'] * vanna_abs.get(k, 0.0) / vanna_total)
        for k in gex_watch
    }
    # sticky: only move when a new strike clearly beats the current one, and has
    # done so for TRUE_PIN_CONFIRM_SEC (an unwatched current strike switches at once)
    cur_pin = _last_true_pin.get('SPX')
    cur_pin = cur_pin if cur_pin in scores else None
    pin_enhanced = confirmed_pick(pick_with_hysteresis(scores, cur_pin), cur_pin,
                                  _true_pin_pending, time.time())

    with _cache_lock:
        existing = dict(_cache.get('$SPX', {}))
    # Only 0DTE is recomputed live: the stream covers just today's book plus
    # the top strikes of one other expiry, so ALL EXPIRATIONS keeps the full
    # chain from the 60 s refresh. TRUE PIN is injected into its levels.
    multi_dict       = existing.get('multi') or {'strikes': [], 'net_gex': []}
    levels_multi_ser = dict(existing.get('levels_multi') or {})
    levels_multi_ser['pin_enhanced'] = float(pin_enhanced) if pin_enhanced is not None else None
    if pin_enhanced is not None:
        _last_true_pin['SPX'] = float(pin_enhanced)
    _last_charm_flow['SPX'] = charm_flow / (365.0 * 24)
    if map_contracts and time.time() - _charm_map.get('SPX', (0, None))[0] >= CHARM_MAP_EVERY_SEC:
        try:
            _charm_map['SPX'] = (time.time(), charm_map.charm_map(map_contracts, spot))
            _record_charm('SPX', spot, _charm_map['SPX'][1], map_contracts, charm_flow / (365.0 * 24))
        except Exception as e:
            print(f'[charm map] {e}')
    total_gex = float(sum(multi_dict.get('net_gex') or [])) + float(df_0dte['net_gex'].sum())

    data = {
        **existing,                     # keeps ddoi, odte_date and other chain fields
        'symbol':       'SPX',
        'spot':         spot,
        'total_gex':    total_gex,
        'regime':       'POSITIVE' if total_gex > 0 else 'NEGATIVE',
        'levels_multi': levels_multi_ser,
        'levels_0dte':  _ser(_sticky_0dte(find_key_levels(df_0dte, spot), df_0dte, spot)),
        'multi':        multi_dict,
        'zero':         zero_dict,
        'has_0dte':     True,
        'updated':      datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'live':         True,   # flag so dashboard knows 0DTE is BS-derived
        # Hedge flow from charm alone, $ per hour of clock time (+ = dealers buy).
        # Whether its sign calls the move into the close is open: the 2026-06..10
        # backtest (tools/pin_backtest.py) and the live record disagree (see the
        # dashboard's tooltip).
        'charm_flow_per_hr': charm_flow / (365.0 * 24),
        # the 0DTE charm flow at each price near spot, and where it turns (charm_map.py)
        'charm_map': _charm_map.get('SPX', (0, None))[1],
    }
    data.pop('last_session', None)  # live data is never the after-hours fallback

    with _cache_lock:
        _cache['$SPX'] = data

    sse.push({'type': 'gex', 'symbol': 'SPX', **data})
    now = time.time()
    if now - _live_log['at'] >= 60:      # every 2 s was ~13k log lines a day
        _live_log['at'] = now
        src = 'thinkorswim' if source == 'tos' else 'Schwab'
        print(f'[GEX live] quotes: {src}, {n_quoted} of {len(meta_snap)} contracts  vol solved {n_solved} / Schwab gamma fallback {n_fallback}')
    return True


# ── Streamer callbacks ────────────────────────────────────────────────────────

def in_trading_hours(symbol: str, ts_ms: int) -> bool:
    """Is this minute inside the symbol's session? On subscribe Schwab sends the last
    price even when the market is shut, which made a stray candle for the current
    minute (a Saturday SPX and ES bar on 2026-10-10, so the chart's last two days
    were Friday plus that one candle)."""
    t = datetime.fromtimestamp(ts_ms / 1000, _ET)
    wd, hm = t.weekday(), t.time()
    if symbol == '$SPX':
        return wd < 5 and dtime(9, 30) <= hm < dtime(16, 0)
    if symbol == '/ES':   # CME Globex: Sun 18:00 - Fri 17:00 ET, halted 17:00-18:00 daily
        if wd == 5 or (wd == 6 and hm < dtime(18, 0)) or (wd == 4 and hm >= dtime(17, 0)):
            return False
        return not (dtime(17, 0) <= hm < dtime(18, 0))
    return True


def on_streamer_candle(candle: dict):
    """
    Called by SchwabStreamer on each incoming candle update.
    Updates candle_cache, pushes SSE, persists completed bars to CSV.
    """
    raw_symbol = candle['symbol']
    ts_ms      = candle['datetime']
    if raw_symbol == '$SPX':
        rolling_profile.update_spot('SPX', candle.get('close'))
        # An index has no volume (Schwab's history has 0); the stream's "total
        # volume" deltas only made stray bars on the price pane
        candle = {**candle, 'volume': 0}
    if not in_trading_hours(raw_symbol, ts_ms):
        return
    is_final   = candle.get('is_final', False)

    push_sse  = False
    write_csv = False
    with _cache_lock:
        existing = _candle_cache.get(raw_symbol, [])
        if existing:
            last_ts = existing[-1]['datetime']
            if ts_ms == last_ts:
                existing[-1] = candle
                push_sse = True
            elif ts_ms > last_ts:
                existing.append(candle)
                push_sse  = True
                write_csv = is_final
            elif is_final:
                # Schwab's completed bar arrives a moment after its minute ends, when
                # live ticks have already started the next candle. Replace the partial
                # tick-built candle for that minute instead of dropping the final one.
                for i in range(len(existing) - 1, max(-1, len(existing) - 11), -1):
                    if existing[i]['datetime'] == ts_ms:
                        existing[i] = candle
                        push_sse  = True
                        write_csv = True
                        break
            if ts_ms == last_ts and is_final:
                write_csv = True      # the completed bar for the current last minute: persist it
        else:
            existing.append(candle)
            push_sse  = True
            write_csv = is_final
        _candle_cache[raw_symbol] = existing

    if not push_sse:
        return

    if write_csv:
        csv_candle = {k: v for k, v in candle.items() if k not in ('is_final', 'symbol')}
        try:
            with _csv_lock:
                append_candles(raw_symbol, [csv_candle])
        except Exception as e:
            print(f'[ERROR] CSV write {raw_symbol}: {e}')

    display_sym = raw_symbol.replace('$', '').replace('/', '')
    sse.push({
        'type':   'candle',
        'symbol':  display_sym,
        'time':    ts_ms // 1000,
        'open':    candle['open'],
        'high':    candle['high'],
        'low':     candle['low'],
        'close':   candle['close'],
        'volume':  candle['volume'],
    })

    if write_csv:   # one line per saved bar (every tick was ~46k lines a day)
        ts = datetime.now().strftime('%H:%M:%S')
        print(f'[{ts}] Streamer candle: {raw_symbol} {candle["close"]:.2f} [saved]')


def on_flow_alert(alert: dict):
    """Called by SchwabStreamer when a weighted options volume spike is detected."""
    alert.setdefault('time', int(time.time()))
    sse.push({'type': 'flow_alert', **alert})
    flow_alerts.append(alert)
    ts = datetime.now().strftime('%H:%M:%S')
    print(f"[{ts}] FLOW  {alert['underlying']} {alert['strike']} "
          f"{alert['side'].upper()} {alert['expiry_label']}  "
          f"+{alert['volume_delta']:,} contracts  {alert.get('direction','?')}")
