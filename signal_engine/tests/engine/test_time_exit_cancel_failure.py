"""Time exit (EOD pass): a stop must not be left working beside a MARKET exit.

Call path (frozen EOD design): tracker.time_exit_all -> _square_off_strategies (per leg: cancel the
leg's OWN stop order id, read that stop once with fetch_order_detail; only a CANCELLED stop with a
readable filled quantity of zero permits the single MARKET exit) -> _verify_positions_closed (ONE
positionbook read, no retry) -> _eod_working_stops (stops still working, an integer or 'unavailable').

The old design cancelled every working order of the strategy from the order book, confirmed the book
was clean (re-cancelling by id), and retried the close. All of that is gone: no order-book cancel,
no confirmation loop, no retry. A stop that is not confirmed cancelled with zero fill is NOT
followed by an exit (a close beside a live or filled stop can reverse the position); the leg stays
tracked and a CRITICAL "EOD still open" / "EOD unverifiable" line carries the evidence.

The broker-wide cancel-all is never used (BUG-019).
"""

from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker

STRAT = "EVWAP-EARLY-PY"


def _order(status="trigger pending", strategy=STRAT, symbol="PFC", product="MIS", oid="SL1"):
    return {
        "orderid": oid,
        "symbol": symbol,
        "action": "BUY",
        "pricetype": "SL-M",
        "product": product,
        "order_status": status,
        "strategy": strategy,
    }


def _stop(status="cancelled", filled=0):
    return {"order_status": status, "filled_quantity": filled}


def _row(symbol="PFC", qty=50):
    return {"symbol": symbol, "exchange": "NSE", "product": "MIS", "quantity": qty}


def _recording_close(tracker, calls=None):
    """A _close_strategy stand-in that records the leg like the real one (one attempt per leg)."""

    async def close(strategy, symbols, only_key=None):
        if calls is not None:
            calls.append("close")
        tracker._eod_attempt_keys.add(only_key)
        return True

    return AsyncMock(side_effect=close)


async def _time_exit(cancel_results, detail, book_rows, orderbook=(), sl_id="SL1"):
    """detail: the stop's fetch_order_detail result (None = unreadable); book_rows: the positionbook
    rows (None = unreadable); orderbook: what the end-of-pass working-stops read sees."""
    engine = _make_engine()
    engine._state(STRAT).open_positions = 1
    tracker = PositionTracker(engine)
    tracker.register(_make_position(symbol="PFC", strategy=STRAT, product="MIS", sl_order_id=sl_id))
    cancel = AsyncMock(return_value=True)  # cancel_all_orders: must never be awaited (BUG-019)
    cancel_one = AsyncMock(side_effect=list(cancel_results) + [True] * 10)  # cancels go by order id
    close = _recording_close(tracker)
    with (
        patch("signal_engine.engine.api_client.cancel_all_orders", cancel),
        patch("signal_engine.engine.tracker.cancel_order", cancel_one),
        patch("signal_engine.engine.tracker.fetch_order_detail", new_callable=AsyncMock, return_value=detail) as read_stop,
        patch.object(PositionTracker, "_close_strategy", close),
        patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=book_rows),
        patch("signal_engine.engine.tracker.fetch_net_position", new_callable=AsyncMock, return_value=50),
        patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=list(orderbook)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
        patch("asyncio.sleep", new_callable=AsyncMock),
        capturing() as logs,
    ):
        await tracker.time_exit_all()
    tracker.cancel_one = cancel_one  # test handle on the by-id cancels
    tracker.read_stop = read_stop
    assert cancel.await_count == 0  # the broker-wide cancel-all is never used
    return tracker, cancel, close, logs


def _alerts(logs) -> str:
    """Every warning, error and critical line logged: outgoing alerts no longer exist."""
    return logs.text("WARNING")


def _critical(logs) -> str:
    return logs.text("CRITICAL")


@pytest.mark.asyncio
class TestTimeExitStopNotLeftWorking:
    async def test_clean_cancel_is_unchanged_one_cancel_one_close(self):
        tracker, cancel, close, logs = await _time_exit([True], _stop(), [])
        assert tracker.cancel_one.await_count == 1 and close.await_count == 1
        assert tracker.tracked_count == 0
        assert "EOD still open" not in _critical(logs) and "EOD unverifiable" not in _critical(logs)

    async def test_api_success_is_not_proof_the_stop_state_decides(self):
        # RETARGET of "the book decides" (re-cancel loop removed): the cancel API says success but the
        # stop's own state still reads trigger pending -> no exit, no re-cancel, reported still open
        tracker, cancel, close, logs = await _time_exit(
            [True], _stop("trigger pending", 0), [_row()], orderbook=[_order()]
        )
        assert tracker.cancel_one.await_count == 1  # was 2: no re-cancel
        assert tracker.read_stop.await_count == 1
        assert close.await_count == 0
        critical = _critical(logs)
        assert "EOD still open" in critical and "SL1" in critical and "trigger pending" in critical

    async def test_stop_still_working_on_a_flat_position_alerts(self):
        # position flat yet the stop never leaves the book: no exit, one cancel (was three re-cancels),
        # CRITICAL names the stop, and the summary counts it as a working stop remaining
        tracker, cancel, close, logs = await _time_exit(
            [True], _stop("open", 0), [], orderbook=[_order()]
        )
        assert close.await_count == 0
        assert tracker.cancel_one.await_count == 1
        assert "EOD still open" in _critical(logs) and "SL1" in _critical(logs)
        assert "working_stops_remaining=1" in logs.text("INFO")

    async def test_cancel_api_failed_but_stop_already_filled_sends_no_exit(self):
        # INVERT: the stop filled before the cancel (API refused). It used to close beside it; now a
        # completed stop means no exit (the stop already flattened or reversed the position)
        tracker, cancel, close, logs = await _time_exit([False], _stop("complete", 50), [])
        assert tracker.cancel_one.await_count == 1  # was 2 (the pre-close retry is gone)
        assert close.await_count == 0
        assert "EOD still open" in _critical(logs) and "complete" in _critical(logs)

    async def test_unreadable_stop_state_is_unverifiable_and_sends_no_exit(self):
        # RETARGET of "unreadable order book": the stop's state cannot be read
        tracker, cancel, close, logs = await _time_exit([True], None, [_row()])
        assert close.await_count == 0
        assert cancel.await_count == 0  # no cancel-all fallback
        assert tracker.cancel_one.await_count == 1  # its own stop, once
        assert tracker.read_stop.await_count == 1  # no retry
        assert "EOD unverifiable" in _critical(logs) and "unreadable" in _critical(logs)

    async def test_other_strategies_and_finished_orders_are_ignored(self):
        book = [
            _order(strategy="BREAKOUT-PY", symbol="TCS", oid="OTHER1"),
            _order("rejected", oid="OLD1"),
            _order("complete", oid="OLD2"),
        ]
        tracker, cancel, close, logs = await _time_exit([True], _stop(), [], orderbook=book)
        assert [c.args for c in tracker.cancel_one.await_args_list] == [("SL1", STRAT)]  # only its own stop
        assert "working_stops_remaining=0" in logs.text("INFO")
        assert "EOD still open" not in _critical(logs)

    async def test_untagged_mis_stop_on_a_squared_off_symbol_is_not_ours_any_more(self):
        # INVERT: it used to count as ours (cancelled with re-cancels, close blocked). Now only the
        # leg's own stop id is cancelled; the untagged stop is not touched
        tracker, cancel, close, logs = await _time_exit(
            [True], _stop(), [], orderbook=[_order(strategy="", oid="UNTAGGED1")]
        )
        assert [c.args[0] for c in tracker.cancel_one.await_args_list] == ["SL1"]
        assert close.await_count == 1
        assert "EOD still open" not in _critical(logs)


@pytest.mark.asyncio
class TestCancelAllSkipsTriggerPending:
    """2026-10-12: OpenAlgo's sandbox cancelallorder filters status "trigger_pending" while it stores
    "trigger pending", so it reports success and leaves every SL-M working. PAYTM's stop then opened a
    long at 15:12. The EOD pass cancels the leg's own stop by its order id (no cancel-all at all)."""

    async def test_working_stop_is_cancelled_by_its_order_id(self):
        engine = _make_engine()
        engine._state(STRAT).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(
            _make_position(symbol="PAYTM", strategy=STRAT, product="MIS", sl_order_id="26101208861159")
        )
        book = {"rows": [_order(symbol="PAYTM") | {"orderid": "26101208861159"}]}

        async def fetch_book():
            return list(book["rows"])

        async def cancel_by_id(order_id, strategy):
            book["rows"] = [o for o in book["rows"] if o["orderid"] != order_id]
            return True

        async def stop_state(order_id, strategy):
            return _stop("cancelled" if not book["rows"] else "trigger pending", 0)

        cancel_all = AsyncMock(return_value=True)  # "success", but cancels nothing (the core bug)
        cancel_one = AsyncMock(side_effect=cancel_by_id)
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", cancel_all),
            patch("signal_engine.engine.tracker.cancel_order", cancel_one),
            patch("signal_engine.engine.tracker.fetch_order_detail", AsyncMock(side_effect=stop_state)),
            patch.object(PositionTracker, "_close_strategy", _recording_close(tracker)),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_net_position", new_callable=AsyncMock, return_value=0),
            patch("signal_engine.engine.tracker.fetch_orderbook", side_effect=fetch_book),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock),
            capturing() as logs,
        ):
            await tracker.time_exit_all()
        cancel_one.assert_awaited_once_with("26101208861159", STRAT)
        assert cancel_all.await_count == 0
        assert book["rows"] == []
        assert "EOD still open" not in _critical(logs)
        assert "working_stops_remaining=0" in logs.text("INFO")


@pytest.mark.asyncio
class TestNoCloseBesideAnUnconfirmedStop:
    """The exit goes out only after the stop's own state reads cancelled with zero fill."""

    async def test_the_stop_is_cancelled_and_confirmed_before_the_close(self):
        calls = []
        state = {"status": "trigger pending"}

        async def cancel_by_id(order_id, strategy):
            calls.append("cancel " + order_id)
            state["status"] = "cancelled"
            return True

        async def stop_state(order_id, strategy):
            calls.append("read " + order_id)
            return _stop(state["status"], 0)

        engine = _make_engine()
        engine._state(STRAT).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="PFC", strategy=STRAT, product="MIS", sl_order_id="SL1"))
        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.cancel_order", AsyncMock(side_effect=cancel_by_id)),
            patch("signal_engine.engine.tracker.fetch_order_detail", AsyncMock(side_effect=stop_state)),
            patch.object(PositionTracker, "_close_strategy", _recording_close(tracker, calls)),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_net_position", new_callable=AsyncMock, return_value=0),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await tracker.time_exit_all()
        assert calls == ["cancel SL1", "read SL1", "close"]

    async def test_a_skipped_position_keeps_its_stop_and_its_tracking(self):
        tracker, cancel, close, logs = await _time_exit(
            [True], _stop("open", 0), [_row()], orderbook=[_order()]
        )
        assert close.await_count == 0
        assert tracker.cancel_one.await_count == 1  # was 1 + 3: no re-cancels
        assert tracker.tracked_count == 1  # left for the poll to book the stop or broker close
        critical = _critical(logs)
        assert "EOD still open" in critical and STRAT in critical and "SL1" in critical

    async def test_one_strategy_skipped_the_other_still_closed(self):
        other = "BREAKOUT-PY"
        engine = _make_engine()
        engine._state(STRAT).open_positions = 1
        engine._state(other).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position(symbol="PFC", strategy=STRAT, product="MIS", sl_order_id="SL1"))
        tracker.register(_make_position(symbol="TCS", strategy=other, product="MIS", sl_order_id="SL2"))
        close = _recording_close(tracker)

        async def stop_state(order_id, strategy):
            return _stop("open", 0) if order_id == "SL1" else _stop("cancelled", 0)  # only SL1 is stuck

        with (
            patch("signal_engine.engine.api_client.cancel_all_orders", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.cancel_order", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.fetch_order_detail", AsyncMock(side_effect=stop_state)),
            patch.object(PositionTracker, "_close_strategy", close),
            patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[_row("PFC", 50)]),
            patch("signal_engine.engine.tracker.fetch_net_position", new_callable=AsyncMock, return_value=50),
            patch("signal_engine.engine.tracker.fetch_orderbook", new_callable=AsyncMock, return_value=[_order()]),
            patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await tracker.time_exit_all()
        assert [c.args[0] for c in close.await_args_list] == [other]
        assert tracker.find_position("PFC", STRAT) is not None
        assert tracker.find_position("TCS", other) is None

    async def test_a_position_left_open_by_the_exit_is_not_closed_again(self):
        """INVERT of "a retry close also waits for a confirmed cancel": there is no retry close. The exit
        leaves the position open, a stop has since reappeared: one close only, one cancel, no re-close."""
        tracker, cancel, close, logs = await _time_exit(
            [True], _stop(), [_row()], orderbook=[_order()]
        )
        assert close.await_count == 1
        assert tracker.cancel_one.await_count == 1
        assert "EOD still open" in _critical(logs)
        assert tracker.tracked_count == 1
