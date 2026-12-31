"""tp_watch follows multi_tp_sides for BREAKINGTRADE-TAIL (2027-01-01): a SHORT books 100% at TP1
(no TP2 either), a LONG keeps 50% at TP1; key absent = both sides 50%; other strategies unchanged.
"""

from datetime import datetime

import pytest

from signal_engine.analysis.breakingtrade import alerts, eod_summary, flip_watch, tp_watch
from signal_engine.common.config import settings
from signal_engine.tests.analysis.test_breakingtrade_tp_watch import (  # noqa: F401
    _make_trades_db,
    isolated_dbs,
)

TAIL = "BREAKINGTRADE-TAIL"


def _profile(monkeypatch, sides="unset", **overrides):
    profile = dict(settings.strategy_profiles[TAIL], **overrides)
    profile.pop("multi_tp_sides", None)
    if sides != "unset":
        profile["multi_tp_sides"] = sides
    monkeypatch.setitem(settings.strategy_profiles, TAIL, profile)


def _open(direction, strategy=TAIL):
    entry, sl, tp = (505.0, 490.0, 520.0) if direction == "LONG" else (505.0, 520.0, 490.0)
    _make_trades_db(
        flip_watch._TRADES_DB, [(strategy, direction, "SBIN", entry, sl, tp, "SUCCESS", "2026-09-07 10:16:04")]
    )


def _messages():
    with alerts._connect() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM outbox ORDER BY rowid")]


def _ltp(monkeypatch, *prices):
    it = iter(prices)
    monkeypatch.setattr(eod_summary, "fetch_ltp", lambda symbol, exchange="NSE": next(it))


def test_short_books_100_percent_at_tp1_and_nothing_after(monkeypatch):
    _profile(monkeypatch, ["LONG"])
    _open("SHORT")
    _ltp(monkeypatch, 489.5, 470.0)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0
    (message,) = _messages()
    assert "TPLevel: TP1" in message and "ExitQtyPct: 100.0" in message


def test_short_gets_no_tp2_even_when_tp2_r_is_set(monkeypatch):
    _profile(monkeypatch, ["LONG"], tp2_r=2.5)
    _open("SHORT")
    _ltp(monkeypatch, 489.5, 450.0, 440.0)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 0
    assert tp_watch.check(datetime(2026, 9, 7, 10, 42)) == 0
    assert len(_messages()) == 1


def test_long_keeps_50_percent_at_tp1(monkeypatch):
    _profile(monkeypatch, ["LONG"])
    _open("LONG")
    _ltp(monkeypatch, 520.5)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    (message,) = _messages()
    assert "ExitQtyPct: 50.0" in message


def test_long_still_gets_tp2_when_configured(monkeypatch):
    _profile(monkeypatch, ["LONG"], tp2_r=2.5)
    _open("LONG")
    _ltp(monkeypatch, 520.5, 542.5)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    assert tp_watch.check(datetime(2026, 9, 7, 10, 41)) == 1
    first, second = _messages()
    assert "ExitQtyPct: 50.0" in first and "TPLevel: TP2" in second


@pytest.mark.parametrize("sides", ["unset", []])
def test_key_absent_short_is_unchanged_50_percent(monkeypatch, sides):
    _profile(monkeypatch, sides)
    _open("SHORT")
    _ltp(monkeypatch, 489.5)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    (message,) = _messages()
    assert "ExitQtyPct: 50.0" in message


def test_levels_for_is_per_side_and_other_strategies_ignore_it(monkeypatch):
    _profile(monkeypatch, ["LONG"])
    assert tp_watch._levels_for(TAIL, "SHORT") == (("TP1",), (1.0,))
    assert tp_watch._levels_for(TAIL, "LONG") == (("TP1",), (0.5, 0.5))
    assert tp_watch._levels_for("BREAKINGTRADE", "SHORT") == (tp_watch._LEVEL_SEQUENCE, tp_watch.DEFAULT_SPLIT)


def test_ri_short_is_unchanged(monkeypatch):
    _profile(monkeypatch, ["LONG"])
    _open("SHORT", strategy="BREAKINGTRADE-RI")
    _ltp(monkeypatch, 489.5)
    assert tp_watch.check(datetime(2026, 9, 7, 10, 40)) == 1
    (message,) = _messages()
    assert "ExitQtyPct: 50.0" in message
