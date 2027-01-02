"""tail_watch skips a tail whose live quote is already max_entry_adverse_r (planned R) or more
toward TP1 from the plan entry (2027-01-01).

Recorded like every other skip (outbox tail_skip, Not Traded row, tail_decisions row with the
plan so it gets MAE/MFE results). A quote below the cap, a quote better than the plan, and an
absent/null key are unchanged.

Fixture plan (B_ROWS): TPO high 510, low 490, close 505.
  buy : entry 505, SL 490, R 15, TP1 520 -> 0.5R adverse at 512.5
  sell: entry 505, SL 510, R 5,  TP1 500 -> 0.5R adverse at 502.5
"""

import pytest

from signal_engine.analysis.breakingtrade import tail_decisions, tail_watch
from signal_engine.common import config as _se_config
from signal_engine.common.config import ConfigError, _parse_strategy_profiles, max_entry_adverse_r_for
from signal_engine.tests.analysis.test_breakingtrade_tail_not_traded import (  # noqa: F401
    _declined,
    isolated,
    market,
)
from signal_engine.tests.engine.test_breakingtrade_tail import B_ROWS, _bars, _frame, _rows, at

TAIL = "BREAKINGTRADE-TAIL"
SELL_CELL = "Sell Tail [B]  sellingTail {B}"
BUY_CELL = "Buy Tail [B]  buyingTail {B}"
REASON = "toward TP1 from entry"


def _set_profile(monkeypatch, **kv):
    profiles = _se_config.settings.strategy_profiles
    profile = {k: v for k, v in profiles[TAIL].items() if k not in ("max_entry_adverse_r", "skip_buy_openings")}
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


def _run(market, ltp, cell=BUY_CELL, symbol="TCS"):
    market["bars"][symbol] = _bars("B", B_ROWS)
    market["ltp"][symbol] = ltp
    return tail_watch.emit(_frame([(symbol, 505.0, cell)]), at(10, 20), at(10, 20))


@pytest.mark.parametrize(
    "cell,ltp,expected",
    [
        (BUY_CELL, 512.5, 0.5),   # exactly at the cap: skipped
        (BUY_CELL, 515.0, 2 / 3),
        (SELL_CELL, 502.5, 0.5),  # exactly at the cap: skipped
        (SELL_CELL, 501.0, 0.8),
    ],
)
def test_quote_at_or_past_the_cap_is_skipped_and_recorded(market, monkeypatch, cell, ltp, expected):
    _set_profile(monkeypatch, max_entry_adverse_r=0.5)
    assert _run(market, ltp, cell) == 0
    rows = _rows()
    assert [r[0] for r in rows] == ["tail_skip"]
    assert REASON in rows[0][5] and f"{expected:.2f}R" in rows[0][5] and "(max 0.5R)" in rows[0][5]
    declined = _declined()
    assert len(declined) == 1 and REASON in declined[0]["message"]
    row = _tail_decision()
    assert row["decision"] == "skipped" and REASON in row["reason"]
    assert row["plan_entry"] == 505.0 and row["plan_sl"] is not None and row["plan_tp1"] is not None


@pytest.mark.parametrize(
    "cell,ltp",
    [
        (BUY_CELL, 512.4),   # 0.493R: just under the cap
        (BUY_CELL, 506.0),   # 0.07R
        (BUY_CELL, 495.0),   # better than the plan (-0.67R)
        (SELL_CELL, 502.55),  # 0.49R
        (SELL_CELL, 508.0),  # better than the plan (-0.6R)
    ],
)
def test_quote_under_the_cap_or_better_is_queued(market, monkeypatch, cell, ltp):
    _set_profile(monkeypatch, max_entry_adverse_r=0.5)
    assert _run(market, ltp, cell) == 1
    assert [r[0] for r in _rows()] == ["trade_signal_tail"]
    assert _declined() == []


@pytest.mark.parametrize("value", ["absent", None])
def test_key_absent_or_null_trades_as_before(market, monkeypatch, value):
    _set_profile(monkeypatch, **({} if value == "absent" else {"max_entry_adverse_r": value}))
    assert _run(market, 515.0) == 1  # 0.67R adverse, under TP1: queued exactly as before
    assert _declined() == []


def test_past_tp1_keeps_its_own_reason(market, monkeypatch):
    _set_profile(monkeypatch, max_entry_adverse_r=0.5)
    assert _run(market, 521.0) == 0
    (row,) = _rows()
    assert "already past TP1" in row[5] and REASON not in row[5]


def test_skipped_row_gets_a_shadow_result(market, monkeypatch):
    _set_profile(monkeypatch, max_entry_adverse_r=0.5)
    assert _run(market, 513.0) == 0
    day = at(10, 20).strftime("%Y-%m-%d")
    monkeypatch.setattr(tail_decisions, "_day_epochs", lambda d: (0, 86400))
    assert tail_decisions.fill_results(day, bars_source=lambda s, d: [(40000, 520.0, 495.0, 510.0)]) == 1
    assert _tail_decision()["first_touch"] is not None


def test_config_failure_never_blocks_a_trade(monkeypatch):
    monkeypatch.setattr(
        _se_config, "max_entry_adverse_r_for", lambda *a: (_ for _ in ()).throw(RuntimeError("x"))
    )
    assert tail_watch._max_entry_adverse_r() is None


def test_entry_adverse_r_boundary_and_sides():
    # RECLTD 2026-12-31: sell, entry 275.15, SL 275.95, quote 274.75 = 0.5R (0.49999999999996 in floats)
    value = tail_watch.entry_adverse_r("sell", 275.15, 275.95, 274.75)
    assert value is not None and value == pytest.approx(0.5) and value >= 0.5 - tail_watch._ADVERSE_EPS
    assert tail_watch.entry_adverse_r("buy", 505, 490, 512.5) == pytest.approx(0.5)
    assert tail_watch.entry_adverse_r("buy", 505, 490, 497.5) == pytest.approx(-0.5)
    assert tail_watch.entry_adverse_r("sell", 505, 510, 507.5) == pytest.approx(-0.5)
    assert tail_watch.entry_adverse_r("buy", 505, 505, 510) is None
    assert tail_watch.entry_adverse_r("buy", 505, 490, None) is None


def test_real_config_and_loader():
    assert _se_config.settings.strategy_profiles[TAIL]["max_entry_adverse_r"] == 0.5
    assert max_entry_adverse_r_for(_se_config.settings, TAIL) == 0.5
    base = {"product": "MIS", "multi_tp_enabled": True}
    for bad in (0, 1, 1.5, -0.2, True, "0.5"):
        with pytest.raises(ConfigError, match="max_entry_adverse_r"):
            _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, max_entry_adverse_r=bad)}})
    with pytest.raises(ConfigError, match="max_entry_adverse_r"):
        _parse_strategy_profiles({"strategy_profiles": {"ORB": {"product": "MIS", "max_entry_adverse_r": 0.5}}})
    off = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, max_entry_adverse_r=None)}})
    assert "max_entry_adverse_r" not in off[TAIL]
    assert max_entry_adverse_r_for(type("C", (), {"strategy_profiles": off})(), TAIL) is None
