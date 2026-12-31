"""tail_watch skips a BUY tail whose opening is in the profile's skip_buy_openings (2027-01-01).

Recorded like every other skip (outbox tail_skip, Not Traded row, tail_decisions row with the
plan so it gets MAE/MFE results). Sells, other openings, and an absent/empty key are unchanged.
"""

import pytest

from signal_engine.analysis.breakingtrade import tail_decisions, tail_watch
from signal_engine.common import config as _se_config
from signal_engine.common.config import ConfigError, _parse_strategy_profiles, canonical_opening
from signal_engine.tests.analysis.test_breakingtrade_tail_not_traded import (  # noqa: F401
    _declined,
    isolated,
    market,
)
from signal_engine.tests.engine.test_breakingtrade_tail import B_ROWS, _bars, _frame, _rows, at

TAIL = "BREAKINGTRADE-TAIL"
SELL_CELL = "Sell Tail [B]  sellingTail {B}"
BUY_CELL = "Buy Tail [B]  buyingTail {B}"


def _set_profile(monkeypatch, **kv):
    profiles = _se_config.settings.strategy_profiles
    profile = {k: v for k, v in profiles[TAIL].items() if k != "skip_buy_openings"}
    profile.update(kv)
    monkeypatch.setitem(profiles, TAIL, profile)


def _tail_decision():
    import sqlite3

    conn = sqlite3.connect(tail_decisions.db_path())
    conn.row_factory = sqlite3.Row
    try:
        (row,) = conn.execute("SELECT * FROM tail_decisions").fetchall()
        return dict(row)
    finally:
        conn.close()


def _run(market, opening, cell=BUY_CELL, symbol="TCS", price=505.0):
    market["bars"][symbol] = _bars("B", B_ROWS)
    market["ltp"].setdefault(symbol, 506.0)
    frame = _frame([(symbol, price, cell)])
    if opening is not None:
        frame["opening"] = opening
    return tail_watch.emit(frame, at(10, 20), at(10, 20))


@pytest.mark.parametrize("opening", ["gapUp", "gap_up", "Gap Up", "GAPUP"])
def test_buy_on_gap_up_is_skipped_with_the_reason_and_recorded(market, monkeypatch, opening):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"])
    assert _run(market, opening) == 0
    kinds = [r[0] for r in _rows()]
    assert kinds == ["tail_skip"]
    assert "opening gapUp excluded for buy tails" in _rows()[0][5]
    declined = _declined()
    assert len(declined) == 1 and "opening gapUp excluded for buy tails" in declined[0]["message"]
    row = _tail_decision()
    assert row["decision"] == "skipped" and row["opening"] == opening
    assert row["plan_entry"] is not None and row["plan_sl"] is not None  # scoreable (MAE/MFE)


def test_skipped_row_gets_a_shadow_result(market, monkeypatch):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"])
    assert _run(market, "gapUp") == 0
    day = at(10, 20).strftime("%Y-%m-%d")
    monkeypatch.setattr(tail_decisions, "_day_epochs", lambda d: (0, 86400))
    assert tail_decisions.fill_results(day, bars_source=lambda s, d: [(40000, 520.0, 495.0, 510.0)]) == 1
    assert _tail_decision()["first_touch"] is not None


def test_sell_on_gap_up_is_not_skipped(market, monkeypatch):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"])
    assert _run(market, "gapUp", cell=SELL_CELL, price=495.0) in (0, 1)
    assert all("excluded for buy tails" not in r[5] for r in _rows())


@pytest.mark.parametrize("opening", ["gapDown", "withinYesterdayValue", "in_prior_value", None])
def test_buy_on_another_opening_is_queued(market, monkeypatch, opening):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"])
    assert _run(market, opening) == 1
    assert [r[0] for r in _rows()] == ["trade_signal_tail"]


def test_gap_up_buy_outside_the_band_gets_the_band_reason(market, monkeypatch):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"], min_entry_price=600.0)
    assert _run(market, "gapUp") == 0
    messages = [r[5] for r in _rows()]
    assert len(messages) == 1
    assert "outside the band" in messages[0] and "excluded for buy tails" not in messages[0]


@pytest.mark.parametrize("opening", [None, "", "notAnOpening"])
def test_missing_or_unknown_opening_never_skips(market, monkeypatch, opening):
    _set_profile(monkeypatch, skip_buy_openings=["gapUp"])
    assert _run(market, opening) == 1
    assert _declined() == []
    assert all("excluded for buy tails" not in r[5] for r in _rows())


@pytest.mark.parametrize("value", ["absent", []])
def test_key_absent_or_empty_buys_on_gap_up_as_before(market, monkeypatch, value):
    _set_profile(monkeypatch, **({} if value == "absent" else {"skip_buy_openings": value}))
    assert _run(market, "gapUp") == 1
    assert _declined() == []


def test_config_failure_never_blocks_a_trade(market, monkeypatch):
    monkeypatch.setattr(_se_config, "skip_buy_openings_for", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert tail_watch._skip_buy_openings() == frozenset()


def test_real_config_and_loader():
    assert _se_config.settings.strategy_profiles[TAIL]["skip_buy_openings"] == ["gapUp"]
    assert canonical_opening("gap_up") == canonical_opening("Gap Up") == "gapUp"
    assert canonical_opening("below_prior_val") == "belowYesterdayVAL"
    assert canonical_opening("nonsense") is None
    base = {"product": "MIS", "multi_tp_enabled": True}
    for bad in ("gapUp", ["gapUpp"], [3]):
        with pytest.raises(ConfigError, match="skip_buy_openings"):
            _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, skip_buy_openings=bad)}})
    with pytest.raises(ConfigError, match="skip_buy_openings"):
        _parse_strategy_profiles({"strategy_profiles": {"ORB": {"product": "MIS", "skip_buy_openings": ["gapUp"]}}})
    empty = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, skip_buy_openings=[])}})
    assert "skip_buy_openings" not in empty[TAIL]
