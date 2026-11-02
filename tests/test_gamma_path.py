import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import gamma_path_test as T


def test_arms_follow_the_regime():
    g = np.array([[-1.0, -1.0, 1.0, 1.0, np.nan]])
    m = np.array([[3.0, -3.0, 3.0, -3.0, 3.0]])
    a = T.arms(g, m)
    assert list(a['negative: with it'][0]) == [1, -1, 0, 0, 0]
    assert list(a['positive: against it'][0]) == [0, 0, -1, 1, 0]
    assert list(a['both'][0]) == [1, -1, -1, 1, 0]


def test_no_reading_or_no_move_makes_no_call():
    a = T.arms(np.array([[np.nan, 1.0]]), np.array([[3.0, np.nan]]))
    assert not a['both'].any()


def test_moved_looks_back_only():
    c = np.arange(12.0).reshape(1, 12)
    m = T.moved(c, 5)
    assert np.isnan(m[0, :5]).all() and (m[0, 5:] == 5.0).all()


def test_big_only_uses_the_sessions_before():
    rng = np.random.default_rng(1)
    m = rng.normal(0, 1, (40, 10))
    a = T.big_only(m)
    n = m.copy()
    n[-1] *= 100
    b = T.big_only(n)
    np.testing.assert_array_equal(a[:-1], b[:-1])
    assert np.isnan(a[:10]).all()


def test_a_regime_that_really_steers_moves_scores_on_both_arms():
    """Moves that carry on when GEX is negative and turn back when positive."""
    import idea_stats as I
    rng = np.random.default_rng(2)
    days, bars = 60, 120
    g = np.where(np.arange(days) % 2 == 0, -1.0, 1.0)[:, None] * np.ones((days, bars))
    step = rng.normal(0, 1, (days, bars))
    for j in range(5, bars):
        step[:, j] += 0.4 * np.sign(step[:, j - 5:j].sum(axis=1)) * -np.sign(g[:, 0])
    c = np.cumsum(step, axis=1)
    m = T.moved(c, 5)
    r = np.full(c.shape, np.nan)
    r[:, :-5] = c[:, 5:] - c[:, :-5]
    x = T.arms(g, m)['both']
    i, j = np.nonzero(np.nan_to_num(x) * np.isfinite(r))
    import pandas as pd
    res = I.Board(quiet=True).direction('both', pd.DataFrame({'day': i, 's': x[i, j], 'r': r[i, j]}))
    assert res['pass'] and res['mean'] > 0
