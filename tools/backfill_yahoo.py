"""
Fill price history that Schwab no longer serves, from Yahoo Finance (the yfinance package,
no key).

Schwab serves $VIX1D and $VIXEQ for the current day only, so every day the after-close
refresh missed (app down, login lapsed) is gone from Schwab for good. Yahoo keeps 5-minute
bars for 60 days and 1-minute bars for 8 days. Checked 2026-11-11 on the days both have:
same bar labels and identical closes (1,167 one-minute and 1,014 five-minute bars each).

Only bars the file doesn't have are added (price_history.append_new, finished bars only).
Every run that adds rows is logged to data/price_history_sources.jsonl, so the rows that
came from Yahoo can always be told apart.

    python tools/backfill_yahoo.py [--dry-run] [SYMBOL ...]       # default: $VIX1D $VIXEQ
"""
import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'src'))
os.environ.setdefault('GEX_NO_AUTO_REAUTH', '1')

import price_history as ph  # noqa: E402

YAHOO = {'$VIX1D': '^VIX1D', '$VIXEQ': '^VIXEQ'}
LIMITS = {'5m': ('60d', 300_000), '1m': ('8d', 60_000)}   # interval -> (Yahoo's history limit, bar ms)


def sources_path() -> str:
    return os.path.join(ph.DATA_DIR, 'price_history_sources.jsonl')


def to_candles(df) -> list:
    """Yahoo's frame (tz-aware bar-start index) as price_history candles."""
    out = []
    for ts, r in df.iterrows():
        if r[['Open', 'High', 'Low', 'Close']].isna().any():
            continue
        v = r['Volume']
        out.append({'datetime': int(ts.timestamp() * 1000), 'open': float(r['Open']), 'high': float(r['High']),
                    'low': float(r['Low']), 'close': float(r['Close']), 'volume': 0 if v != v else int(v)})
    return out


def fetch(ticker: str, interval: str):
    import yfinance as yf
    return yf.Ticker(ticker).history(period=LIMITS[interval][0], interval=interval, auto_adjust=False)


def log_rows(sym: str, interval: str, ticker: str, rows: list) -> None:
    """Note in data/price_history_sources.jsonl which rows came from Yahoo."""
    if not rows:
        return
    days = sorted({datetime.fromtimestamp(r['datetime'] / 1000, ph.ET).date().isoformat() for r in rows})
    with open(sources_path(), 'a', encoding='utf-8') as f:
        f.write(json.dumps({'saved': datetime.now(ph.ET).isoformat(timespec='seconds'), 'symbol': sym,
                            'interval': interval, 'source': f'yahoo {ticker}',
                            'rows': len(rows), 'days': days}) + '\n')


def fill(symbols, dry_run: bool = False, fetch_fn=fetch, now_ms: int | None = None) -> dict:
    """{(symbol, interval): [rows added, or that would be]}."""
    out = {}
    for sym in symbols:
        for interval, (_, ms) in LIMITS.items():
            candles = ph.finished(to_candles(fetch_fn(YAHOO[sym], interval)), ms, now_ms)
            if not candles:
                out[(sym, interval)] = []
                continue
            if dry_run:
                have = {c['datetime'] for c in ph.load_range(sym, candles[0]['datetime'], interval=interval)}
                rows = [c for c in candles if c['datetime'] not in have]
            else:
                rows = ph.append_new(sym, candles, interval)
                log_rows(sym, interval, YAHOO[sym], rows)
            out[(sym, interval)] = rows
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('symbols', nargs='*', default=list(YAHOO))
    ap.add_argument('--dry-run', action='store_true', help='count what would be added, write nothing')
    a = ap.parse_args()
    unknown = [s for s in a.symbols if s not in YAHOO]
    if unknown:
        sys.exit(f'no Yahoo ticker known for {unknown}; known: {list(YAHOO)}')
    for (sym, interval), rows in fill(a.symbols, a.dry_run).items():
        days = sorted({datetime.fromtimestamp(r['datetime'] / 1000, ph.ET).strftime('%m-%d') for r in rows})
        print(f"{sym} {interval}: {'would add' if a.dry_run else 'added'} {len(rows)} bars"
              + (f" on {len(days)} days ({days[0]}..{days[-1]})" if days else ''))


if __name__ == '__main__':
    main()
