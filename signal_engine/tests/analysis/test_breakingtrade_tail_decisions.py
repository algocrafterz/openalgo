"""tail_decisions: one row per evaluated BREAKINGTRADE-TAIL tail (data capture only).

Temp DBs only: the tail suite's autouse `isolated` fixture points store._DB_PATH at tmp_path,
and tail_decisions.db follows it.
"""

import sqlite3
import pytest

import signal_engine.tests.engine.test_breakingtrade_tail as _tail
from signal_engine.analysis.breakingtrade import tail_decisions, tail_watch
from signal_engine.tests.engine.test_breakingtrade_tail import (
    B_ROWS, TODAY, _bars, _decisions, _frame, _rows, at,
)

isolated = _tail.isolated
market = _tail.market


def _dec():
    conn = sqlite3.connect(tail_decisions.db_path())
    conn.row_factory = sqlite3.Row
    try:
        return {r["symbol"]: dict(r) for r in conn.execute("SELECT * FROM tail_decisions")}
    finally:
        conn.close()


def _frame_ctx(rows):
    frame = _frame([(s, p, c) for s, p, c, *_ in rows])
    frame["sector"] = [r[3] for r in rows]
    frame["opening"] = "Open Drive"
    frame["open_type"] = "OD"
    frame["change_pct"] = [r[4] for r in rows]
    return frame


class TestWriter:
    def test_idempotent_and_final_replaces_only_deferral(self):
        args = (TODAY, "TCS", "B", "buy")
        assert tail_decisions.record(*args, "deferred", "bars unavailable")
        assert not tail_decisions.record(*args, "deferred", "again")
        assert tail_decisions.record(*args, "queued", "ok", entry=505, sl=490, tp=520)
        assert not tail_decisions.record(*args, "skipped", "later")
        row = _dec()["TCS"]
        assert row["decision"] == "queued" and row["reason"] == "ok"
        assert row["plan_entry"] == 505 and row["stop_pct"] == pytest.approx(0.029703, abs=1e-6)
        assert row["mae_r"] is None and row["first_touch"] is None

    def test_failure_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(tail_decisions, "_connect", lambda *a: (_ for _ in ()).throw(OSError("x")))
        assert tail_decisions.record(TODAY, "TCS", "B", "buy", "queued") is False
        assert tail_decisions.record(TODAY, "TCS", "B", "buy", "bogus") is False

    def test_breadth_and_columns_from_frame(self):
        frame = _frame_ctx([("A", 500.0, "Buy Tail [B]", "Auto", 1.0),
                            ("B", 500.0, "Buy Tail [B]", "IT", -2.0),
                            ("C", 500.0, "Buy Tail [B]", "IT", 3.0)])
        ctx = tail_decisions.frame_context(frame)
        assert (ctx["B"]["advancers"], ctx["B"]["decliners"], ctx["B"]["net"]) == (2, 1, 1)
        assert ctx["B"]["sector"] == "IT" and ctx["B"]["open_type"] == "OD"


class TestEmitHooks:
    def test_every_decision_kind_recorded(self, market):
        market["bars"]["TCS"] = _bars("B", B_ROWS)
        market["ltp"]["TCS"] = 506.0
        market["bars"]["TIGHT"] = _bars("B", [(505.2, 504.8, 505)] * 6 + [(505, 505, 505)])
        market["ltp"]["TIGHT"] = 505.0
        frame = _frame_ctx([
            ("TCS", 505.0, "Buy Tail [B]  buyingTail {B}", "IT", 1.0),
            ("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}", "X", -1.0),
            ("TIGHT", 505.0, "Buy Tail [B]  buyingTail {B}", "Y", 0.0),
            ("NOBARS", 505.0, "Buy Tail [B]  buyingTail {B}", "Z", 1.0),
        ])
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 1
        rows = _dec()
        assert rows["TCS"]["decision"] == "queued"
        assert (rows["TCS"]["plan_entry"], rows["TCS"]["plan_sl"], rows["TCS"]["plan_tp1"]) == (
            505.0, 490.0, 520.0)
        assert rows["TCS"]["sector"] == "IT" and rows["TCS"]["open_type"] == "OD"
        assert rows["TCS"]["price_in_band"] == 1 and rows["TCS"]["entry_in_band"] == 1
        assert (rows["TCS"]["advancers"], rows["TCS"]["decliners"], rows["TCS"]["net"]) == (2, 1, 1)
        assert rows["TCS"]["seen_wall_at"].startswith(TODAY)
        assert rows["PENNY"]["decision"] == "skipped" and "outside the band" in rows["PENNY"]["reason"]
        assert rows["PENNY"]["price_in_band"] == 0
        assert rows["TIGHT"]["decision"] == "skipped" and rows["TIGHT"]["plan_sl"] is not None
        assert rows["NOBARS"]["decision"] == "deferred"
        assert "bars unavailable" in rows["NOBARS"]["reason"] or "not complete" in rows["NOBARS"]["reason"]
        # a re-poll adds nothing and a final decision replaces the deferral
        market["bars"]["NOBARS"] = _bars("B", B_ROWS)
        market["ltp"]["NOBARS"] = 506.0
        tail_watch.emit(frame, at(10, 19), at(10, 19))
        again = _dec()
        assert len(again) == 4 and again["NOBARS"]["decision"] == "queued"
        assert again["TCS"]["seen_wall_at"] == rows["TCS"]["seen_wall_at"]

    def test_late_and_multi_letter_skips_recorded(self, market):
        frame = _frame([("LATE", 505.0, "Buy Tail [B]  buyingTail {B}"),
                        ("MULTI", 505.0, "Buy Tail [B,C]  buyingTail {B,C}")])
        tail_watch.emit(frame, at(10, 40), at(10, 40))
        rows = _dec()
        assert rows["LATE"]["reason"].startswith("late:")
        assert "multi-letter" in rows["MULTI"]["reason"]

    def test_failing_writer_changes_nothing(self, market, monkeypatch):
        market["bars"]["TCS"] = _bars("B", B_ROWS)
        market["ltp"]["TCS"] = 506.0
        frame = _frame([("TCS", 505.0, "Buy Tail [B]  buyingTail {B}"),
                        ("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}")])
        monkeypatch.setattr(tail_decisions, "record", lambda *a, **k: 1 / 0)
        monkeypatch.setattr(tail_decisions, "frame_context", lambda *a, **k: 1 / 0)
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 1
        assert [(r[0], r[1]) for r in _decisions()] == [
            ("tail_skip", "PENNY"), ("trade_signal_tail", "TCS")]


class TestFillResults:
    def test_compute_result_long_and_short(self):
        bars = [(0, 506, 500, 503), (1, 512, 499, 511), (2, 521, 510, 520)]
        r = tail_decisions.compute_result("buy", 505, 490, 520, bars)
        assert r == {"mae_r": 0.4, "mfe_r": 1.0667, "close_r": 1.0, "first_touch": "TP1"}
        bars = [(0, 506, 489, 495)]
        assert tail_decisions.compute_result("buy", 505, 490, 520, bars)["first_touch"] == "SL"
        s = tail_decisions.compute_result("sell", 100, 105, 90, [(0, 102, 95, 96)])
        assert s["first_touch"] == "none" and s["mfe_r"] == 1.0 and s["mae_r"] == 0.4
        assert s["close_r"] == 0.8
        assert tail_decisions.compute_result("buy", 100, 100, 110, bars) is None
        assert tail_decisions.compute_result("buy", 100, 95, 110, []) is None

    def test_fill_results_injected_bars_and_idempotent(self):
        tail_decisions.record(TODAY, "TCS", "B", "buy", "queued", entry=505, sl=490, tp=520)
        tail_decisions.record(TODAY, "NOPLAN", "B", "buy", "skipped", "bad")
        lo, _ = tail_decisions._day_epochs(TODAY)
        t = lambda h, m: lo + h * 3600 + m * 60  # noqa: E731
        bars = [(t(10, 10), 400, 300, 350),  # before the TPO close: ignored
                (t(10, 16), 508, 503, 507), (t(10, 40), 521, 507, 520)]
        calls = []
        src = lambda s, d: calls.append(s) or bars  # noqa: E731
        assert tail_decisions.fill_results(TODAY, src) == 1
        row = _dec()["TCS"]
        assert row["first_touch"] == "TP1" and row["mae_r"] == pytest.approx(0.1333, abs=1e-4)
        assert row["filled_at"] and calls == ["TCS"]
        assert tail_decisions.fill_results(TODAY, src) == 0

    def test_duckdb_reader_read_only(self, tmp_path):
        duckdb = pytest.importorskip("duckdb")
        path = str(tmp_path / "h.duckdb")
        con = duckdb.connect(path)
        con.execute("CREATE TABLE market_data (symbol VARCHAR, exchange VARCHAR, interval VARCHAR,"
                    " timestamp BIGINT, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE)")
        lo, _ = tail_decisions._day_epochs(TODAY)
        con.execute("INSERT INTO market_data VALUES ('TCS','NSE','1m', ?, 1, 508, 503, 507),"
                    " ('TCS','NSE','1m', ?, 1, 521, 507, 520), ('TCS','NSE','5m', ?, 1, 9, 9, 9)",
                    [lo + 10 * 3600 + 16 * 60, lo + 10 * 3600 + 40 * 60, lo + 10 * 3600 + 20 * 60])
        con.close()
        tail_decisions.record(TODAY, "TCS", "B", "buy", "queued", entry=505, sl=490, tp=520)
        assert tail_decisions.fill_results(TODAY, path) == 1
        assert _dec()["TCS"]["first_touch"] == "TP1"
