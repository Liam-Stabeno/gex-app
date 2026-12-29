"""
The heatmap's streamed 0DTE column (server side): background.live_gex_once turns the
streamed option quotes into today's 0DTE GEX per strike and pushes it over SSE; it pauses
when the option stream goes quiet, so the page falls back to the chain refresh and the
heatmap poll. The page side is tests/live_heat.test.js.

Run from the project root:   python -m pytest tests/test_live_heat.py -q
"""
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import background as bg  # noqa: E402
import bs  # noqa: E402

DAY = "2026-12-08"
T = 2.0 / (365 * 24)                    # two hours to the close
SPOT, K = 6800.0, 6800.0
CALL, PUT = "SPXW  261208C06800000", "SPXW  261208P06800000"
CALL_OI, PUT_OI = 1000, 3000             # from the chain, fixed for the session


@pytest.fixture
def live(monkeypatch):
    """The live loop's state with one streamed 0DTE strike, and the SSE pushes it makes."""
    pushes = []
    monkeypatch.setattr(bg.sse, "push", pushes.append)
    monkeypatch.setattr(bg.bs, "t_to_close", lambda expiry, now=None: T if expiry == DAY else 0.0)
    monkeypatch.setattr(bg.tos_rtd, "is_enabled", lambda: False)
    monkeypatch.setattr(bg, "_record_charm", lambda *a, **k: None)      # never writes data/
    monkeypatch.setattr(bg, "_cache", {"$SPX": {"spot": SPOT, "odte_date": DAY,
                                                "multi": {"strikes": [K], "net_gex": [5e7]}}})
    monkeypatch.setattr(bg, "_candle_cache", {})
    monkeypatch.setattr(bg, "_cache_lock", threading.Lock())
    monkeypatch.setattr(bg, "_contract_meta", {
        CALL: {"strike": K, "side": "call", "expiry_date": DAY, "is_0dte": True, "gamma": 0.0},
        PUT:  {"strike": K, "side": "put",  "expiry_date": DAY, "is_0dte": True, "gamma": 0.0}})
    monkeypatch.setattr(bg, "_oi_cache", {CALL: CALL_OI, PUT: PUT_OI})
    monkeypatch.setattr(bg, "_quote_cache", {CALL: (14.9, 15.1), PUT: (14.4, 14.6)})
    for name in ("_live_iv", "_live_0dte", "_last_true_pin", "_true_pin_pending",
                 "_last_charm_flow", "_charm_map", "_level_state"):
        monkeypatch.setattr(bg, name, {})
    monkeypatch.setattr(bg, "_live_log", {"at": 0.0, "source": "schwab"})
    monkeypatch.setattr(bg, "_last_option_quote", time.time())
    return pushes


def expected_gex(call_mid: float) -> float:
    """The strike's 0DTE GEX from the call's streamed mid (the OTM side at K >= spot):
    vol solved from the mid, BS gamma at the streamed spot, OI from the chain."""
    sigma = bs.iv(call_mid, SPOT, K, T, bg._RISK_FREE, "c")
    return bs._bs_gamma(SPOT, K, T, bg._RISK_FREE, sigma) * (CALL_OI - PUT_OI) * 100 * SPOT


def zero_at(push: dict, k: float) -> float:
    z = push["zero"]
    return z["net_gex"][z["strikes"].index(k)]


def test_option_stream_fresh(monkeypatch):
    monkeypatch.setattr(bg, "_last_option_quote", 1000.0)
    assert bg.option_stream_fresh(1000.0 + bg.OPTION_STREAM_QUIET_SEC)
    assert not bg.option_stream_fresh(1000.0 + bg.OPTION_STREAM_QUIET_SEC + 1)


def test_streamed_quotes_make_the_0dte_column(live):
    assert bg.live_gex_once() is True
    push = live[-1]
    assert push["type"] == "gex" and push["live"] is True
    assert zero_at(push, K) == pytest.approx(expected_gex(15.0), rel=1e-9)
    assert bg.live_0dte("SPX") == {K: pytest.approx(expected_gex(15.0), rel=1e-9)}, "what the levels and the recorder read"
    assert push["multi"] == {"strikes": [K], "net_gex": [5e7]}, "later expirations stay the chain's"


def test_a_quote_change_moves_the_column_on_the_next_pass(live):
    bg.live_gex_once()
    before = zero_at(live[-1], K)
    bg._quote_cache[CALL] = (19.9, 20.1)          # the call reprices: higher vol, less gamma at the money
    bg.live_gex_once()
    after = zero_at(live[-1], K)
    assert after == pytest.approx(expected_gex(20.0), rel=1e-9)
    assert abs(after) < abs(before)


def test_quiet_option_stream_pauses_the_live_column(live, monkeypatch, capsys):
    monkeypatch.setattr(bg, "_last_option_quote", time.time() - bg.OPTION_STREAM_QUIET_SEC - 5)
    assert bg.live_gex_once() is False, "frozen quotes are never pushed as live"
    assert live == [] and bg.live_0dte("SPX") is None, "the recorder and levels fall back to the chain"
    assert "live 0DTE paused" in capsys.readouterr().out

    # a quote arrives: on_options_quote marks the stream fresh and the next pass is live again
    for mod, fn in ((bg.market_recorder, "option_quote"), (bg.delta_flow, "record_tick"),
                    (bg.rolling_profile, "record_stream_volume")):
        monkeypatch.setattr(mod, fn, lambda *a, **k: None)              # never writes data/
    bg.on_options_quote({"symbol": CALL, "bid": 15.9, "ask": 16.1, "last": None, "volume": None})
    assert bg.option_stream_fresh()
    assert bg.live_gex_once() is True
    assert zero_at(live[-1], K) == pytest.approx(expected_gex(16.0), rel=1e-9)
    assert "live 0DTE resumed" in capsys.readouterr().out


TOS_CALL, TOS_PUT = ".SPXW261208C6800", ".SPXW261208P6800"


@pytest.fixture
def tos(live, monkeypatch):
    """thinkorswim connected and quoting (the call at a 20 mid, Schwab's cache says 15)."""
    t = bg.tos_rtd
    monkeypatch.setattr(t, "is_enabled", lambda: True)
    monkeypatch.setattr(t, "_connected", True)
    monkeypatch.setattr(t, "_last_change", time.time())
    monkeypatch.setattr(t, "_spx", (0.0, 0.0))
    monkeypatch.setattr(t, "_quotes", {TOS_CALL: {"bid": 19.9, "ask": 20.1}, TOS_PUT: {"bid": 19.4, "ask": 19.6}})
    bg._contract_meta[CALL]["tos_symbol"], bg._contract_meta[PUT]["tos_symbol"] = TOS_CALL, TOS_PUT
    return t


def test_schwab_first_thinkorswim_when_its_stream_goes_quiet(live, tos, monkeypatch, capsys):
    assert bg.live_quote_source() == "schwab" and bg.live_gex_once() is True
    assert zero_at(live[-1], K) == pytest.approx(expected_gex(15.0), rel=1e-9), "Schwab's quotes: the faster stream"
    monkeypatch.setattr(bg, "_last_option_quote", 0.0)
    assert bg.live_quote_source() == "tos" and bg.live_gex_once() is True
    assert zero_at(live[-1], K) == pytest.approx(expected_gex(20.0), rel=1e-9)
    assert "on thinkorswim's quotes" in capsys.readouterr().out


def test_a_silent_thinkorswim_link_does_not_hold_off_the_pause(live, tos, monkeypatch, capsys):
    """12/23: connected but frozen since 09:26. With Schwab's stream quiet too, the old quotes
    were still pushed as live."""
    monkeypatch.setattr(bg, "_last_option_quote", 0.0)
    monkeypatch.setattr(tos, "_last_change", time.time() - tos.QUIET_SEC - 5)
    assert tos._connected and bg.live_quote_source() is None
    assert bg.live_gex_once() is False and live == []
    assert "live 0DTE paused" in capsys.readouterr().out
    monkeypatch.setattr(tos, "_last_change", time.time())
    monkeypatch.setattr(tos, "is_enabled", lambda: False)
    assert bg.live_quote_source() is None, "switched off: not used"


def test_on_thinkorswim_a_contract_it_lacks_uses_the_chain_not_schwabs_old_quote(live, tos, monkeypatch):
    monkeypatch.setattr(bg, "_last_option_quote", 0.0)
    tos._quotes.clear()
    for sym in (CALL, PUT):
        bg._contract_meta[sym]["gamma"] = 0.004
    assert bg.live_gex_once() is True
    assert zero_at(live[-1], K) == pytest.approx(0.004 * (CALL_OI - PUT_OI) * 100 * SPOT, rel=1e-9)


def test_on_thinkorswim_the_spot_is_its_own(live, tos, monkeypatch):
    monkeypatch.setattr(tos, "_spx", (6803.0, time.time()))
    bg.live_gex_once()
    assert live[-1]["spot"] == SPOT, "Schwab's while its stream is live"
    monkeypatch.setattr(bg, "_last_option_quote", 0.0)
    bg.live_gex_once()
    assert live[-1]["spot"] == 6803.0
