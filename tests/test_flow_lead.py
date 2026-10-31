"""
tools/flow_lead_test.py: who goes first, the flow or the price, and what counts as heavy
flow or a real move.

Run from the project root:   python -m pytest tests/test_flow_lead.py -q
"""
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import flow_lead_test as fl  # noqa: E402

N = 60 // fl.BIN_SEC * fl.LAST_MIN + 200


def frame(lag):
    """Flow that copies ES's moves `lag` bins later (lag > 0: price went first)."""
    r = np.random.default_rng(3).normal(0, 1, N)
    return pd.DataFrame({'flow': np.roll(r, lag), 'steady': np.roll(r, lag), 'mid': 7000 + np.cumsum(r), 'es_vol': 1.0})


def test_lag_corr_finds_price_going_first():
    f = frame(1)
    assert fl.lag_corr(f, 'flow', -1) > 0.9, "the ES move one bin before the flow"
    assert abs(fl.lag_corr(f, 'flow', 1)) < 0.1 and abs(fl.lag_corr(f, 'flow', 0)) < 0.1


def test_lag_corr_finds_flow_going_first():
    f = frame(-1)
    assert fl.lag_corr(f, 'flow', 1) > 0.9
    assert abs(fl.lag_corr(f, 'flow', -1)) < 0.1


def test_minutes_sums_flow_and_keeps_the_last_mid():
    n = 60 // fl.BIN_SEC
    f = pd.DataFrame({'flow': [1.0] * (2 * n), 'steady': [0.5] * (2 * n), 'mid': np.arange(2.0 * n), 'es_vol': [2.0] * (2 * n)})
    m = fl.minutes(f)
    assert list(m['flow']) == [n, n] and list(m['es_vol']) == [2 * n, 2 * n]
    assert list(m['mid']) == [n - 1, 2 * n - 1]


def minute_frame(flow, mid):
    return pd.DataFrame({'flow': flow, 'steady': flow, 'mid': mid, 'es_vol': 10.0})


def test_minute_hits_scores_the_flow_against_the_next_minutes_only():
    n = fl.LAST_MIN + 20
    sign = np.where(np.arange(n) % 2 == 0, 1.0, -1.0)
    mid = 100 + np.cumsum(sign)                           # up, down, up, down: flow calls each next minute
    hits, _ = fl.minute_hits(minute_frame(-sign * 5, mid), 'flow', 1, 1)
    assert hits == 1.0, "each minute's flow is the opposite of the minute just gone, so the same as the next"
    hits, price = fl.minute_hits(minute_frame(sign * 5, mid), 'flow', 1, 1)
    assert hits == 0.0 and price == 0.0, "flow that only follows the last minute is wrong here, as price is"


def test_heavy_needs_the_days_earlier_minutes():
    flow = pd.Series(np.random.default_rng(1).normal(0, 1, 200))
    z = fl.heavy(pd.DataFrame({'flow': flow}), 'flow')
    assert z.iloc[:fl.Z_WINDOW // 2].isna().all()
    spiked = flow.copy()
    spiked[150] = 100.0
    assert fl.heavy(pd.DataFrame({'flow': spiked}), 'flow').iloc[:150].equals(z.iloc[:150]), "later minutes change nothing before them"


def test_heavy_rows_need_price_standing_still_and_keep_apart():
    n = 400
    flow = np.random.default_rng(2).normal(0, 1, n)
    mid = np.full(n, 7000.0)
    flow[100], flow[102], flow[200] = 50.0, 50.0, -50.0
    mid[150:] = 7005.0                                    # moved in minute 150
    flow[150] = 50.0
    mid[202:] = 6995.0
    rows = fl.heavy_rows(minute_frame(flow, mid), 'flow', 'd')
    assert [r['m'] for r in rows] == [100, 200], "102 is inside the cooldown, 150 had price moving"
    assert rows[0]['above'] and rows[0]['next_1'] == 0.0
    assert not rows[1]['above'] and rows[1]['next_5'] == 10.0, "price fell, the way the flow sold"


def test_move_rows_keep_before_and_during_apart():
    n = 400
    mid = np.full(n, 7000.0)
    mid[105:] = 7020.0                                    # up 20 over minute 105
    flow = np.zeros(n)
    flow[96:100] = -1.0                                   # sold before it
    flow[101:106] = 3.0                                   # bought during it
    rows = fl.move_rows(minute_frame(flow, mid), 'd')
    assert len(rows) == 1 and rows[0]['m'] == 105 and rows[0]['above']
    assert rows[0]['before'] == 0.0 and rows[0]['during'] == 1.0
    assert rows[0]['run'] == 0.0


def test_move_rows_cool_down_after_a_move():
    n = 400
    mid = np.full(n, 7000.0)
    mid[105:] = 7020.0
    mid[112:] = 7040.0
    mid[130:] = 7060.0
    rows = fl.move_rows(minute_frame(np.ones(n), mid), 'd')
    assert [r['m'] for r in rows] == [105, 130], "112 is inside the first move's 15 min"
