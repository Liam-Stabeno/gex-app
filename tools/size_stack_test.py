"""
Is GEX telling us anything the VIX doesn't? Net GEX at 12:00 is the best lead on the scoreboard,
and it says how big the rest of the day runs. But GEX is negative on nervous days, and nervous
days are what the VIX prices, so it could just be the VIX by another name. This pits them:

  y          the rest of the day's range vs its usual (predictions.usual_range), in logs
  the rest   so far today vs usual, and yesterday vs usual: what the range alone knows
  VIX        VIX, and VIX9D vs VIX, at the last close: nothing from today, so they can't
             echo today's move

Each reading is scored on what's left of y after a least squares fit on the others, one value a
day: bigger than that fit said when GEX is negative? And the mirror: when VIX is high, once GEX
is in the fit? With so few days the fit is kept small, and the numbers are the chance to see
which one survives the other, not a model. Daily ranges are scored over all days with a VIX, GEX
over days with GEX.

Run:  python tools/size_stack_test.py      (the .venv)
"""
import sys

import numpy as np
import pandas as pd

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import day_type_test as D  # noqa: E402
import idea_stats as I  # noqa: E402
import predictions as P  # noqa: E402

TRAIL = 60


def vol_table() -> pd.DataFrame:
    """Each day's view from the last close."""
    v, v9 = I.daily('VIX'), I.daily('VIX9D')
    x = pd.DataFrame({'vix': np.log(v), 'vix9': np.log(v9 / v.reindex(v9.index))})
    x['vix_rel'] = x['vix'] - x['vix'].rolling(TRAIL, min_periods=TRAIL // 2).mean()
    return x.shift()


def left_after(y: pd.Series, others: pd.DataFrame) -> pd.Series:
    """y less a least squares fit on the others, in %."""
    a = np.column_stack([np.ones(len(y))] + [others[c].values for c in others])
    return 100 * (y - a @ np.linalg.lstsq(a, y.values, rcond=None)[0])


def score(b, x: pd.DataFrame, name: str, s: pd.Series, others: list):
    e = left_after(x['y'], x[others])
    v = (s * e).dropna()
    v = v[s.reindex(v.index) != 0]
    b.days(name, v.set_axis(x.loc[v.index, 'day']), len(v))


def main():
    by_day = P.sessions(max_age=0)
    days = P.full_sessions(by_day)
    rows = []
    for d in days:
        if P.snapshots(d):
            rows += D.day_rows(d, days, by_day)
    df = pd.DataFrame(rows)
    vol = vol_table()
    df = df.join(vol, on='day')
    b = I.Board(unit='% of range')
    for check in D.CHECKS:
        x = df[df['check'] == check].copy()
        x = x.assign(y=np.log(x['ratio']), far=x['guess'].astype(float), past=x['yesterday'].astype(float))
        for col, title in (('net', 'net GEX'), ('at_price', 'GEX at price')):
            z = x.dropna(subset=[col, 'y', 'vix_rel', 'vix9', 'past']).reset_index(drop=True)
            if len(z) < I.MIN_DAYS:
                continue
            gex = -np.sign(z[col])
            z = z.assign(neg=gex)
            b.section(f'{check}, {title}: {len(z)} days, the rest of the day bigger than usual {100 * (z["y"] > 0).mean():.0f}%')
            score(b, z, f'{check} {title} negative, nothing else known', gex, [])
            score(b, z, f'{check} {title} negative, beyond the range', gex, ['far', 'past'])
            score(b, z, f'{check} {title} negative, beyond range and VIX', gex, ['far', 'past', 'vix_rel', 'vix9'])
            for vname, vcol in (('VIX high', 'vix_rel'), ('VIX9D vs VIX high', 'vix9')):
                s = np.sign(z[vcol] - z[vcol].median())
                score(b, z, f'{check} {vname}, beyond the range', s, ['far', 'past'])
                score(b, z, f'{check} {vname}, beyond range and {title}', s, ['far', 'past', 'neg'])
            c = np.corrcoef(z['neg'], z['vix_rel'])[0, 1]
            print(f'  how often they agree: {title} negative vs VIX above its 60 day average, corr {c:+.2f}')
    b.finish('size_stack_rows.csv')


if __name__ == '__main__':
    main()
