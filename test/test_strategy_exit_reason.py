"""Exit reason fields on closed trades (display only, read from the signal DB).

Run with: uv run pytest test/test_strategy_exit_reason.py -v
"""

import json
import sqlite3

import pytest

from services.strategy_trade_enrichment import add_exit_info


@pytest.fixture
def signals_db(tmp_path):
    path = tmp_path / "trades.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE trades (id INTEGER PRIMARY KEY, strategy TEXT, direction TEXT, "
        "symbol TEXT, status TEXT, executed_at TEXT, fill_price REAL, trade_mode TEXT, context TEXT)"
    )
    conn.commit()
    conn.close()
    return path


def _exit(path, fill, ctx, symbol="ACUTAAS"):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO trades (strategy, direction, symbol, status, executed_at, fill_price, "
        "trade_mode, context) VALUES ('BT-TAIL', 'EXIT', ?, 'SUCCESS', '2027-01-01T10:18:39', ?, "
        "'analyze', ?)",
        (symbol, fill, json.dumps(ctx)),
    )
    conn.commit()
    conn.close()


def _trade(**kw):
    base = {
        "strategy": "BT-TAIL",
        "symbol": "ACUTAAS",
        "mode": "analyze",
        "trade_date": "2027-01-01",
        "exit_price": 4300.9,
        "direction": "SHORT",
    }
    base.update(kw)
    return base


BAD_FILL = {
    "exit_types": ["BAD_FILL_CLOSE"],
    "exit_class": "BAD_FILL_CLOSE",
    "reason": "ENTRY_REJECTED_SLIPPAGE",
    "detail": "fill 4295.00 slipped 0.73R from signal 4309.80 (max 0.50R) - auto-closed",
    "signal_entry": 4309.8,
    "slippage_r": 0.7327,
}


def test_bad_fill_exit_fields_reach_the_trade(signals_db):
    _exit(signals_db, 4300.9, BAD_FILL)
    [t] = add_exit_info([_trade()], "2027-01-01", "2027-01-01", db_path=signals_db)
    assert t["exit_types"] == ["BAD_FILL_CLOSE"]
    assert t["exit_class"] == "BAD_FILL_CLOSE"
    assert t["exit_cause"] == "ENTRY_REJECTED_SLIPPAGE"
    assert t["signal_price"] == 4309.8
    assert t["slippage_r"] == pytest.approx(0.7327)


def test_plain_exit_type_and_signal_entry_fallback(signals_db):
    _exit(signals_db, 4300.9, {"exit_types": ["SL"]})
    [t] = add_exit_info([_trade(signal_entry=4309.8)], "2027-01-01", "2027-01-01", db_path=signals_db)
    assert t["exit_types"] == ["SL"]
    assert t["exit_class"] is None
    assert t["signal_price"] == 4309.8


def test_no_match_leaves_fields_none_and_does_not_mutate(signals_db):
    _exit(signals_db, 4100.0, {"exit_types": ["SL"]})
    original = _trade()
    [t] = add_exit_info([original], "2027-01-01", "2027-01-01", db_path=signals_db)
    assert t["exit_types"] is None and t["signal_price"] is None
    assert "exit_types" not in original


def test_conflicting_equal_matches_give_no_reason(signals_db):
    _exit(signals_db, 4300.9, {"exit_types": ["SL"]})
    _exit(signals_db, 4300.9, {"exit_types": ["TP1"]})
    [t] = add_exit_info([_trade()], "2027-01-01", "2027-01-01", db_path=signals_db)
    assert t["exit_types"] is None


def test_missing_db_degrades_to_none(tmp_path):
    [t] = add_exit_info([_trade()], "2027-01-01", "2027-01-01", db_path=tmp_path / "absent.db")
    assert t["exit_types"] is None
