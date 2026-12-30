"""Shared factories for the main-pipeline test modules.

Split out of the former 1,878-line test_main.py so the entry, exit, partial-exit
and helper suites can each live in their own file without duplicating setup.
"""

from unittest.mock import AsyncMock, MagicMock

from signal_engine.engine.models import Direction, OrderStatus, TradeResult


def _bracket_trade_results():
    sl_result = TradeResult(order_id="SL001", status=OrderStatus.SUCCESS, message="ok")
    tp_result = TradeResult(order_id="TP001", status=OrderStatus.SUCCESS, message="ok")
    return sl_result, tp_result


def _valid_message():
    # VBL, not RELIANCE: a symbol outside ORB-PY's universe, so these tests exercise the plain Pine path.
    return "ORB LONG\nSymbol: VBL\nEntry: 2500\nSL: 2485\nTP: 2540"


def _mock_signal():
    sig = MagicMock()
    sig.strategy = "ORB"
    sig.direction = Direction.LONG
    sig.symbol = "VBL"
    sig.entry = 2500.0
    sig.sl = 2485.0
    sig.tp = 2540.0
    return sig


def tracker_mock() -> MagicMock:
    """Stand-in for the module-level PositionTracker.

    A bare MagicMock returns non-awaitable attributes, so the tracker's coroutine
    methods have to be AsyncMock explicitly. Used via
    patch("signal_engine.engine.main.tracker", new_callable=tracker_mock).
    """
    m = MagicMock()
    m.book_close = AsyncMock()
    m.send_day_summary = AsyncMock()
    m.maybe_send_day_summary = AsyncMock()
    m.fetch_own_position = AsyncMock(return_value=0)
    # The position-book-row read that counts as proof of flatness (None = no row / unreadable).
    m.fetch_own_position_proven = AsyncMock(return_value=0)
    m.other_strategy_exit_in_flight = MagicMock(return_value=False)  # no other strategy exiting
    m.find_position = MagicMock(return_value=None)  # an empty tracker: nothing held yet
    return m
