"""Close detection: the three guards, batch polling, orphan handling, OCO."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine.strategies import ORB
from signal_engine.engine.tracker import PositionTracker, TrackedPosition

_IST = timezone(timedelta(hours=5, minutes=30))
_AGED = datetime.now(_IST) - timedelta(minutes=5)  # past Guard 1 (30s min age)

from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position


class TestTrackerCheckPositions:
    @pytest.mark.asyncio
    async def test_position_still_open(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position())

        book = [{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 50, "pnl": 0}]
        with patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=book):
            await tracker.check_positions()
            assert tracker.tracked_count == 1
            assert engine.open_positions_for(ORB) == 1

    @pytest.mark.asyncio
    async def test_position_closed_with_profit(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0
        tracker.register(_make_position())

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
        ):
            await tracker.check_positions()
            assert tracker.tracked_count == 0
            assert engine.open_positions_for(ORB) == 0
            assert engine._state(ORB).daily_realised_loss == 0.0  # profit, no loss recorded

    @pytest.mark.asyncio
    async def test_position_closed_with_loss(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0
        tracker.register(_make_position())

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
        ):
            await tracker.check_positions()
            assert tracker.tracked_count == 0
            assert engine.open_positions_for(ORB) == 0
            assert engine._state(ORB).daily_realised_loss == 500.0  # lost 500

    @pytest.mark.asyncio
    async def test_api_error_skips_cycle(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position())

        with patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=None):
            await tracker.check_positions()
            assert tracker.tracked_count == 1  # not removed
            assert engine.open_positions_for(ORB) == 1  # unchanged

    @pytest.mark.asyncio
    async def test_ghost_close_mid_morning_does_not_send_day_summary(self):
        """Ghost-close before the 30-min EOD window must NOT trigger send_day_summary.

        Positionbook momentarily returns qty=0 mid-morning (10:46 scenario).
        The time-exit scheduler will send the real summary at 3 PM.
        """
        _IST = timezone(timedelta(hours=5, minutes=30))
        fake_now = datetime.now(_IST).replace(hour=10, minute=46, second=0, microsecond=0)
        entry_time = fake_now - timedelta(hours=1)  # entered at 09:46

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0
        tracker.register(_make_position(entry_time=entry_time))
        tracker.send_day_summary = AsyncMock()

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
            patch("signal_engine.engine.tracker.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fake_now
            await tracker.check_positions()

        tracker.send_day_summary.assert_not_called()

    @pytest.mark.asyncio
    async def test_legitimate_close_near_eod_sends_day_summary(self):
        """Last position closing after 14:30 (within 30 min of 15:00) triggers summary."""
        _IST = timezone(timedelta(hours=5, minutes=30))
        fake_now = datetime.now(_IST).replace(hour=14, minute=45, second=0, microsecond=0)
        entry_time = fake_now - timedelta(hours=4)  # entered at ~10:45

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0
        tracker.register(_make_position(entry_time=entry_time))
        tracker.send_day_summary = AsyncMock()

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
            patch("signal_engine.engine.tracker.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = fake_now
            await tracker.check_positions()

        tracker.send_day_summary.assert_called_once()


class TestMaybeSendDaySummarySharedGate:
    """maybe_send_day_summary() is the one gate every full-close path now shares —
    the polling path via _maybe_send_day_summary, and the signal-driven SL-HIT
    reconcile / full TP exit / invalid-partial-conversion paths in main.py directly.

    Regression: those main.py paths used to call send_day_summary() unconditionally
    whenever the position book emptied, with no time-of-day check. Since
    send_day_summary() is one-shot (guarded by _day_summary_sent), a genuine SL/TP
    exit that happened to empty the book mid-morning — while the entry window and
    max_trades_per_day still had room — would send an incomplete summary and then
    permanently suppress the real end-of-day one, even though every later trade kept
    updating the in-memory counters correctly.
    """

    @pytest.mark.asyncio
    async def test_open_positions_skip_entirely(self):
        engine = _make_engine()
        tracker = PositionTracker(engine)
        tracker.register(_make_position())
        tracker.send_day_summary = AsyncMock()

        await tracker.maybe_send_day_summary()

        tracker.send_day_summary.assert_not_called()

    @pytest.mark.asyncio
    async def test_mid_morning_close_does_not_send_yet(self):
        """A signal-driven full exit at 10:46 with the book now empty must NOT send —
        trading could still continue for the rest of the session."""
        fake_now = datetime.now(_IST).replace(hour=10, minute=46, second=0, microsecond=0)
        engine = _make_engine()
        tracker = PositionTracker(engine)
        tracker.send_day_summary = AsyncMock()

        with patch("signal_engine.engine.tracker.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            await tracker.maybe_send_day_summary()

        tracker.send_day_summary.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_near_eod_sends(self):
        """The same empty-book condition at 14:45 (within 30 min of 15:00) does send."""
        fake_now = datetime.now(_IST).replace(hour=14, minute=45, second=0, microsecond=0)
        engine = _make_engine()
        tracker = PositionTracker(engine)
        tracker.send_day_summary = AsyncMock()

        with patch("signal_engine.engine.tracker.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            await tracker.maybe_send_day_summary()

        tracker.send_day_summary.assert_called_once()


class TestOCOCancellation:
    def _make_bracket_position(self, **overrides) -> TrackedPosition:
        defaults = {
            "symbol": "RELIANCE",
            "strategy": "ORB",
            "exchange": "NSE",
            "product": "MIS",
            "entry_price": 2500.0,
            "fill_price": 2500.0,  # confirmed fill bypasses Guard 2 (order status check)
            "quantity": 50,
            "sl": 2485.0,
            "tp": 2540.0,
            "entry_order_id": "ENTRY001",
            "sl_order_id": "SL001",
            "entry_time": _AGED,
        }
        defaults.update(overrides)
        return TrackedPosition(**defaults)

    @pytest.mark.asyncio
    async def test_position_with_bracket_ids_stored(self):
        engine = _make_engine()
        tracker = PositionTracker(engine)
        pos = self._make_bracket_position()
        tracker.register(pos)
        key = "RELIANCE:ORB"
        assert tracker._positions[key].sl_order_id == "SL001"

    @pytest.mark.asyncio
    async def test_sl_triggered_position_closed(self):
        """When position closes with loss (SL triggered), position is removed from tracker."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = self._make_bracket_position()
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-500.0),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        assert engine.open_positions_for(ORB) == 0

    @pytest.mark.asyncio
    async def test_tp_triggered_position_closed(self):
        """When position closes with profit (TP hit), position is removed from tracker."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = self._make_bracket_position()
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        assert engine.open_positions_for(ORB) == 0

    @pytest.mark.asyncio
    async def test_cancel_fails_gracefully(self):
        """Cancel failure must not raise; position still removed."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = self._make_bracket_position()
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=False),
        ):
            # Must not raise
            await tracker.check_positions()

        assert tracker.tracked_count == 0

    @pytest.mark.asyncio
    async def test_no_bracket_ids_no_cancel(self):
        """Position without bracket IDs should not attempt cancellation."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position()  # no bracket IDs
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock) as mock_cancel,
        ):
            await tracker.check_positions()

        mock_cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_exception_does_not_propagate(self):
        """Exception in cancel_order must be caught gracefully."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = self._make_bracket_position()
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, side_effect=Exception("network down")),
        ):
            # Must not raise
            await tracker.check_positions()

        assert tracker.tracked_count == 0


class TestBatchPositionCheck:
    """Polling optimization: one positionbook call replaces N individual openposition calls."""

    @pytest.mark.asyncio
    async def test_batch_check_absent_row_with_unexecuted_stop_stays_tracked(self):
        """E-02: a symbol missing from the positionbook is NOT proof of a close.

        Flattrade returns an empty book as success for a failed read. With the stop not
        executed, the position stays tracked and its stop is not cancelled.
        """
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(symbol="RELIANCE", strategy=ORB, fill_price=2500.0)
        pos.sl_order_id = "SL_LIVE"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="open"),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-200.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock) as mock_cancel,
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 1
        assert engine.open_positions_for(ORB) == 1
        mock_cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_check_absent_row_with_executed_stop_is_closed(self):
        """E-02 counterpart: a symbol missing from the positionbook whose stop is `complete`
        is a real close (the sandbox drops a row closed at exactly zero P&L)."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(symbol="RELIANCE", strategy=ORB, fill_price=2500.0)
        pos.sl_order_id = "SL_FILLED"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="complete"),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-200.0),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        assert engine.open_positions_for(ORB) == 0

    @pytest.mark.asyncio
    async def test_batch_check_position_still_open(self):
        """Positionbook returns qty>0 for tracked symbol -> still open."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB))

        positionbook = [
            {"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 50, "pnl": 100.0},
        ]
        with patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=positionbook):
            await tracker.check_positions()

        assert tracker.tracked_count == 1
        assert engine.open_positions_for(ORB) == 1

    @pytest.mark.asyncio
    async def test_batch_check_multiple_positions_mixed(self):
        """Mix of open and closed positions in a single positionbook call."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 2
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB))
        tracker.register(_make_position(symbol="TCS", strategy=ORB))

        # TCS still open (qty=10), RELIANCE closed (row with qty 0)
        positionbook = [
            {"symbol": "TCS", "exchange": "NSE", "product": "MIS", "quantity": 10, "pnl": 50.0},
            {"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0},
        ]
        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=positionbook),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-100.0),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 1  # only TCS remains
        assert engine.open_positions_for(ORB) == 1

    @pytest.mark.asyncio
    async def test_batch_check_api_error_skips_cycle(self):
        """If positionbook returns None (API error), skip entire cycle."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position())

        with patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=None):
            await tracker.check_positions()

        assert tracker.tracked_count == 1  # nothing removed
        assert engine.open_positions_for(ORB) == 1

    @pytest.mark.asyncio
    async def test_batch_check_zero_qty_in_book_means_closed(self):
        """Positionbook may return the symbol with qty=0 (explicitly closed)."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB))

        positionbook = [
            {"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0, "pnl": -150.0},
        ]
        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=positionbook),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-150.0),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0

    @pytest.mark.asyncio
    async def test_single_api_call_for_all_positions(self):
        """Verify only 1 positionbook call is made regardless of position count."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 3
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB))
        tracker.register(_make_position(symbol="TCS", strategy=ORB))
        tracker.register(_make_position(symbol="INFY", strategy=ORB))

        positionbook = [
            {"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 50, "pnl": 0},
            {"symbol": "TCS", "exchange": "NSE", "product": "MIS", "quantity": 10, "pnl": 0},
            {"symbol": "INFY", "exchange": "NSE", "product": "MIS", "quantity": 20, "pnl": 0},
        ]
        mock_pb = AsyncMock(return_value=positionbook)
        with patch("signal_engine.engine.tracker.fetch_positionbook", mock_pb):
            await tracker.check_positions()

        # Exactly 1 API call, not 3
        mock_pb.assert_called_once()


class TestOrphanSlCancel:
    """Orphaned SL orders must be cancelled when a position is released as orphan."""

    @pytest.mark.asyncio
    async def test_guard2_immediate_rejection_cancels_sl(self):
        """Guard 2: broker returns 'rejected' -> slot released AND orphaned SL cancelled."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(fill_price=0.0, entry_order_id="ENTRY_REJ")
        pos.sl_order_id = "SL_ORPHAN_REJ"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="rejected"),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[{"orderid": "ENTRY_REJ", "filled_quantity": 0}]),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True) as mock_cancel
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        mock_cancel.assert_awaited_once_with("SL_ORPHAN_REJ", pos.strategy)

    @pytest.mark.asyncio
    async def test_a_released_orphan_is_logged_at_error(self):
        """Releasing a rejected entry leaves no trade record: the line that says so is ERROR."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(fill_price=0.0, entry_order_id="ENTRY_LOG")
        pos.sl_order_id = "SL_LOG"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="rejected"),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[{"orderid": "ENTRY_LOG", "filled_quantity": 0}]),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True),
            capturing() as logs,
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        assert logs.has("ORPHANED POSITION", "ERROR")
        assert logs.has("entry ENTRY_LOG released, no trade recorded", "ERROR")

    @pytest.mark.asyncio
    async def test_guard3_zero_pnl_with_no_order_to_ask_about_is_unknown_and_kept(self):
        """INVERTED (BUG-084): was test_guard3_zero_pnl_cancels_sl, which released the orphan and
        cancelled its SL when the fill could not be confirmed (no entry order id). With no order
        to read the filled quantity of, the fill is UNKNOWN, never zero: the position stays
        tracked, its stop is NOT cancelled, CRITICAL is logged and the registry key is kept.
        The readable-zero release is in test_bug084_corrections.py."""
        from signal_engine.engine import executor

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(fill_price=0.0, entry_order_id="")
        pos.sl_order_id = "SL_ORPHAN_G3"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="complete"),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True) as mock_cancel,
            capturing() as logs,
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 1
        mock_cancel.assert_not_awaited()
        assert logs.has("NOT releasing as an orphan", "CRITICAL")
        assert ("RELIANCE", "NSE") in executor.UNRESOLVED_BROKER_IDENTITIES
        executor.UNRESOLVED_BROKER_IDENTITIES.discard(("RELIANCE", "NSE"))
        executor.UNRESOLVED_MANUAL_KEYS.discard(("RELIANCE", "NSE"))

    @pytest.mark.asyncio
    async def test_a_complete_entry_closed_at_break_even_is_not_an_orphan(self):
        """E-20: an entry the broker reports complete did fill. A zero-P&L close (break-even
        stop-out) is a real close, not a rejected order: the risk slot is not released as a
        rejection and the position is not flagged as an execution issue."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(fill_price=0.0, entry_order_id="ENTRY_BE")
        pos.sl_order_id = "SL_BE"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="complete"),
            patch("signal_engine.engine.tracker.fetch_order_fill_price", new_callable=AsyncMock, return_value=None),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True),
            capturing() as logs,
        ):
            await tracker.check_positions()

        assert not logs.has("ORPHANED POSITION", "ERROR")  # not released as an orphan
        assert tracker.tracked_count == 0  # booked as a real close
        assert pos.fill_price == pos.entry_price

    @pytest.mark.asyncio
    async def test_no_sl_order_id_no_cancel_on_orphan(self):
        """Orphan release with no sl_order_id should not attempt cancel."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(fill_price=0.0, entry_order_id="ENTRY_NOSL")
        pos.sl_order_id = ""
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value="rejected"),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[{"orderid": "ENTRY_NOSL", "filled_quantity": 0}]),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock) as mock_cancel
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 0
        mock_cancel.assert_not_called()


class TestGuard2Timeout:
    """Guard 2 — ambiguous order status — bypasses wait after guard2_timeout_minutes."""

    @pytest.mark.asyncio
    async def test_guard2_waits_when_young_and_status_unknown(self):
        """Position younger than guard2_timeout should keep waiting on unknown order status."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        # entry_time = 5 min ago (passes Guard 1, but < 30 min guard2_timeout)
        pos = _make_position(fill_price=0.0, entry_order_id="ORDER123")
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value=""),
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 1  # still waiting

    @pytest.mark.asyncio
    async def test_guard2_keeps_an_absent_position_when_old_and_status_unknown(self):
        """Position older than guard2_timeout, no position-book row, order status unreadable:
        nothing proves it never traded, so it stays tracked and its stop is not cancelled.
        (Owner decision 2026-11-10: an unknown broker state never cancels a stop or drops a
        position. It used to be released as an orphan.) An explicit rejection still releases
        it: see test_guard2_immediate_rejection_cancels_sl."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0
        old_entry = datetime.now(_IST) - timedelta(minutes=35)  # > 30 min guard2_timeout
        pos = _make_position(fill_price=0.0, entry_order_id="ORDER456", entry_time=old_entry)
        pos.sl_order_id = "SL_ORPHAN"
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value=""),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True) as mock_cancel
        ):
            await tracker.check_positions()

        assert tracker.tracked_count == 1  # kept: unknown is not a rejection
        mock_cancel.assert_not_awaited()  # the stop stays in place

    @pytest.mark.asyncio
    async def test_guard2_processes_real_close_when_position_was_seen_filled(self):
        """Guard 2 timeout with ever_seen_nonzero_qty=True must NOT orphan the position.

        Reproduces the Apr 22 bug: orderstatus API returns '' (500 errors) but the position
        DID appear in positionbook with qty > 0 earlier. The tracker was wrongly releasing
        the slot as an orphan rejection, leaving live unmanaged broker positions.
        """
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 1000.0  # baseline
        old_entry = datetime.now(_IST) - timedelta(minutes=35)  # > 30 min guard2_timeout
        pos = _make_position(fill_price=0.0, entry_order_id="ORDER_REAL", entry_time=old_entry)
        pos.sl_order_id = "SL_REAL"
        pos.ever_seen_nonzero_qty = True  # position WAS confirmed in positionbook
        tracker.register(pos)

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 0}]),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value=""),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock) as mock_cancel,
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=1200.0),
            capturing() as logs,
        ):
            await tracker.check_positions()

        # Must NOT be treated as orphan — slot released via record_close, not record_rejection
        assert not logs.has("ORPHANED POSITION", "ERROR")
        # SL cancel is attempted defensively (2026-09-23 fix) — orderstatus never resolved,
        # so the engine cannot actually know the SL is already gone; cancel_order safely
        # no-ops broker-side if it is. See TestSLCancelledOnBrokerDetectedClose.
        mock_cancel.assert_awaited_once_with("SL_REAL", ORB)
        assert tracker.tracked_count == 0  # position recorded as closed


class TestSLCancelledOnBrokerDetectedClose:
    """2026-09-22: an out-of-band close (OpenAlgo's own catch_up processor force-settling a
    stale MIS position, NOT the engine's own SL/TP order triggering) left the engine's SL-M
    order resting live on the broker with nothing to protect - _record_closed_trade() never
    cancelled it. It sat there for ~4 hours (SBIN, order 26092255072374) until OpenAlgo's own
    EOD squareoff finally cancelled it, and that delayed cancel's margin release then errored
    because the margin had already been freed by the earlier settlement - the one system
    error that day's EOD regression check flagged.
    """

    @pytest.mark.asyncio
    async def test_a_broker_detected_close_cancels_the_resting_sl(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(
            symbol="SBIN", fill_price=800.0, sl_order_id="SL-M-STILL-LIVE", entry_time=_AGED,
        )
        tracker.register(pos)
        # positionbook shows SBIN already flat — settled out-of-band, not via this SL.
        book = [{"symbol": "SBIN", "quantity": 0, "ltp": 810.0, "today_realized_pnl": 100.0}]

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=book),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=100.0),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True) as mock_cancel,
            patch("signal_engine.engine.tracker.db.save_tracker_exit"),
            patch.object(tracker, "_position_too_young", return_value=False),
            patch.object(tracker, "_maybe_send_day_summary", new_callable=AsyncMock),
        ):
            await tracker.check_positions()

        mock_cancel.assert_awaited_once_with("SL-M-STILL-LIVE", ORB)
        assert tracker.tracked_count == 0


class TestFilledSLIsNotCancelled:
    """A normal SL-HIT close: the stop itself filled, so cancelling it only makes OpenAlgo log
    "Cannot cancel order in complete status" on every stop-out."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,expect_cancel", [("complete", False), ("open", True), ("", True)])
    async def test_cancel_only_when_sl_not_complete(self, status, expect_cancel):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker._last_realised_pnl = 0.0
        pos = _make_position(
            symbol="SBIN", fill_price=800.0, sl_order_id="SL-M-1", entry_time=_AGED,
        )
        tracker.register(pos)
        book = [{"symbol": "SBIN", "quantity": 0, "ltp": 790.0, "today_realized_pnl": -100.0}]

        with (
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=book),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-100.0),
            patch("signal_engine.engine.tracker.fetch_order_status", new_callable=AsyncMock, return_value=status),
            patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock, return_value=True) as mock_cancel,
            patch("signal_engine.engine.tracker.db.save_tracker_exit"),
            patch.object(tracker, "_position_too_young", return_value=False),
            patch.object(tracker, "_maybe_send_day_summary", new_callable=AsyncMock),
        ):
            await tracker.check_positions()

        assert mock_cancel.await_count == (1 if expect_cancel else 0)
        assert tracker.tracked_count == 0
