"""tools/gex_pattern_test.py: a planted pattern has to score the way its words say."""
import os
import sys

import numpy as np

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import gex_pattern_test as G  # noqa: E402

K = np.arange(6900.0, 7105.0, 5)


def day(closes, gex):
    """A day whose bars are flat at each close, with one board all day: {strike: GEX}, 1 elsewhere."""
    c = np.array(closes, float)
    row = np.array([gex.get(k, 1.0) for k in K])
    n = len(c)
    d = dict(bars=np.column_stack([np.arange(n) * 60.0, c, c, c, c]), K=K, odte=np.tile(row, (n, 1)), jo=np.arange(n), jc=np.arange(n))
    return G.Day('2026-01-05', d, 'odte')


def path(*legs):
    """Price through (level, minutes) points, in straight lines."""
    out = [legs[0][0]]
    for (a, _), (b, m) in zip(legs, legs[1:]):
        out += list(np.linspace(a, b, m + 1)[1:])
    return out


def test_bounce_is_positive_when_price_turns_back_and_first_touches_count():
    D = day(path((7030, 0), (7000, 30), (7030, 30), (7000, 30), (6970, 30), (6970, 60)), {7000.0: 100.0})
    t = [r for r in G.touches(D) if r['k'] == 7000]
    assert [r['nth'] for r in t] == [1, 2]
    assert all(r['king'] and r['big'] and r['side'] == 1 for r in t)
    assert t[0]['b15'] > 0 > t[1]['b15']                  # turned back, then went through
    up = [r for r in G.touches(day(path((6970, 0), (7000, 30), (6970, 40)), {7000.0: -100.0})) if r['k'] == 7000]
    assert up[0]['side'] == -1 and up[0]['b15'] > 0       # from below, falling back is a bounce too


def test_opening_on_a_strike_uses_up_its_first_touch():
    t = [r for r in G.touches(day(path((7000, 0), (7020, 20), (7000, 20), (7020, 80)), {7000.0: 100.0})) if r['k'] == 7000]
    assert [r['nth'] for r in t] == [2]


def test_gatekeeper_is_a_big_strike_short_of_the_king():
    t = {r['k']: r for r in G.touches(day(path((7000, 0), (7050, 50), (7050, 70)), {7025.0: 60.0, 7050.0: 100.0}))}
    assert t[7025]['big'] and not t[7025]['king'] and t[7025]['beyond'] == 25
    assert t[7030]['beyond'] == 20 and not t[7030]['big']


def states(closes, gex):
    return {(r['kind'].split(':')[0], r['s']) for r in G.states(day(closes, gex))}


def test_each_pattern_points_the_way_its_words_say():
    flat = [7000.5] * 60
    assert ('trend', 1) in states(flat, {7040.0: 100.0}) and ('trend', -1) in states(flat, {6960.0: -100.0})
    assert not any(k == 'trend' for k, _ in states(flat, {7040.0: 100.0, 6970.0: 60.0}))     # something big the other way
    assert ('rug', -1) in states(flat, {7015.0: 100.0, 7010.0: -90.0})
    assert not any(k == 'rug' for k, _ in states(flat, {7015.0: 100.0, 7010.0: -90.0, 6980.0: 80.0}))   # a floor
    assert ('rug', 1) in states(flat, {6985.0: 100.0, 6990.0: -90.0})
    top = states([7038.0] * 60, {7000.0: 90.0, 7040.0: 100.0})
    assert ('whipsaw', -1) in top and ('whipsaw', 1) in states([7002.0] * 60, {7000.0: 90.0, 7040.0: 100.0})
    assert not any(k == 'whipsaw' for k, _ in states([7020.0] * 60, {7000.0: 90.0, 7040.0: 100.0}))     # the middle


def test_rolling_and_growing_read_the_board_as_it_changes():
    D = day([7000.5] * 90, {6980.0: 100.0, 7030.0: 50.0})
    n = {k: i for i, k in enumerate(D.K)}
    for b in (D.at_close, D.at_open):
        b[50:, n[6980]], b[50:, n[6990]] = 40.0, 100.0    # the floor's size moved up 10 pts
    assert ('rolling: floor up / ceiling down', 1) in {(r['kind'], r['s']) for r in G.states(D)}
    D = day([7000.5] * 90, {6980.0: 100.0, 7030.0: 30.0})
    D.at_close[50:, n[7030]] = 60.0
    assert ('growing: toward the strike', 1) in {(r['kind'], r['s']) for r in G.states(D)}


def test_air_pocket_needs_the_width_and_the_quiet():
    gex = {k: 50.0 for k in K} | {7000.0: 0.5, 7005.0: 0.5, 7010.0: 0.5, 7030.0: 0.5, 6950.0: 100.0}
    m, e = G.pockets(day(path((6990, 0), (7040, 50), (7040, 30)), gex), 0.05)
    assert e and e[0]['s'] == 1 and len(e) == 1           # one 10 pt run; a single quiet strike isn't one
    assert 8 <= sum(x[2] for x in m) <= 12


def test_the_board_after_the_bar_is_never_used_for_its_touch():
    D = day(path((7030, 0), (7000, 30), (7000, 40)), {7000.0: 100.0})
    D.at_close[:] = np.nan
    assert [r for r in G.touches(D) if r['k'] == 7000]
