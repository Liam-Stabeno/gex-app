"""src/big_picture.py and its routes: the daily candles (saved, late and today's) and the newest
saved list of areas. The page side is tests/big_picture.test.js.

Run from the project root:   python -m pytest tests/test_big_picture.py -q
"""
import json
import sys
import threading
from datetime import date, datetime, time as dtime
from pathlib import Path

import flask
import jinja2
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import big_picture as bp  # noqa: E402
import key_dates  # noqa: E402
import price_history as ph  # noqa: E402
import routes  # noqa: E402

WED, FRI, MON = date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30)


def ms(d, h=0, m=0):
    return int(datetime.combine(d, dtime(h, m), ph.ET).timestamp() * 1000)


def minute(t, c):
    return {"datetime": t, "open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 0}


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Wednesday in the daily file; Friday (13:00 close) only as minutes; Monday is today."""
    monkeypatch.setattr(ph, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(key_dates, "stock_close", lambda day, *a: "13:00" if day == "2026-11-27" else "16:00")
    bp._cache.clear()
    ph.save_candles("$SPX", [{"datetime": ms(WED), "open": 10, "high": 20, "low": 5, "close": 15, "volume": 0}], "1d")
    fri = [minute(ms(FRI, 9, 30) + i * 60_000, 100 + i * 0.1) for i in range(210)]
    ph.save_candles("$SPX", [minute(ms(FRI, 8, 0), 9000)] + fri + [minute(ms(FRI, 13, 0), 555), minute(ms(FRI, 15, 0), 777)])
    yield tmp_path
    bp._cache.clear()


def test_a_day_the_daily_file_misses_comes_from_its_minutes(data):
    assert bp.daily("$SPX", [], MON) == [["2026-11-25", 10, 20, 5, 15], ["2026-11-27", 100, pytest.approx(121.9), 99, 555]]


def test_today_is_the_live_candle_so_far_and_never_cached(data):
    early = [minute(ms(FRI, 12, 0), 50), minute(ms(MON, 8, 0), 9000)]
    assert bp.today_bar(early, MON) is None and len(bp.daily("$SPX", early, MON)) == 2
    live = early + [minute(ms(MON, 9, 30), 200), minute(ms(MON, 9, 31), 210)]
    assert bp.daily("$SPX", live, MON)[-1] == ["2026-11-30", 200, 211, 199, 210]
    assert bp.daily("$SPX", live + [minute(ms(MON, 9, 32), 220)], MON)[-1] == ["2026-11-30", 200, 221, 199, 220]
    assert len(bp.daily("$SPX", live, MON)) == 3


def quarter(day, h, m):
    return int(datetime.combine(day, dtime(h, m), ph.ET).timestamp())


def test_a_session_in_15_minute_candles(data):
    """Friday's half day from its minutes: 14 quarter hours, the last closing at the 13:00 print
    (555), nothing from before 9:30 or after the bell."""
    day, first, steps = bp.intraday("$SPX", [], MON)[-1]
    assert (day, first) == ("2026-11-27", quarter(FRI, 9, 30)) and [s[0] for s in steps] == list(range(14))
    assert steps[0] == [0, 100, pytest.approx(102.4), 99, pytest.approx(101.4)]
    assert steps[-1][4] == 555 and steps[-1][2] == 555 and max(s[2] for s in steps[:-1]) < 130


def test_a_day_uses_the_bars_that_cover_more_of_it(data):
    """Wednesday has no minutes, Friday's 5-min bars stop at 10:00: 5-min for one, 1-min for the
    other."""
    five = [minute(ms(d, 9, 30) + i * 300_000, base + i) for d, base, n in ((WED, 300, 78), (FRI, 9000, 6)) for i in range(n)]
    ph.save_candles("$SPX", five, "5m")
    wed, fri = bp.intraday("$SPX", [], MON)
    assert wed[0] == "2026-11-25" and len(wed[2]) == 26 and wed[2][0] == [0, 300, 303, 299, 302]
    assert len(fri[2]) == 14 and fri[2][0][1] == 100


def test_today_in_15_minute_candles_is_live(data):
    live = [minute(ms(MON, 9, 30) + i * 60_000, 200 + i) for i in range(17)]
    assert bp.today_steps(live[:0], MON) is None and len(bp.intraday("$SPX", [], MON)) == 1
    assert bp.intraday("$SPX", live, MON)[-1] == ["2026-11-30", quarter(MON, 9, 30), [[0, 200, 215, 199, 214], [1, 215, 217, 214, 216]]]
    assert len(bp.intraday("$SPX", live, MON)) == 2


def areas_file(d, day, symbol="SPX", n=1):
    areas = [{"low": 1, "high": 9, "group": "near", "days_60": 1, "days_year": 2, "prices": []}] * n
    (d / f"lineup_areas_{day}.json").write_text(json.dumps({"asof": day, "symbol": symbol, "areas": areas}), encoding="utf-8")


def test_the_newest_readable_list_is_used(tmp_path):
    assert bp.latest_areas("SPX", str(tmp_path)) is None
    areas_file(tmp_path, "2026-12-01")
    areas_file(tmp_path, "2026-12-29")
    areas_file(tmp_path, "2026-12-30", symbol="NDX")
    areas_file(tmp_path, "2026-12-31", n=0)
    (tmp_path / "lineup_areas_2027-01-04.json").write_text("{half", encoding="utf-8")
    (tmp_path / "lineup_areas_backup.json").write_text("{}", encoding="utf-8")
    assert bp.latest_areas("SPX", str(tmp_path))["asof"] == "2026-12-29"


def test_the_routes(data, monkeypatch):
    areas_file(data, "2026-11-27")
    now = datetime.now(ph.ET).date()
    monkeypatch.setattr(key_dates, "stock_close", lambda day, *a: "16:00")
    monkeypatch.setattr(routes, "_cache_lock", threading.Lock())
    live = [] if now.weekday() >= 5 else [minute(ms(now, 9, 30), 200)]
    monkeypatch.setattr(routes, "_candle_cache", {"$SPX": live})
    app = flask.Flask(__name__, template_folder=str(ROOT / "templates"))
    routes.register(app)
    web = app.test_client()
    full, last = web.get("/api/big_picture/SPX").get_json(), web.get("/api/big_picture/SPX?last=1").get_json()
    assert full["areas"]["asof"] == last["asof"] == "2026-11-27" and full["bars"][0][0] == "2026-11-25"
    assert last["bar"] == ([now.isoformat(), 200, 201, 199, 200] if live else None)
    steps = [now.isoformat(), quarter(now, 9, 30), [[0, 200, 201, 199, 200]]] if live else None
    assert last["steps"] == steps
    days = web.get("/api/big_picture/SPX?intraday=1").get_json()
    assert days[0][0] == "2026-11-27" and (not live or days[-1] == steps)
    assert web.get("/api/big_picture/QQQ").status_code == 404
    assert b"BIG PICTURE" in web.get("/big_picture").data


def test_the_page_renders_and_the_desktop_app_opens_it():
    html = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates"))).get_template("big_picture.html").render()
    assert "const PANEL = 'big'" in html
    src = (ROOT / "desktop" / "gexdash.py").read_text(encoding="utf-8")
    assert "'big': '/big_picture'" in src and "'big': 'Big picture'" in src
