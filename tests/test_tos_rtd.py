"""
The thinkorswim RTD client's pieces that don't need a running thinkorswim.
Run from the project root:   python -m pytest tests/test_tos_rtd.py -q
"""
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
tos_rtd = pytest.importorskip("tos_rtd")


def test_refresh_answer_with_and_without_the_count():
    data = ((3, 4), (101.5, "N/A"))
    assert tos_rtd._refresh_pairs((data, 2)) == [(3, 101.5), (4, "N/A")], "pywin32: (array, topic count)"
    assert tos_rtd._refresh_pairs(data) == [(3, 101.5), (4, "N/A")], "the array alone"
    assert tos_rtd._refresh_pairs(((), 0)) == [] and tos_rtd._refresh_pairs(None) == []
    assert tos_rtd._refresh_pairs(((7,), (2.5,))) == [(7, 2.5)], "one topic"


def test_connect_answer_is_the_value():
    assert tos_rtd._value(("", True)) == "" and tos_rtd._value((6893.46, False)) == 6893.46
    assert tos_rtd._value(12.5) == 12.5


def test_a_quote_goes_stale_so_schwab_takes_over(monkeypatch):
    monkeypatch.setattr(tos_rtd, "_quotes", {".SPXW261216C6850": {"bid": 100.0, "ask": 101.0, "t": 1000.0}})
    assert tos_rtd.get_quote(".SPXW261216C6850", now=1000.0 + tos_rtd.STALE_SEC - 0.1) == (100.0, 101.0)
    assert tos_rtd.get_quote(".SPXW261216C6850", now=1000.0 + tos_rtd.STALE_SEC + 0.1) == (0.0, 0.0)
    assert tos_rtd.get_quote(".SPXW261216P6850", now=1000.0) == (0.0, 0.0), "never quoted"


def test_topic_ids_stay_inside_thinkorswims_array():
    assert 0 < tos_rtd._PROBE_TOPIC < tos_rtd._MAX_TOPIC < 200_000


def test_option_symbol_format():
    c = {"symbol": "SPXW  261216C06850000", "expiry_date": "2026-12-16", "side": "call", "strike": 6850.0}
    assert tos_rtd.contract_to_tos(c) == ".SPXW261216C6850"
    assert tos_rtd.contract_to_tos({**c, "side": "put", "strike": 6852.5}) == ".SPXW261216P6852.5"


def test_the_main_thread_leaves_the_single_threaded_apartment_free():
    """Imported first, the module puts the importing thread in the MTA, so the RTD thread's
    STA is the process's main one (where COM must create thinkorswim's RTDService)."""
    import subprocess
    code = ("import sys; sys.path.insert(0, r'%s'); import tos_rtd, pythoncom; "
            "print(sys.coinit_flags)") % str(Path(__file__).resolve().parent.parent / "src")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "0", out.stderr
