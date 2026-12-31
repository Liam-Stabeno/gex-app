"""
Pull Schwab's 1-minute trade bars for every listed SPX option contract within --band
points of the price, into data/option_trade_bars_SPX_<date>.csv (merged, deduped).

    python tools/backfill_option_history.py --today      # today's 0DTE only (before 16:00!)
    python tools/backfill_option_history.py              # all listed expirations, as far back as Schwab has
    python tools/backfill_option_history.py --band 200 --rate 1.5

Expired contracts can't be fetched (Schwab drops them), so past 0DTE days are gone;
for listed contracts Schwab keeps about 31 trading days of 1-minute bars.
"""
import argparse
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
os.environ.setdefault('GEX_NO_AUTO_REAUTH', '1')     # a script never pops the login window

import option_history as oh                           # noqa: E402
from gex import get_access_token, fetch_option_chain  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--today', action='store_true', help="only today's 0DTE (today's bars)")
    ap.add_argument('--band', type=float, default=300, help='strikes within this of spot')
    ap.add_argument('--rate', type=float, default=1.0, help='requests per second')
    ap.add_argument('--days', type=int, default=45, help='calendar days back (Schwab keeps ~31 trading days)')
    ap.add_argument('--traded-today', action='store_true',
                    help="today's bars for every listed expiration within 10%% that traded today and isn't saved yet")
    a = ap.parse_args()

    now = datetime.now(oh.ET)
    today = now.date().isoformat()
    if a.traded_today:                      # what the app's 17:15 step does, on demand
        contracts = oh.evening_list(now.date())
        start_ms, _ = oh.trading_day_ms(now.date())
        print(f'{len(contracts)} contracts in later expirations with trades of today not saved yet', flush=True)
        with oh.history_lock(wait=3600) as lock:
            if not lock.ok:
                sys.exit('another option-history run holds the lock')
            s = oh.pull(contracts, start_ms, int(now.timestamp() * 1000), rate=a.rate)
        print(f"done: {s['contracts']} contracts, {s['with_bars']} traded, {s['bars']} bars, "
              f"{s['added']} new rows saved, {s.get('errors', 0)} errors")
        return

    chain = fetch_option_chain('$SPX', get_access_token(), strike_count=150)
    spot = chain['underlyingPrice']
    if a.today:
        contracts = oh.contracts_from_chain(chain, spot, spot * 0.05, expiries={today})
        start_ms, _ = oh.trading_day_ms(now.date())
    else:                                   # the finished days: only what is missing in them
        contracts, days = oh.contracts_from_chain(chain, spot, a.band), oh.finished_sessions(a.days, now)
    end_ms = int(now.timestamp() * 1000)
    print(f'spot {spot:.2f}: {len(contracts)} contracts, '
          f'~{len(contracts) / a.rate / 60:.0f} min at {a.rate}/s', flush=True)
    t0 = time.time()
    with oh.history_lock(wait=3600) as lock:          # never alongside another history writer
        if not lock.ok:
            sys.exit('another option-history run holds the lock')
        if not a.today:
            print(f'done: {oh.fill_missing(contracts, days, rate=a.rate)}')
            return
        s = oh.pull(contracts, start_ms, end_ms, rate=a.rate)
    print(f"done in {(time.time() - t0) / 60:.1f} min: {s['contracts']} contracts, "
          f"{s['with_bars']} traded, {s['bars']} bars, {s['added']} new rows saved")


if __name__ == '__main__':
    main()
