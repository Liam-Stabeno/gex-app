import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import flow_burst as F  # noqa: E402
import notify  # noqa: E402

DAY = "2026-12-29"
T0 = F._open_ts(DAY)


def day(bursts=(), n=120, step=0.5):
    """A quiet day: $10M a minute either way and SPX +-`step`; bursts: {minute: (call $M, put $M)}."""
    call = [10e6 if i % 2 else -10e6 for i in range(F.SESSION)]
    put = [0.0] * F.SESSION
    for i, (c, p) in dict(bursts).items():
        call[i], put[i] = c * 1e6, p * 1e6
    return call, put, {T0 + 60 * i: 7000 + step * (i % 2) for i in range(n)}


def running(per):
    out, total = [], 0.0
    for i, v in enumerate(per):
        total += v
        if v:
            out.append({"time": T0 + 60 * i, "value": total})
    return out


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(F, "_state", {"day": None, "flags": []})
    monkeypatch.setattr(F.delta_flow, "_DATA_DIR", str(tmp_path))
    return tmp_path


def test_a_burst_is_flagged_once_and_says_what_it_was():
    call, put, close = day({60: (300, 5)})
    flags = F.scan(call, put, close, T0, 120)
    assert len(flags) == 1, "and not again while its five minutes last"
    f = flags[0]
    assert f["time"] == T0 + 61 * 60, "known when its minute ends"
    assert f["dir"] == 1 and f["what"] == "calls bought" and f["calm"] and f["mult"] >= F.MULT
    assert F.scan(call, put, close, T0, 60) == [], "nothing before it happened"


def test_direction_and_words():
    assert F.what(5, 4, True) == "calls bought, puts sold"
    assert F.what(-1, 9, True) == "puts sold"
    assert F.what(-2, -9, False) == "puts bought"
    assert F.what(-9, -8, False) == "calls sold, puts bought"
    call, put, close = day({60: (0, -300)})
    f = F.scan(call, put, close, T0, 120)[0]
    assert f["dir"] == -1 and f["what"] == "puts bought" and f["put"] < 0


def test_calls_bought_against_puts_bought_is_no_burst():
    call, put, close = day({60: (300, -300)})
    assert F.scan(call, put, close, T0, 120) == []


def test_not_calm_when_spx_already_moved():
    call, put, close = day({60: (300, 0)})
    for i in range(58, 120):
        close[T0 + 60 * i] = 7006.0
    f = F.scan(call, put, close, T0, 120)[0]
    assert not f["calm"] and f["moved"] > 5
    assert "already +" in F.text(f)[1] and F.text(f)[0] == "▲ BULLISH flow: calls bought"


def test_nothing_in_the_first_minutes_and_a_gap_between_flags():
    call, put, close = day({20: (900, 0)})
    assert F.scan(call, put, close, T0, 24) == []
    # the one at 66 is still in the last five minutes when the 10-minute gap ends, at 70
    call, put, close = day({60: (300, 0), 66: (900, 0), 90: (6000, 0)})
    times = [(f["time"] - T0) // 60 - 1 for f in F.scan(call, put, close, T0, 120)]
    assert times == [60, 70, 90]


def test_check_announces_only_the_minute_that_just_ended(fresh):
    call, put, close = day({60: (300, 0)})
    series = {"call": running(call[:61]), "put": running(put[:61])}
    now = T0 + 61 * 60 + 2
    new = F.check(now, series, close)
    assert [f["time"] for f in new] == [T0 + 61 * 60]
    assert F.check(now + 1, series, close) == [], "once"
    saved = json.loads((fresh / f"flow_bursts_SPX_{DAY}.json").read_text())
    assert len(saved) == 1 and saved[0]["after"] == {"5": None, "15": None, "30": None}
    # graded as the minutes pass, from the price it was flagged at
    F.check(T0 + 77 * 60 + 2, series, {**close, T0 + 65 * 60: 7004.0, T0 + 75 * 60: 6998.0})
    after = json.loads((fresh / f"flow_bursts_SPX_{DAY}.json").read_text())[0]["after"]
    assert after == {"5": 4.0, "15": -2.0, "30": None}


def test_a_burst_that_is_one_trade_says_so():
    call, put, close = day({60: (0, 300)})
    f = F.scan(call, put, close, T0, 120)[0]
    most = lambda a, b: [f["flow"] * 0.9, 5250, "SPXW  261229P07450000"]
    assert "Mostly ONE trade, 5,250 of the 7450 puts" in F.text(F.one_trade(dict(f), most))[1]
    small = lambda a, b: [f["flow"] * 0.3, 50, "SPXW  261229P07450000"]
    against = lambda a, b: [-f["flow"], 50, "SPXW  261229P07450000"]
    for other in (small, against, lambda a, b: None):
        assert "one" not in F.one_trade(dict(f), other)


def test_a_restart_fills_in_quietly(fresh):
    call, put, close = day({60: (300, 0)})
    series = {"call": running(call[:80]), "put": running(put[:80])}
    assert F.check(T0 + 80 * 60 + 2, series, close) == [], "20 minutes old: not announced"
    assert len(F._state["flags"]) == 1
    F._state.update(day=None, flags=[])
    F.check(T0 + 81 * 60 + 2, series, close)
    assert len(F._state["flags"]) == 1, "read back, not doubled"


def test_a_past_day_from_its_saved_flow(fresh):
    call, put, close = day({60: (300, 0)})
    (fresh / f"delta_flow_ticks_{DAY}.json").write_text(json.dumps(
        {"points": {"0dte_call": running(call[:120]), "0dte_put": running(put[:120])}}))
    flags = F.from_saved(DAY, close=close)
    assert len(flags) == 1 and flags[0]["after"]["15"] is not None
    assert F.from_saved("2026-01-02", close=close) == []


def test_the_loop_notifies_pushes_and_logs_plain_letters(monkeypatch, capsys):
    call, put, close = day({60: (300, 0)})
    sent, now = [], T0 + 61 * 60 + 2
    monkeypatch.setattr(F.delta_flow, "get_series_0dte", lambda dt: {"call": running(call[:61]), "put": running(put[:61])})
    monkeypatch.setattr(F.time, "time", lambda: now)

    def sleep(_s):
        if sent:
            raise KeyboardInterrupt
        sent.append("slept")
    monkeypatch.setattr(F.time, "sleep", sleep)
    F.configure(push=lambda m: sent.append(m["type"]), notify=lambda t, line: sent.append(t), closes=lambda: close)
    with pytest.raises(KeyboardInterrupt):
        F.loop()
    assert sent == ["slept", "▲ BULLISH flow: calls bought", "flow_burst"]
    assert capsys.readouterr().out.isascii()


def test_notification_words_are_passed_as_data(monkeypatch):
    seen = {}

    class Done:
        returncode, stderr = 0, ""
    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **k: seen.update(cmd=cmd, env=k["env"]) or Done)
    assert notify.show("a'; rm", "$(x)")
    assert seen["env"]["GEX_TITLE"] == "a'; rm" and "rm" not in seen["cmd"][-1]


def test_get_route_day_matches_new_york():
    assert datetime.fromtimestamp(T0, F.ET).strftime("%H:%M") == "09:30"
