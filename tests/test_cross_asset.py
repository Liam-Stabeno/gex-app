import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import cross_asset_test as T


def test_moved_looks_back_only():
    x = np.arange(10.0).reshape(1, 10)
    m = T.moved(x, 3)
    assert np.isnan(m[0, :3]).all() and (m[0, 3:] == 3.0).all()


def test_beta_uses_only_the_days_before():
    rng = np.random.default_rng(1)
    es = np.cumsum(rng.normal(0, 1, (40, 78)), axis=1)
    x = 2.0 * es + np.cumsum(rng.normal(0, 0.2, (40, 78)), axis=1)
    b = T.beta_by_day(x, es)
    assert np.isnan(b[0])
    assert abs(b[-1] - 2.0) < 0.1
    y = x.copy()
    y[-1] = 0.0
    assert T.beta_by_day(y, es)[-1] == b[-1]


def test_beyond_beta_is_zero_when_x_is_just_es_scaled():
    rng = np.random.default_rng(2)
    es = np.cumsum(rng.normal(0, 1, (30, 78)), axis=1)
    r = T.beyond_beta(3.0 * es, es, 3)
    assert np.nanmax(np.abs(r[12:])) < 1e-6


def test_a_real_lead_is_found_and_the_wrong_day_loses_it():
    """X moves a bar before ES: the right day scores, the wrong day doesn't."""
    import idea_stats as I
    from types import SimpleNamespace
    rng = np.random.default_rng(3)
    lead = rng.normal(0, 1, (120, 78))
    es = np.cumsum(np.c_[np.zeros(120), lead[:, :-1]] + rng.normal(0, 0.5, (120, 78)), axis=1)
    x = np.cumsum(lead, axis=1)
    a = SimpleNamespace(es=es, days=[f'd{i:03d}' for i in range(120)], grain=5)
    right = T.score(I.Board(quiet=True), a, 'x', np.sign(T.beyond_beta(x, es, 1)), 1)
    wrong = T.score(I.Board(quiet=True), a, 'x', np.roll(np.sign(T.beyond_beta(x, es, 1)), 1, axis=0), 1)
    assert right['pass'] and right['mean'] > 0.5
    assert abs(wrong['mean']) < 0.1
