"""BUG-084 fix round 2: a close of an entry whose fill the order book PROVES books normally;
an unreadable fill refuses; a readable exact zero releases the entry as an orphan, no P&L."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import BookEntry, PositionTracker


def _setup():
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()
    a = _make_position(fill_price=0.0, entry_order_id="EA")  # entry registered with fill 0
    a.sl_order_id = "SLA"
    b = _make_position(strategy="OTHER", fill_price=2501.0, entry_order_id="EB")
    b.sl_order_id = "SLB"
    eng = _make_engine()
    eng._state(ORB).open_positions = 1
    tr = PositionTracker(eng)
    tr._last_realised_pnl = 0.0
    tr.register(a)
    tr.register(b)
    book = {"RELIANCE": BookEntry(quantity=50, ltp=2490.0, exchange="NSE", product="MIS")}
    return a, tr, book


async def _check(a, tr, book, orderbook):
    with (
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=2480.0)),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=-1000.0)),
        patch.object(tr, "_record_closed_trade", AsyncMock()) as rec,
        patch.object(tr._risk_engine, "record_close") as risk_close,
        capturing() as logs,
    ):
        closed = await tr._check_one_position(tr._key("RELIANCE", ORB), a, book, MagicMock())
    return closed, rec, risk_close, logs


@pytest.mark.asyncio
async def test_proven_filled_entry_with_own_stop_fill_is_booked():
    a, tr, book = _setup()
    ob = [{"orderid": "EA", "filled_quantity": 50, "order_status": "complete"}]
    closed, rec, risk_close, _ = await _check(a, tr, book, ob)
    assert closed is True
    rec.assert_awaited_once()
    # P&L from the stop's own fill: LONG from the signal price to 2480 over the quantity
    expected = (2480.0 - a.entry_price) * a.quantity if a.direction.value == "LONG" else (a.entry_price - 2480.0) * a.quantity
    assert risk_close.call_args.args[0] == pytest.approx(expected)
    assert a.fill_price == a.entry_price
    assert tr._key("RELIANCE", ORB) not in tr._positions  # the flat leg is not left tracked


@pytest.mark.asyncio
@pytest.mark.parametrize("orderbook", [None, [], [{"orderid": "EA", "order_status": "complete"}]])
async def test_unreadable_fill_refuses_and_books_nothing(orderbook):
    a, tr, book = _setup()
    closed, rec, risk_close, logs = await _check(a, tr, book, orderbook)
    assert closed is False
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert tr._last_realised_pnl == 0.0
    assert "NOT releasing as an orphan" in logs.text("CRITICAL")
    assert executor.UNRESOLVED_BROKER_IDENTITIES  # registry key kept
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_unreadable_critical_is_rate_limited():
    a, tr, book = _setup()
    with capturing() as logs:
        for _ in range(3):
            with (
                patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=None)),
                patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)),
            ):
                assert await tr._book_broker_close(tr._key("RELIANCE", ORB), a, timedelta(minutes=5), MagicMock(), None) is False
    assert logs.count("NOT releasing as an orphan", "CRITICAL") == 1
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_exact_zero_releases_an_orphan_and_books_no_pnl():
    a, tr, book = _setup()
    ob = [{"orderid": "EA", "filled_quantity": 0, "order_status": "cancelled"}]
    # Round 3: a stop fill would now contradict the zero (see test_bug084_fix3), so no stop fill here.
    with (
        # Round 5: the genuine zero needs the stop positively reported cancelled (not just unreadable).
        patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=ob)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=-1000.0)),
        patch("signal_engine.engine.tracker.cancel_order", AsyncMock()),
        patch.object(tr, "_record_closed_trade", AsyncMock()) as rec,
        patch.object(tr._risk_engine, "record_close") as risk_close,
    ):
        closed = await tr._book_broker_close(tr._key("RELIANCE", ORB), a, timedelta(minutes=5), MagicMock(), None)
    assert closed is True
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr._last_realised_pnl == 0.0
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
