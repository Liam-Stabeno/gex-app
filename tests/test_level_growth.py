"""
tools/level_growth_test.py: what counts as a level appearing or growing, and the fair
comparison of what price did next.

Run from the project root:   python -m pytest tests/test_level_growth.py -q
"""
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import level_growth_test as lg  # noqa: E402


def test_a_strike_that_wasnt_a_level_appears():
    assert lg.classify(30, 5, 100, 100) == 'appear'
    assert lg.classify(-30, -5, 100, 100) == 'appear'


def test_a_level_that_flips_sign_is_a_new_level():
    assert lg.classify(30, -30, 100, 100) == 'appear'


def test_a_level_grows_only_by_the_full_factor():
    assert lg.classify(60, 30, 100, 100) == 'grow'
    assert lg.classify(40, 30, 100, 100) is None


def test_too_small_to_be_a_level_is_nothing():
    assert lg.classify(10, 1, 100, 100) is None
    assert lg.classify(10, 1, 0, 100) is None


def heat(times, spots, cols, strikes=(7010.0,)):
    return {'times': times, 'spots': spots, 'strikes': list(strikes), 'all': cols}


T = 1_000_000


def test_moments_need_the_look_back_and_stop_at_the_cutoff():
    t0 = T + 60 * lg.FROM_MIN
    h = heat([T, t0, t0 + 60, T + 60 * 344, T + 60 * 359, T + 60 * 360], [7000.0] * 6, [[0.0]] * 6)
    got = list(lg.moments(h, T))
    assert [x[2] for x in got] == [1, 2, 4], "9:45 on, nothing from 15:30, and 13:50 has no snapshot 15 min before"
    assert got[0][3] == 0, "the snapshot 15 min before"


def test_moments_skip_a_gap_in_the_recording():
    t0 = T + 60 * 120
    assert not list(lg.moments(heat([T, t0], [7000.0] * 2, [[0.0]] * 2), T))


def test_page_events_cool_down_and_say_if_price_came_to_the_strike():
    t = T + 60 * 20
    times = [T + 60 * 5, t, t + 60]
    h = heat(times, [7000.0, 7000.0, 7000.0], [[1.0, 100.0], [50.0, 100.0], [90.0, 100.0]], strikes=(7010.0, 6990.0))
    ev, moved, total = lg.page_events(h, T)
    assert [(e['strike'], e['kind']) for e in ev if e['kind'] != 'still'] == [(7010.0, 'appear +')]
    assert [e['kind'] for e in ev if e['strike'] == 7010.0] == ['appear +', 'still'], "price stood still: not chasing it"
    assert (moved, total) == (0, 1)


def test_a_strike_price_is_moving_to_isnt_still():
    t = T + 60 * 20
    h = heat([T + 60 * 5, t], [6990.0, 7000.0], [[1.0, 100.0], [50.0, 100.0]], strikes=(7010.0, 6990.0))
    ev, moved, total = lg.page_events(h, T)
    assert (moved, total) == (1, 1) and not [e for e in ev if e['kind'] == 'still']


def bar(h, l):
    return (0, 0, h, l, 0)


def test_first_hit_finds_which_side_came_first():
    assert lg.first_hit([bar(7001, 6999), bar(7011, 7000)], 7010, 6990, True) == 1
    assert lg.first_hit([bar(7001, 6989), bar(7011, 7000)], 7010, 6990, True) == 0
    assert lg.first_hit([bar(7001, 6989)], 6990, 7010, False) == 1


def test_first_hit_calls_neither_and_both_in_one_bar_undecided():
    assert lg.first_hit([bar(7001, 6999)], 7010, 6990, True) is None
    assert lg.first_hit([bar(7011, 6989)], 7010, 6990, True) is None


def days_of(n, above, value):
    return [{'day': f'd{i}', 'above': above, 'x': value + (0.1 if value > 0 else -0.1) * (i % 2)} for i in range(n)]


def test_side_edge_cancels_a_market_drifting_one_way():
    # every event 'toward' +5 above price and -5 below: the market went up, the levels did nothing
    df = pd.DataFrame(days_of(6, True, 5.0) + days_of(6, False, -5.0))
    assert abs(lg.side_edge(df, 'x')[0]) < 1e-9


def test_side_edge_finds_a_move_toward_both_sides():
    df = pd.DataFrame(days_of(6, True, 5.0) + days_of(6, False, 5.0))
    mean, bar_, first, later = lg.side_edge(df, 'x')
    assert mean > 4 and bar_ < 1 and first > 0 and later > 0


def test_side_edge_needs_both_sides():
    assert np.isnan(lg.side_edge(pd.DataFrame(days_of(6, True, 5.0)), 'x')[0])
