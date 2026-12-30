"""The time exit closes each strategy's own legs, never the whole account.

2026-10-28: the 14:45 square-off sent OpenAlgo /closeposition once per strategy. That endpoint
closes every open position in the account whatever the strategy tag, so BREAKINGTRADE's call
also closed BREAKINGTRADE-RI's ANGELONE leg and three EVWAP-EARLY-PY positions, none of which
the engine booked. Each leg now gets its own MARKET order for its own quantity, capped by what
the broker's net position leaves for it.
"""

from contextlib import nullcontext
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker

BT, RI = "BREAKINGTRADE", "BREAKINGTRADE-RI"


def _tracker(*positions):
    tracker = PositionTracker(_make_engine())
    for pos in positions:
        tracker.register(pos)
    return tracker


def _ok(order_id):
    return TradeResult(status=OrderStatus.SUCCESS, order_id=order_id, message="ok")


async def _close(tracker, strategy, symbols, net, send=None, book=None):
    send = send or AsyncMock(side_effect=lambda order, pos: _ok(f"X-{pos.strategy}"))
    with (
        patch("signal_engine.engine.tracker.fetch_net_position", AsyncMock(return_value=net)),
        (
            patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=book))
            if book is not None
            else nullcontext()
        ),
        patch("signal_engine.engine.main._send_exit_with_retries", send),
        patch("signal_engine.engine.api_client.close_all_positions", AsyncMock()) as close_all,
        capturing() as logs,
    ):
        await tracker._close_strategy(strategy, symbols)
    return send, close_all, logs


def _filled_close(order_id, strategy, symbol, qty, action="SELL"):
    return {
        "orderid": order_id, "symbol": symbol, "action": action, "pricetype": "MARKET",
        "product": "MIS", "order_status": "complete", "strategy": strategy, "quantity": qty,
    }


class TestCloseOwnLegs:
    @pytest.mark.asyncio
    async def test_sells_only_this_strategys_quantity_on_a_shared_symbol(self):
        tracker = _tracker(
            _make_position(symbol="ANGELONE", strategy=BT, quantity=132),
            _make_position(symbol="ANGELONE", strategy=RI, quantity=132),
        )
        send, close_all, _ = await _close(tracker, BT, {"ANGELONE"}, net=264)

        close_all.assert_not_awaited()
        assert send.await_count == 1
        order, pos = send.await_args.args
        assert pos.strategy == BT
        assert order.quantity == 132
        assert order.strategy_tag == BT

    @pytest.mark.asyncio
    async def test_the_second_strategy_still_closes_after_the_first(self):
        tracker = _tracker(
            _make_position(symbol="ANGELONE", strategy=BT, quantity=132),
            _make_position(symbol="ANGELONE", strategy=RI, quantity=132),
        )
        await _close(tracker, BT, {"ANGELONE"}, net=264)
        # BT's sell has filled: the broker now nets to RI's 132 alone.
        filled = [_filled_close(f"X-{BT}", BT, "ANGELONE", 132)]
        send, _, _ = await _close(tracker, RI, {"ANGELONE"}, net=132, book=filled)
        order, pos = send.await_args.args
        assert pos.strategy == RI and order.quantity == 132

    @pytest.mark.asyncio
    async def test_a_foreign_short_on_the_symbol_does_not_change_the_long_legs_close(self):
        # HDFCBANK shape: our long 131, an untracked short of 259 elsewhere in the account.
        tracker = _tracker(_make_position(symbol="HDFCBANK", strategy=BT, quantity=131))
        send, _, logs = await _close(tracker, BT, {"HDFCBANK"}, net=131 - 259)
        # The broker shows no long left for this leg: sending a SELL would deepen the short.
        send.assert_not_awaited()
        assert logs.has("nothing for this leg to close", "CRITICAL")

    @pytest.mark.asyncio
    async def test_a_leg_whose_stop_already_filled_is_not_sold_again(self):
        tracker = _tracker(_make_position(symbol="RVNL", strategy=BT, quantity=312))
        send, _, logs = await _close(tracker, BT, {"RVNL"}, net=0)
        send.assert_not_awaited()
        assert logs.has("nothing for this leg to close", "CRITICAL")

    @pytest.mark.asyncio
    async def test_a_partly_closed_leg_sells_only_what_is_left(self):
        tracker = _tracker(_make_position(symbol="RVNL", strategy=BT, quantity=312))
        send, _, _ = await _close(tracker, BT, {"RVNL"}, net=100)
        order, _ = send.await_args.args
        assert order.quantity == 100

    @pytest.mark.asyncio
    async def test_a_short_leg_buys_back_its_own_quantity(self):
        tracker = _tracker(
            _make_position(symbol="TCS", strategy=BT, quantity=70, direction=Direction.SHORT),
            _make_position(symbol="TCS", strategy=RI, quantity=30),
        )
        send, _, _ = await _close(tracker, BT, {"TCS"}, net=30 - 70)
        order, _ = send.await_args.args
        assert order.quantity == 70 and order.action == "BUY"

    @pytest.mark.asyncio
    async def test_an_unreadable_position_closes_the_tracked_quantity(self):
        tracker = _tracker(_make_position(symbol="RVNL", strategy=BT, quantity=312))
        send, _, _ = await _close(tracker, BT, {"RVNL"}, net=None)
        order, _ = send.await_args.args
        assert order.quantity == 312

    @pytest.mark.asyncio
    async def test_other_symbols_of_the_strategy_are_left_alone(self):
        tracker = _tracker(
            _make_position(symbol="ANGELONE", strategy=BT, quantity=132),
            _make_position(symbol="COLPAL", strategy=BT, quantity=52),
        )
        send, _, _ = await _close(tracker, BT, {"COLPAL"}, net=52)
        assert send.await_count == 1
        assert send.await_args.args[1].symbol == "COLPAL"

    @pytest.mark.asyncio
    async def test_the_closing_order_is_remembered_for_booking(self):
        tracker = _tracker(_make_position(symbol="COLPAL", strategy=BT, quantity=52))
        await _close(tracker, BT, {"COLPAL"}, net=52)
        assert tracker._square_off_orders[tracker._key("COLPAL", BT)] == f"X-{BT}"


class TestTimeExitEndToEnd:
    @pytest.mark.asyncio
    async def test_two_strategies_on_one_symbol_each_book_their_own_fill(self):
        tracker = _tracker(
            _make_position(symbol="ANGELONE", strategy=BT, quantity=132, fill_price=290.65),
            _make_position(symbol="ANGELONE", strategy=RI, quantity=132, fill_price=290.8),
        )
        nets = iter([264, 132])
        filled = [_filled_close(f"X-{BT}", BT, "ANGELONE", 132)]
        send = AsyncMock(side_effect=lambda order, pos: _ok(f"X-{pos.strategy}"))
        saved = []
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=filled)),
            patch(
                "signal_engine.engine.tracker.fetch_net_position",
                AsyncMock(side_effect=lambda *a: next(nets, 0)),
            ),
            patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=293.05)),
            patch("signal_engine.engine.tracker.fetch_positionbook", AsyncMock(return_value=[])),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)),
            patch("signal_engine.engine.main._send_exit_with_retries", send),
            patch("signal_engine.engine.api_client.close_all_positions", AsyncMock()) as close_all,
            patch.object(
                PositionTracker,
                "_save_close_row",
                lambda self, pos, **kw: saved.append((pos.strategy, kw)),
            ),
            patch("asyncio.sleep", AsyncMock())
        ):
            await tracker.time_exit_all()

        close_all.assert_not_awaited()
        assert send.await_count == 2
        assert tracker.tracked_count == 0
        booked = dict(saved)
        assert booked[BT]["order_id"] == f"X-{BT}"
        assert booked[RI]["order_id"] == f"X-{RI}"
        assert round(booked[BT]["total_pnl"], 2) == round(132 * (293.05 - 290.65), 2)
        assert round(booked[RI]["total_pnl"], 2) == round(132 * (293.05 - 290.8), 2)


EVWAP = "EVWAP-EARLY-PY"
LICI_EXIT_ID = "26120153107708"


async def _lici_follow_up(status, *, held_id=LICI_EXIT_ID, via="square_off"):
    """2026-12-01 LICI: tracked 127, the pass's own exit order filled, the broker is flat."""
    pos = _make_position(symbol="LICI", strategy=EVWAP, quantity=127)
    tracker = _tracker(pos)
    key = tracker._key("LICI", EVWAP)
    if held_id and via == "square_off":
        tracker._square_off_orders[key] = held_id
    elif held_id:
        pos.exit_order_id = held_id
    if isinstance(status, Exception):
        read = AsyncMock(side_effect=status)
    else:
        read = AsyncMock(return_value=status)
    send = AsyncMock(side_effect=lambda order, p: _ok("SHOULD-NOT-SEND"))
    cancel = AsyncMock()
    with (
        patch("signal_engine.engine.tracker.fetch_net_position", AsyncMock(return_value=0)),
        patch("signal_engine.engine.tracker.fetch_order_status", read),
        patch("signal_engine.engine.main._send_exit_with_retries", send),
        patch("signal_engine.engine.api_client.cancel_order", cancel),
        patch("signal_engine.engine.api_client.close_all_positions", AsyncMock()),
        capturing() as logs,
    ):
        result = await tracker._close_one_leg(key, pos, EVWAP, send)
    send.assert_not_awaited()
    cancel.assert_not_awaited()
    assert result is None  # same return value as before the change
    assert tracker.find_position("LICI", EVWAP) is pos  # state untouched
    assert tracker._square_off_orders.get(key) == (
        (held_id or None) if via == "square_off" else None
    )
    return read, logs


class TestLeaveNothingToCloseWithAHeldExit:
    @pytest.mark.asyncio
    async def test_a_filled_own_exit_is_info_not_critical(self):
        read, logs = await _lici_follow_up("complete")
        read.assert_awaited_once_with(LICI_EXIT_ID, EVWAP)
        assert not logs.has("nothing for this leg to close", "DEBUG")
        assert not logs.messages("CRITICAL")
        assert logs.has(f"already closed by its own exit order {LICI_EXIT_ID}", "INFO")

    @pytest.mark.asyncio
    async def test_an_adopted_held_exit_id_is_read_too(self):
        read, logs = await _lici_follow_up("COMPLETE", via="adopted")
        read.assert_awaited_once_with(LICI_EXIT_ID, EVWAP)
        assert not logs.messages("CRITICAL")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        [
            "open",
            "pending",
            "partially filled",
            "trigger pending",
            "rejected",
            "cancelled",
            "something new",
        ],
    )
    async def test_any_other_status_keeps_the_critical(self, status):
        read, logs = await _lici_follow_up(status)
        read.assert_awaited_once_with(LICI_EXIT_ID, EVWAP)
        assert logs.has("nothing for this leg to close", "CRITICAL")
        assert not logs.has("could not read", "WARNING")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [None, "", RuntimeError("boom"), TimeoutError()])
    async def test_an_unreadable_status_keeps_the_critical_and_warns(self, failure):
        read, logs = await _lici_follow_up(failure)
        read.assert_awaited_once()
        assert logs.has("nothing for this leg to close", "CRITICAL")
        assert logs.has(f"could not read whether its exit order {LICI_EXIT_ID} was filled")

    @pytest.mark.asyncio
    async def test_no_held_exit_keeps_the_critical_and_reads_nothing(self):
        read, logs = await _lici_follow_up("complete", held_id="")
        read.assert_not_awaited()
        assert logs.has("nothing for this leg to close", "CRITICAL")
        assert not logs.has("could not read", "WARNING")


class TestHeldExitStatusReadRespectsTheDeadline:
    @pytest.mark.asyncio
    async def test_no_time_for_the_status_read_means_no_read_and_the_critical_stays(self):
        """The one status read is gated by _can_begin(_API_CALL_WORST_S): when it says no, the
        read never starts, the CRITICAL stays, no unreadable-status WARNING is logged (the read was
        skipped, not failed) and nothing is sent or cancelled."""
        from signal_engine.engine import tracker as tracker_mod

        pos = _make_position(symbol="LICI", strategy=EVWAP, quantity=127)
        tracker = _tracker(pos)
        key = tracker._key("LICI", EVWAP)
        tracker._square_off_orders[key] = LICI_EXIT_ID
        real_gate = tracker._can_begin
        asked = []

        def gate(cost, *args, **kwargs):
            asked.append(cost)
            if (
                cost == tracker_mod._API_CALL_WORST_S
                and tracker_mod._API_CALL_WORST_S != tracker_mod._CLOSE_BEGIN_MIN_S
            ):
                return False
            return real_gate(cost, *args, **kwargs)

        tracker._can_begin = gate
        read = AsyncMock(return_value="complete")
        send = AsyncMock(side_effect=lambda order, p: _ok("SHOULD-NOT-SEND"))
        cancel = AsyncMock()
        with (
            patch("signal_engine.engine.tracker.fetch_net_position", AsyncMock(return_value=0)),
            patch("signal_engine.engine.tracker.fetch_order_status", read),
            patch("signal_engine.engine.main._send_exit_with_retries", send),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
            patch("signal_engine.engine.api_client.close_all_positions", AsyncMock()),
            capturing() as logs,
        ):
            result = await tracker._close_one_leg(key, pos, EVWAP, send)
        assert tracker_mod._API_CALL_WORST_S in asked  # the gate under test was reached
        read.assert_not_awaited()
        send.assert_not_awaited()
        cancel.assert_not_awaited()
        assert logs.has("nothing for this leg to close", "CRITICAL")
        assert not logs.has("could not read", "WARNING")
        assert not logs.has("already closed by its own exit order", "INFO")
        assert result is None
        assert tracker.find_position("LICI", EVWAP) is pos
        assert tracker._square_off_orders.get(key) == LICI_EXIT_ID
