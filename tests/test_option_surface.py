import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import bs
import es_micro_test as M
import option_surface_test as T


def test_vanna_matches_the_apps_own():
    s, t, v = 7000.0, 120 / T.YEAR_MIN, 0.2
    k = np.array([6900.0, 7000.0, 7100.0])
    want = [bs._bs_vanna(s, x, t, 0.0, v) for x in k]
    np.testing.assert_allclose(T.vanna(s, k, t, np.full(3, v)), want, rtol=1e-9)


def chain():
    rows = []
    for k, d_c, iv in ((6950, 0.8, 0.22), (6975, 0.6, 0.21), (7000, 0.5, 0.20), (7025, 0.4, 0.21), (7050, 0.25, 0.23)):
        c, p = max(7000 - k, 0) + 10.0, max(k - 7000, 0) + 10.0
        rows.append(dict(strike=float(k), side='call', mid_close=c, delta=d_c, iv=iv, oi=100, dv=4.0, spot=7000.0))
        rows.append(dict(strike=float(k), side='put', mid_close=p, delta=d_c - 1, iv=iv + 0.05, oi=300, dv=1.0, spot=7000.0))
    return pd.DataFrame(rows)


def test_a_minutes_chain_reads_the_way_it_should():
    m = T.minute(chain(), 150)
    assert m['strike'] == 7000.0
    assert m['straddle'] == 20.0
    assert m['forward'] == 7000.0            # parity with no carry
    assert abs(m['atm'] - (0.21 + 0.20 + 0.21 + 0.26 + 0.25 + 0.26) / 6) < 1e-9
    assert m['call'] > 0 and m['put'] > 0
    assert m['volume'] == 25.0


def test_skew_is_puts_over_calls():
    g = chain()
    g.loc[(g['side'] == 'put') & (g['strike'] == 6975), 'delta'] = -0.25
    g.loc[(g['side'] == 'put') & (g['strike'] == 6975), 'iv'] = 0.30
    m = T.minute(g, 150)
    assert abs(m['skew'] - (0.30 - 0.23)) < 1e-9


def test_a_lopsided_book_says_the_bigger_side():
    assert M.disagree(np.array([2.0, -2.0, 2.0]), np.array([-5.0, 5.0, 5.0])).tolist() == [-1.0, 1.0, 0.0]


def test_rolling_sums_look_back_only():
    v = np.arange(6.0).reshape(1, 6)
    s = M.summed(v, 2)
    assert np.isnan(s[0, 0]) and s[0, 1] == 1.0 and s[0, 5] == 9.0


def test_todays_norm_ignores_the_current_minute():
    v = np.array([[1.0] * 6 + [100.0, 1.0]])
    d = M.from_day_so_far(v)
    assert d[0, 6] == 99.0
