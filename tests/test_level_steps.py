"""The replay's gamma levels at every snapshot (gex_stats.gamma_level_steps): the same levels
the live chart showed, and nothing in them from later in the day.

Run from the project root:   python -m pytest tests/test_level_steps.py -q
"""
import json
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import gex_stats as gs  # noqa: E402

DAY = date(2026, 11, 10)
LEVELS = ("support", "resistance", "trapdoor", "squeeze")


def snapshots(n=40):
    """Made-up snapshots a minute apart: a wandering price that ends 120 pts higher."""
    rnd, out, gex = random.Random(5), [], {k: random.Random(k).uniform(-4e8, 6e8) for k in range(6900, 8000, 5)}
    for i in range(n):
        spot = 7400 + 3 * i + rnd.uniform(-6, 6)
        gex = {k: g * rnd.uniform(0.85, 1.2) for k, g in gex.items()}
        out.append((datetime(2026, 11, 10, 9, 31, 5, tzinfo=gs.ET) + timedelta(minutes=i), round(spot, 2),
                    {k: [g, g / 3, g / 2] for k, g in gex.items() if abs(k - spot) <= 400}))
    return out


def as_heatmap(rows, band=250.0):
    """What load_heatmap returns for these snapshots alone."""
    spots = [sp for _, sp, _ in rows]
    ks = sorted({k for _, _, g in rows for k in g if min(spots) - band <= k <= max(spots) + band})
    col = lambda j: [[round(g[k][j]) if k in g else 0 for k in ks] for _, _, g in rows]
    return {"times": [int(t.timestamp()) for t, _, _ in rows], "spots": spots, "strikes": ks,
            "all": col(0), "odte": col(1), "week": col(2), "full": []}


def steps(monkeypatch, rows, mode="all"):
    monkeypatch.setattr(gs, "load_heatmap", lambda *a, **k: as_heatmap(rows))
    return gs.gamma_level_steps(mode, day=DAY)


def test_every_step_is_what_the_day_up_to_it_gives(monkeypatch):
    rows = snapshots()
    for mode in ("all", "odte", "week"):
        whole = steps(monkeypatch, rows, mode)
        assert len(whole) == len(rows)
        for n in (1, 2, 7, 23, 39):
            assert steps(monkeypatch, rows[:n], mode) == whole[:n], (mode, n)


def test_the_last_step_is_what_the_live_chart_shows(monkeypatch):
    rows = snapshots()
    for mode in ("all", "odte"):
        for n in (3, 18, 40):
            last = steps(monkeypatch, rows[:n], mode)[-1]
            gs._gl_history.clear()
            now = gs.current_gamma_levels(None, mode, day=DAY)
            for k in LEVELS + ("walls", "air_pockets", "brakes", "spot"):
                assert last[k] == now[k], (mode, n, k)


def test_a_day_or_view_without_snapshots_is_empty(monkeypatch):
    rows = snapshots(5)
    assert steps(monkeypatch, rows, "full") == [] and steps(monkeypatch, rows, "x:2026-11-20") == []
    monkeypatch.setattr(gs, "load_heatmap", lambda *a, **k: {"times": [], "spots": [], "strikes": [], "all": []})
    assert gs.gamma_level_steps("all", day=DAY) == []


def test_the_level_history_carries_the_recorded_total(monkeypatch, tmp_path):
    # the replay's gamma regime: net GEX as recorded, either sign; None where the row has none
    import background
    (tmp_path / "gex_snapshots_SPX_2026-11-10.csv").write_text(
        "timestamp,spot,total_gex,flip_level,put_wall,call_wall,pin,true_pin\n"
        "2026-11-10 09:31:05,7400.5,-250000000.5,7390,7300,7500,7450,7425\n"
        "2026-11-10 09:32:05,7401.5,,7390,7300,7500,7450,\n", encoding="utf-8")
    monkeypatch.setattr(background, "_DATA_DIR", str(tmp_path))
    rows = background.load_level_history("SPX", DAY)
    assert [r["total_gex"] for r in rows] == [-250000000.5, None]
    assert rows[0]["pin_enhanced"] == 7425 and rows[1]["pin_enhanced"] is None


def test_full_says_when_its_first_reading_came(monkeypatch, tmp_path):
    snap = {"ts": "2026-10-28T09:31:05-04:00", "spot": 7700.0, "exp": ["2026-10-28"], "rows": [[7700.0, 0, 9, 9, 5.0]]}
    (tmp_path / "gex_grid_SPX_2026-10-28.jsonl").write_text(json.dumps(snap) + "\n", encoding="utf-8")
    load = lambda: gs.load_heatmap("SPX", day=date(2026, 10, 28), data_dir=tmp_path)
    assert load()["full_from"] is None and load()["times"]
    monkeypatch.setattr(gs, "_full_snapshots", lambda *a: [(1793194300, {7700.0: 9.0}), (1793195200, {7700.0: 8.0})])
    assert load()["full_from"] == 1793194300
