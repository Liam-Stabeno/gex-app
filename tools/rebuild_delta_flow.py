"""
Δ FLOW for the tick days before the live series began (2026-10-28), so the scoreboard's Flow
cards can grade every day with ticks: the same trades and classification, from the day's
option_ticks (tick_flow_test.trades), in the file delta_flow.py saves. A day that has a file
is left alone.

Run:  python tools/rebuild_delta_flow.py      (the .venv)
"""
import glob
import json
import os
import sys

ROOT = r'C:\Productivity\TradingApp'
sys.path.insert(0, ROOT + r'\src')
sys.path.insert(0, ROOT + r'\tools')
import delta_flow as D  # noqa: E402
import predictions as P  # noqa: E402
import tick_flow_test as tf  # noqa: E402

SESSION_END_MIN = 405            # delta_flow.SESSION: 9:30-16:15


def series(tr, day: str) -> dict:
    """{series: [{time, value}]}: the cumulative at each minute, as the live file has it."""
    t_open = P._open_ts(day)
    tr = tr[(tr['s'] != 0) & ~tr['outside'] & tr['minute'].between(t_open, t_open + 60 * SESSION_END_MIN - 1)]
    delta = tr['s'] * tr['dv'] * tr['delta'] * 100 * tr['spot']
    out = {}
    for key, pick in (('call', tr['call']), ('put', ~tr['call']),
                      ('0dte_call', tr['call'] & tr['odte']), ('0dte_put', ~tr['call'] & tr['odte'])):
        cum = delta[pick].groupby(tr['minute'][pick]).sum().sort_index().cumsum()
        out[key] = [{'time': int(t), 'value': float(v)} for t, v in cum.items()]
    return out


def rebuild(day: str, path: str):
    points = series(tf.trades(day), day)
    with open(path + '.tmp', 'w') as f:
        json.dump({'day': day, 'cum': {k: (v[-1]['value'] if v else 0.0) for k, v in points.items()},
                   'points': points, 'rebuilt': 'option_ticks'}, f)
    os.replace(path + '.tmp', path)


def main():
    days = sorted(os.path.basename(f)[17:27] for f in glob.glob(os.path.join(ROOT, 'data', 'option_ticks_SPX_2026-*.csv.gz')))
    for day in days:
        path = D._path(day)
        if day == tf.TODAY or os.path.exists(path):
            continue
        rebuild(day, path)
        print(f'{day} rebuilt')


if __name__ == '__main__':
    main()
