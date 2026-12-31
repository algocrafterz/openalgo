"""BREAKINGTRADE-TAIL skips appear on the Not Traded page (/logs/not-traded).

The page lists trades.db DECLINED rows. A tail skip is decided by the breakingtrade poller
(tail_watch.py), not by the engine, so before this it was only an alerts row in
breakingtrade.db and the page never showed it. Every skip, a deferral that ends late, and a
deferral still undecided at the 12:00 cutoff now also write one DECLINED row through
db.save_declined (stage "tail_watch"), once per stock and day. Nothing here changes what is
traded: the decisions and the queued entries are the same as before.

conftest redirects trades.db per test; test_breakingtrade_tail's autouse fixture redirects
breakingtrade.db and forbids Telegram.
"""

import sqlite3
from datetime import timedelta

import signal_engine.tests.engine.test_breakingtrade_tail as _tail
from signal_engine.engine import db as engine_db
from signal_engine.analysis.breakingtrade import alerts, tail_watch
from signal_engine.tests.engine.test_breakingtrade_tail import (
    B_ROWS,
    DAY,
    TODAY,
    _bars,
    _frame,
    _rows,
    at,
)

# The tail suite's fixtures: `isolated` (autouse: per-test breakingtrade.db, no Telegram, phase
# "analyze") and `market` (tail enabled, bars and quotes from dicts).
isolated = _tail.isolated
market = _tail.market


def _declined():
    conn = sqlite3.connect(engine_db._DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id")]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _emit(market, symbol, letter, now, cell=None, price=505.0, captured=None, bars=B_ROWS):
    market["bars"][symbol] = _bars(letter, bars)
    market["ltp"].setdefault(symbol, 506.0)
    side = "Buy" if cell is None else None
    cell = cell or f"{side} Tail [{letter}]  buyingTail {{{letter}}}"
    return tail_watch.emit(_frame([(symbol, price, cell)]), captured or now, now)


class TestSkipsAreRecorded:
    def test_band_skip_is_a_declined_row_in_the_engine_schema(self, market):
        frame = _frame([("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}"),
                        ("MRF", 12000.0, "Sell Tail [B]  sellingTail {B}")])
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 0
        rows = _declined()
        assert [(r["strategy"], r["symbol"], r["direction"], r["status"]) for r in rows] == [
            ("BREAKINGTRADE-TAIL", "PENNY", "LONG", "DECLINED"),
            ("BREAKINGTRADE-TAIL", "MRF", "SHORT", "DECLINED"),
        ]
        penny = rows[0]
        assert penny["message"] == "[tail_watch] TPO B buy tail: price 120 outside the band"
        assert penny["entry"] == 120.0 and penny["sl"] is None and penny["tp"] is None
        assert penny["order_id"] == engine_db.DECLINED_ORDER_ID and penny["quantity"] == 0
        assert penny["trade_mode"] == "analyze"
        assert penny["received_at"].startswith(f"{TODAY}T10:16")
        assert penny["signal_time"] == "10:16"

    def test_late_skip_is_recorded_once_across_polls(self, market):
        assert _emit(market, "TCS", "B", at(10, 25)) == 0
        assert _emit(market, "TCS", "B", at(10, 31)) == 0
        (row,) = _declined()
        assert row["message"] == "[tail_watch] TPO B buy tail: late: seen 10 min after the TPO close"
        assert [r[0] for r in _rows()] == ["tail_skip"]

    def test_no_live_quote_defers_instead_of_skipping_and_retries_inside_the_window(self, market):
        market["ltp"]["TCS"] = None  # no live quote
        assert _emit(market, "TCS", "B", at(10, 16)) == 0
        assert _declined() == []  # not consumed, nothing on the Not Traded page
        assert [r[0] for r in _rows()] == ["tail_deferred"]
        market["ltp"]["TCS"] = 506.0  # the quote is back on the next burst poll
        assert _emit(market, "TCS", "B", at(10, 17)) == 1

    def test_no_quote_for_the_whole_window_ends_as_a_late_skip_naming_the_cause(self, market):
        market["ltp"]["TCS"] = None
        assert _emit(market, "TCS", "B", at(10, 16)) == 0
        assert _emit(market, "TCS", "B", at(10, 25)) == 0
        (row,) = _declined()
        assert row["message"] == (
            "[tail_watch] TPO B buy tail: late: seen 10 min after the TPO close "
            "(deferred earlier: no live quote after 3 attempts)"
        )

    def test_plan_skip_carries_the_tpo_levels(self, market):
        market["ltp"]["TCS"] = 489.0  # already past the stop (490)
        assert _emit(market, "TCS", "B", at(10, 16)) == 0
        (row,) = _declined()
        assert row["message"] == "[tail_watch] TPO B buy tail: price 489 already past SL 490"
        assert (row["entry"], row["sl"], row["tp"]) == (505.0, 490.0, 520.0)

    def test_multi_letter_skip(self, market):
        cell = 'Sell Tail [B,C]  sellingTail {["B","C"]}'
        assert _emit(market, "TCS", "B", at(10, 16), cell=cell) == 0
        (row,) = _declined()
        assert row["direction"] == "SHORT"
        assert row["message"] == "[tail_watch] TPO B sell tail: multi-letter tail [B,C]"

    def test_live_phase_is_stamped_live(self, monkeypatch):
        monkeypatch.setattr(alerts, "_current_phase", lambda: "live")
        assert tail_watch.record_not_traded("PENNY", "buy", "B", "price 120 outside the band", at(10, 16), entry=120.0)
        assert _declined()[0]["trade_mode"] == "live"

    def test_a_queued_entry_writes_no_declined_row(self, market):
        assert _emit(market, "TCS", "B", at(10, 20)) == 1
        assert _declined() == []

    def test_a_write_failure_never_stops_the_poll(self, market, monkeypatch):
        def boom(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(engine_db, "has_declined", boom)
        frame = _frame([("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}")])
        assert tail_watch.emit(frame, at(10, 16), at(10, 16)) == 0
        assert [r[0] for r in _rows()] == ["tail_skip"]  # the decision itself is unchanged


class TestDeferrals:
    def test_deferral_is_noted_once_and_consumes_nothing(self, market):
        assert _emit(market, "TCS", "B", at(10, 16), bars=B_ROWS[:5]) == 0
        assert _emit(market, "TCS", "B", at(10, 18), bars=B_ROWS[:5]) == 0
        assert [r[0] for r in _rows()] == ["tail_deferred"]
        assert alerts.tail_decided_today("TCS", TODAY) is False
        assert _declined() == []

    def test_deferred_then_late_names_the_deferral(self, market):
        assert _emit(market, "TCS", "B", at(10, 16), bars=B_ROWS[:5]) == 0
        assert _emit(market, "TCS", "B", at(10, 25)) == 0
        (row,) = _declined()
        assert row["message"] == (
            "[tail_watch] TPO B buy tail: late: seen 10 min after the TPO close "
            "(deferred earlier: TPO bars not complete yet)"
        )

    def test_deferral_undecided_at_the_cutoff_is_recorded_as_expired_once(self, market):
        # E closes 11:45; the vendor stamp is still before it on both late polls.
        stale = at(11, 44)
        assert _emit(market, "TCS", "E", at(11, 46), captured=stale) == 0
        assert _emit(market, "TCS", "E", at(11, 50), captured=stale) == 0
        assert _declined() == []
        assert _emit(market, "TCS", "E", at(12, 1)) == 0
        assert _emit(market, "TCS", "E", at(12, 16)) == 0
        (row,) = _declined()
        assert row["message"] == (
            "[tail_watch] TPO E buy tail: expired: deferred (vendor data not yet past the TPO "
            "close) and not decided before the 12:00 entry cutoff"
        )
        assert row["entry"] == 505.0 and row["received_at"].startswith(f"{TODAY}T12:01")
        assert [r[0] for r in _rows()] == ["tail_deferred", "tail_skip"]

    def test_after_the_cutoff_a_never_deferred_tail_writes_nothing(self, market):
        assert _emit(market, "TCS", "E", at(12, 1)) == 0
        assert _rows() == [] and _declined() == []

    def test_a_deferral_from_yesterday_is_not_expired_today(self, market):
        alerts.record(
            alerts.TAIL_DEFERRED_KIND,
            "BREAKINGTRADE-TAIL DEFER TCS buy tail TPO E: TPO bars not complete yet",
            symbol="TCS", direction="up", scan="TPO Tail E", strategy="BREAKINGTRADE-TAIL",
            deliver=False, when=at(11, 46) - timedelta(days=1),
        )
        assert _emit(market, "TCS", "E", at(12, 1)) == 0
        assert _declined() == []


class TestBackfill:
    def _seed(self):
        for when, msg in (
            (at(10, 20, 42), "BREAKINGTRADE-TAIL SKIP CUB sell tail TPO B: price 196.57 outside the band"),
            (at(10, 25, 22), "BREAKINGTRADE-TAIL SKIP M&M sell tail TPO B: late: seen 10 min after the TPO close"),
        ):
            alerts.record("tail_skip", msg, symbol=msg.split()[2], direction="down",
                          scan="TPO Tail B", strategy="BREAKINGTRADE-TAIL", deliver=False, when=when)

    def test_dry_run_writes_nothing(self):
        self._seed()
        planned = tail_watch.backfill_not_traded(TODAY, "analyze")
        assert [(p[1], p[3], p[5]) for p in planned] == [("CUB", "B", False), ("M&M", "B", False)]
        assert _declined() == []

    def test_write_is_idempotent_and_keeps_the_skip_time(self):
        self._seed()
        tail_watch.backfill_not_traded(TODAY, "analyze", write=True)
        again = tail_watch.backfill_not_traded(TODAY, "analyze", write=True)
        assert [p[5] for p in again] == [False, False]
        rows = _declined()
        assert [(r["symbol"], r["direction"], r["entry"], r["trade_mode"]) for r in rows] == [
            ("CUB", "SHORT", 196.57, "analyze"),
            ("M&M", "SHORT", None, "analyze"),
        ]
        assert rows[0]["received_at"] == f"{TODAY}T10:20:42"
        assert rows[1]["message"] == "[tail_watch] TPO B sell tail: late: seen 10 min after the TPO close"


class TestPageLabels:
    def test_tail_reasons_get_trader_wording(self):
        from blueprints.not_traded import CAT_LATE, CAT_POLICY, CAT_STOP, label_reason

        cases = {
            "[tail_watch] TPO B sell tail: late: seen 10 min after the TPO close":
                (CAT_LATE, "TPO B tail seen 10 minutes after its period closed"),
            "[tail_watch] TPO C buy tail: price 138.4 outside the band":
                (CAT_POLICY, "TPO C tail: price 138.4 outside the strategy's price band"),
            "[tail_watch] TPO B sell tail: multi-letter tail [B,C]":
                (CAT_POLICY, "Tail spans more than one TPO period [B,C]"),
            "[tail_watch] TPO D buy tail: buy and sell tail both on TPO D":
                (CAT_POLICY, "Buy and sell tail on the same TPO period (D)"),
            "[tail_watch] TPO B buy tail: stop distance 0.1000% below minimum 0.4000%":
                (CAT_STOP, "TPO B tail: stop too close to the entry (0.1000%, minimum 0.4000%)"),
            "[tail_watch] TPO B buy tail: price 489 already past SL 490":
                (CAT_LATE, "TPO B tail: price 489 had already passed the SL"),
            "[tail_watch] TPO E buy tail: expired: deferred (x) and not decided before the 12:00 entry cutoff":
                (CAT_LATE, "TPO E tail could not be checked before the 12:00 entry cutoff"),
            "[tail_watch] TPO B buy tail: something new":
                (CAT_POLICY, "Tail entry rules did not allow this entry"),
        }
        for message, (category, reason) in cases.items():
            got = label_reason("DECLINED", message)
            assert (got["category"], got["reason"]) == (category, reason), message
            assert got["detail"] == message

    def test_page_lists_the_tail_row_with_its_strategy(self, market):
        from blueprints.not_traded import day_view

        frame = _frame([("PENNY", 120.0, "Buy Tail [B]  buyingTail {B}")])
        tail_watch.emit(frame, at(10, 16), at(10, 16))
        view = day_view(TODAY, path=engine_db._DB_PATH)
        assert view["strategies"] == ["BREAKINGTRADE-TAIL"]
        (row,) = view["rows"]
        assert (row["strategy"], row["symbol"], row["direction"], row["status"]) == (
            "BREAKINGTRADE-TAIL", "PENNY", "LONG", "DECLINED")
        assert row["reason"] == "TPO B tail: price 120 outside the strategy's price band"
        assert row["trade_mode"] == "analyze"
        assert DAY.strftime("%Y-%m-%d") == TODAY
