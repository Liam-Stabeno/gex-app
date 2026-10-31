"""
tools/day_type_test.py: one reading a day, against the guess that needs no GEX.

Run from the project root:   python -m pytest tests/test_day_type.py -q
"""
import os
import sys

import pandas as pd

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(ROOT, 'src'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
import day_type_test as dt  # noqa: E402

T = 1_000_000


def bars(n, lo=0):
    return [(T + 60 * (lo + i), 100.0, 101.0 + i, 99.0 - i, 100.0) for i in range(n)]


def test_session_range_only_covers_its_stretch():
    assert dt.P.session_range(bars(60), T, 0, 10) == (101 + 9) - (99 - 9)


def test_session_range_refuses_a_stretch_mostly_missing():
    assert dt.P.session_range(bars(5), T, 0, 10) is None


def test_reading_at_uses_the_latest_snapshot_before_and_goes_stale():
    tl = [(100, {}, {}, -5.0), (200, {}, {}, 7.0)]
    tt = [100, 200]
    assert dt.reading_at(150, tl, tt) == -5.0
    assert dt.reading_at(200, tl, tt) == 7.0
    assert dt.reading_at(50, tl, tt) is None
    assert dt.reading_at(200 + dt.P.STALE_SEC + 1, tl, tt) is None


def test_score_counts_each_day_once_and_compares_with_the_guess():
    # GEX right on all four days, the day-so-far guess on two, yesterday on all four
    x = pd.DataFrame({'day': list('abcd'), 'at_price': [-1.0, -1.0, 1.0, 1.0], 'bigger': [True, True, False, False],
                      'guess': [True, False, False, True], 'yesterday': [True, True, False, False]})
    s = dt.score(x, 'at_price')
    assert s['fair'] == 100 and s['guess'] == 50 and s['yesterday'] == 100
    assert s['guess_edge'][0] == 50 and s['yesterday_edge'][0] == 0
