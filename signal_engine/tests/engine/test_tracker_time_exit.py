"""Time exit: CNC awareness and broker close verification."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine.strategies import ORB, RSI_TP_MR
from signal_engine.engine.tracker import PositionTracker

_IST = timezone(timedelta(hours=5, minutes=30))
_AGED = datetime.now(_IST) - timedelta(minutes=5)  # past Guard 1 (30s min age)

from signal_engine.tests.tracker_fixtures import _make_engine, _make_position


async def _fake_close(self, strategy, symbols, only_key=None):
    """_close_strategy stand-in that counts as one exit sent (checkpoint 4: a leg with no exit
    attempt and no reason is a blocked leg, never read as closed from a flat row)."""
    self._eod_attempt_keys.add(only_key)


class TestTimeExitCncAwareness:
    """time_exit_all() should only close MIS positions, not CNC swing positions."""

    @pytest.mark.asyncio
    async def test_time_exit_skips_cnc_positions(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 2
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))
        tracker.register(_make_position(symbol="HDFCBANK", strategy=RSI_TP_MR, product="CNC"))

        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", _fake_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        # CNC position should survive time exit
        assert tracker.tracked_count == 1
        assert tracker.find_position("HDFCBANK", RSI_TP_MR) is not None

    @pytest.mark.asyncio
    async def test_time_exit_closes_all_mis_positions(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 2
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))
        tracker.register(_make_position(symbol="TCS", strategy=ORB, product="MIS"))

        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", _fake_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        assert tracker.tracked_count == 0

    @pytest.mark.asyncio
    async def test_time_exit_loss_is_recorded_on_risk_engine(self):
        """A losing time-exit must count toward the risk engine's daily loss counter.

        Regression: _book_one_time_exit previously called record_close(pnl=0.0, ...)
        unconditionally, a leftover from before per-position P&L was computed at all —
        so a real time-exit loss never reached daily_realised_loss and the daily loss
        limit circuit breaker could not see it.
        """
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", _fake_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=-500.0),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        assert engine._state(ORB).daily_realised_loss == pytest.approx(500.0)
        assert engine.open_positions_for(ORB) == 0


def _one_exit_sent(tracker):
    """A _close_strategy stand-in that records the single exit attempt the EOD pass makes."""
    async def _send(strategy, symbols, only_key=None):
        tracker._eod_attempt_keys.add(only_key)
    return AsyncMock(side_effect=_send)


class TestTimeExitVerification:
    """time_exit_all() sends one exit per leg, reads the position book once, and never retries."""

    @pytest.mark.asyncio
    async def test_confirmed_closed_first_attempt(self):
        """Position confirmed closed on first verification — no retry needed."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        mock_close = AsyncMock()
        mock_cancel = AsyncMock()
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", mock_cancel),
            patch.object(PositionTracker, "_close_strategy", mock_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        # _close_strategy called once — no retry
        assert mock_close.call_count == 1

    @pytest.mark.asyncio
    async def test_no_retry_when_position_still_open(self, logged):
        """Frozen design: broker still shows the position -> ONE exit only, one book read, the
        leg stays tracked and is reported still open (CRITICAL); no second close."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        mock_close = _one_exit_sent(tracker)
        mock_book = AsyncMock(return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 50}])
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", mock_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", mock_book),
            # booking reads the book again for P&L; stub it so the count is the verification's
            patch.object(PositionTracker, "_book_time_exit_trades", new_callable=AsyncMock),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        assert mock_close.call_count == 1  # no retry
        assert mock_book.await_count == 1  # one final verification
        assert tracker.tracked_count == 1  # nothing booked closed, nothing removed
        assert logged.count("EOD still open", "CRITICAL") == 1

    @pytest.mark.asyncio
    async def test_failure_logged_once_and_never_retried_when_position_stays_open(self, logged):
        """A CRITICAL line names the position that remains open; no retry, no 'FAILED to close' loop."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        mock_close = _one_exit_sent(tracker)
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", mock_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock,
                  return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": 50}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await tracker.time_exit_all()

        assert mock_close.call_count == 1  # one attempt, then it reports and stops
        assert logged.count("EOD still open", "CRITICAL") == 1
        assert logged.count("Time exit: FAILED to close RELIANCE", "ERROR") == 0

    @pytest.mark.asyncio
    async def test_api_error_is_unverifiable_and_the_leg_stays_tracked(self, logged):
        """Verification API error (None) is NOT read as closed: the leg is reported unverifiable
        (CRITICAL) and stays tracked. No retry."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        mock_close = _one_exit_sent(tracker)
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", mock_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=None),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("asyncio.sleep", new_callable=AsyncMock)
        ):
            await tracker.time_exit_all()

        assert mock_close.call_count == 1
        assert tracker.tracked_count == 1
        assert logged.count("EOD unverifiable", "CRITICAL") == 1


class TestTimeExitVerificationReadings:
    """The final position-book read must tell a one-share remainder from an API error.

    fetch_open_position returned -1 for an API error, so a real one-share short still open after
    the square-off (net -1) was read as an error and counted as closed. The EOD pass reads the
    position book once and classifies every leg: partial, reversal, unverifiable, never "closed".
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remaining,marker", [(1, "EOD partial"), (-1, "REVERSAL")])
    async def test_a_one_share_remainder_is_reported_not_read_as_an_error_or_flat(self, logged, remaining, marker):
        """A one-share broker row is a real reading: 1 of 50 long is partial, -1 against a long
        leg is a reversal; neither is closed and neither is retried."""
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        mock_close = _one_exit_sent(tracker)
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", mock_close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock,
                  return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": remaining}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await tracker.time_exit_all()

        assert mock_close.call_count == 1  # no retry
        assert tracker.tracked_count == 1
        assert logged.count(marker, "CRITICAL") == 1

    @pytest.mark.asyncio
    async def test_an_unreadable_position_is_reported_not_silently_counted_closed(self, logged):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="RELIANCE", strategy=ORB, product="MIS"))

        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", new_callable=AsyncMock),
            patch.object(PositionTracker, "_close_strategy", _one_exit_sent(tracker)),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock,
                  return_value=[{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": "junk"}]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await tracker.time_exit_all()

        # Frozen design: an unreadable row is "unverifiable": the leg is not booked closed (still
        # tracked), one CRITICAL line says so, and the real booking path runs without raising.
        assert tracker._positions
        assert tracker._positions[next(iter(tracker._positions))].symbol == "RELIANCE"
        assert tracker.tracked_count == 1
        assert logged.count("EOD unverifiable", "CRITICAL") == 1
