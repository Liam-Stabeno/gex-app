import os
import json
import time
import threading
import requests
import pandas as pd
import numpy as np
from datetime import datetime
from dotenv import load_dotenv

# (connect, read) seconds for every Schwab REST call. Without it a request that
# never gets an answer blocks its loop forever (seen 2026-10-06: 37 min freeze).
SCHWAB_TIMEOUT = (5, 20)

# TRUE PIN = argmax over strikes of  w_gamma*|GEX| + w_charm*|charm| + w_vanna*|vanna|,
# each normalised to its total across strikes. Was (0.40, 0.35, 0.25); a backtest on
# 35 days (tools/pin_backtest.py, 2026-10-06) found charm/vanna made it worse: median
# distance to the close 25.6 pts vs 18.8 with mostly gamma. Re-run before changing.
TRUE_PIN_WEIGHTS = {'gamma': 0.90, 'charm': 0.10, 'vanna': 0.00}
# TRUE PIN only moves to a new strike when that strike's score beats the current
# one by this margin; near-equal strikes otherwise flip it every update (noise).
TRUE_PIN_SWITCH_MARGIN = 0.10


LEVEL_SWITCH_MARGIN = 0.15   # put / call wall and pin move only for a strike 15% bigger


def sticky_levels(new: dict, prev: dict | None, gex_by_strike, spot: float,
                  margin: float = LEVEL_SWITCH_MARGIN) -> dict:
    """Keep the previous put wall / call wall / pin unless the new strike is clearly
    bigger. Two near-equal strikes otherwise swap every refresh (the put wall flipped
    7500/7700 twelve times on 2026-10-06)."""
    if not prev or gex_by_strike is None or gex_by_strike.empty:
        return new
    g = dict(zip(gex_by_strike['strike'].astype(float), gex_by_strike['net_gex'].astype(float)))
    out = dict(new)
    for key, side_ok in (('call_wall', lambda k: k > spot), ('put_wall', lambda k: k < spot),
                         ('pin', lambda k: True)):
        p, n = prev.get(key), new.get(key)
        if p is None or n is None or float(p) == float(n):
            continue
        p = float(p)
        if p in g and side_ok(p) and abs(g[p]) * (1 + margin) >= abs(g.get(float(n), 0.0)):
            out[key] = p
    return out


def pick_with_hysteresis(scores: dict, current, margin: float = TRUE_PIN_SWITCH_MARGIN):
    """Highest-scoring key, unless the current key is still within `margin` of it."""
    if not scores:
        return None
    best = max(scores, key=scores.get)
    if current in scores and scores[best] < scores[current] * (1.0 + margin):
        return current
    return best


# A new TRUE PIN must stay the pick this long before it shows. The margin alone let it
# flip 7720/7750 and 7780/7800 31 times on 2026-10-08; 18 of those lasted <= 2 min.
TRUE_PIN_CONFIRM_SEC = 180


def confirmed_pick(pick, current, pending: dict, now: float, hold: float = TRUE_PIN_CONFIRM_SEC):
    """Move from `current` to `pick` only once `pick` has been the choice for `hold`
    seconds in a row. `pending` ({'key', 'since'}) carries the challenger between calls."""
    if current is None or pick == current:
        pending.clear()
        return pick
    if pick is None:
        return current
    if pending.get('key') != pick:
        pending.update(key=pick, since=now)
    if now - pending['since'] >= hold:
        pending.clear()
        return pick
    return current


def drop_expired(chain: dict, now=None) -> dict:
    """The chain without contracts that already expired today. After 16:00 ET Schwab
    still lists the day's expiry (OI intact, gamma huge as T -> 0), which put a fake
    -351M wall at 7765 into the levels, heatmap and after-hours view on 2026-10-08."""
    from zoneinfo import ZoneInfo
    from datetime import time as dtime
    now = now or datetime.now(ZoneInfo('America/New_York'))
    if now.time() < dtime(16, 0):
        return chain
    today = now.date().isoformat()
    out = dict(chain)
    for side in ('callExpDateMap', 'putExpDateMap'):
        out[side] = {k: v for k, v in (chain.get(side) or {}).items() if k.split(':')[0] > today}
    return out

load_dotenv()

CLIENT_ID = os.environ['SCHWAB_CLIENT_ID']
CLIENT_SECRET = os.environ['SCHWAB_CLIENT_SECRET']

# Resolve data/ relative to the project root (one level up from src/)
_SRC_DIR     = os.path.dirname(os.path.abspath(__file__))
_PROJECT_DIR = os.path.dirname(_SRC_DIR)
TOKENS_FILE  = os.path.join(_PROJECT_DIR, 'data', 'tokens.json')

# ── Token cache — shared across all threads ────────────────────────────────────
# Schwab access tokens last 30 min; refresh proactively at 25 min so a fresh
# token is always ready when the streamer or GEX loop asks for one.
_token_lock   = threading.Lock()
_cached_token = {'access_token': None, 'expires_at': 0.0}
TOKEN_TTL     = 25 * 60   # seconds before we refresh (25 of 30 min)


class SchwabAuthError(Exception):
    """Raised when Schwab OAuth needs manual re-authentication (expired refresh token)."""


def _print_reauth_banner() -> None:
    """Print a clear, actionable message when the refresh token has lapsed."""
    print()
    print("=" * 70)
    print("  SCHWAB LOGIN EXPIRED (refresh tokens last 7 days)")
    print("  The Schwab login window has opened: log in there. The dashboard")
    print("  carries on by itself once you're logged in (no restart needed).")
    print("  If no window appeared, run reauth.bat.")
    print("=" * 70)
    print()


REAUTH_EVERY_SEC = 15 * 60
MANUAL_REAUTH_GAP_SEC = 5      # a Schwab login button: a double click opens one window
_reauth_opened_at = 0.0


def request_reauth(renew: bool = False, manual: bool = False) -> bool:
    """Open the Schwab login (src/auth.py, its own console window) and return True,
    at most once per REAUTH_EVERY_SEC. If a login window is already open auth.py
    doesn't open another (with renew it opens the login page again). It saves new
    tokens to TOKENS_FILE, and get_access_token() picks them up on its next try.
    renew: the login still works but won't last through the next session.
    manual: someone clicked a Schwab login button: auth.py as reauth.bat runs it, any
    time (a double click within MANUAL_REAUTH_GAP_SEC opens one).
    GEX_NO_AUTO_REAUTH=1 turns off the automatic ones (scripts, tests)."""
    global _reauth_opened_at
    since = time.time() - _reauth_opened_at
    if manual:
        if since < MANUAL_REAUTH_GAP_SEC:
            return False
    elif os.environ.get('GEX_NO_AUTO_REAUTH') == '1' or since < REAUTH_EVERY_SEC:
        return False
    _reauth_opened_at = time.time()
    import subprocess
    import sys
    flag = [] if manual else ['--renew' if renew else '--auto']
    cmd = [sys.executable, os.path.join(_SRC_DIR, 'auth.py'), *flag]
    flags = subprocess.CREATE_NEW_CONSOLE
    # Outside the dashboard's job object, so a dashboard restart doesn't close it
    for extra in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):
        try:
            subprocess.Popen(cmd, cwd=_PROJECT_DIR, creationflags=flags | extra)
            return True
        except OSError:
            continue
    print("[auth] could not open the Schwab login window: run reauth.bat")
    return False


LOGIN_LIFE_SEC = 7 * 86400   # Schwab refresh tokens


def login_lapses_at() -> float | None:
    """Epoch seconds when the Schwab login lapses, 7 x 24 h after it was made
    (data/auth_state.json, written by auth.py). Across a clock change that's an hour
    off the login's wall clock time, so compare timestamps, not ET times."""
    try:
        with open(os.path.join(_PROJECT_DIR, 'data', 'auth_state.json')) as f:
            return float(json.load(f)['logged_in_at']) + LOGIN_LIFE_SEC
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_tokens() -> dict:
    with open(TOKENS_FILE, 'r') as f:
        return json.load(f)


def refresh_access_token(refresh_token: str) -> dict:
    import base64
    credentials = f"{CLIENT_ID}:{CLIENT_SECRET}"
    encoded = base64.b64encode(credentials.encode()).decode()

    response = requests.post(
        "https://api.schwabapi.com/v1/oauth/token",
        timeout=SCHWAB_TIMEOUT,
        headers={
            "Authorization": f"Basic {encoded}",
            "Content-Type": "application/x-www-form-urlencoded"
        },
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token
        }
    )

    if not response.ok:
        body = response.text
        # A 400 with invalid_grant means the 7-day refresh token has lapsed.
        # Retrying can't fix it — the user must re-run auth.py. Surface a clear
        # message instead of a raw HTTPError traceback.
        if response.status_code == 400 and "invalid_grant" in body:
            if request_reauth():        # banner only when the window opens, not every retry
                _print_reauth_banner()
            raise SchwabAuthError(
                "Schwab login expired — log in in the Schwab login window (or run reauth.bat)."
            )
        print(f"Token refresh failed: {body}")
        response.raise_for_status()

    tokens = response.json()
    with open(TOKENS_FILE, 'w') as f:
        json.dump(tokens, f, indent=2)
    print("Access token refreshed.")
    return tokens


def get_access_token(force: bool = False) -> str:
    """
    Return a valid Schwab access token, refreshing at most once per TOKEN_TTL seconds.
    Thread-safe — multiple threads share a single cached token.

    Several processes share TOKENS_FILE (the app, backfill scripts): when another one
    has refreshed (the file holds a newer access token than ours), that token is used
    instead of refreshing again, so the processes don't knock out each other's token
    (2026-10-13: hundreds of history requests got 401 with a superseded token).
    force: refresh now (after a 401 with nothing newer in the file).
    """
    with _token_lock:
        now = time.time()
        try:
            mtime = os.path.getmtime(TOKENS_FILE)
        except OSError:
            mtime = 0.0
        if not force and mtime > _cached_token.get('file_mtime', 0.0):
            try:
                t = load_tokens()
            except (OSError, ValueError):
                t = {}
            _cached_token['file_mtime'] = mtime
            if t.get('access_token') and t['access_token'] != _cached_token['access_token'] \
                    and now - mtime < TOKEN_TTL:
                _cached_token['access_token'] = t['access_token']
                _cached_token['expires_at']   = mtime + TOKEN_TTL
                return t['access_token']
        if not force and _cached_token['access_token'] and now < _cached_token['expires_at']:
            return _cached_token['access_token']
        tokens = load_tokens()
        if force and tokens.get('access_token') and tokens['access_token'] != _cached_token['access_token'] \
                and now - mtime < TOKEN_TTL:
            # ours was rejected, but another process already refreshed: use that one
            _cached_token['access_token'] = tokens['access_token']
            _cached_token['expires_at']   = mtime + TOKEN_TTL
            _cached_token['file_mtime']   = mtime
            return tokens['access_token']
        # Token missing, expired or rejected — refresh once
        tokens = refresh_access_token(tokens['refresh_token'])
        _cached_token['access_token'] = tokens['access_token']
        _cached_token['expires_at']   = now + TOKEN_TTL
        try:
            _cached_token['file_mtime'] = os.path.getmtime(TOKENS_FILE)   # our own write
        except OSError:
            pass
        return tokens['access_token']


def fetch_option_chain(symbol: str, access_token: str,
                        strike_count: int = 100) -> dict:
    """Fetch option chain for a symbol, limited to 60 DTE.

    strike_count: strikes centered on spot (half above, half below).
    SPX has daily expirations with 5-pt spacing → many more strikes per
    window → hits Schwab's body-size limit at 200.  SPY/QQQ are safe at 200.
    """
    from datetime import timedelta
    today    = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    to_date  = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")

    params = {
        "symbol": symbol,
        "contractType": "ALL",
        "includeUnderlyingQuote": "true",
        "strikeCount": strike_count,
        "fromDate": today,
        "toDate": to_date,
    }

    response = requests.get(
        "https://api.schwabapi.com/marketdata/v1/chains",
        timeout=SCHWAB_TIMEOUT,
        headers={"Authorization": f"Bearer {access_token}"},
        params=params
    )

    # After market close Schwab rejects today as fromDate — retry with tomorrow
    if response.status_code == 400:
        params["fromDate"] = tomorrow
        response = requests.get(
            "https://api.schwabapi.com/marketdata/v1/chains",
            timeout=SCHWAB_TIMEOUT,
            headers={"Authorization": f"Bearer {access_token}"},
            params=params
        )

    if not response.ok:
        print(f"Option chain fetch failed: {response.text}")
        response.raise_for_status()

    data = response.json()
    return data


def parse_gex(chain: dict) -> pd.DataFrame:
    """
    Parse option chain JSON into GEX dataframes split by 0DTE vs multi-expiry.
    GEX = Gamma * Open Interest * Contract Multiplier * Spot Price
    Calls add positive GEX, puts add negative GEX.
    Returns: (gex_all, gex_0dte, gex_multi, spot, raw_df)
    """
    spot = chain['underlyingPrice']
    multiplier = 100

    rows = []

    for exp_date, strikes in chain.get('callExpDateMap', {}).items():
        is_0dte = exp_date.endswith(':0')
        for strike_str, options in strikes.items():
            strike = float(strike_str)
            for opt in options:
                gamma = opt.get('gamma', 0) or 0
                oi = opt.get('openInterest', 0) or 0
                gex = gamma * oi * multiplier * spot
                rows.append({
                    'expiration': exp_date.split(':')[0],
                    'is_0dte': is_0dte,
                    'strike': strike,
                    'type': 'call',
                    'gamma': gamma,
                    'oi': oi,
                    'gex': gex
                })

    for exp_date, strikes in chain.get('putExpDateMap', {}).items():
        is_0dte = exp_date.endswith(':0')
        for strike_str, options in strikes.items():
            strike = float(strike_str)
            for opt in options:
                gamma = opt.get('gamma', 0) or 0
                oi = opt.get('openInterest', 0) or 0
                gex = gamma * oi * multiplier * spot * -1
                rows.append({
                    'expiration': exp_date.split(':')[0],
                    'is_0dte': is_0dte,
                    'strike': strike,
                    'type': 'put',
                    'gamma': gamma,
                    'oi': oi,
                    'gex': gex
                })

    df = pd.DataFrame(rows)

    def aggregate(subset):
        if subset.empty:
            return pd.DataFrame(columns=['strike', 'net_gex'])
        return (
            subset.groupby('strike')['gex']
            .sum()
            .reset_index()
            .rename(columns={'gex': 'net_gex'})
            .sort_values('strike')
        )

    gex_all   = aggregate(df)
    gex_0dte  = aggregate(df[df['is_0dte']])
    gex_multi = aggregate(df[~df['is_0dte']])

    return gex_all, gex_0dte, gex_multi, spot, df


def find_key_levels(gex_by_strike: pd.DataFrame, spot: float) -> dict:
    # If total GEX is effectively zero, no meaningful levels exist
    if gex_by_strike['net_gex'].abs().sum() < 1000:
        return {'spot': spot, 'flip_level': None, 'put_wall': None, 'call_wall': None, 'pin': None}
    """Identify GEX flip point, put wall, and largest gamma strike."""

    # GEX flip: where cumulative GEX crosses zero near spot
    near_spot = gex_by_strike.copy()
    near_spot['cumulative'] = near_spot['net_gex'].cumsum()

    # Zero cross — where net GEX flips from negative to positive
    flip_candidates = near_spot[
        (near_spot['cumulative'].shift(1, fill_value=0) < 0) &
        (near_spot['cumulative'] >= 0)
    ]
    flip_level = flip_candidates['strike'].iloc[0] if not flip_candidates.empty else None

    # Put wall: most negative GEX strike below spot
    below_spot = gex_by_strike[gex_by_strike['strike'] < spot]
    put_wall = below_spot.loc[below_spot['net_gex'].idxmin(), 'strike'] if not below_spot.empty else None

    # Call wall: most positive GEX strike above spot
    above_spot = gex_by_strike[gex_by_strike['strike'] > spot]
    call_wall = above_spot.loc[above_spot['net_gex'].idxmax(), 'strike'] if not above_spot.empty else None

    # Largest absolute gamma strike (pin magnet)
    pin = gex_by_strike.loc[gex_by_strike['net_gex'].abs().idxmax(), 'strike']

    return {
        'spot': spot,
        'flip_level': flip_level,
        'put_wall': put_wall,
        'call_wall': call_wall,
        'pin': pin
    }


def get_watch_contracts(chain: dict, call_wall: float,
                        n_strikes: int = 3,       # kept for backwards compat (ignored)
                        underlying: str = '',
                        max_per_expiry: int = 40,
                        spot_band_pct: float = 0.10) -> list:
    """
    Extract option contract symbols to watch for flow monitoring.

    Selection strategy:
      • 0DTE: ALL strikes in the chain — no filtering, no OI threshold.
              Full 300-strike book streamed for today's expiry.
      • MULTI (nearest non-0DTE expiry): top max_per_expiry strikes by OI
              within ±spot_band_pct of spot.

    Returns list of dicts:
        { symbol, strike, side ('call'|'put'), expiry_label ('0DTE'|'MULTI'),
          delta (float, real from chain), oi (int), is_0dte (bool), underlying (str) }

    A 'weight' key is still set for backwards compat (= abs(delta), floored at 0.01).
    """
    spot = chain.get('underlyingPrice', 0)
    if not spot:
        return []

    call_map = chain.get('callExpDateMap', {})
    put_map  = chain.get('putExpDateMap',  {})

    # Separate 0DTE and multi-expiry keys; pick nearest multi
    dte0_key  = None
    multi_key = None
    for exp_key in sorted(call_map.keys()):
        if exp_key.endswith(':0'):
            if dte0_key is None:
                dte0_key = exp_key
        else:
            if multi_key is None:
                multi_key = exp_key

    def contracts_for_0dte(exp_key: str) -> list:
        """0DTE strikes within ±5% of spot — wide enough to catch all active strikes."""
        expiry_date = exp_key.split(':')[0]   # e.g. '2026-06-10'
        lo_0dte = spot * 0.95
        hi_0dte = spot * 1.05
        result = []
        all_call_strikes = call_map.get(exp_key, {})
        for strike_str, opts in all_call_strikes.items():
            strike = float(strike_str)
            if not (lo_0dte <= strike <= hi_0dte):
                continue

            # ── Call ─────────────────────────────────────────────────────────
            calls = opts
            if calls and calls[0].get('symbol'):
                opt   = calls[0]
                delta = float(opt.get('delta') or 0.50)
                oi    = int(opt.get('openInterest') or 0)
                result.append({
                    'symbol':       opt['symbol'],
                    'strike':       strike,
                    'side':         'call',
                    'expiry_label': '0DTE',
                    'expiry_date':  expiry_date,
                    'delta':        delta,
                    'gamma':        float(opt.get('gamma') or 0),   # Schwab's gamma, fallback for live GEX
                    'weight':       max(abs(delta), 0.01),
                    'oi':           oi,
                    'is_0dte':      True,
                    'underlying':   underlying,
                })

            # ── Put ──────────────────────────────────────────────────────────
            puts = put_map.get(exp_key, {}).get(strike_str, [])
            if puts and puts[0].get('symbol'):
                opt   = puts[0]
                delta = float(opt.get('delta') or -0.50)
                oi    = int(opt.get('openInterest') or 0)
                result.append({
                    'symbol':       opt['symbol'],
                    'strike':       strike,
                    'side':         'put',
                    'expiry_label': '0DTE',
                    'expiry_date':  expiry_date,
                    'delta':        delta,
                    'gamma':        float(opt.get('gamma') or 0),   # Schwab's gamma, fallback for live GEX
                    'weight':       max(abs(delta), 0.01),
                    'oi':           oi,
                    'is_0dte':      True,
                    'underlying':   underlying,
                })

        return result

    def contracts_for_multi(exp_key: str) -> list:
        """Top OI strikes within ±spot_band_pct for the nearest multi-expiry."""
        expiry_date = exp_key.split(':')[0]   # e.g. '2026-06-12'
        result = []
        lo_bound = spot * (1 - spot_band_pct)
        hi_bound = spot * (1 + spot_band_pct)

        candidates = []
        all_call_strikes = call_map.get(exp_key, {})
        for strike_str, opts in all_call_strikes.items():
            strike = float(strike_str)
            if not (lo_bound <= strike <= hi_bound):
                continue
            if not opts:
                continue
            oi = opts[0].get('openInterest', 0) or 0
            candidates.append((oi, strike))

        candidates.sort(reverse=True)
        top_strikes = [s for _, s in candidates[:max_per_expiry]]

        for strike in top_strikes:
            strike_str = f"{strike:.1f}"

            calls = all_call_strikes.get(strike_str, [])
            if calls and calls[0].get('symbol'):
                opt   = calls[0]
                delta = float(opt.get('delta') or 0.50)
                oi    = int(opt.get('openInterest') or 0)
                result.append({
                    'symbol':       opt['symbol'],
                    'strike':       strike,
                    'side':         'call',
                    'expiry_label': 'MULTI',
                    'expiry_date':  expiry_date,
                    'delta':        delta,
                    'gamma':        float(opt.get('gamma') or 0),   # Schwab's gamma, fallback for live GEX
                    'weight':       max(abs(delta), 0.01),
                    'oi':           oi,
                    'is_0dte':      False,
                    'underlying':   underlying,
                })

            puts = put_map.get(exp_key, {}).get(strike_str, [])
            if puts and puts[0].get('symbol'):
                opt   = puts[0]
                delta = float(opt.get('delta') or -0.50)
                oi    = int(opt.get('openInterest') or 0)
                result.append({
                    'symbol':       opt['symbol'],
                    'strike':       strike,
                    'side':         'put',
                    'expiry_label': 'MULTI',
                    'expiry_date':  expiry_date,
                    'delta':        delta,
                    'gamma':        float(opt.get('gamma') or 0),   # Schwab's gamma, fallback for live GEX
                    'weight':       max(abs(delta), 0.01),
                    'oi':           oi,
                    'is_0dte':      False,
                    'underlying':   underlying,
                })

        return result

    contracts = []
    if dte0_key:
        contracts.extend(contracts_for_0dte(dte0_key))
    if multi_key:
        contracts.extend(contracts_for_multi(multi_key))
    return contracts


def print_summary(levels: dict, gex_by_strike: pd.DataFrame, symbol: str = "SPX"):
    spot = levels['spot']
    print(f"\n{'='*50}")
    print(f"  {symbol}  spot={spot:.2f}")
    print(f"  Flip:      {levels.get('flip_level')}")
    print(f"  Put Wall:  {levels.get('put_wall')}")
    print(f"  Call Wall: {levels.get('call_wall')}")
    print(f"  Pin:       {levels.get('pin')}")
    print(f"{'='*50}\n")


# ── ROLLING PROFILE HOOK START (install_rolling_profile.py) ──
# Wraps fetch_option_chain so each fetched chain is also snapshotted for the
# rolling 0DTE volume profile. Remove with: install_rolling_profile.py --uninstall
try:
    import functools as _rp_functools
    import inspect as _rp_inspect
    import rolling_profile as _rp_module
    from rolling_profile import record_chain as _rp_record

    _rp_orig_fetch = fetch_option_chain
    _rp_first_param = next(iter(_rp_inspect.signature(_rp_orig_fetch).parameters), None)

    @_rp_functools.wraps(_rp_orig_fetch)
    def fetch_option_chain(*args, **kwargs):
        chain = _rp_orig_fetch(*args, **kwargs)
        try:
            symbol = args[0] if args else kwargs.get(_rp_first_param)
            # only the dashboard records: a script's chain fetch (a 10-strike check on
            # 2026-10-13) wrote a partial snapshot into the day's file
            if isinstance(symbol, str) and _rp_module.RECORD_CHAINS:
                _rp_record(symbol, chain)
        except Exception as _rp_e:  # never break the GEX loop
            print(f"[rolling_profile] record failed: {_rp_e}")
        return chain
except ImportError as _rp_e:
    print(f"[rolling_profile] hook disabled: {_rp_e}")
# ── ROLLING PROFILE HOOK END ──
