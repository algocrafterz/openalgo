"""Partial exits: quantity resolution and runner SL re-placement."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine.main import (
    _replace_runner_sl,
    compute_next_tp,
    handle_message,
    structural_runner_sl,
)
from signal_engine.engine.models import (
    Direction,
    OrderStatus,
    TradeResult,
    ValidationResult,
    ValidationStatus,
)
from signal_engine.tests.instant_backoff import instant_backoff  # noqa: F401
from signal_engine.tests.pipeline_fixtures import tracker_mock
from signal_engine.engine.tracker import TrackedPosition

pytestmark = pytest.mark.usefixtures("instant_backoff")


@pytest.fixture(autouse=True)
def _accepted_exit_order_is_complete():
    """These tests start from an exit order that traded. The order's price is unreadable in
    them, so since E-03 its status (complete) is what lets the close be booked."""
    with patch("signal_engine.engine.main.fetch_order_status", new_callable=AsyncMock, return_value="complete"):
        yield


class TestPartialExitFlow:
    """Multi-TP partial exit: TP1 exits a fraction of qty, keeps position registered."""

    @pytest.mark.asyncio
    async def test_tp1_exits_partial_qty(self):
        """TP1 with exit_pct=0.5 should exit 50% of position and keep it tracked."""
        mock_signal = MagicMock()
        mock_signal.strategy = "RSI-TP-MR"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "HDFCBANK"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP1"
        mock_signal.exchange = ""
        mock_signal.product = ""
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine") as _mock_risk,
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()) as mock_build_exit,
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_pos = MagicMock()
            mock_pos.symbol = "HDFCBANK"
            mock_pos.strategy = "RSI-TP-MR"
            mock_pos.exchange = "NSE"
            mock_pos.product = "CNC"
            mock_pos.quantity = 100
            mock_pos.entry_price = 0.0
            mock_pos.tp = 0.0  # tp=0 and entry_price=0 skip SL re-placement
            mock_pos.sl_order_id = ""
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1000.0

            # Configure strategy profile: TP1 = 50% exit
            mock_settings.strategy_profiles = {
                "RSI-TP-MR": {"tp_levels": {"TP1": 0.5, "TP2": 1.0}, "product": "CNC"},
            }
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0

            await handle_message("RSI-TP-MR EXIT\nSymbol: HDFCBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

            # Should exit 50 qty (50% of 100), not full 100
            exit_qty = mock_build_exit.call_args.kwargs.get("quantity", mock_build_exit.call_args.args[2] if len(mock_build_exit.call_args.args) > 2 else None)
            assert exit_qty == 50

            # Position should NOT be fully unregistered (partial exit)
            mock_tracker.unregister.assert_not_called()

    @pytest.mark.asyncio
    async def test_tp2_exits_remaining_full_qty(self):
        """TP2 with exit_pct=1.0 should exit remaining qty and unregister position."""
        mock_signal = MagicMock()
        mock_signal.strategy = "RSI-TP-MR"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "HDFCBANK"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP2"
        mock_signal.exchange = ""
        mock_signal.product = ""
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT002", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine") as _mock_risk,
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()) as mock_build_exit,
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_pos = MagicMock()
            mock_pos.symbol = "HDFCBANK"
            mock_pos.strategy = "RSI-TP-MR"
            mock_pos.exchange = "NSE"
            mock_pos.product = "CNC"
            mock_pos.quantity = 50  # remaining after TP1 took 50
            mock_pos.sl_order_id = ""
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1500.0

            mock_settings.strategy_profiles = {
                "RSI-TP-MR": {"tp_levels": {"TP1": 0.5, "TP2": 1.0}, "product": "CNC"},
            }
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0

            await handle_message("RSI-TP-MR EXIT\nSymbol: HDFCBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP2")

            # Full remaining qty exit
            exit_qty = mock_build_exit.call_args.kwargs.get("quantity", mock_build_exit.call_args.args[2] if len(mock_build_exit.call_args.args) > 2 else None)
            assert exit_qty == 50

            # Should be fully unregistered
            mock_tracker.unregister.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_tp_level_exits_full_position(self):
        """EXIT without tp_level (safety EXIT, not TP HIT) should exit full qty."""
        mock_signal = MagicMock()
        mock_signal.strategy = "RSI-TP-MR"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "HDFCBANK"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = None
        mock_signal.exchange = ""
        mock_signal.product = ""
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT003", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine") as _mock_risk,
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()) as mock_build_exit,
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_pos = MagicMock()
            mock_pos.symbol = "HDFCBANK"
            mock_pos.strategy = "RSI-TP-MR"
            mock_pos.exchange = "NSE"
            mock_pos.product = "CNC"
            mock_pos.quantity = 100
            mock_pos.sl_order_id = ""
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1500.0

            mock_settings.strategy_profiles = {
                "RSI-TP-MR": {"tp_levels": {"TP1": 0.5, "TP2": 1.0}, "product": "CNC"},
            }
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0

            await handle_message("RSI-TP-MR EXIT\nSymbol: HDFCBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0")

            # Full qty exit — no tp_level means close everything
            exit_qty = mock_build_exit.call_args.kwargs.get("quantity", mock_build_exit.call_args.args[2] if len(mock_build_exit.call_args.args) > 2 else None)
            assert exit_qty == 100
            mock_tracker.unregister.assert_called_once()

    @pytest.mark.asyncio
    async def test_tp1_partial_exit_row_carries_its_own_pnl_and_fill_price(self):
        """2026-09-22 EOD bug: a partial leg's trades.db row is written by the plain save()
        call in _handle_exit_locked, not by book_close() - it is the only row ever persisted
        for that leg. Before the fix it carried the raw alert's context (empty) and
        result.fill_price (never set for exit orders), so the leg's pnl silently never
        reached trades.db - confirmed live on INFY's 88-share TP1 leg (order
        26092281366297): fill_price=NULL, context={}. save() must see a real pnl/exit_types
        and a non-null fill_price for this leg before it persists.
        """
        mock_signal = MagicMock()
        mock_signal.strategy = "RSI-TP-MR"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "HDFCBANK"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 1027.5  # approx exit price used for the partial leg's fill_price
        mock_signal.tp_level = "TP1"
        mock_signal.exchange = ""
        mock_signal.product = ""
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT004", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine") as _mock_risk,
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=1500.0),
            patch("signal_engine.engine.main.save") as mock_save,
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_pos = MagicMock()
            mock_pos.symbol = "HDFCBANK"
            mock_pos.strategy = "RSI-TP-MR"
            mock_pos.exchange = "NSE"
            mock_pos.product = "CNC"
            mock_pos.quantity = 100
            mock_pos.entry_price = 0.0
            mock_pos.tp = 0.0
            mock_pos.sl_order_id = ""
            mock_pos.sl = 1010.0
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1000.0

            mock_settings.strategy_profiles = {
                "RSI-TP-MR": {"tp_levels": {"TP1": 0.5, "TP2": 1.0}, "product": "CNC"},
            }
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0

            await handle_message("RSI-TP-MR EXIT\nSymbol: HDFCBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

            mock_save.assert_called_once()
            saved_signal, _saved_order, saved_result = mock_save.call_args.args
            assert saved_signal.context == {
                "pnl": 500.0, "exit_types": ["TP1"], "partial": True, "sl_after": 1010.0,
            }
            assert saved_result.fill_price == 1027.5


class TestPartialExitSlReplacement:
    """After partial exit, a new SL-M must be placed for the remaining position qty."""

    def _make_partial_exit_context(self, sl_order_id="SL001", sl_price=2485.0, bracket_enabled=True):
        """Helper: set up mocks for an ORB partial exit scenario."""
        from signal_engine.engine.models import Direction as _Direction

        mock_signal = MagicMock()
        mock_signal.strategy = "ORB"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "RELIANCE"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP1"
        mock_signal.exchange = ""
        mock_signal.product = ""

        mock_pos = MagicMock()
        mock_pos.symbol = "RELIANCE"
        mock_pos.strategy = "ORB"
        mock_pos.exchange = "NSE"
        mock_pos.product = "MIS"
        mock_pos.quantity = 100
        mock_pos.entry_price = 2500.0
        mock_pos.tp = 2525.0  # TP1 price — new SL after partial exit (locks TP1 profit on remaining qty)
        mock_pos.sl = sl_price
        mock_pos.direction = _Direction.LONG
        mock_pos.sl_order_id = sl_order_id

        return mock_signal, mock_pos

    @pytest.mark.asyncio
    async def test_sl_replayed_for_remaining_qty_after_partial_exit(self):
        """After TP1 partial exit (50%), a new SL-M must be placed for remaining 50 shares."""
        from signal_engine.engine.models import Direction as _Direction

        mock_signal, mock_pos = self._make_partial_exit_context(sl_order_id="SL001", sl_price=2485.0)
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
        new_sl_result = TradeResult(order_id="SL002", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=new_sl_result) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 0.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1  # 10% of R below TP1

            await handle_message("ORB EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

        # SL = TP1 - 0.1R = 2525 - 0.1*(2525-2500) = 2525 - 2.5 = 2522.5
        mock_place_sl.assert_called_once()
        call_kwargs = mock_place_sl.call_args.kwargs
        assert call_kwargs["symbol"] == "RELIANCE"
        assert call_kwargs["quantity"] == 50  # remaining after 50% partial exit
        assert call_kwargs["sl_price"] == pytest.approx(2522.5)  # TP1 - 0.1R buffer
        assert call_kwargs["direction"] == _Direction.LONG

        # sl_order_id updated to new SL order
        assert mock_pos.sl_order_id == "SL002"

    @pytest.mark.asyncio
    async def test_sl_falls_back_to_entry_when_tp_missing(self):
        """Defensive: if pos.tp is 0/missing, fall back to entry_price (old breakeven behaviour)."""
        mock_signal, mock_pos = self._make_partial_exit_context(sl_order_id="SL001", sl_price=2485.0)
        mock_pos.tp = 0.0  # simulate missing TP on position (shouldn't happen in practice)
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
        new_sl_result = TradeResult(order_id="SL002", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=new_sl_result) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 0.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1

            await handle_message("ORB EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == 2500.0  # fallback: no buffer when tp=0

    @pytest.mark.asyncio
    async def test_sl_replacement_failure_logs_error(self, logged):
        """If SL re-placement fails after partial exit, the error is logged."""
        mock_signal, mock_pos = self._make_partial_exit_context(sl_order_id="SL001")
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
        failed_sl_result = TradeResult(order_id="", status=OrderStatus.REJECTED, message="margin error")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=failed_sl_result),
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings,
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 0.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1

            await handle_message("ORB EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

        # sl_order_id remains empty — no protection, but position is still tracked
        assert mock_pos.sl_order_id == ""
        assert logged.count("SL re-placement failed for RELIANCE", "ERROR") == 1

    @pytest.mark.asyncio
    async def test_sl_not_replayed_when_bracket_disabled(self):
        """When bracket_enabled=False, no SL re-placement attempt after partial exit."""
        mock_signal, mock_pos = self._make_partial_exit_context(sl_order_id="")
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 0.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = False  # brackets disabled

            await handle_message("ORB EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

        mock_place_sl.assert_not_called()

    @pytest.mark.asyncio
    async def test_runner_sl_buffer_applied_for_short_position(self):
        """SHORT position: runner SL must be TP1 + 0.1R (above TP1, not below)."""
        from signal_engine.engine.models import Direction as _Direction

        mock_signal = MagicMock()
        mock_signal.strategy = "ORB"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "AXISBANK"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP1"
        mock_signal.exchange = ""
        mock_signal.product = ""

        mock_pos = MagicMock()
        mock_pos.symbol = "AXISBANK"
        mock_pos.strategy = "ORB"
        mock_pos.exchange = "NSE"
        mock_pos.product = "MIS"
        mock_pos.quantity = 100
        mock_pos.entry_price = 1100.0   # SHORT: entry above TP
        mock_pos.tp = 1075.0            # TP1 below entry for short (R = 25)
        mock_pos.sl = 1115.0
        mock_pos.direction = _Direction.SHORT
        mock_pos.sl_order_id = "SL001"

        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT001", status=OrderStatus.SUCCESS, message="ok")
        new_sl_result = TradeResult(order_id="SL002", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=500.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=new_sl_result) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 0.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1

            await handle_message("ORB EXIT\nSymbol: AXISBANK\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1")

        # SHORT: TP1 = 1075, entry = 1100, R = 25, buffer = 0.1 * 25 = 2.5
        # new SL = TP1 + buffer = 1075 + 2.5 = 1077.5 (above TP for short = closer to entry)
        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == pytest.approx(1077.5)

    @pytest.mark.asyncio
    async def test_tp15_exits_remaining_and_no_sl_replayed(self):
        """TP1.5 is a full exit of remaining position — no SL re-placement needed."""
        from signal_engine.engine.models import Direction as _Direction

        mock_signal = MagicMock()
        mock_signal.strategy = "ORB"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "RELIANCE"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP1.5"
        mock_signal.exchange = ""
        mock_signal.product = ""

        mock_pos = MagicMock()
        mock_pos.symbol = "RELIANCE"
        mock_pos.strategy = "ORB"
        mock_pos.exchange = "NSE"
        mock_pos.product = "MIS"
        mock_pos.quantity = 50  # remaining after TP1 partial exit
        mock_pos.sl = 2485.0
        mock_pos.direction = _Direction.LONG
        mock_pos.sl_order_id = "SL002"

        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT002", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine") as _mock_risk,
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=1000.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 500.0
            mock_settings.strategy_profiles = {
                "ORB": {"tp_levels": {"TP1": 0.5, "TP1.5": 1.0}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_tracker._positions = {}
            mock_tracker.send_day_summary = AsyncMock()

            await handle_message("ORB EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1.5")

        # Full exit at TP1.5 — position unregistered, no SL re-placement
        mock_tracker.unregister.assert_called_once_with("RELIANCE", "ORB")
        mock_place_sl.assert_not_called()


class TestStructuralRunnerStop:
    """After TP1 the runner's stop belongs at the level that justified the trade, not at a
    fixed fraction of R. The thesis is "price accepted beyond VAH"; if price falls back
    through VAH the thesis is dead. Floored at entry so a booked winner can never turn into
    a loser."""

    def test_long_uses_trigger_level_when_above_entry(self):
        # PVAH 183.83 sits BELOW entry 184.04, so break-even wins.
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=184.04, tp=184.88,
            context={"trigger": "VAH-RT", "pvah": "183.83"},
        ) == 184.04

    def test_long_uses_level_when_it_sits_above_entry(self):
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=184.04, tp=184.88,
            context={"trigger": "VAH-RT", "pvah": "184.50"},
        ) == 184.50

    def test_value_area_families_read_the_p_prefixed_key(self):
        """breakout.pine emits PVAH/PPOC/PVAL while the trigger tag stays bare VAH/POC/VAL.

        Regression for the silent fallback: context["vah"] does not exist on the wire, so
        looking it up dropped every value-area runner onto the TP1-buffer rule.
        """
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=100.0, tp=102.0,
            context={"trigger": "VAH-ACC", "pvah": "101.0"},
        ) == 101.0
        assert structural_runner_sl(
            direction=Direction.SHORT, entry_price=100.0, tp=98.0,
            context={"trigger": "VAL-REJ", "pval": "99.0"},
        ) == 99.0

    def test_bare_family_key_still_resolves_for_pre_rename_alerts(self):
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=100.0, tp=102.0,
            context={"trigger": "VAH-RT", "vah": "101.0"},
        ) == 101.0

    def test_full_alert_context_resolves_the_triggering_family_only(self):
        """The real alert carries all eleven levels; only the trigger's own level is used."""
        ctx = {
            "trigger": "VAL-RT", "score": "8", "rvol": "1.7",
            "orh": "184.20", "orm": "182.75", "orl": "181.30",
            "ibh": "184.60", "ibm": "182.95", "ibl": "181.30",
            "pvah": "183.83", "ppoc": "182.10", "pval": "180.44",
            "pdh": "185.00", "pdl": "179.20",
        }
        assert structural_runner_sl(
            direction=Direction.SHORT, entry_price=181.00, tp=179.50, context=ctx,
        ) == 180.44

    def test_short_floors_at_entry(self):
        assert structural_runner_sl(
            direction=Direction.SHORT, entry_price=275.85, tp=274.30,
            context={"trigger": "IBL-RT", "ibl": "276.10"},
        ) == 275.85

    def test_short_uses_level_when_it_sits_below_entry(self):
        assert structural_runner_sl(
            direction=Direction.SHORT, entry_price=275.85, tp=274.30,
            context={"trigger": "IBL-RT", "ibl": "275.00"},
        ) == 275.00

    def test_falls_back_to_none_without_a_trigger(self):
        """A plain ORB breakout carries no key level — caller keeps the TP1-buffer rule."""
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=184.04, tp=184.88, context={},
        ) is None

    def test_falls_back_when_level_price_absent(self):
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=184.04, tp=184.88,
            context={"trigger": "VAH-RT"},
        ) is None

    def test_falls_back_on_unparseable_level_price(self):
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=184.04, tp=184.88,
            context={"trigger": "VAH-RT", "vah": "-"},
        ) is None

    def test_trigger_family_is_read_before_the_suffix(self):
        """Trigger is FAMILY-VARIANT, e.g. PDH-BRK; only the family names a level."""
        assert structural_runner_sl(
            direction=Direction.LONG, entry_price=100.0, tp=102.0,
            context={"trigger": "PDH-BRK", "pdh": "101.0"},
        ) == 101.0


class TestComputeNextTpExtended:
    """TP2 -> TP3 at 3R. Only reachable once TP2 becomes a partial exit under extended
    runner tiers — previously TP2 always closed the position, so this branch was dead."""

    def _pos(self, **overrides):
        defaults = {
            "symbol": "RELIANCE", "strategy": "BREAKOUT", "exchange": "NSE", "product": "MIS",
            "entry_price": 2500.0, "quantity": 34, "sl": 2485.0, "tp": 2525.0,
            "direction": Direction.LONG,
        }
        defaults.update(overrides)
        return TrackedPosition(**defaults)

    def test_tp2_hit_returns_tp3_at_3r(self):
        pos = self._pos()
        assert compute_next_tp(pos, "TP2") == ("TP3", 2500.0 + 3.0 * 25.0)

    def test_tp1_and_tp1_5_chain_unchanged(self):
        pos = self._pos()
        assert compute_next_tp(pos, "TP1") == ("TP1.5", 2500.0 + 1.5 * 25.0)
        assert compute_next_tp(pos, "TP1.5") == ("TP2", 2500.0 + 2.0 * 25.0)

    def test_tp3_has_no_further_level(self):
        pos = self._pos()
        assert compute_next_tp(pos, "TP3") is None

    def test_short_direction_tp2_to_tp3(self):
        pos = self._pos(entry_price=1100.0, tp=1075.0, direction=Direction.SHORT)
        assert compute_next_tp(pos, "TP2") == ("TP3", 1100.0 - 3.0 * 25.0)


class TestExtendedRunnerTierRatchet:
    """With use_extended_runner_tiers on, the runner SL after a TP2 partial ratchets to the
    TP2 price (not always TP1), and never loosens versus the SL already in place. Off must
    remain byte-identical to the pre-existing TP1-buffer-only behaviour."""

    def _make_tp2_partial_context(self, sl_price):
        from signal_engine.engine.models import Direction as _Direction

        mock_signal = MagicMock()
        mock_signal.strategy = "BREAKOUT"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "RELIANCE"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP2"
        mock_signal.exchange = ""
        mock_signal.product = ""

        mock_pos = MagicMock()
        mock_pos.symbol = "RELIANCE"
        mock_pos.strategy = "BREAKOUT"
        mock_pos.exchange = "NSE"
        mock_pos.product = "MIS"
        mock_pos.quantity = 66  # remaining after a TP1 partial
        mock_pos.entry_price = 2500.0
        mock_pos.tp = 2525.0  # TP1 price, R = 25
        mock_pos.sl = sl_price
        mock_pos.direction = _Direction.LONG
        mock_pos.sl_order_id = "SL002"
        mock_pos.context = {}  # no key-level thesis -> structural_runner_sl falls through
        return mock_signal, mock_pos

    async def _run(self, mock_signal, mock_pos, use_extended_runner_tiers):
        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT002", status=OrderStatus.SUCCESS, message="ok")
        new_sl_result = TradeResult(order_id="SL003", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=new_sl_result) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1500.0
            mock_settings.strategy_profiles = {
                "BREAKOUT": {"tp_levels": {"TP1": 0.4, "TP2": 0.5}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1
            mock_settings.use_extended_runner_tiers = use_extended_runner_tiers

            await handle_message("BREAKOUT EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP2")

        return mock_place_sl

    @pytest.mark.asyncio
    async def test_flag_off_anchors_to_tp1_same_as_before(self):
        """use_extended_runner_tiers=False: TP2 partial still anchors the buffer to TP1."""
        mock_signal, mock_pos = self._make_tp2_partial_context(sl_price=2522.5)
        mock_place_sl = await self._run(mock_signal, mock_pos, use_extended_runner_tiers=False)

        # TP1=2525, R=25, buffer=0.1*25=2.5 -> SL = 2525 - 2.5 = 2522.5 (unchanged behavior)
        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == pytest.approx(2522.5)

    @pytest.mark.asyncio
    async def test_flag_on_ratchets_to_tp2(self):
        """use_extended_runner_tiers=True: TP2 partial ratchets the buffer to TP2, not TP1."""
        mock_signal, mock_pos = self._make_tp2_partial_context(sl_price=2522.5)
        mock_place_sl = await self._run(mock_signal, mock_pos, use_extended_runner_tiers=True)

        # TP2 = entry + 2R = 2500 + 50 = 2550, buffer = 0.1 * 25 * 2.0 (TP2's own multiplier)
        # = 5.0 -> candidate = 2545.0, which tightens versus the existing 2522.5 SL. The
        # buffer scales with the anchor's multiplier so it keeps the same 30%-of-leg headroom
        # at TP2 that it has at TP1, instead of sitting proportionally closer to TP2.
        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == pytest.approx(2545.0)

    @pytest.mark.asyncio
    async def test_flag_on_never_loosens_existing_sl(self):
        """A tighter SL already in place must never be loosened by the TP2 ratchet."""
        mock_signal, mock_pos = self._make_tp2_partial_context(sl_price=2560.0)  # tighter than 2545.0
        mock_place_sl = await self._run(mock_signal, mock_pos, use_extended_runner_tiers=True)

        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == pytest.approx(2560.0)

    @pytest.mark.asyncio
    async def test_buffer_scales_with_anchor_multiplier_at_tp1_5(self):
        """The buffer must scale with the ratcheted level's own R-multiple (1.5 at TP1.5),
        not the flat TP1-sized buffer — otherwise the stop sits proportionally tighter (more
        stop-hunt-prone) the further out the ratchet goes."""
        from signal_engine.engine.models import Direction as _Direction

        mock_signal = MagicMock()
        mock_signal.strategy = "BREAKOUT"
        mock_signal.direction = Direction.EXIT
        mock_signal.symbol = "RELIANCE"
        mock_signal.entry = 0.0
        mock_signal.sl = 0.0
        mock_signal.tp = 0.0
        mock_signal.tp_level = "TP1.5"
        mock_signal.exchange = ""
        mock_signal.product = ""

        mock_pos = MagicMock()
        mock_pos.symbol = "RELIANCE"
        mock_pos.strategy = "BREAKOUT"
        mock_pos.exchange = "NSE"
        mock_pos.product = "MIS"
        mock_pos.quantity = 66
        mock_pos.entry_price = 2500.0
        mock_pos.tp = 2525.0  # TP1 price, R = 25
        mock_pos.sl = 2522.5  # from an earlier TP1 ratchet
        mock_pos.direction = _Direction.LONG
        mock_pos.sl_order_id = "SL002"
        mock_pos.context = {}

        valid_result = ValidationResult(status=ValidationStatus.VALID)
        exit_result = TradeResult(order_id="EXIT002", status=OrderStatus.SUCCESS, message="ok")
        new_sl_result = TradeResult(order_id="SL003", status=OrderStatus.SUCCESS, message="ok")

        with (
            patch("signal_engine.engine.main.parse", return_value=mock_signal),
            patch("signal_engine.engine.main.validate", return_value=valid_result),
            patch("signal_engine.engine.main.tracker", new_callable=tracker_mock) as mock_tracker,
            patch("signal_engine.engine.main.risk_engine"),
            patch("signal_engine.engine.main.build_exit_order", return_value=MagicMock()),
            patch("signal_engine.engine.main.send_order", new_callable=AsyncMock, return_value=exit_result),
            patch("signal_engine.engine.main.cancel_order", new_callable=AsyncMock, return_value=True),
            patch("signal_engine.engine.main.fetch_realised_pnl", new_callable=AsyncMock, return_value=2000.0),
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=new_sl_result) as mock_place_sl,
            patch("signal_engine.engine.main.save"),
            patch("signal_engine.engine.main.settings") as mock_settings
        ):
            mock_tracker.find_position.return_value = mock_pos
            mock_tracker._time_exit_active = False
            mock_tracker._last_realised_pnl = 1500.0
            mock_settings.strategy_profiles = {
                "BREAKOUT": {"tp_levels": {"TP1": 0.4, "TP1.5": 0.3}, "product": "MIS"},
            }
            mock_settings.bracket_enabled = True
            mock_settings.bracket_tp_exit_retries = 1
            mock_settings.bracket_retry_delay = 0.0
            mock_settings.tp1_runner_sl_buffer = 0.1
            mock_settings.use_extended_runner_tiers = True

            await handle_message("BREAKOUT EXIT\nSymbol: RELIANCE\nEntry: 0.0\nSL: 0.0\nTP: 0.0\nTpLevel: TP1.5")

        # TP1.5 = entry + 1.5R = 2500 + 37.5 = 2537.5, buffer = 0.1 * 25 * 1.5 = 3.75
        # -> candidate = 2533.75.
        mock_place_sl.assert_called_once()
        assert mock_place_sl.call_args.kwargs["sl_price"] == pytest.approx(2533.75)


class TestKeyLevelRunnerRatchet:
    """A key-level trade's runner stop must also ratchet as further TP levels are reached.

    structural_runner_sl() floors the runner at the level that justified the trade (itself
    floored at entry), which is the right FLOOR but was being used as the ANSWER: because it
    returns a non-None price for every key-level trigger, _replace_runner_sl() took it and
    returned before the extended-tier ratchet in the elif branch could run. Every BREAKOUT
    trade carries a trigger, so the ratchet added on 2026-09-02 was reachable only for plain
    ORB breakouts and never for the strategy it was written for.

    That is harmless while TP2 closes the position outright, and becomes a real leak the
    moment extended runner tiers hold 35% past TP2 (enabled 2026-09-06): the held tranche sits
    behind a break-even stop after price has already run 2R, so a reversal gives the whole
    move back instead of banking ~1.4R. The runner SL must be whichever of the two is
    TIGHTER — structural early on, ratcheted once a further level is banked.
    """

    def _pos(self, sl, direction=Direction.LONG):
        pos = MagicMock()
        pos.symbol, pos.strategy, pos.exchange, pos.product = "RELIANCE", "BREAKOUT", "NSE", "MIS"
        pos.quantity = 35
        pos.entry_price = 2500.0
        pos.tp = 2525.0  # TP1, so R = 25
        pos.sl = sl
        pos.direction = direction
        pos.sl_order_id = "SL001"
        pos.context = {"trigger": "VAH-RT", "pvah": "2490.0"}  # below entry -> structural = 2500
        return pos

    async def _run(self, pos, tp_level, extended=True, buffer=0.3):
        ok = TradeResult(order_id="SL999", status=OrderStatus.SUCCESS, message="ok")
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=ok) as place,
            patch("signal_engine.engine.main.settings") as st,
        ):
            st.bracket_enabled = True
            st.tp1_runner_sl_buffer = buffer
            st.use_extended_runner_tiers = extended
            await _replace_runner_sl(pos, pos.quantity, tp_level)
        return place

    @pytest.mark.asyncio
    async def test_long_tp2_ratchets_above_the_structural_floor(self):
        """TP2 at 2550, buffer 0.3R x 2.0 = 15 -> 2535, which beats break-even 2500."""
        pos = self._pos(sl=2500.0)
        place = await self._run(pos, "TP2")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(2535.0)

    @pytest.mark.asyncio
    async def test_long_tp1_keeps_the_structural_stop_when_it_is_tighter(self):
        """At TP1 the ratchet gives 2525 - 0.3x25 = 2517.5, above break-even, so it wins.

        With a level ABOVE entry the structural stop can be the tighter of the two and must
        then be kept — the ratchet must never loosen a stop, in either direction.
        """
        pos = self._pos(sl=2500.0)
        pos.context = {"trigger": "VAH-RT", "pvah": "2520.0"}
        place = await self._run(pos, "TP1")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(2520.0)

    @pytest.mark.asyncio
    async def test_short_tp2_ratchets_below_the_structural_floor(self):
        pos = self._pos(sl=2500.0, direction=Direction.SHORT)
        pos.entry_price, pos.tp = 2500.0, 2475.0  # R = 25 downward
        pos.context = {"trigger": "VAL-RT", "pval": "2510.0"}  # above entry -> structural = 2500
        place = await self._run(pos, "TP2")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(2465.0)

    @pytest.mark.asyncio
    async def test_flag_off_leaves_the_structural_stop_untouched(self):
        """Reverting use_extended_runner_tiers must restore the old behaviour exactly."""
        pos = self._pos(sl=2500.0)
        place = await self._run(pos, "TP2", extended=False)
        assert place.call_args.kwargs["sl_price"] == pytest.approx(2500.0)

    @pytest.mark.asyncio
    async def test_gap_through_tp1_straight_to_tp2_still_ratchets(self):
        """A single 5-min bar can span TP1..TP3; breakout.pine emits ONE alert for the best
        level reached, so the engine may see TP2 with no preceding TP1 and pos.sl still at
        the original loss-side stop. The ratchet must anchor on the level actually reported.
        """
        pos = self._pos(sl=2485.0)  # original stop, never moved
        place = await self._run(pos, "TP2")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(2535.0)
