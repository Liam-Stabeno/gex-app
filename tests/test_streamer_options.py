"""streamer: LEVELONE_OPTIONS parsing and the fill-from-memory before on_options_quote."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import streamer  # noqa: E402

SYM = "SPXW  261028C07735000"


def test_fields_subscribed_and_parsed():
    assert set(streamer.OPTIONS_FIELDS.split(",")) >= {"16", "17", "18"}, "bid / ask / last size"
    q = streamer._parse_options({"content": [{"key": SYM, "2": 22.1, "3": 22.2, "4": 22.2, "8": 2313,
                                              "16": 12, "17": 30.0, "18": 4}]})[0]
    assert (q["bid_size"], q["ask_size"], q["last_size"]) == (12, 30, 4)
    q = streamer._parse_options({"content": [{"key": SYM, "2": 22.0}]})[0]
    assert q["last_size"] is None and q["volume"] is None, "a field Schwab didn't resend"


def test_sizes_filled_from_memory():
    seen = []
    s = streamer.SchwabStreamer(on_candle=lambda *a: None, on_options_quote=seen.append)
    s._contract_info[SYM] = {"strike": 7735.0, "side": "call", "expiry_label": "0DTE", "weight": 0.5, "is_0dte": True}
    for raw in ({"key": SYM, "2": 22.1, "3": 22.2, "4": 22.2, "8": 2313, "16": 12, "17": 30, "18": 4},
                {"key": SYM, "2": 22.0, "3": 22.1}):                           # quote only: sizes unchanged
        s._handle_options_quote(streamer._parse_options({"content": [raw]})[0])
    assert seen[-1]["bid"] == 22.0 and (seen[-1]["bid_size"], seen[-1]["last_size"], seen[-1]["volume"]) == (12, 4, 2313)


def test_alert_side_from_the_quote_before_the_trade():
    alerts = []
    s = streamer.SchwabStreamer(on_candle=lambda *a: None, on_flow_alert=alerts.append)
    s._contract_info[SYM] = {"strike": 7735.0, "side": "call", "expiry_label": "0DTE", "weight": 1.0, "is_0dte": True}

    def tick(**f):
        s._handle_options_quote(streamer._parse_options({"content": [{"key": SYM, **f}]})[0])
    tick(**{"2": 1.0, "3": 1.2, "4": 1.1, "8": 100})
    # 1,000 traded at 1.2 = the ask that stood; the quote on the same tick already moved up to 1.3/1.5
    tick(**{"2": 1.3, "3": 1.5, "4": 1.2, "8": 1100})
    assert alerts[-1]["direction"] == "BUY" and alerts[-1]["direction_certain"], alerts[-1]
    assert (alerts[-1]["bid"], alerts[-1]["ask"]) == (1.0, 1.2), "the quote it was judged on"
    # far outside the quote before (1.3/1.5, spread 0.2): a multi-leg order's leg, no side
    tick(**{"4": 2.4, "8": 2100})
    assert alerts[-1]["direction"] is None
    # exactly a spread outside still counts (8.7 + 0.2 is 8.899999999999999 in binary)
    tick(**{"2": 8.5, "3": 8.7})
    tick(**{"4": 8.9, "8": 3100})
    assert alerts[-1]["direction"] == "BUY"


def test_side_known_only_for_one_print_exactly_at_the_quote():
    k = streamer.side_known
    assert k(12.6, 12.6, 12.8, 1000, 1000) and k(12.8, 12.6, 12.8, 950, 1000) and k(0.85, 0.8, 0.85, 500, 500)
    assert not k(12.7, 12.6, 12.8, 1000, 1000), "inside the quote"
    assert not k(12.9, 12.6, 12.8, 1000, 1000), "outside it"
    assert not k(12.6, 12.6, 12.8, 3, 1084), "the price is a 3-contract trade's, not the big one's"
    assert not k(27.38, 27.38, 27.6, 1750, 1750), "no quote stands between the exchange's steps"
    assert not k(12.6, None, None, 1000, 1000) and not k(12.6, 12.6, 12.8, None, 1000)


def test_an_alert_is_known_only_when_no_other_part_trades_near_it(monkeypatch):
    """12/31/2026 11:21 PT: 1,000 of the 7250 puts and 1,084 of the 7245 in one second were drawn as
    two green arrows. One order in two parts: neither side can be told."""
    alerts, timers = [], []

    class Timer:
        def __init__(self, sec, fn, args):
            timers.append(lambda: fn(*args))

        def start(self):
            pass
    monkeypatch.setattr(streamer.threading, "Timer", Timer)
    clock = [1000.0]
    monkeypatch.setattr(streamer.time, "time", lambda: clock[0])
    s = streamer.SchwabStreamer(on_candle=lambda *a: None, on_flow_alert=alerts.append)
    A, B = "SPXW  261231P07250000", "SPXW  261231P07245000"
    for sym, k in ((A, 7250.0), (B, 7245.0)):
        s._contract_info[sym] = {"strike": k, "side": "put", "expiry_label": "0DTE", "weight": 1.0, "is_0dte": True}

    def tick(sym, vol, size):
        s._handle_options_quote(streamer._parse_options({"content": [
            {"key": sym, "2": 12.6, "3": 12.8, "4": 12.6, "8": vol, "18": size}]})[0])
    tick(A, 100, 1), tick(B, 100, 1)
    clock[0] = 1010.0
    tick(A, 1100, 1000)
    assert alerts == [] and len(timers) == 1, "held: its other part may still come"
    clock[0] = 1010.4
    tick(B, 1184, 1084)
    assert [(a["symbol"], a["known"]) for a in alerts] == [(B, False)], "the first part is there already"
    timers.pop()()
    assert (alerts[1]["symbol"], alerts[1]["known"], alerts[1]["time"]) == (A, False, 1010)
    clock[0] = 1020.0
    tick(A, 2100, 1000), tick(B, 1200, 16)                    # alone but for a small one
    timers.pop()()
    assert alerts[-1]["known"] and alerts[-1]["direction"] == "SELL"
