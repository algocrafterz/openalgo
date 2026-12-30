"""BUG-084 fix round 4: Guard 2 (tracker._verify_unconfirmed_fill) and main._abort_exit_on_rejected_entry
do not release a readable exact-zero entry fill when its protective stop is CONFIRMED FILLED (check (a)
of tracker._refuse_contradicted_zero, reused). A genuine zero fill (no stop fill, not seen open) is
still released as an orphan; the stop is read only in the exact-zero case."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_bug084_fix2 import _setup

_AGE = timedelta(minutes=5)


def _ob(filled=0, status="cancelled"):
    return [{"orderid": "EA", "filled_quantity": filled, "order_status": status}]


async def _guard2(tr, a, orderbook, stop_fill):
    stop = AsyncMock(return_value=stop_fill)
    # Round 5: the entry reads "cancelled"; the stop reads "complete" when it filled, else "cancelled".
    status = AsyncMock(side_effect=lambda oid, strat: "cancelled" if (oid == "EA" or stop_fill is None) else "complete")
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", status),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", stop),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch.object(tr, "_release_orphan", AsyncMock()) as orphan,
        patch.object(tr._risk_engine, "record_close") as risk_close,
        patch.object(tr, "_record_closed_trade", AsyncMock()) as rec,
        capturing() as logs,
    ):
        verdict = await tr._verify_unconfirmed_fill(tr._key("RELIANCE", ORB), a, _AGE, MagicMock())
        again = await tr._verify_unconfirmed_fill(tr._key("RELIANCE", ORB), a, _AGE, MagicMock())
    return verdict, again, orphan, risk_close, rec, stop, logs


async def _abort(tr, a, orderbook, stop_fill):
    from signal_engine.engine import main

    stop = AsyncMock(return_value=stop_fill)
    tstatus = AsyncMock(side_effect=lambda oid, strat: "cancelled" if stop_fill is None else "complete")
    a.exit_pending = True
    with (
        patch.object(main, "fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_order_status", tstatus),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", stop),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch.object(main, "tracker", tr),
        patch.object(main, "risk_engine", MagicMock()) as risk,
        patch.object(main, "cancel_order", AsyncMock()) as cancel,
        patch.object(tr, "unregister", MagicMock()) as unreg,
        patch.dict(main._sl_hit_unproven_alerted, {}, clear=True),
        capturing() as logs,
    ):
        sig = MagicMock(symbol="RELIANCE", strategy="ORB")
        result = await main._abort_exit_on_rejected_entry(sig, a)
        again = await main._abort_exit_on_rejected_entry(sig, a)
    return result, again, cancel, unreg, risk, stop, logs


@pytest.mark.asyncio
async def test_guard2_zero_fill_with_stop_confirmed_filled_is_not_released():
    a, tr, _book = _setup()
    verdict, again, orphan, risk_close, rec, stop, logs = await _guard2(tr, a, _ob(0), 2480.0)
    assert verdict == "wait" and again == "wait"
    orphan.assert_not_awaited()
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert executor.UNRESOLVED_BROKER_IDENTITIES  # registry key kept
    assert "(a)" in logs.text("CRITICAL") and "SLA" in logs.text("CRITICAL")
    assert logs.count("operator reconciliation", "CRITICAL") == 1  # rate limited (600 s)
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_guard2_genuine_zero_fill_is_still_released():
    a, tr, _book = _setup()
    verdict, _again, orphan, _risk, rec, stop, logs = await _guard2(tr, a, _ob(0), None)
    assert verdict == "orphaned"
    orphan.assert_awaited()
    rec.assert_not_awaited()
    assert not logs.text("CRITICAL")
    stop.assert_not_awaited()  # round 5: a stop that reads cancelled needs no fill-price read
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_guard2_stop_is_not_read_when_quantity_is_positive_or_unreadable():
    for ob in (_ob(30), []):
        a, tr, _book = _setup()
        verdict, _again, orphan, _risk, _rec, stop, _logs = await _guard2(tr, a, ob, 2480.0)
        assert verdict == "wait"
        orphan.assert_not_awaited()
        stop.assert_not_awaited()
        executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_zero_fill_with_stop_confirmed_filled_keeps_everything():
    a, tr, _book = _setup()
    result, again, cancel, unreg, risk, stop, logs = await _abort(tr, a, _ob(0), 2480.0)
    assert result is True and again is True and a.exit_pending is False
    cancel.assert_not_awaited()
    unreg.assert_not_called()
    risk.record_rejection.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert executor.UNRESOLVED_BROKER_IDENTITIES
    assert "(a)" in logs.text("CRITICAL")
    assert logs.count("operator reconciliation", "CRITICAL") == 1  # rate limited (600 s)
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_genuine_zero_fill_still_cancels_stop_and_unregisters():
    a, tr, _book = _setup()
    result, _again, cancel, unreg, risk, stop, logs = await _abort(tr, a, _ob(0), None)
    assert result is True
    cancel.assert_awaited()
    unreg.assert_called()
    risk.record_rejection.assert_called()
    assert not logs.text("CRITICAL")
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_stop_is_not_read_when_quantity_is_positive():
    a, tr, _book = _setup()
    result, _again, cancel, unreg, _risk, stop, _logs = await _abort(tr, a, _ob(30), 2480.0)
    assert result is True
    cancel.assert_not_awaited()
    unreg.assert_not_called()
    stop.assert_not_awaited()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
