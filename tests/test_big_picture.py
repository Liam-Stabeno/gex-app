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


def areas_file(d, day, symbol="SPX", n=1):
    areas = [{"low": 1, "high": 9, "group": "kept", "days_60": 1, "days_year": 2, "prices": []}] * n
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
    assert web.get("/api/big_picture/QQQ").status_code == 404
    assert b"BIG PICTURE" in web.get("/big_picture").data


def test_the_page_renders_and_the_desktop_app_opens_it():
    html = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / "templates"))).get_template("big_picture.html").render()
    assert "const PANEL = 'big'" in html
    src = (ROOT / "desktop" / "gexdash.py").read_text(encoding="utf-8")
    assert "'big': '/big_picture'" in src and "'big': 'Big picture'" in src
