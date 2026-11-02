import os
import re
import sys
from datetime import datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))

import idea_stats as I
import research


def calls(rows):
    return pd.DataFrame(rows, columns=['day', 's', 'r'])


def test_t_bar_matches_the_tables():
    for df, want in ((5, 2.571), (13, 2.160), (30, 2.042), (500, 1.965)):
        assert abs(I.t_bar(df) - want) < 0.01


def test_p_value_at_the_bar_is_five_percent():
    for df in (13, 30, 500):
        assert abs(I.p_value(I.t_bar(df), df) - 0.05) < 0.003


def test_survivors_benjamini_hochberg():
    assert I.survivors([0.001, 0.02, 0.9, 0.04]) == [True, True, False, True]
    assert I.survivors([0.5, 0.6]) == [False, False]


def test_finished_counts_today_only_once_settled():
    assert I.finished(datetime(2026, 11, 2, 13, 0, tzinfo=I.ET)) == '2026-11-01'
    assert I.finished(datetime(2026, 11, 2, 16, 15, tzinfo=I.ET)) == '2026-11-02'


def test_one_day_is_one_observation():
    """Repeating a day's calls can't change the score: only the number of days counts."""
    days = [f'2026-01-{d:02d}' for d in range(1, 21)]
    rs = np.random.default_rng(1).normal(0.2, 1.0, 20)
    once = calls([(d, 1, r) for d, r in zip(days, rs)])
    many = pd.concat([once] * 50, ignore_index=True)
    a, b = I.Board().direction('once', once), I.Board().direction('many', many)
    assert a['days'] == b['days'] == 20
    assert abs(a['mean'] - b['mean']) < 1e-9 and abs(a['bar'] - b['bar']) < 1e-9


def test_drift_is_taken_out():
    """A signal that always buys a market that always rises by the same amount earns nothing."""
    days = [f'2026-01-{d:02d}' for d in range(1, 21)]
    x = calls([(d, 1, 1.0 + 0.01 * i) for i, d in enumerate(days)])
    r = I.Board().direction('buy', x, base=x['r'].mean())
    assert abs(r['mean']) < 1e-9 and not r['pass']


def test_a_real_edge_passes_and_a_flipped_one_shows_minus():
    days = [f'2026-01-{d:02d}' for d in range(1, 29)]
    rs = np.random.default_rng(2).normal(1.0, 1.0, 28)
    b = I.Board()
    assert b.direction('with', calls([(d, 1, r) for d, r in zip(days, rs)]))['pass']
    r = b.direction('against', calls([(d, -1, r) for d, r in zip(days, rs)]))
    assert r['pass'] and r['mean'] < 0


def test_halves_must_agree():
    days = [f'2026-01-{d:02d}' for d in range(1, 21)]
    d = pd.Series([3.0] * 19 + [-40.0], index=days)
    d.iloc[:10] = -1.0
    d.iloc[10:] = 5.0
    r = I.Board().days('split', d, 20)
    assert r['first'] * r['later'] < 0 and not r['pass']


def test_too_few_days_is_no_test():
    assert I.Board().direction('few', calls([('2026-01-01', 1, 1.0)] * 9)) is None
    assert I.Board(min_days=1).rows == []


def test_a_day_with_more_calls_counts_for_more():
    """Each call counts once: the mean is the mean over calls, not over days."""
    x = calls([('a', 1, 10.0)] + [('b', 1, 0.0)] * 3 + [(f'c{i}', 1, 0.0) for i in range(12)])
    assert abs(I.Board().direction('w', x)['mean'] - 10.0 / 16) < 1e-9
    assert abs(I.weighted(x['s'] * x['r'], x['day']).mean() - 10.0 / 16) < 1e-9


def test_calls_that_depend_on_the_path_score_zero_on_a_random_walk():
    """Averaging each day's new highs first scores them about -11 pts on a random walk."""
    rng = np.random.default_rng(5)
    c = np.cumsum(rng.normal(0, 2.0, (800, 390)), axis=1)
    i, j = [], []
    for d in range(len(c)):
        best = -1e9
        for m in range(90):
            best = max(best, c[d, m])
        for m in range(90, 389, 15):
            if c[d, m] > best:
                i.append(d)
                j.append(m)
            best = max(best, c[d, m:m + 15].max())
    x = pd.DataFrame({'day': i, 's': 1.0, 'r': c[i, 389] - c[i, j]})
    r = I.Board().direction('new high', x)
    assert abs(r['mean']) < r['bar']
    biased = (x['s'] * x['r']).groupby(x['day']).mean().mean()
    assert biased < -3 and biased < r['mean']


def test_comparing_two_sets_of_calls_keeps_their_means():
    a = pd.Series([1.0, 3.0]), pd.Series(['x', 'y'])
    w = I.weighted(*a, days=['x', 'y', 'z', 'w'])
    assert abs(w.mean() - 2.0) < 1e-9 and w['z'] == 0.0


def test_placebo_passes_about_as_often_as_chance():
    b = I.Board()
    rng = np.random.default_rng(3)
    days = [f'd{i:03d}' for i in range(60)]
    for k in range(300):
        s = pd.Series(rng.normal(0, 1, 60), index=days)
        b.days(f't{k}', s, 60)
    assert b.placebo <= 30
    assert sum(r['pass'] for r in b.rows) <= 30


def test_result_line_reads_in_the_weekly_report(capsys):
    b = I.Board()
    days = [f'd{i:03d}' for i in range(30)]
    b.days('good', pd.Series(np.random.default_rng(4).normal(-1, 1, 30), index=days), 30)
    b.finish()
    m = research.RESULT.search(capsys.readouterr().out)
    assert m and m.group(1) == '1' and 'good (against)' in m.group(3)
