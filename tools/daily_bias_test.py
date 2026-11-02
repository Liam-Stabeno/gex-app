"""
Does anything known before the open say which way the day goes, or how far? The one test here
with years behind it: 20 years of daily bars, so one result is thousands of days, not dozens.

Prices are SPY's, not SPX's: SPY's open is a real trade, while SPX's first print is worked out
before many stocks have opened, so it understates a gap and the gap then seems to run on
(SPX's open made "go with the gap" look like +14 pts; on SPY it doesn't).

Direction is scored on the open to the close, the part of the day that can be traded; drift
is taken out, so "buy" needs to beat a market that rises anyway. Every input closed the day
before, except the gap, known at 9:30. Points are at today's SPX level.

  volatility  VIX vs VIX3M and VIX9D, a jump or drop in VIX, VVIX, SKEW
  price       the gap, yesterday's move and close, runs of days, RSI(2), 20 and 200 day trend
  calendar    weekday, turn of the month, monthly expiration
  other       credit, small vs large, equal weight, defensives, bonds, dollar, gold, oil, breadth;
              "beat" is after the trailing 60 day beta to SPY, or HYG, which moves less than
              stocks, would "beat" them on every down day and just repeat yesterday's move

Size: is today's range bigger than yesterday's alone would say? The baseline is the last 1, 5
and 20 days' ranges; each idea has to add to that.

A trailing median marks "high": it uses only days before, so nothing here sees the future.

Run:  python tools/daily_bias_test.py      (the .venv)
"""
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, r'C:\Productivity\TradingApp\tools')
import idea_stats as I  # noqa: E402

START = '2007-01-01'
TRAIL = 250                      # days behind a trailing median
BETA_DAYS = 60
BIG_GAP, HUGE_GAP = 0.2, 0.5     # % of SPX
VIX_JUMP, VIX_DROP = 10.0, -8.0  # % in a day
RECENT = '2024-01-01'
SPX_NOW = 7700.0
OTHERS = ('HYG', 'IWM', 'RSP', 'QQQ', 'KRE', 'XLU', 'XLP', 'XLK', 'XLY', 'TLT', 'UUP', 'GLD', 'USO')
VOL = ('VIX', 'VIX3M', 'VIX9D', 'VVIX', 'SKEW')
BREADTH = ('ADVN', 'DECN', 'UVOL', 'DVOL', 'TRIN')


def third_friday(d: pd.Timestamp) -> pd.Timestamp:
    first = d.replace(day=1)
    return first + pd.Timedelta(days=(4 - first.weekday()) % 7 + 14)


def table() -> pd.DataFrame:
    x = I.history('SPY', '_1d').set_index('day')[['open', 'high', 'low', 'close']].astype(float)
    x = x[(x['high'] > 0) & (x['low'] > 0)]
    for s in VOL + OTHERS + BREADTH:
        x[s] = I.daily(s).reindex(x.index)
    return x


def beat(a: pd.Series, b: pd.Series) -> pd.Series:
    """a's move beyond what its trailing beta to b says."""
    beta = (a.rolling(BETA_DAYS).cov(b) / b.rolling(BETA_DAYS).var()).shift()
    return a - beta * b


def inputs(x: pd.DataFrame) -> pd.DataFrame:
    """Each row knows only what's known at that day's open."""
    f = pd.DataFrame(index=x.index)
    c = x['close']
    ret = 100 * c.pct_change()
    prev = c.shift()
    f['o2c'] = 100 * (c / x['open'] - 1)
    f['gap'] = 100 * (x['open'] / prev - 1)
    f['range'] = 100 * np.log(x['high'] / x['low'])
    f['r1'] = ret.shift()
    f['o2c1'] = f['o2c'].shift()
    f['r5'] = (100 * c.pct_change(5)).shift()
    f['close_at'] = ((c - x['low']) / (x['high'] - x['low'])).shift()
    up = ret.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    dn = (-ret).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    f['rsi2'] = (100 * up / (up + dn)).shift()
    f['ma20'] = (c / c.rolling(20).mean() - 1).shift()
    f['ma200'] = (c / c.rolling(200).mean() - 1).shift()
    f['downs'] = ((ret < 0).astype(int).groupby((ret >= 0).cumsum()).cumsum()).shift()
    f['ups'] = ((ret > 0).astype(int).groupby((ret <= 0).cumsum()).cumsum()).shift()
    for s, b in (('VIX', 'VIX3M'), ('VIX9D', 'VIX')):
        f[f'{s}/{b}'] = (x[s] / x[b]).shift()
    f['vix_ret'] = (100 * x['VIX'].pct_change()).shift()
    for s in ('VIX', 'VVIX', 'SKEW'):
        f[s] = x[s].shift()
    for s in OTHERS:
        f[s] = (100 * x[s].pct_change()).shift()
    for s in ('HYG', 'IWM', 'RSP', 'QQQ', 'KRE'):
        f[s + '_rel'] = beat(f[s], f['r1'])
    f['defensive'] = beat((f['XLU'] + f['XLP']) / 2 - (f['XLK'] + f['XLY']) / 2, f['r1'])
    f['ad'] = (x['ADVN'] / (x['ADVN'] + x['DECN']) - 0.5).shift()
    f['ud'] = (x['UVOL'] / (x['UVOL'] + x['DVOL']) - 0.5).shift()
    f['trin'] = x['TRIN'].shift()
    for k in (1, 5, 20):
        f[f'range{k}'] = f['range'].rolling(k).mean().shift()
    t = pd.to_datetime(f.index)
    f['weekday'] = t.weekday
    f['month'] = t.to_period('M')
    f['opex'] = t == pd.DatetimeIndex([third_friday(d) for d in t])
    f['opex_week'] = [abs((third_friday(d) - d).days) < 5 and d <= third_friday(d) for d in t]
    f['after_opex'] = [0 < (d - third_friday(d)).days < 7 for d in t]
    by_month = f.groupby('month').cumcount()
    left = f.groupby('month').cumcount(ascending=False)
    f['turn'] = (by_month < 3) | (left == 0)
    f['last_day'] = left == 0
    return f.drop(columns='month')[f.index >= START]


def high(v: pd.Series) -> pd.Series:
    """+1 above its own trailing median, -1 below."""
    return np.sign(v - v.rolling(TRAIL, min_periods=TRAIL // 2).median().shift()).where(lambda s: s != 0)


def ideas(f: pd.DataFrame) -> dict:
    """{group: {name: signal}}: +1 says the day rises, -1 falls, NaN or 0 says nothing."""
    w = lambda cond: cond.astype(float).where(cond)                    # one-sided: buy when true
    gap, big = f['gap'], f['gap'].abs() >= BIG_GAP
    closed = np.where(f['close_at'] > 2 / 3, 1.0, np.where(f['close_at'] < 1 / 3, -1.0, np.nan))
    out = {'volatility': {
        'VIX over VIX3M: buy': w(f['VIX/VIX3M'] > 1),
        'VIX vs VIX3M high: buy': high(f['VIX/VIX3M']),
        'VIX9D over VIX: buy': w(f['VIX9D/VIX'] > 1),
        'VIX jumped 10%+: buy': w(f['vix_ret'] >= VIX_JUMP),
        'VIX fell 8%+: sell': -w(f['vix_ret'] <= VIX_DROP),
        'VIX high: buy': high(f['VIX']),
        'VVIX high: buy': high(f['VVIX']),
        'SKEW high: sell': -high(f['SKEW']),
    }, 'price': {
        'gap: go with it': np.sign(gap).where(big),
        'gap 0.5%+: go with it': np.sign(gap).where(gap.abs() >= HUGE_GAP),
        'yesterday up: buy': np.sign(f['r1']),
        'yesterday open to close: same way': np.sign(f['o2c1']),
        'last 5 days up: sell': -np.sign(f['r5']),
        'closed near its high or low: same way': pd.Series(closed, f.index),
        '3+ down days: buy': w(f['downs'] >= 3),
        '3+ up days: sell': -w(f['ups'] >= 3),
        'RSI(2) under 10: buy': w(f['rsi2'] < 10),
        'RSI(2) over 90: sell': -w(f['rsi2'] > 90),
        'above 20 day average: buy': np.sign(f['ma20']),
        'above 200 day average: buy': np.sign(f['ma200']),
    }, 'calendar': {
        **{f'{n}: buy': w(f['weekday'] == i) for i, n in enumerate(('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'))},
        'turn of the month: buy': w(f['turn']),
        'last day of the month: buy': w(f['last_day']),
        'monthly expiration Friday: buy': w(f['opex']),
        'expiration week: buy': w(f['opex_week']),
        'week after expiration: sell': -w(f['after_opex']),
    }, 'other markets, yesterday': {
        'credit beat stocks: buy': np.sign(f['HYG_rel']),
        'small caps beat large: buy': np.sign(f['IWM_rel']),
        'equal weight beat cap weight: buy': np.sign(f['RSP_rel']),
        'Nasdaq beat S&P: buy': np.sign(f['QQQ_rel']),
        'regional banks beat S&P: buy': np.sign(f['KRE_rel']),
        'defensives beat growth: sell': -np.sign(f['defensive']),
        'bonds up: buy': np.sign(f['TLT']),
        'dollar up: sell': -np.sign(f['UUP']),
        'gold up: sell': -np.sign(f['GLD']),
        'oil up: buy': np.sign(f['USO']),
        'more stocks rose than fell: buy': np.sign(f['ad']),
        'more volume up than down: buy': np.sign(f['ud']),
        'TRIN high: buy': high(f['trin']),
    }}
    return out


def score_size(f: pd.DataFrame, b: I.Board):
    """Beyond the last 1, 5 and 20 days' ranges, is today's range bigger? Baseline by least squares."""
    x = f.dropna(subset=['range', 'range1', 'range5', 'range20'])
    x = x[x['range'] > 0]
    a = np.column_stack([np.ones(len(x))] + [np.log(x[c]) for c in ('range1', 'range5', 'range20')])
    y = np.log(x['range']).values
    left = pd.Series(100 * (y - a @ np.linalg.lstsq(a, y, rcond=None)[0]), x.index)
    w = lambda cond: cond.astype(float).where(cond)
    b.section("SIZE: today's range vs what the last 1, 5, 20 days' ranges say, % (s = bigger)")
    for name, s in {'VIX high': high(x['VIX']), 'VVIX high': high(x['VVIX']), 'VIX vs VIX3M high': high(x['VIX/VIX3M']),
                    'VIX9D vs VIX high': high(x['VIX9D/VIX']), 'VIX jumped 10%+': w(x['vix_ret'] >= VIX_JUMP),
                    'gap 0.5%+': w(x['gap'].abs() >= HUGE_GAP), 'Monday': w(x['weekday'] == 0), 'Friday': w(x['weekday'] == 4),
                    'monthly expiration Friday': w(x['opex']), 'turn of the month': w(x['turn'])}.items():
        v = (s * left).dropna()
        b.days(name, v[s.reindex(v.index) != 0], len(v))


def main():
    x = table()
    f = inputs(x)
    pts = SPX_NOW / 100
    print(f'{len(f)} days {f.index[0]} .. {f.index[-1]}; open to close averages {pts * f["o2c"].mean():+.2f} pts, its usual day is +-{pts * f["o2c"].std():.1f}; '
          f'points at SPX {SPX_NOW:.0f}')
    y = f[['o2c']].assign(day=f.index)
    b = I.Board()
    base = pts * f['o2c'].mean()
    recent = {}
    for group, sigs in ideas(f).items():
        b.section(f'DIRECTION, {group}: open to close, drift out')
        for name, s in sigs.items():
            z = y.assign(s=pd.Series(s, f.index).replace(0, np.nan), r=pts * y['o2c'])
            r = b.direction(name, z.dropna(subset=['s', 'r']), base)
            if r:
                v = z[z['day'] >= RECENT].dropna(subset=['s', 'r'])
                recent[name] = float((v['s'] * (v['r'] - base)).mean()) if len(v) else float('nan')
    score_size(f, b)
    print(f'\nsince {RECENT}, passes only (the mean over days, recent stretch, same sign is what you want to see):')
    for r in b.rows:
        if r['pass'] and r['name'] in recent:
            print(f'  {r["name"]:52s} all {r["mean"]:+6.2f}  since {RECENT[:4]} {recent[r["name"]]:+6.2f}')
    b.finish('daily_bias_rows.csv')


if __name__ == '__main__':
    main()
