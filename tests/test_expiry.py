"""
0DTE and expired are decided by the expiration date in the contract's own symbol.
Run from the project root:   python -m pytest tests/test_expiry.py -q
"""
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import bs              # noqa: E402
import expiry          # noqa: E402
import gex             # noqa: E402
import key_dates as kd  # noqa: E402

at = lambda *ymdhm: datetime(*ymdhm, tzinfo=expiry.ET)  # noqa: E731


@pytest.fixture(autouse=True)
def calendar(monkeypatch):
    """12/24 closes early whatever the calendar file says."""
    monkeypatch.setattr(kd, "stock_close", lambda day, path=None: "13:00" if day == "2026-12-24" else "16:00")


def opt(symbol, oi=100, gamma=0.01):
    return [{"symbol": symbol, "openInterest": oi, "gamma": gamma, "delta": 0.5}]


def test_the_date_comes_from_either_symbol_format():
    assert expiry.of_symbol("SPXW  261229C07420000") == ("SPXW", "2026-12-29")
    assert expiry.of_symbol(".SPXW261229P7422.5") == ("SPXW", "2026-12-29")
    assert expiry.of_symbol("SPX   270115C07000000") == ("SPX", "2027-01-15")
    assert expiry.of_symbol("$SPX") is None and expiry.of_symbol(None) is None


def test_contracts_expire_at_that_days_close():
    assert expiry.expires_at("2026-12-23") == at(2026, 12, 23, 16, 0)
    assert expiry.expires_at("2026-12-24") == at(2026, 12, 24, 13, 0), "early close"
    assert expiry.expires_at("2027-01-15", "SPX") == at(2027, 1, 15, 9, 30), "the monthly settles at the open"
    assert not expiry.is_expired("2026-12-24", at(2026, 12, 24, 12, 59)) and expiry.is_expired("2026-12-24", at(2026, 12, 24, 13, 0))


def test_time_left_on_an_early_close_day():
    assert bs.t_to_close("2026-12-24", at(2026, 12, 24, 11, 0)) == pytest.approx(2 / (365 * 24))
    assert bs.t_to_close("2026-12-24", at(2026, 12, 24, 13, 0)) == 0.0


def test_0dte_is_the_symbols_date_not_schwabs_day_count():
    """Schwab's count says 1 and 2 days left; in New York it is already 12/29."""
    chain = {"underlyingPrice": 7420.0,
             "callExpDateMap": {"2026-12-29:1": {"7420.0": opt("SPXW  261229C07420000")},
                                "2026-12-30:2": {"7420.0": opt("SPXW  261230C07420000")}},
             "putExpDateMap": {"2026-12-29:1": {"7420.0": opt("SPXW  261229P07420000", oi=300)}}}
    filed = expiry.by_expiration(chain, at(2026, 12, 29, 0, 1))
    assert list(filed["callExpDateMap"]) == ["2026-12-29:0", "2026-12-30:1"] and list(filed["putExpDateMap"]) == ["2026-12-29:0"]
    assert list(chain["callExpDateMap"]) == ["2026-12-29:1", "2026-12-30:2"], "input kept"
    assert list(expiry.by_expiration(chain, at(2026, 12, 28, 23, 59))["callExpDateMap"]) == ["2026-12-29:1", "2026-12-30:2"]
    _, odte, later, _, _ = gex.parse_gex(filed)
    assert odte["net_gex"].sum() == pytest.approx(0.01 * (100 - 300) * 100 * 7420)
    assert later["net_gex"].sum() == pytest.approx(0.01 * 100 * 100 * 7420)
    watch = gex.get_watch_contracts(filed, None)
    assert {c["symbol"][6:12]: c["is_0dte"] for c in watch} == {"261229": True, "261230": False}


def test_a_contract_filed_under_the_wrong_date_is_moved_to_its_own():
    chain = {"callExpDateMap": {"2026-12-29:0": {"7420.0": opt("SPXW  261229C07420000") + opt("SPXW  261230C07420000")}}}
    filed = expiry.by_expiration(chain, at(2026, 12, 29, 10, 0))["callExpDateMap"]
    assert {k: [o["symbol"] for o in v["7420.0"]] for k, v in filed.items()} == {
        "2026-12-29:0": ["SPXW  261229C07420000"], "2026-12-30:1": ["SPXW  261230C07420000"]}


def test_expired_contracts_go_at_the_early_close():
    """12/24: the expired 0DTE stayed in the GEX (+660M to 695M) until the app closed at 15:24."""
    chain = {"underlyingPrice": 7431.0,
             "callExpDateMap": {"2026-12-24:0": {"7430.0": opt("SPXW  261224C07430000")},
                                "2026-12-28:4": {"7430.0": opt("SPXW  261228C07430000")}},
             "putExpDateMap": {"2026-12-24:0": {"7430.0": opt("SPXW  261224P07430000")}}}
    assert gex.drop_expired(chain, at(2026, 12, 24, 12, 59)) is chain
    after = gex.drop_expired(chain, at(2026, 12, 24, 13, 0))
    assert list(after["callExpDateMap"]) == ["2026-12-28:4"] and after["putExpDateMap"] == {}
    assert gex.parse_gex(after)[1].empty, "no 0DTE left"


def test_only_the_am_settled_monthly_goes_at_the_open():
    chain = {"callExpDateMap": {"2027-01-15:0": {"7000.0": opt("SPX   270115C07000000") + opt("SPXW  270115C07000000")}}}
    left = gex.drop_expired(chain, at(2027, 1, 15, 9, 30))["callExpDateMap"]["2027-01-15:0"]["7000.0"]
    assert [o["symbol"] for o in left] == ["SPXW  270115C07000000"]


def test_the_chain_request_uses_new_yorks_date(monkeypatch):
    seen = {}
    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(2026, 12, 29, 1, 0).astimezone(tz)          # 22:00 on 12/28 on this PC
    class Answer:
        status_code, ok = 200, True
        json = staticmethod(lambda: {"callExpDateMap": {}, "putExpDateMap": {}})
    monkeypatch.setattr(gex, "datetime", Now)
    monkeypatch.setattr(gex.requests, "get", lambda url, params=None, **k: seen.update(params) or Answer())
    fetch = getattr(gex, "_rp_orig_fetch", gex.fetch_option_chain)
    fetch("$SPX", "t")
    assert (seen["fromDate"], seen["toDate"]) == ("2026-12-29", "2027-01-28")


def test_a_saved_session_loses_its_0dte_once_it_expired():
    """What the page falls back on overnight, when Schwab lists open interest as 0."""
    import background as bg
    last = {"odte_date": "2026-12-24", "has_0dte": True, "total_gex": 1161.0, "levels_0dte": {"pin": 7430.0},
            "zero": {"strikes": [7430.0, 7435.0], "net_gex": [500.0, 197.0]}, "multi": {"net_gex": [464.0]}}
    assert bg._without_expired(last, at(2026, 12, 24, 12, 59)) is last
    after = bg._without_expired(last, at(2026, 12, 24, 13, 0))
    assert (after["total_gex"], after["has_0dte"], after["zero"]["net_gex"]) == (464.0, False, [])
    assert after["levels_0dte"] == {"pin": None} and after["multi"] == last["multi"]
    assert last["has_0dte"], "input kept"
