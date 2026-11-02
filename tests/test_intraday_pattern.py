import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import intraday_pattern_test as T

LEVEL = 7000.0


def session(seed=0, days=30, bars=390):
    """Random walk sessions in the shape idea_stats.sessions gives."""
    rng = np.random.default_rng(seed)
    raw = 7000 + np.cumsum(rng.normal(0, 1.2, (days, bars)), axis=1)
    o = raw + rng.normal(0, 0.3, raw.shape)
    h, l = np.maximum(o, raw) + rng.uniform(0, 1, raw.shape), np.minimum(o, raw) - rng.uniform(0, 1, raw.shape)
    v = rng.uniform(500, 1500, raw.shape)
    v[:, 200] *= 12
    scale = lambda a: LEVEL * np.log(a)
    return SimpleNamespace(days=[f'2026-{m:02d}-{d:02d}' for m in (1, 2) for d in range(1, 16)][:days], o=scale(o), h=scale(h), l=scale(l),
                           c=scale(raw), raw=raw, v=v, level=LEVEL, grain=1)


def with_later_bars_changed(p, cut):
    """The same sessions, with the last day's bars from `cut` on replaced."""
    q = SimpleNamespace(**{k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in vars(p).items()})
    rng = np.random.default_rng(99)
    k = p.raw.shape[1] - cut
    q.raw[-1, cut:] += np.cumsum(rng.normal(3, 5, k))
    q.c[-1, cut:] = LEVEL * np.log(q.raw[-1, cut:])
    q.o[-1, cut:] = q.c[-1, cut:] + 1
    q.h[-1, cut:] = q.c[-1, cut:] + 40
    q.l[-1, cut:] = q.c[-1, cut:] - 40
    q.v[-1, cut:] *= 30
    return q


@pytest.mark.parametrize('cut', [45, 130, 201, 300])
def test_no_signal_sees_the_future(cut):
    """Nothing before a bar moves when that bar and the later ones change."""
    p = session(1)
    hi, lo = np.full(len(p.days), LEVEL * np.log(7010)), np.full(len(p.days), LEVEL * np.log(6990))
    a, b = T.signals(p, hi, lo), T.signals(with_later_bars_changed(p, cut), hi, lo)
    for group, sigs in a.items():
        for name, (s, _) in sigs.items():
            np.testing.assert_array_equal(s[:, :cut], b[group][name][0][:, :cut], err_msg=f'{group}: {name}')


def test_vwap_and_stretch_ignore_later_bars():
    p, q = session(2), None
    q = with_later_bars_changed(p, 150)
    np.testing.assert_array_equal(T.vwap(p)[:, :150], T.vwap(q)[:, :150])
    np.testing.assert_array_equal(T.touches(p.raw, 100, 0)[:, :150], T.touches(q.raw, 100, 0)[:, :150])


def test_shuffle_keeps_the_days_bars_and_moves_their_order():
    p = session(5)
    q = T.shuffled(p)
    np.testing.assert_allclose(np.sort(p.v, axis=1), np.sort(q.v, axis=1))
    np.testing.assert_allclose(np.sort(np.abs(np.diff(p.c, axis=1)), axis=1), np.sort(np.abs(np.diff(q.c, axis=1)), axis=1))
    assert np.abs(p.c - q.c).max() > 1
    assert (q.h >= q.l).all()


def test_shuffle_leaves_no_drift_to_find():
    """The coin takes out the day's net move: a day that only rose is level on average."""
    p = session(6)
    p.c = np.cumsum(np.full(p.c.shape, 1.0), axis=1)
    p.o, p.h, p.l = p.c.copy(), p.c.copy(), p.c.copy()
    q = T.shuffled(p)
    assert abs(np.mean(q.c[:, -1] - q.c[:, 0])) < 30


def test_hm_is_the_bar_that_closes_then():
    assert T.hm(930) == -1 and T.hm(1000) == 29 and T.hm(1600) == 389


def test_ahead_starts_from_the_close_and_takes_out_the_clock():
    c = np.array([[0.0, 1.0, 3.0], [0.0, 3.0, 3.0]])
    r = T.ahead(c, 1)
    np.testing.assert_allclose(r[:, 0], [-1.0, 1.0])
    assert np.isnan(r[:, 2]).all()


def test_first_call_only_and_cooldown():
    s = np.zeros((1, 40))
    s[0, [5, 6, 19, 21, 30, 39]] = 1.0
    assert list(np.nonzero(T.cool(s, 15))[1]) == [5, 21, 39]
    m = np.zeros((2, 5), bool)
    m[0, [2, 4]] = True
    out = T.first(m, -1.0)
    assert out[0, 2] == -1.0 and out[0, 4] == 0.0 and not out[1].any()


def test_orb_takes_whichever_side_breaks_first():
    p = session(3, days=1)
    p.h[0, :15], p.l[0, :15] = 10.0, -10.0
    p.c[:] = 0.0
    p.c[0, 20], p.c[0, 40] = -11.0, 11.0
    s = T.orb(p, 15)
    assert s[0, 20] == -1.0 and s[0, 40] == 0.0


def test_failed_break_fades_from_the_close_back_inside():
    p = session(4, days=1)
    p.o[:], p.c[:], p.h[:], p.l[:] = 0.0, 0.0, 0.0, 0.0
    level = np.array([5.0])
    p.h[0, 50] = 6.0
    p.c[0, 50:53] = 5.5
    p.c[0, 53:] = 4.0
    s = T.failed(p, level, 1.0)
    assert s[0, 53] == -1.0 and s.sum() == -1.0


def test_touch_says_which_way_it_came_from():
    raw = np.full((1, 40), 7030.0)
    raw[0, 20:] = 7000.4
    s = T.touches(raw, 100, 0)
    assert s[0, 20] == 1.0
    raw[0, :20] = 6970.0
    assert T.touches(raw, 100, 0)[0, 20] == -1.0
