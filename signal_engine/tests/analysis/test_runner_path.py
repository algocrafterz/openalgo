"""runner_path: once-a-minute capture of an open BREAKINGTRADE-TAIL position. Data capture only -
the tests pin idempotency, swallowed failures, and that tp_watch's exit decisions are unchanged."""

import json
import os
import sqlite3
from datetime import datetime

import pytest

from signal_engine.analysis.breakingtrade import alerts, eod_summary, flip_watch, runner_path, store, tp_watch

DAY = "2026-12-31"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_DB_PATH", str(tmp_path / "breakingtrade.db"))
    monkeypatch.setattr(flip_watch, "_TRADES_DB", str(tmp_path / "trades.db"))
    monkeypatch.setattr(runner_path, "DB_PATH", str(tmp_path / "runner_path.db"))
    monkeypatch.setattr(alerts, "_current_phase", lambda: "analyze")
    runner_path._extremes.clear()
    runner_path._last_minute.clear()


def _rows():
    conn = sqlite3.connect(runner_path.DB_PATH)
    try:
        return conn.execute(
            "SELECT symbol, minute, ltp, run_high, run_low, stop, qty_open, tp1_hit "
            "FROM runner_path ORDER BY minute, symbol"
        ).fetchall()
    finally:
        conn.close()


POS = {
    "direction": "LONG", "entry": 100.0, "stop": 99.0, "stop_basis": "entry_row_sl",
    "qty_open": 10, "qty_basis": "entry_qty", "tp1_hit": False,
}


def _at(h, m, s=0):
    return datetime(2026, 12, 31, h, m, s)


def test_one_row_per_minute_and_extremes_track_every_pass():
    for sec, px in ((0, 100.5), (20, 102.0), (40, 99.5)):
        runner_path.capture_pass(_at(10, 0, sec), {"X": POS}, {"X": px}, lambda s: None)
    runner_path.capture_pass(_at(10, 1, 0), {"X": POS}, {"X": 101.0}, lambda s: None)
    rows = _rows()
    assert [r[1] for r in rows] == ["2026-12-31T10:00", "2026-12-31T10:01"]
    assert rows[0][2:5] == (100.5, 100.5, 100.0)  # first sample of the minute (entry in extremes)
    assert rows[1][2:5] == (101.0, 102.0, 99.5)  # extremes include the in-between passes


def test_writer_is_idempotent_and_survives_a_restart():
    runner_path.capture_pass(_at(10, 0), {"X": POS}, {"X": 101.0}, lambda s: None)
    runner_path._last_minute.clear()  # restart: memory gone, table stays
    runner_path._extremes.clear()
    assert runner_path.capture_pass(_at(10, 0, 30), {"X": POS}, {"X": 100.2}, lambda s: None) == 0
    assert len(_rows()) == 1
    runner_path.capture_pass(_at(10, 1), {"X": POS}, {"X": 100.2}, lambda s: None)
    assert _rows()[1][3] == 101.0  # high re-seeded from the table


def test_runner_without_quote_is_fetched_once_per_minute_only():
    calls = []

    def fetch(sym):
        calls.append(sym)
        return 101.0

    for sec in (0, 20, 40):
        runner_path.capture_pass(_at(10, 0, sec), {"X": POS}, {}, fetch)
    assert calls == ["X"] and len(_rows()) == 1


def test_flat_position_is_not_recorded():
    _tail_trade(legs=[(5, True, 99.5), (5, False, None)])
    assert runner_path.open_positions(DAY) == {}


def test_write_exception_is_swallowed(monkeypatch):
    monkeypatch.setattr(runner_path, "DB_PATH", "/proc/no/such/dir/x.db")
    assert runner_path.write_sample(
        day=DAY, symbol="X", strategy="S", minute="m", side="LONG", ts="t", ltp=1.0, run_high=1.0,
        run_low=1.0, stop=None, stop_basis=None, qty_open=1, qty_basis=None, tp1_hit=False,
    ) is False
    assert runner_path.capture_pass(_at(10, 0), {"X": POS}, {"X": 1.0}, lambda s: None) == 0


def test_describe_and_fetch_exceptions_are_swallowed():
    def boom(*a):
        raise RuntimeError("x")

    assert runner_path.capture_pass(_at(10, 0), {"X": POS, "Y": POS}, {"Y": 1.0}, boom) == 1


def test_summary_line():
    runner_path.capture_pass(_at(10, 0), {"X": POS}, {"X": 101.0}, lambda s: None)
    runner_path.capture_pass(_at(10, 1), {"X": POS}, {"X": 98.0}, lambda s: None)
    assert runner_path.summary(DAY) == ["X LONG n=2 10:00-10:01 high=101 low=98"]


def _tail_trade(legs=()):
    """TCS LONG 10 @100 sl 99; legs = [(qty, partial, sl_after)] EXIT rows after the entry."""
    conn = sqlite3.connect(flip_watch._TRADES_DB)
    conn.execute(
        "CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT, direction TEXT, "
        "symbol TEXT, entry REAL, sl REAL, tp REAL, quantity INTEGER, status TEXT, executed_at TEXT, "
        "context TEXT, message TEXT)"
    )
    conn.execute(
        "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, executed_at, "
        "context, message) VALUES ('BREAKINGTRADE-TAIL','LONG','TCS',100,99,101,10,'SUCCESS',"
        "'2026-12-31 09:55:00','{}','success')"
    )
    for qty, partial, sl_after in legs:
        ctx = {"pnl": 1.0, "exit_types": ["TP1"]}
        if partial:
            ctx.update(partial=True, sl_after=sl_after)
        conn.execute(
            "INSERT INTO trades (strategy, direction, symbol, entry, sl, tp, quantity, status, "
            "executed_at, context, message) VALUES ('BREAKINGTRADE-TAIL','EXIT','TCS',0,0,0,?,"
            "'SUCCESS','2026-12-31 10:30:00',?,?)",
            (qty, json.dumps(ctx), "success" if partial else "Closed by tracker"),
        )
    conn.commit()
    conn.close()


def test_runner_after_a_tp1_leg_is_captured_with_leg_stop_and_reduced_qty():
    _tail_trade(legs=[(4, True, 100.2)])
    pos = runner_path.open_positions(DAY)["TCS"]
    assert (pos["qty_open"], pos["stop"], pos["stop_basis"], pos["tp1_hit"]) == (6, 100.2, "leg_sl_after", True)
    assert pos["qty_basis"] == "entry_qty_minus_legs"
    assert runner_path.capture_pass(_at(10, 31), {"TCS": pos}, {"TCS": 101.5}, lambda s: None) == 1
    row = sqlite3.connect(runner_path.DB_PATH).execute("SELECT stop, stop_basis, qty_open, tp1_hit FROM runner_path").fetchone()
    assert row == (100.2, "leg_sl_after", 6, 1)


def test_entry_without_legs_uses_entry_row_sl_and_full_qty():
    _tail_trade()
    pos = runner_path.open_positions(DAY)["TCS"]
    assert (pos["qty_open"], pos["stop"], pos["stop_basis"], pos["tp1_hit"]) == (10, 99.0, "entry_row_sl", False)


def test_flat_after_the_final_close_row_is_not_captured():
    _tail_trade(legs=[(4, True, 100.2), (6, False, None)])
    assert runner_path.open_positions(DAY) == {}


def test_flat_when_legs_took_the_whole_quantity():
    _tail_trade(legs=[(10, True, 100.2)])
    assert runner_path.open_positions(DAY) == {}


def test_open_positions_is_read_only_and_survives_a_missing_db():
    assert runner_path.open_positions(DAY) == {}  # no file: swallowed, and not created
    assert not os.path.exists(flip_watch._TRADES_DB)


def test_quote_failed_symbol_triggers_no_second_fetch():
    calls = []
    runner_path.capture_pass(_at(10, 0), {"X": POS, "Y": POS}, {"X": None}, lambda s: calls.append(s) or 101.0)
    assert calls == ["Y"]
    assert [r[0] for r in _rows()] == ["Y"]


def test_fetch_timeout_is_swallowed_and_skips_the_sample():
    import time

    def slow(sym):
        time.sleep(1.0)
        return 101.0

    t0 = time.monotonic()
    assert runner_path.capture_pass(_at(10, 0), {"X": POS}, {}, slow, budget=0.1) == 0
    assert time.monotonic() - t0 < 0.8 and not os.path.exists(runner_path.DB_PATH)


@pytest.mark.parametrize("ltp,expect_sent", [(100.5, 0), (101.2, 1)])
def test_tp_watch_exit_decision_is_the_same_with_capture(monkeypatch, ltp, expect_sent):
    _tail_trade()
    sent = []
    monkeypatch.setattr(eod_summary, "fetch_ltp", lambda s: ltp)
    monkeypatch.setattr(tp_watch, "_send_tp_hit", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(tp_watch, "_tp1_fraction", lambda s: 0.5)
    assert tp_watch.check(_at(10, 0)) == expect_sent == len(sent)
    assert len(_rows()) == 1 and _rows()[0][6] == 10


def test_a_failing_capture_does_not_change_the_exit(monkeypatch):
    _tail_trade()
    sent = []
    monkeypatch.setattr(eod_summary, "fetch_ltp", lambda s: 101.2)
    monkeypatch.setattr(tp_watch, "_send_tp_hit", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(tp_watch, "_tp1_fraction", lambda s: 0.5)

    def boom(*a, **k):
        raise RuntimeError("capture broke")

    monkeypatch.setattr(runner_path, "capture_pass", boom)
    assert tp_watch.check(_at(10, 0)) == 1 and len(sent) == 1
