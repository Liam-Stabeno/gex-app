"""
When an SPX option contract expires, from the expiration date in its own symbol.

Schwab's chain files contracts under keys like '2026-12-29:0', where the number is its own
count of days left, and the app used that ':0' to mean 0DTE. The date in the contract's symbol
is the fact (SPXW  261229C07420000, thinkorswim's .SPXW261229C7420), so everything here starts
from it, counted against the date in New York, not this PC's (Pacific).

Contracts stop trading on their expiration date when the stock market closes: 16:00 ET, 13:00 on
an early-close day (12/24/2026: last trades of that day's SPXW in the 13:00 minute, later
expirations until 13:14). Until 2026-12-29 the app assumed 16:00 every day, so 12/24's expired
0DTE still showed +660 to 695M of GEX at 15:20. The monthly 'SPX' root settles at the open.
"""
import re
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
_SYMBOL = re.compile(r'\.?([A-Z]+) *(\d\d)(\d\d)(\d\d)[CP][\d.]+$')


def of_symbol(symbol: str | None) -> tuple | None:
    """(root, 'YYYY-MM-DD') from a Schwab or thinkorswim option symbol, None if it isn't one."""
    m = _SYMBOL.match(symbol or '')
    return (m[1], f'20{m[2]}-{m[3]}-{m[4]}') if m else None


def expires_at(expiration: str, root: str = 'SPXW') -> datetime:
    """The moment (ET) a contract with this expiration date expires."""
    import key_dates
    h, m = (9, 30) if root == 'SPX' else map(int, key_dates.stock_close(expiration).split(':'))
    return datetime.combine(date.fromisoformat(expiration), dtime(h, m), ET)


def is_expired(expiration: str, now: datetime | None = None, root: str = 'SPXW') -> bool:
    return (now or datetime.now(ET)) >= expires_at(expiration, root)


def by_expiration(chain: dict, now: datetime | None = None) -> dict:
    """The chain with every contract filed under the expiration date in its symbol, the days
    left counted from today in New York: '2026-12-29:0' is 0DTE because it expires today. A
    contract without a readable symbol keeps the date of the key it came under."""
    today = (now or datetime.now(ET)).astimezone(ET).date()
    out = dict(chain)
    for side in ('callExpDateMap', 'putExpDateMap'):
        if not isinstance(chain.get(side), dict):
            continue
        filed: dict = {}
        for key, strikes in chain[side].items():
            for strike, opts in (strikes or {}).items():
                for o in opts or []:
                    exp = (of_symbol(o.get('symbol')) or (None, key.split(':')[0]))[1]
                    filed.setdefault(exp, {}).setdefault(strike, []).append(o)
        out[side] = {f'{exp}:{(date.fromisoformat(exp) - today).days}': filed[exp] for exp in sorted(filed)}
    return out


def drop_expired(chain: dict, now: datetime | None = None) -> dict:
    """The chain without contracts that have expired. After the close Schwab still lists the
    day's expiration (open interest intact, gamma huge as time runs out), which put a fake
    -351M wall at 7765 into the levels, heatmap and after-hours view on 2026-10-08. The same
    object when nothing has expired."""
    now = now or datetime.now(ET)
    today = now.astimezone(ET).date().isoformat()
    out, dropped = dict(chain), False
    for side in ('callExpDateMap', 'putExpDateMap'):
        kept = {}
        for key, strikes in (chain.get(side) or {}).items():
            exp = key.split(':')[0]
            if exp > today:
                kept[key] = strikes
                continue
            left = {}
            for k, opts in strikes.items():
                live = [o for o in opts if not is_expired(exp, now, (of_symbol(o.get('symbol')) or ('SPXW',))[0])]
                dropped |= len(live) < len(opts)
                if live:
                    left[k] = live
            if left:
                kept[key] = left
        out[side] = kept
    return out if dropped else chain
