"""BUG-084 fix round 3: a readable exact zero fill that CONTRADICTS other evidence (the stop
filled, the entry order is complete, the position was seen open) is never released as an orphan;
a pure zero still is. Plus two booking paths: positive fill without a stop fill, and a zero P&L."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_bug084_fix2 import _check, _setup
from signal_engine.engine.tracker import BookEntry

_AGE = timedelta(minutes=5)


def _ob(status="cancelled", filled=0):
    return [{"orderid": "EA", "filled_quantity": filled, "order_status": status}]


async def _close(tr, a, orderbook, stop_fill=None, entry=None, realised=-1000.0):
    # Round 5: a stop is "not filled" only when positively cancelled; a fill reads as complete.
    stop_status = "complete" if stop_fill is not None else "cancelled"
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value=stop_status)),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=stop_fill)),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=realised)),
        patch.object(tr, "_record_closed_trade", AsyncMock()) as rec,
        patch.object(tr, "_release_orphan", AsyncMock()) as orphan,
        patch.object(tr._risk_engine, "record_close") as risk_close,
        capturing() as logs,
    ):
        closed = await tr._book_broker_close(tr._key("RELIANCE", ORB), a, _AGE, MagicMock(), entry)
    return closed, rec, orphan, risk_close, logs


def _assert_refused(tr, a, closed, rec, orphan, risk_close, logs, tag):
    assert closed is False
    rec.assert_not_awaited()
    orphan.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert tr._last_realised_pnl == 0.0
    assert executor.UNRESOLVED_BROKER_IDENTITIES  # registry key kept
    text = logs.text("CRITICAL")
    assert logs.count("operator reconciliation", "CRITICAL") == 1
    assert tag in text and "EA" in text and "SLA" in text
    assert "filled quantity 0" in text
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_zero_fill_with_stop_confirmed_filled_is_refused():
    a, tr, _book = _setup()
    res = await _close(tr, a, _ob("cancelled", 0), stop_fill=2480.0)
    _assert_refused(tr, a, *res, "(a)")


@pytest.mark.asyncio
async def test_zero_fill_with_shared_stop_fill_is_refused_through_the_poll():
    a, tr, book = _setup()
    closed, rec, risk_close, logs = await _check(a, tr, book, _ob("cancelled", 0))
    assert closed is False and tr._key("RELIANCE", ORB) in tr._positions
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert "(a)" in logs.text("CRITICAL")
    assert executor.UNRESOLVED_BROKER_IDENTITIES
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_zero_fill_with_status_complete_is_refused():
    a, tr, _book = _setup()
    res = await _close(tr, a, _ob("complete", 0))
    _assert_refused(tr, a, *res, "(b)")


@pytest.mark.asyncio
async def test_zero_fill_with_position_seen_nonzero_is_refused():
    a, tr, _book = _setup()
    a.ever_seen_nonzero_qty = True
    res = await _close(tr, a, _ob("cancelled", 0))
    _assert_refused(tr, a, *res, "(c)")


@pytest.mark.asyncio
async def test_pure_zero_still_releases_an_orphan():
    a, tr, _book = _setup()
    closed, rec, orphan, risk_close, logs = await _close(tr, a, _ob("cancelled", 0))
    assert closed is True
    orphan.assert_awaited_once()
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert not logs.has("operator reconciliation", "CRITICAL")


@pytest.mark.asyncio
async def test_contradiction_critical_is_rate_limited():
    a, tr, _book = _setup()
    a.ever_seen_nonzero_qty = True
    with capturing() as logs:
        for _ in range(3):
            with (
                patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
                patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=_ob())),
                patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)),
            ):
                assert await tr._book_broker_close(tr._key("RELIANCE", ORB), a, _AGE, MagicMock(), None) is False
    assert logs.count("operator reconciliation", "CRITICAL") == 1
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry, realised, expected",
    [
        (BookEntry(quantity=0, ltp=0.0, realised=-197.2, exchange="NSE", product="MIS"), -1000.0, -197.2),
        (None, -1000.0, -1000.0),  # no per-symbol figure: the portfolio delta
    ],
)
async def test_positive_fill_without_stop_fill_books_once_from_the_fallback(entry, realised, expected):
    a, tr, _book = _setup()
    closed, rec, orphan, risk_close, _ = await _close(
        tr, a, _ob("complete", 50), stop_fill=None, entry=entry, realised=realised
    )
    assert closed is True
    rec.assert_awaited_once()
    orphan.assert_not_awaited()
    risk_close.assert_called_once()
    assert risk_close.call_args.args[0] == pytest.approx(expected)
    assert a.fill_price == a.entry_price


@pytest.mark.asyncio
async def test_positive_fill_with_zero_pnl_books_once_and_guard3_does_not_release():
    a, tr, _book = _setup()
    key = tr._key("RELIANCE", ORB)
    entry = BookEntry(quantity=0, ltp=0.0, realised=0.0, exchange="NSE", product="MIS")
    closed, rec, orphan, risk_close, _ = await _close(tr, a, _ob("complete", 50), entry=entry, realised=0.0)
    assert closed is True
    risk_close.assert_called_once()
    assert risk_close.call_args.args[0] == 0.0
    rec.assert_awaited_once()
    tr._positions.pop(key, None)  # the caller removes a booked close
    # A later poll: the removed position is not booked again and Guard 3 releases nothing.
    again, rec2, orphan2, risk_close2, _ = await _close(tr, a, _ob("complete", 50), entry=entry, realised=0.0)
    assert again is False
    rec2.assert_not_awaited()
    orphan.assert_not_awaited()
    orphan2.assert_not_awaited()
    risk_close2.assert_not_called()


@pytest.mark.asyncio
async def test_guard2_cancelled_zero_fill_seen_open_is_kept():
    a, tr, _book = _setup()
    a.ever_seen_nonzero_qty = True
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=_ob())),
        patch.object(tr, "_release_orphan", AsyncMock()) as orphan,
        capturing() as logs,
    ):
        verdict = await tr._verify_unconfirmed_fill(tr._key("RELIANCE", ORB), a, _AGE, MagicMock())
    assert verdict == "wait"
    orphan.assert_not_awaited()
    assert "(c)" in logs.text("CRITICAL") and executor.UNRESOLVED_BROKER_IDENTITIES
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_zero_fill_seen_open_keeps_the_entry():
    from signal_engine.engine import main

    a, tr, _book = _setup()
    a.ever_seen_nonzero_qty = True
    a.exit_pending = True
    tr_mock = MagicMock()
    tr_mock._entry_filled_quantity = AsyncMock(return_value=0)
    cancel = AsyncMock()
    with (
        patch.object(main, "fetch_order_status", AsyncMock(return_value="cancelled")),
        patch.object(main, "tracker", tr_mock),
        patch.object(main, "risk_engine", MagicMock()) as risk,
        patch.object(main, "cancel_order", cancel),
        patch.dict(main._sl_hit_unproven_alerted, {}, clear=True),
        capturing() as logs,
    ):
        sig = MagicMock(symbol="RELIANCE", strategy="ORB")
        result = await main._abort_exit_on_rejected_entry(sig, a)
    assert result is True and a.exit_pending is False
    cancel.assert_not_awaited()
    tr_mock.unregister.assert_not_called()
    risk.record_rejection.assert_not_called()
    assert "operator reconciliation" in logs.text("CRITICAL")
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
