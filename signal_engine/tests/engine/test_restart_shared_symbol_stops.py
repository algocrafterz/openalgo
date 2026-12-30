"""Restart restore when two or more strategy tags hold the same symbol.

The sandbox nets every strategy on a symbol into one position with no strategy field, so the
restart rebuilds each strategy's leg from trades.db and the order book. The order book's stop
rows carry their strategy tag. The old restore mapped each symbol to ONE working stop (the
last one) and gave it to the oldest leg, so with EVWAP-EARLY-PY and EVWAP-EARLY-PY-CAP4 both
long on one symbol:

- one tag's leg held the other tag's stop id, and the other leg had none;
- that leg's exit cancelled the neighbour's live stop;
- when the borrowed stop filled, the wrong leg was booked closed with its own quantity;
- a quantity that did not reconcile merged the whole position under one tag.

Every test here drives the real _recover_sl_order_ids and _restore_tracker_positions through
`startup`, so the same file can be pointed at an older startup module to prove the defect.
"""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from loguru import logger

from signal_engine.engine import main, startup
from signal_engine.engine.models import Direction
from signal_engine.tests.tracker_fixtures import _make_engine
from signal_engine.engine.tracker import BookEntry, PositionTracker

EVWAP = "EVWAP-EARLY-PY"
CAP4 = "EVWAP-EARLY-PY-CAP4"
ORB_PY = "ORB-PY"
SYM = "HINDALCO"


def _stop(order_id, strategy, action="SELL", quantity=50, status="trigger pending"):
    return {
        "orderid": order_id,
        "symbol": SYM,
        "action": action,
        "pricetype": "SL-M",
        "order_status": status,
        "strategy": strategy,
        "quantity": quantity,
        "product": "MIS",
    }


def _entry(quantity, executed_at, direction=Direction.LONG, entry=700.0):
    return {
        "entry": entry,
        "sl": entry - 7.0 if direction == Direction.LONG else entry + 7.0,
        "tp": entry + 14.0 if direction == Direction.LONG else entry - 14.0,
        "quantity": quantity,
        "order_id": f"E-{executed_at}",
        "direction": direction,
        "executed_at": executed_at,
        "sig_id": "",
        "fill_price": entry,
    }


async def _restore(
    rows: dict,
    book: list,
    net_qty: int,
    tracker=None,
    symbol=SYM,
    open_legs=None,
    ambiguous_symbols=None,
):
    """Run the restart's stop recovery and restore against one broker row; returns
    (tracker, restored count, unmatched list). `open_legs` lists the strategies trades.db
    shows still open on the symbol (db.fetch_all_open_positions); by default none, as with an
    empty trades.db. `ambiguous_symbols`, when given, is passed through to collect the
    symbols left untracked as ambiguous."""
    extra = {} if ambiguous_symbols is None else {"ambiguous_symbols": ambiguous_symbols}
    tracker = tracker or PositionTracker(_make_engine(trade_mode="analyze"))
    profiles = {s: {} for _sym, s in rows}
    broker = [{"symbol": symbol, "quantity": net_qty, "average_price": 700.0, "exchange": "NSE", "product": "MIS"}]
    unmatched: list = []
    still_open = [{"strategy": s, "symbol": symbol} for s in open_legs or []]
    with (
        patch("signal_engine.engine.db.fetch_all_open_positions", return_value=still_open),
        patch.object(
            startup,
            "settings",
            SimpleNamespace(product="MIS", strategy_profiles=profiles, exchange="NSE"),
        ),
        patch.object(
            startup,
            "fetch_last_entry_trade",
            side_effect=lambda sym, strat, include_unconfirmed=False: rows.get((sym, strat)),
        ),
        patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=book)),
    ):
        sl_orders = await startup._recover_sl_order_ids(broker)
        n = startup._restore_tracker_positions(
            tracker, broker, "MIS", sl_orders, unmatched=unmatched, **extra
        )
    return tracker, n, unmatched


def _leg(tracker, strategy, symbol=SYM) -> Any:
    return tracker.find_position(symbol, strategy)


# ---------------------------------------------------------------------------
# (a) / (b): each restored leg gets its own stop and its own quantity
# ---------------------------------------------------------------------------


class TestEachLegKeepsItsOwnStop:
    @pytest.mark.asyncio
    async def test_two_tags_same_side_equal_quantities(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-CAP4", CAP4), _stop("SL-EVWAP", EVWAP)]  # EVWAP's stop is the later row
        tracker, n, _ = await _restore(rows, book, 100)
        assert n == 2
        assert (_leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == ("SL-EVWAP", 50)
        assert (_leg(tracker, CAP4).sl_order_id, _leg(tracker, CAP4).quantity) == ("SL-CAP4", 50)

    @pytest.mark.asyncio
    async def test_two_tags_same_side_unequal_quantities(self):
        rows = {
            (SYM, EVWAP): _entry(60, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=60), _stop("SL-CAP4", CAP4, quantity=40)]
        tracker, n, _ = await _restore(rows, book, 100)
        assert n == 2
        assert (_leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == ("SL-EVWAP", 60)
        assert (_leg(tracker, CAP4).sl_order_id, _leg(tracker, CAP4).quantity) == ("SL-CAP4", 40)

    @pytest.mark.asyncio
    async def test_three_strategies_on_one_symbol(self):
        rows = {
            (SYM, EVWAP): _entry(30, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(20, "2026-12-01T09:45:00"),
            (SYM, ORB_PY): _entry(10, "2026-12-01T09:50:00"),
        }
        book = [
            _stop("SL-EVWAP", EVWAP, quantity=30),
            _stop("SL-CAP4", CAP4, quantity=20),
            _stop("SL-ORB", ORB_PY, quantity=10),
        ]
        tracker, n, _ = await _restore(rows, book, 60)
        assert n == 3
        got = {
            s: (_leg(tracker, s).sl_order_id, _leg(tracker, s).quantity)
            for s in (EVWAP, CAP4, ORB_PY)
        }
        assert got == {EVWAP: ("SL-EVWAP", 30), CAP4: ("SL-CAP4", 20), ORB_PY: ("SL-ORB", 10)}

    @pytest.mark.asyncio
    async def test_only_one_tag_has_a_working_stop(self):
        """The leg without a stop of its own gets an empty id, never the neighbour's."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-CAP4", CAP4), _stop("SL-EVWAP-OLD", EVWAP, status="cancelled")]
        tracker, n, _ = await _restore(rows, book, 100)
        assert n == 2
        assert _leg(tracker, EVWAP).sl_order_id == ""
        assert _leg(tracker, CAP4).sl_order_id == "SL-CAP4"

    @pytest.mark.asyncio
    async def test_same_symbol_opposite_directions_takes_the_exit_side_stop_only(self):
        """EVWAP long 80, CAP4 short 30: the net long 50 is EVWAP's and its stop is the SELL."""
        rows = {
            (SYM, EVWAP): _entry(80, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(30, "2026-12-01T09:45:00", direction=Direction.SHORT),
        }
        book = [
            _stop("SL-EVWAP", EVWAP, quantity=80),
            _stop("SL-CAP4", CAP4, action="BUY", quantity=30),
        ]
        tracker, n, _ = await _restore(rows, book, 50)
        assert n == 1
        assert _leg(tracker, EVWAP).sl_order_id == "SL-EVWAP"
        assert _leg(tracker, CAP4) is None


# ---------------------------------------------------------------------------
# Baseline: one tag on a symbol restores exactly as before
# ---------------------------------------------------------------------------


class TestSingleTagRestoreUnchanged:
    """Golden values of the old code path. This class passes on the old code too."""

    @pytest.mark.asyncio
    async def test_tagged_stop(self):
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        tracker, n, unmatched = await _restore(
            rows, [_stop("SL-1", EVWAP), _stop("SL-2", EVWAP)], 50
        )
        pos = _leg(tracker, EVWAP)
        assert (n, unmatched) == (1, [])
        assert (pos.sl_order_id, pos.quantity, pos.direction, pos.entry_price) == (
            "SL-2",
            50,
            Direction.LONG,
            700.0,
        )

    @pytest.mark.asyncio
    async def test_untagged_stop_from_a_broker_book_without_a_strategy_field(self):
        """A row with no tag. Live rows are tagged by orderbook_service.attach_strategy from
        the strategy book; a live order it has no record of comes back untagged like this."""
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        book = [{k: v for k, v in _stop("SL-LIVE", EVWAP).items() if k != "strategy"}]
        tracker, n, _ = await _restore(rows, book, 50)
        assert (n, _leg(tracker, EVWAP).sl_order_id) == (1, "SL-LIVE")

    @pytest.mark.asyncio
    async def test_no_working_stop(self):
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        tracker, n, _ = await _restore(rows, [_stop("SL-1", EVWAP, status="complete")], 50)
        assert (n, _leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == (1, "", 50)

    @pytest.mark.asyncio
    async def test_short_position(self):
        rows = {(SYM, EVWAP): _entry(40, "2026-12-01T09:40:00", direction=Direction.SHORT)}
        tracker, n, _ = await _restore(rows, [_stop("SL-S", EVWAP, action="BUY", quantity=40)], -40)
        pos = _leg(tracker, EVWAP)
        assert (n, pos.sl_order_id, pos.quantity, pos.direction) == (1, "SL-S", 40, Direction.SHORT)


# ---------------------------------------------------------------------------
# (d): quantities that do not reconcile are never merged under one tag
# ---------------------------------------------------------------------------


class TestQuantityMismatchIsNotMerged:
    @pytest.mark.asyncio
    async def test_twin_already_closed_restores_the_open_one_under_its_own_tag(self):
        """CAP4 entered later and was stopped out; its entry row still says 50."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP), _stop("SL-CAP4", CAP4, status="complete")]
        tracker, n, _ = await _restore(rows, book, 50)
        assert n == 1
        assert _leg(tracker, CAP4) is None
        assert (_leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == ("SL-EVWAP", 50)

    @pytest.mark.asyncio
    async def test_partial_exit_split_by_each_tags_own_stop_quantity(self):
        """EVWAP sold 20 of 50 (its stop re-placed for 30); entries say 50 + 40, broker 70."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=30), _stop("SL-CAP4", CAP4, quantity=40)]
        tracker, n, _ = await _restore(rows, book, 70)
        assert n == 2
        assert (_leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == ("SL-EVWAP", 30)
        assert (_leg(tracker, CAP4).sl_order_id, _leg(tracker, CAP4).quantity) == ("SL-CAP4", 40)

    @pytest.mark.asyncio
    async def test_unreconcilable_position_is_left_untracked_and_flagged(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=50)]  # 50 != broker 70: no exact split
        tracker, n, unmatched = await _restore(rows, book, 70)
        assert n == 0
        assert _leg(tracker, EVWAP) is None and _leg(tracker, CAP4) is None
        assert unmatched == [(SYM, 70)]


# ---------------------------------------------------------------------------
# (c): one tag's exit cancels only its own stop
# ---------------------------------------------------------------------------


class TestExitCancelsOnlyItsOwnStop:
    @pytest.mark.asyncio
    async def test_cancel_before_exit_leaves_the_other_tags_stop_working(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP), _stop("SL-CAP4", CAP4)]
        tracker, _n, _ = await _restore(rows, book, 100)
        live = {"SL-EVWAP", "SL-CAP4"}

        async def cancel(order_id, _strategy):
            live.discard(order_id)
            return True

        async def read_book():
            return [
                dict(r, order_status="trigger pending" if r["orderid"] in live else "cancelled")
                for r in book
            ]

        with (
            patch.object(main, "cancel_order", side_effect=cancel) as cancel_mock,
            patch.object(main, "fetch_orderbook", side_effect=read_book),
            patch.object(main, "fetch_order_status", AsyncMock(return_value="cancelled")),
            patch("signal_engine.engine.executor.asyncio.sleep", AsyncMock()),
        ):
            ok = await main._cancel_sl_before_exit(_leg(tracker, EVWAP))
        assert ok is True
        assert {c.args[0] for c in cancel_mock.call_args_list} == {"SL-EVWAP"}
        assert live == {"SL-CAP4"}


# ---------------------------------------------------------------------------
# (e): a stop fill books the leg that owns the stop, with that leg's quantity
# ---------------------------------------------------------------------------


class _Cfg:
    tracker_guard2_timeout_minutes = 10
    tracker_min_position_age_seconds = 0
    max_trades_per_day = 8


class TestStopFillBooksTheOwningLeg:
    @pytest.mark.asyncio
    async def test_a_fill_of_one_tags_stop_closes_that_leg_only(self):
        rows = {
            (SYM, EVWAP): _entry(60, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=60), _stop("SL-CAP4", CAP4, quantity=40)]
        tracker, n, _ = await _restore(rows, book, 100)
        assert n == 2
        booked = []

        async def book_close(key, pos, _age, _settings, _entry=None):
            booked.append((pos.strategy, pos.quantity))
            return True

        async def fill(order_id, _strategy, max_attempts=3):
            return 693.0 if order_id == "SL-CAP4" else None  # only CAP4's stop has filled

        shared_row = {SYM: BookEntry(60, 693.0)}  # the netted row still holds EVWAP's 60
        with (
            patch("signal_engine.engine.tracker.fetch_order_fill_price", side_effect=fill),
            patch.object(tracker, "_book_broker_close", side_effect=book_close),
        ):
            for strategy in (EVWAP, CAP4):
                pos = _leg(tracker, strategy)
                await tracker._check_one_position(
                    tracker._key(SYM, strategy), pos, shared_row, _Cfg()
                )
        assert booked == [(CAP4, 40)]
        assert _leg(tracker, CAP4) is None
        assert _leg(tracker, EVWAP) is not None and _leg(tracker, EVWAP).quantity == 60


# ---------------------------------------------------------------------------
# Review round: a closed twin, genuine ambiguity, partly filled stops, single-leg pins
# ---------------------------------------------------------------------------


@contextmanager
def _logged(level="WARNING"):
    """(level name, message) of every loguru record at `level` or above inside the block."""
    records: list = []
    handler = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])), level=level
    )
    try:
        yield records
    finally:
        logger.remove(handler)


def _untagged(order_id, action="SELL", quantity=50):
    return {k: v for k, v in _stop(order_id, "", action, quantity).items() if k != "strategy"}


class TestClosedTwinIsNotACandidate:
    @pytest.mark.asyncio
    async def test_closed_twin_with_a_different_quantity_restores_the_live_leg(self):
        """EVWAP entered 50 and closed; CAP4 holds 70 with an untagged stop. HEAD restored CAP4
        at 70 (unique quantity match); it must not be left untracked."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(70, "2026-12-01T09:45:00"),
        }
        tracker, n, unmatched = await _restore(
            rows, [_untagged("SL-U", quantity=70)], 70, open_legs=[CAP4]
        )
        assert (n, unmatched) == (1, [])
        assert _leg(tracker, EVWAP) is None
        pos = _leg(tracker, CAP4)
        assert (pos.quantity, pos.sl_order_id, pos.direction) == (70, "SL-U", Direction.LONG)

    @pytest.mark.asyncio
    async def test_unique_quantity_match_when_trades_db_shows_neither_open(self):
        """No stop of its own on either side and no open-leg view: the old unique
        quantity+direction rule still restores CAP4 at 70."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(70, "2026-12-01T09:45:00"),
        }
        tracker, n, unmatched = await _restore(rows, [], 70)
        assert (n, unmatched) == (1, [])
        assert _leg(tracker, EVWAP) is None
        assert (_leg(tracker, CAP4).quantity, _leg(tracker, CAP4).sl_order_id) == (70, "")

    @pytest.mark.asyncio
    async def test_closed_twin_with_the_same_quantity_restores_the_one_trades_db_shows_open(self):
        """EVWAP (the later entry) closed its 50; CAP4 holds 50. The leg trades.db shows open
        is restored; HEAD took the later entry, EVWAP, by executed_at."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:45:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:40:00"),
        }
        tracker, n, unmatched = await _restore(rows, [], 50, open_legs=[CAP4])
        assert (n, unmatched) == (1, [])
        assert _leg(tracker, EVWAP) is None
        assert (_leg(tracker, CAP4).quantity, _leg(tracker, CAP4).sl_order_id) == (50, "")


class TestGenuineAmbiguity:
    @pytest.mark.asyncio
    async def test_two_live_candidates_without_own_stops_are_left_untracked_and_flagged(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        with _logged("CRITICAL") as records:
            tracker, n, unmatched = await _restore(rows, [], 70, open_legs=[EVWAP, CAP4])
        assert (n, unmatched) == (0, [(SYM, 70)])
        assert _leg(tracker, EVWAP) is None and _leg(tracker, CAP4) is None
        assert any(SYM in msg and "not tracked" in msg for _lvl, msg in records)

    @pytest.mark.asyncio
    async def test_same_quantity_twins_both_open_are_left_untracked(self):
        """Both 50, both open in trades.db, broker 50, no stops: nothing tells them apart."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        tracker, n, unmatched = await _restore(rows, [], 50, open_legs=[EVWAP, CAP4])
        assert (n, unmatched) == (0, [(SYM, 50)])


class TestOwnedStopDetails:
    @pytest.mark.asyncio
    async def test_short_side_two_tags_each_with_its_own_stop(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00", direction=Direction.SHORT),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00", direction=Direction.SHORT),
        }
        book = [
            _stop("SL-EVWAP", EVWAP, action="BUY", quantity=30),
            _stop("SL-CAP4", CAP4, action="BUY", quantity=40),
            _stop("SL-EVWAP-SELL", EVWAP, action="SELL", quantity=30),  # entry side: not a stop
        ]
        tracker, n, _ = await _restore(rows, book, -70)
        assert n == 2
        evwap, cap4 = _leg(tracker, EVWAP), _leg(tracker, CAP4)
        assert (evwap.sl_order_id, evwap.quantity, evwap.direction) == (
            "SL-EVWAP",
            30,
            Direction.SHORT,
        )
        assert (cap4.sl_order_id, cap4.quantity, cap4.direction) == ("SL-CAP4", 40, Direction.SHORT)

    @pytest.mark.asyncio
    async def test_partially_filled_own_stop_counts_for_its_pending_quantity(self):
        """EVWAP's stop for 50 filled 30 (20 pending); CAP4 holds 40; broker 60."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        partial = dict(
            _stop("SL-EVWAP", EVWAP, quantity=50, status="partially filled"), pending_quantity=20
        )
        book = [partial, _stop("SL-CAP4", CAP4, quantity=40)]
        tracker, n, unmatched = await _restore(rows, book, 60)
        assert (n, unmatched) == (2, [])
        assert (_leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == ("SL-EVWAP", 20)
        assert (_leg(tracker, CAP4).sl_order_id, _leg(tracker, CAP4).quantity) == ("SL-CAP4", 40)

    @pytest.mark.asyncio
    async def test_a_tag_that_prefixes_another_does_not_take_its_stop(self):
        """EVWAP-EARLY-PY is a prefix of EVWAP-EARLY-PY-CAP4; only CAP4's stop exists."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        tracker, n, _ = await _restore(rows, [_stop("SL-CAP4", CAP4)], 100)
        assert n == 2
        assert _leg(tracker, EVWAP).sl_order_id == ""
        assert _leg(tracker, CAP4).sl_order_id == "SL-CAP4"

    @pytest.mark.asyncio
    async def test_multi_leg_book_with_untagged_stops_keeps_the_first_leg_rule(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        tracker, n, _ = await _restore(rows, [_untagged("SL-U1"), _untagged("SL-U2")], 100)
        assert n == 2
        assert _leg(tracker, EVWAP).sl_order_id == "SL-U2"  # oldest leg, last working stop
        assert _leg(tracker, CAP4).sl_order_id == ""


class TestSingleTagStopNotBorrowed:
    """Two single-leg cases where the old code took the symbol's last working stop and the
    new code leaves the id blank (the poll loop's missing-stop retry places a fresh one)."""

    @pytest.mark.asyncio
    async def test_only_working_stop_carries_another_tag(self):
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        with _logged() as records:
            tracker, n, _ = await _restore(rows, [_stop("SL-CAP4", CAP4)], 50)
        assert (n, _leg(tracker, EVWAP).sl_order_id, _leg(tracker, EVWAP).quantity) == (1, "", 50)
        assert any("of its own" in msg and EVWAP in msg for _lvl, msg in records)

    @pytest.mark.asyncio
    async def test_own_stop_on_the_entry_side_is_not_taken_and_is_reported_missing(self):
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        with _logged() as records:
            tracker, n, _ = await _restore(rows, [_stop("SL-X", EVWAP, action="BUY")], 50)
        assert (n, _leg(tracker, EVWAP).sl_order_id) == (1, "")
        assert any("no working stop order found" in msg and SYM in msg for _lvl, msg in records)


# ---------------------------------------------------------------------------
# Review round 2: no live leg HEAD tracked is left untracked
# ---------------------------------------------------------------------------


class TestLiveLegsStayTrackedAfterAClosedTwinIsDropped:
    @pytest.mark.asyncio
    async def test_live_entries_that_add_up_after_a_closed_twin_is_dropped_are_split(self):
        """EVWAP 50 and ORB-PY 20 open, CAP4 30 closed, broker 70, no stops. HEAD tracked the
        whole 70 under one tag; it must not be left untracked, and each live leg keeps its own."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(30, "2026-12-01T09:45:00"),
            (SYM, ORB_PY): _entry(20, "2026-12-01T09:50:00"),
        }
        tracker, n, unmatched = await _restore(rows, [], 70, open_legs=[EVWAP, ORB_PY])
        assert (n, unmatched) == (2, [])
        assert _leg(tracker, CAP4) is None
        assert _leg(tracker, EVWAP).quantity == 50
        assert _leg(tracker, ORB_PY).quantity == 20


class TestUniqueQuantityRuleWithUnreconciledOwnStops:
    @pytest.mark.asyncio
    async def test_stale_own_stop_quantity_still_restores_the_unique_quantity_match(self):
        """EVWAP entered 50 (= broker) and its own stop still says 30; CAP4 entered 40. The stop
        quantities do not add up, but only EVWAP's entry matches: HEAD tracked EVWAP at 50 with
        its stop, and so must this."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=30)]
        tracker, n, unmatched = await _restore(rows, book, 50, open_legs=[EVWAP, CAP4])
        assert (n, unmatched) == (1, [])
        assert _leg(tracker, CAP4) is None
        assert (_leg(tracker, EVWAP).quantity, _leg(tracker, EVWAP).sl_order_id) == (50, "SL-EVWAP")

    @pytest.mark.asyncio
    async def test_unique_match_never_takes_another_strategys_stop(self):
        """CAP4's own stop (30) does not explain the broker's 50; EVWAP's entry does. EVWAP is
        restored with no stop id, never CAP4's."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-CAP4", CAP4, quantity=30)]
        tracker, n, _ = await _restore(rows, book, 50, open_legs=[EVWAP, CAP4])
        assert n == 1 and _leg(tracker, CAP4) is None
        assert (_leg(tracker, EVWAP).quantity, _leg(tracker, EVWAP).sl_order_id) == (50, "")

    @pytest.mark.asyncio
    async def test_unreconciled_own_stops_and_no_unique_match_stay_untracked(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP, quantity=30)]
        tracker, n, unmatched = await _restore(rows, book, 70, open_legs=[EVWAP, CAP4])
        assert (n, unmatched) == (0, [(SYM, 70)])

    @pytest.mark.asyncio
    async def test_equal_quantity_twins_with_only_an_untagged_stop_stay_untracked(self):
        """Deliberate difference from HEAD, which gave the whole position to the later entry
        (CAP4) by timestamp: nothing says which strategy holds it, so it is not guessed."""
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        tracker, n, unmatched = await _restore(
            rows, [_untagged("SL-U1")], 50, open_legs=[EVWAP, CAP4]
        )
        assert (n, unmatched) == (0, [(SYM, 50)])


class TestOrphanOwnedStopIsReported:
    @pytest.mark.asyncio
    async def test_other_strategys_stop_on_a_restored_symbol_is_logged_critical(self):
        rows = {(SYM, EVWAP): _entry(50, "2026-12-01T09:40:00")}
        with _logged("CRITICAL") as records:
            tracker, n, _ = await _restore(rows, [_stop("SL-CAP4", CAP4, quantity=50)], 50)
        assert (n, _leg(tracker, EVWAP).sl_order_id) == (1, "")
        assert any(
            "SL-CAP4" in msg
            and SYM in msg
            and CAP4 in msg
            and "qty 50" in msg
            and "Cancel it at the broker or check the strategy it belongs to" in msg
            for _lvl, msg in records
        )

    @pytest.mark.asyncio
    async def test_owned_and_untagged_stops_are_not_reported(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(50, "2026-12-01T09:45:00"),
        }
        book = [_stop("SL-EVWAP", EVWAP), _stop("SL-CAP4", CAP4), _untagged("SL-U")]
        with _logged("CRITICAL") as records:
            _tracker, n, _ = await _restore(rows, book, 100)
        assert n == 2
        assert not any("Cancel it at the broker" in msg for _lvl, msg in records)


class TestAmbiguousPositionsReportedUnderTheirOwnCause:
    @pytest.mark.asyncio
    async def test_ambiguous_symbol_is_collected_and_not_called_missing(self):
        rows = {
            (SYM, EVWAP): _entry(50, "2026-12-01T09:40:00"),
            (SYM, CAP4): _entry(40, "2026-12-01T09:45:00"),
        }
        ambiguous: set = set()
        _tracker, n, unmatched = await _restore(
            rows, [], 70, open_legs=[EVWAP, CAP4], ambiguous_symbols=ambiguous
        )
        assert (n, unmatched, ambiguous) == (0, [(SYM, 70)], {SYM})
        # Fix round 3: the RESTART summary lines are WARNING (was CRITICAL): they only aggregate
        # rows already reported individually.
        with _logged("WARNING") as records:
            startup._log_unmatched_positions(unmatched + [("SBIN", 40)], ambiguous)
        missing = [m for _lvl, m in records if "no entry trade" in m]
        several = [m for _lvl, m in records if "several strategies" in m]
        assert len(missing) == 1 and "SBIN +40" in missing[0] and SYM not in missing[0]
        assert len(several) == 1 and f"{SYM} +70" in several[0] and "SBIN" not in several[0]
