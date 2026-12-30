"""Tests for order executor — RED phase first."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from signal_engine.common.config import settings as _real_settings
from signal_engine.engine.executor import (
    build_exit_order,
    build_order,
    place_sl_order,
    send_bracket_legs,
    send_order,
)
from signal_engine.engine.models import Action, Direction, OrderStatus, TradeResult
from signal_engine.tests.conftest import make_signal as _make_signal


class TestBuildOrder:
    def test_long_maps_to_buy(self):
        order = build_order(_make_signal(direction=Direction.LONG), quantity=10)
        assert order.action == Action.BUY

    def test_short_maps_to_sell(self):
        order = build_order(
            _make_signal(direction=Direction.SHORT, entry=3800, sl=3830, tp=3750),
            quantity=10,
        )
        assert order.action == Action.SELL

    def test_market_order_price_zero(self):
        order = build_order(_make_signal(), quantity=10)
        assert order.price == 0

    def test_limit_order_uses_entry_price(self):
        order = build_order(_make_signal(), quantity=10, order_type="LIMIT")
        assert order.price == 2500.0

    def test_quantity_set(self):
        order = build_order(_make_signal(), quantity=42)
        assert order.quantity == 42

    def test_strategy_tag_captured(self):
        order = build_order(_make_signal(strategy="VWAP"), quantity=10)
        assert order.strategy_tag == "VWAP"

    def test_exchange_and_product_defaults(self):
        order = build_order(_make_signal(), quantity=10)
        assert order.exchange == "NSE"
        assert order.product == "MIS"


class TestSendOrder:
    @pytest.mark.asyncio
    async def test_success_response(self):
        order = build_order(_make_signal(), quantity=10)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"orderid": "12345", "status": "success"}
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await send_order(order)
            assert result.status == OrderStatus.SUCCESS
            assert result.order_id == "12345"

    @pytest.mark.asyncio
    async def test_timeout_handling(self):
        order = build_order(_make_signal(), quantity=10)
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=httpx.TimeoutException("timeout"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await send_order(order)
            assert result.status == OrderStatus.TIMEOUT
            assert result.order_id == ""

    @pytest.mark.asyncio
    async def test_http_error_handling(self):
        order = build_order(_make_signal(), quantity=10)
        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.text = "Bad Request"
        mock_response.headers = {"content-type": "application/json"}
        mock_response.json.return_value = {
            "status": "error",
            "message": "MIS orders cannot be placed after square-off time",
            "mode": "analyze",
        }

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await send_order(order)
            assert result.status == OrderStatus.REJECTED
            assert "square-off" in result.message

    @pytest.mark.asyncio
    async def test_generic_error_handling(self):
        order = build_order(_make_signal(), quantity=10)
        mock_client = AsyncMock()
        mock_client.post = AsyncMock(side_effect=ConnectionError("connection failed"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await send_order(order)
            assert result.status == OrderStatus.ERROR


class TestBuildExitOrder:
    """Tests for build_exit_order — MARKET order to close LONG or SHORT positions."""

    def test_long_exit_action_is_sell(self):
        order = build_exit_order(
            "RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR", direction=Direction.LONG
        )
        assert order.action == Action.SELL

    def test_short_exit_action_is_buy(self):
        """Closing a SHORT requires BUY (cover), not SELL (which would expand the short)."""
        order = build_exit_order("RELIANCE", "NSE", 50, "MIS", "ORB", direction=Direction.SHORT)
        assert order.action == Action.BUY

    def test_default_direction_long(self):
        """Default direction=LONG for backward compat — exits as SELL."""
        order = build_exit_order("RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR")
        assert order.action == Action.SELL

    def test_order_type_is_market(self):
        order = build_exit_order("RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR")
        assert order.order_type == "MARKET"

    def test_price_is_zero(self):
        order = build_exit_order("RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR")
        assert order.price == 0.0

    def test_quantity_matches(self):
        order = build_exit_order("RELIANCE", "NSE", 42, "CNC", "RSI-TP-MR")
        assert order.quantity == 42

    def test_product_passthrough(self):
        order = build_exit_order("RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR")
        assert order.product == "CNC"

    def test_strategy_tag_captured(self):
        order = build_exit_order("RELIANCE", "NSE", 50, "CNC", "RSI-TP-MR")
        assert order.strategy_tag == "RSI-TP-MR"

    def test_symbol_and_exchange(self):
        order = build_exit_order("HDFCBANK", "NSE", 10, "MIS", "ORB")
        assert order.symbol == "HDFCBANK"
        assert order.exchange == "NSE"


class TestPlaceSlOrder:
    """SL leg construction — action, order type, and conservative tick rounding.

    Exercises the live place_sl_order path (the previous build_sl_order helper it
    duplicated had no callers and was removed).
    """

    @staticmethod
    async def _capture(direction, sl_price):
        """Run place_sl_order with send_order stubbed, return the Order it built."""
        captured = {}

        async def _send(order):
            captured["order"] = order
            return TradeResult(order_id="SL1", status=OrderStatus.SUCCESS, message="ok")

        with patch("signal_engine.engine.executor.send_order", side_effect=_send):
            await place_sl_order(
                symbol="RELIANCE",
                exchange="NSE",
                direction=direction,
                quantity=10,
                sl_price=sl_price,
                product="MIS",
                strategy_tag="ORB",
            )
        return captured["order"]

    @pytest.mark.asyncio
    async def test_long_entry_produces_sell_slm(self):
        order = await self._capture(Direction.LONG, 2485.0)
        assert order.action == Action.SELL

    @pytest.mark.asyncio
    async def test_short_entry_produces_buy_slm(self):
        order = await self._capture(Direction.SHORT, 2515.0)
        assert order.action == Action.BUY

    @pytest.mark.asyncio
    async def test_sl_order_type_is_slm(self):
        order = await self._capture(Direction.LONG, 2485.0)
        assert order.order_type == "SL-M"

    @pytest.mark.asyncio
    async def test_trigger_price_set_to_sl(self):
        order = await self._capture(Direction.LONG, 2485.0)
        assert order.trigger_price == 2485.0

    @pytest.mark.asyncio
    async def test_long_sl_rounds_up_for_early_trigger(self):
        """LONG SL below entry must round UP so trigger fires before stated SL level.

        RELIANCE at ~Rs 2,485 is in NSE's 0.10 tick tier (NSE/CMTR/67133), so 2485.023 goes to
        2485.1; the old fixed 0.05 tick gave 2485.05, which is not a valid 0.10 price.
        """
        order = await self._capture(Direction.LONG, 2485.023)
        assert order.trigger_price == 2485.1

    @pytest.mark.asyncio
    async def test_short_sl_rounds_down_for_early_trigger(self):
        """SHORT SL above entry must round DOWN so trigger fires before stated SL level.

        In the 0.10 tick tier 2515.077 goes to 2515.0 (the old fixed 0.05 tick gave 2515.05).
        """
        order = await self._capture(Direction.SHORT, 2515.077)
        assert order.trigger_price == 2515.0

    @pytest.mark.asyncio
    async def test_quantity_passed_through(self):
        captured = {}

        async def _send(order):
            captured["order"] = order
            return TradeResult(order_id="SL1", status=OrderStatus.SUCCESS, message="ok")

        with patch("signal_engine.engine.executor.send_order", side_effect=_send):
            await place_sl_order(
                symbol="RELIANCE",
                exchange="NSE",
                direction=Direction.LONG,
                quantity=42,
                sl_price=2485.0,
                product="MIS",
                strategy_tag="ORB",
            )
        assert captured["order"].quantity == 42

    @pytest.mark.asyncio
    async def test_price_is_zero_for_slm(self):
        order = await self._capture(Direction.LONG, 2485.0)
        assert order.price == 0.0

    @pytest.mark.asyncio
    async def test_symbol_exchange_and_strategy_captured(self):
        order = await self._capture(Direction.LONG, 2485.0)
        assert order.symbol == "RELIANCE"
        assert order.exchange == "NSE"
        assert order.strategy_tag == "ORB"
        assert order.product == "MIS"


class TestPlaceSlOrderAmbiguousTimeout:
    """2026-09-24: place_sl_order's retry loop blindly retried on every TIMEOUT, even
    though a client-side TIMEOUT does not mean the broker never got the order. Confirmed
    live: 5 consecutive "failed" SL retries for NAUKRI and SOLARINDS had ALL actually
    succeeded on the broker, stacking 5 duplicate resting SL-M orders per symbol. These
    tests pin the fix: check the orderbook for a matching resting order before retrying
    (or giving up) after a TIMEOUT.
    """

    @pytest.mark.asyncio
    async def test_timeout_then_confirmed_resting_order_stops_retrying(self):
        timeout_result = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        send_mock = AsyncMock(return_value=timeout_result)
        matching_order = {
            "symbol": "RELIANCE",
            "action": "SELL",
            "quantity": 10,
            "trigger_price": 2485.0,
            "order_status": "trigger pending",
            "orderid": "RECOVERED_SL1",
        }
        test_settings = dataclasses.replace(
            _real_settings,
            bracket_max_sl_retries=5,
            bracket_retry_delay=0.0,
            sl_timeout_settle_seconds=0.0,
        )
        with (
            patch("signal_engine.engine.executor.send_order", send_mock),
            patch("signal_engine.engine.executor.settings", test_settings),
            patch(
                "signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[matching_order])
            ),
        ):
            result = await place_sl_order(
                symbol="RELIANCE",
                exchange="NSE",
                direction=Direction.LONG,
                quantity=10,
                sl_price=2485.0,
                product="MIS",
                strategy_tag="ORB",
            )
        assert result.status == OrderStatus.SUCCESS
        assert result.order_id == "RECOVERED_SL1"
        send_mock.assert_awaited_once()  # recovered on the first TIMEOUT — no further retries

    @pytest.mark.asyncio
    async def test_timeout_with_no_matching_order_stops_after_the_unknown_send_cap(self):
        """Policy updated 2026-10-15 (was: retry a timed-out stop to exhaustion).

        A timeout is an UNKNOWN outcome, not a failure: INFY ended with nine live stops because
        five unknown sends per call were each followed by more. Now one cycle sends at most
        _MAX_UNKNOWN_SENDS of them, leaves the key flagged so the next cycle reconciles with the
        order book BEFORE any resend, and keeps the key on the watch list. The guarantee that a
        position is not abandoned is pinned in test_stop_pending_duplicates.py: confirmed
        failures still retry to exhaustion, the next cycle sends again after the grace window,
        and the tracker keeps recovering an exhausted position (test_tracker_stop_recovery.py).
        """
        from signal_engine.engine import executor

        timeout_result = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        send_mock = AsyncMock(return_value=timeout_result)
        test_settings = dataclasses.replace(
            _real_settings,
            bracket_max_sl_retries=3,
            bracket_retry_delay=0.0,
            sl_timeout_settle_seconds=0.0,
        )
        with (
            patch("signal_engine.engine.executor.send_order", send_mock),
            patch("signal_engine.engine.executor.settings", test_settings),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])),
        ):
            result = await place_sl_order(
                symbol="RELIANCE",
                exchange="NSE",
                direction=Direction.LONG,
                quantity=10,
                sl_price=2485.0,
                product="MIS",
                strategy_tag="ORB",
            )
        assert result.status == OrderStatus.TIMEOUT
        assert send_mock.await_count == executor._MAX_UNKNOWN_SENDS
        assert ("ORB", "RELIANCE", "SELL") in executor._UNCONFIRMED_SL
        assert ("ORB", "RELIANCE", "SELL") in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_orderbook_match_requires_same_quantity(self):
        """A resting order for a different quantity must never be adopted."""
        timeout_result = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        send_mock = AsyncMock(return_value=timeout_result)
        wrong_qty_order = {
            "symbol": "RELIANCE",
            "action": "SELL",
            "quantity": 999,
            "trigger_price": 2485.0,
            "order_status": "trigger pending",
            "orderid": "NOT_THIS_ONE",
        }
        test_settings = dataclasses.replace(
            _real_settings,
            bracket_max_sl_retries=2,
            bracket_retry_delay=0.0,
            sl_timeout_settle_seconds=0.0,
        )
        with (
            patch("signal_engine.engine.executor.send_order", send_mock),
            patch("signal_engine.engine.executor.settings", test_settings),
            patch(
                "signal_engine.engine.api_client.fetch_orderbook",
                AsyncMock(return_value=[wrong_qty_order]),
            ),
        ):
            result = await place_sl_order(
                symbol="RELIANCE",
                exchange="NSE",
                direction=Direction.LONG,
                quantity=10,
                sl_price=2485.0,
                product="MIS",
                strategy_tag="ORB",
            )
        assert result.status == OrderStatus.TIMEOUT
        assert send_mock.await_count == 2


class TestSendBracketLegs:
    def _success_result(self, order_id="SL001"):
        return MagicMock(status=OrderStatus.SUCCESS, order_id=order_id)

    def _failure_result(self):
        return MagicMock(status=OrderStatus.REJECTED, order_id="")

    def _no_retry_wait_settings(self):
        """Real settings, only the pause between SL attempts removed; the retry count is unchanged."""
        return dataclasses.replace(_real_settings, bracket_retry_delay=0.0)

    @pytest.mark.asyncio
    async def test_sl_placed_tp_always_none(self):
        """send_bracket_legs places SL only. TP is handled by the tracker via LTP monitoring."""
        signal = _make_signal()
        sl_result = self._success_result("SL001")

        with patch("signal_engine.engine.executor.send_order", new_callable=AsyncMock) as mock_send:
            mock_send.return_value = sl_result
            result_sl, result_tp = await send_bracket_legs(
                signal, quantity=10, entry_order_id="E001"
            )

        assert result_sl.order_id == "SL001"
        assert result_tp is None
        assert mock_send.call_count == 1

    @pytest.mark.asyncio
    async def test_tp_not_placed_when_sl_fails(self):
        signal = _make_signal()
        failure = self._failure_result()

        with (
            patch("signal_engine.engine.executor.send_order", new_callable=AsyncMock) as mock_send,
            patch("signal_engine.engine.executor.settings", self._no_retry_wait_settings()),
        ):
            mock_send.return_value = failure
            result_sl, result_tp = await send_bracket_legs(
                signal, quantity=10, entry_order_id="E001"
            )

        assert result_sl.status == OrderStatus.REJECTED
        assert result_tp is None
        # Only the SL order attempts (retries), TP should never be called
        # All calls should be to build_sl_order (no TP attempt)

    @pytest.mark.asyncio
    async def test_sl_fails_all_retries_returns_failure(self):
        signal = _make_signal()
        failure = self._failure_result()

        with (
            patch("signal_engine.engine.executor.send_order", new_callable=AsyncMock) as mock_send,
            patch("signal_engine.engine.executor.settings", self._no_retry_wait_settings()),
        ):
            mock_send.return_value = failure
            result_sl, result_tp = await send_bracket_legs(
                signal, quantity=10, entry_order_id="E001"
            )

        # Should have retried bracket_max_retries times (3 by default from config)
        assert result_sl.status == OrderStatus.REJECTED
        assert result_tp is None

    @pytest.mark.asyncio
    async def test_sl_order_type_is_slm(self):
        """SL order must be placed as SL-M (not LIMIT)."""
        signal = _make_signal(direction=Direction.LONG, sl=2485.0, tp=2540.0)
        orders_placed = []

        async def record_order(order):
            orders_placed.append(order.order_type)
            return self._success_result(f"ID{len(orders_placed)}")

        with patch("signal_engine.engine.executor.send_order", side_effect=record_order):
            await send_bracket_legs(signal, quantity=10, entry_order_id="E001")

        assert len(orders_placed) == 1
        assert orders_placed[0] == "SL-M"
