"""G3: a partial exit's order id is never "the order that closes the position".

A held partial exit that the sweeper later finds FILLED used to be filed as the position's
closing order (`sl_order_id`), so the runner shares got no stop, the quantity stayed at the old
figure, and a later empty book plus that `complete` order booked the whole position closed.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import order_reconcile as oc
from signal_engine.engine.main import sweep_unresolved_orders
from signal_engine.engine.models import OrderStatus, TradeResult
from signal_engine.tests.engine.test_exit_status_verification import _exit, _row
from signal_engine.tests.engine.test_flatness_proof import _Poll
from signal_engine.tests.engine.test_main_characterization import harness
from signal_engine.common.timeutils import IST


async def _held_partial(sweep_fill=2500.0):
    """Partial exit (25 of 50) accepted, status unreadable, no proof: held. Then the sweeper finds
    the exit FILLED on the order book."""
    h, tracker, pos = await _exit(status="", own=50, exit_qty_pct=0.5)
    pending = oc.get_uncertain("ORB", "RELIANCE")
    assert pending is not None and pending.quantity == 25
    book = [
        {
            "orderid": "EX1", "symbol": "RELIANCE", "action": "SELL", "quantity": 25,
            "order_status": "complete", "strategy": "ORB",
            "timestamp": pending.since.strftime("%Y-%m-%d %H:%M:%S"),
        }
    ]
    h2 = harness(
        tracker=tracker,
        fetch_orderbook=AsyncMock(return_value=book),
        fetch_order_fill_price=AsyncMock(return_value=sweep_fill),
    )
    with h2.stack:
        await sweep_unresolved_orders()
    return h2, tracker, pos


@pytest.mark.asyncio
async def test_a_late_filled_partial_exit_reduces_the_quantity_and_clears_the_stop_id():
    h2, tracker, pos = await _held_partial()
    assert oc.get_uncertain("ORB", "RELIANCE") is None
    assert pos.quantity == 25
    assert pos.sl_order_id == ""  # not the partial exit's id
    assert pos.sl_retry_count == 0 and pos.last_sl_retry_at is None
    assert tracker.find_position("RELIANCE", "ORB") is pos
    h2.risk.record_close.assert_not_called()  # no P&L booked here
    # The late fill is logged once (no message goes out): leg, size, what is now tracked, P&L.
    lines = [
        m for m in h2.logged.messages("CRITICAL") if "a partial exit of 25 completed late" in m
    ]
    assert len(lines) == 1
    assert "RELIANCE [ORB]" in lines[0] and "tracking 25 remaining" in lines[0]
    assert "leg P&L 0.00 booked" in lines[0]  # filled at the entry price: booked, not skipped


@pytest.mark.asyncio
async def test_after_a_late_partial_an_empty_book_does_not_book_the_position_closed():
    _, tracker, pos = await _held_partial()
    pos.entry_time = datetime.now(IST) - timedelta(minutes=90)  # past the young-position guard
    # every order reads `complete`, as the old code needed to prove the whole position flat
    with _Poll([], status="complete") as poll:
        await tracker.check_positions()
    assert tracker.find_position("RELIANCE", "ORB") is pos
    poll.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_after_a_late_partial_the_stop_retry_places_a_stop_for_the_remaining_shares():
    _, tracker, pos = await _held_partial()
    placed = TradeResult(order_id="SLNEW", status=OrderStatus.SUCCESS, message="ok")
    with _Poll([_row(25)], status="open"), patch(
        "signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock, return_value=placed
    ) as place:
        await tracker.check_positions()
    place.assert_awaited_once()
    assert place.await_args.kwargs["quantity"] == 25
    assert pos.sl_order_id == "SLNEW"


@pytest.mark.asyncio
async def test_a_late_filled_full_exit_is_still_filed_as_the_closing_order():
    h, tracker, pos = await _exit(status="", own=50)
    pending = oc.get_uncertain("ORB", "RELIANCE")
    book = [
        {
            "orderid": "EX1", "symbol": "RELIANCE", "action": "SELL", "quantity": 50,
            "order_status": "complete", "strategy": "ORB",
            "timestamp": pending.since.strftime("%Y-%m-%d %H:%M:%S"),
        }
    ]
    h2 = harness(tracker=tracker, fetch_orderbook=AsyncMock(return_value=book))
    with h2.stack:
        await sweep_unresolved_orders()
    assert pos.sl_order_id == "EX1"
    assert pos.quantity == 50


@pytest.mark.asyncio
async def test_a_late_filled_partial_exit_books_its_own_leg_once():
    # 25 shares bought at 2500 and sold at 2520: +500 for the leg.
    h2, tracker, pos = await _held_partial(sweep_fill=2520.0)
    assert pos.realized_pnl == 500.0
    h2.risk.record_partial_close.assert_called_once_with(500.0, strategy="ORB")
    h2.risk.record_close.assert_not_called()  # the position is still open: no slot freed
    assert tracker._day_pnl == 500.0
    assert tracker._day_trades == 0  # a leg is not a completed trade


@pytest.mark.asyncio
async def test_a_late_filled_partial_exit_with_no_readable_price_books_nothing():
    h2, tracker, pos = await _held_partial(sweep_fill=None)
    assert pos.realized_pnl == 0.0
    h2.risk.record_partial_close.assert_not_called()
    assert h2.logged.has("leg P&L not booked (no fill price)", "CRITICAL")
