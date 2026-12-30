"""BUG-084 final corrections.

1. No automatic release of an entry hold, anywhere: dead zero-fill rows are evidence only.
2. Partial-fill loss paths: tracker Guard 3 and main._abort_exit_on_rejected_entry read the
   order's filled quantity before treating a rejection / cancellation as unfilled.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import db, executor, main, order_reconcile
from signal_engine.engine.models import Action, Direction, Order, Signal
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_late_entry_hold import (  # noqa: F401  (fixtures + helpers)
    KEY,
    _clean,
    _criticals,
    _hold,
    _no_real_sleep,
    _row,
    _signal,
    _order,
    engine,
)
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker

NOTE = "operator may confirm via --resolve-entry"


def _patches(book):
    return (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    )


def _stamp():
    return (datetime.now(IST) + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")


# --- item 1: no automatic release ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [60.0, 400.0, 3 * 86400.0])
async def test_dead_zero_rows_never_release_same_day_or_carried(engine, age):
    pending = _hold(engine, age=age)
    book = [
        _row(status="cancelled", order_id="D1", filled=0, stamp=_stamp()),
        _row(status="rejected", order_id="D2", filled="0", stamp=_stamp()),
    ]
    messages, sink = _criticals()
    p1, p2 = _patches(book)
    try:
        with p1, p2:
            await main.sweep_unresolved_orders()
    finally:
        logger.remove(sink)
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    assert engine.pending_entries_for("BREAKOUT-PY") == 1
    assert not (db.get_timeout_hold(pending.row_id) or {}).get("resolution")
    assert not any("ENTRY HOLD RELEASED" in m for m in messages)
    # the dead-zero set is REPORTED as evidence for the operator
    assert any("ENTRY UNRESOLVED" in m and NOTE in m for m in messages)
    assert NOTE in db.get_timeout_hold(pending.row_id)["evidence"]


@pytest.mark.asyncio
async def test_dead_zero_evidence_report_is_rate_limited(engine):
    _hold(engine, age=60.0)
    book = [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]
    messages, sink = _criticals()
    p1, p2 = _patches(book)
    try:
        with p1, p2:
            await main.sweep_unresolved_orders()
            order_reconcile._last_checked.clear()
            await main.sweep_unresolved_orders()
            assert len([m for m in messages if "ENTRY UNRESOLVED" in m]) == 1
            order_reconcile._last_checked.clear()
            order_reconcile._last_alerted[("BREAKOUT-PY", "NTPC")] -= timedelta(seconds=601)
            await main.sweep_unresolved_orders()
            assert len([m for m in messages if "ENTRY UNRESOLVED" in m]) == 2
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("book", [[], None])
async def test_empty_or_unreadable_book_never_releases(engine, book):
    pending = _hold(engine, age=60.0)
    p1, p2 = _patches(book)
    with p1, p2:
        for _ in range(3):
            order_reconcile._last_checked.clear()
            await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES


@pytest.mark.asyncio
async def test_operator_resolution_still_releases_a_dead_zero_hold(engine):
    from signal_engine.intake import ingest_outbox

    pending = _hold(engine, age=60.0)
    ok, _ = ingest_outbox.resolve_entry_hold(
        pending.row_id, "NTPC", "NSE", "B1", "cancelled", "0", "checked at the broker"
    )
    assert ok
    await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES
    assert engine.pending_entries_for("BREAKOUT-PY") == 0


@pytest.mark.asyncio
async def test_immediate_timeout_path_holds_on_dead_zero_rows_instead_of_returning_no_hold(engine):
    """_recover_ambiguous_entry_timeout used to return None (no hold) on release_proof."""
    since = datetime.now(IST).replace(microsecond=0) - timedelta(seconds=5)
    book = [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]
    signal, order = _signal(), _order()
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main._recover_ambiguous_entry_timeout(signal, order, since)
    held = order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC")
    assert held is not None and NOTE in held.evidence
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES


def test_no_remaining_automatic_release_call_site():
    """Only the operator path calls _release_entry_hold; no resolution is ever written by 'auto'."""
    import inspect

    src = inspect.getsource(main)
    assert 'by="auto' not in src and '"by": "auto"' not in src
    # The set of calling functions is asserted in test_bug084_fix1.py (AST, not a text count).


# --- item 2a: tracker Guard 3 ----------------------------------------------------------------------


async def _guard3(entry_order_id, book):
    engine_ = _make_engine()
    engine_._state(ORB).open_positions = 1
    tracker = PositionTracker(engine_)
    tracker._last_realised_pnl = 0.0
    pos = _make_position(fill_price=0.0, entry_order_id=entry_order_id)
    pos.sl_order_id = "SL_G3"
    tracker.register(pos)
    cancel = AsyncMock(return_value=True)
    with (
        patch("signal_engine.engine.tracker.fetch_positionbook", new_callable=AsyncMock, return_value=[]),
        # Round 5: the entry reads "open"; the stop SL_G3 reads "cancelled" (positively not filled), so a
        # readable exact zero is still the genuine orphan. An unreadable / pending stop now retains
        # (see test_bug084_fix5).
        patch(
            "signal_engine.engine.tracker.fetch_order_status",
            new=AsyncMock(side_effect=lambda oid, strat: "cancelled" if oid == "SL_G3" else "open"),
        ),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=book)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
        patch("signal_engine.engine.tracker.cancel_order", cancel),
        patch.object(PositionTracker, "_resolve_stuck_order", AsyncMock(return_value="proceed")),
        capturing() as logs,
    ):
        # Reach Guard 3 directly through the booking path the poll uses.
        result = await tracker._book_broker_close(
            "RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), None
        )
    return tracker, pos, result, cancel, logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "book",
    [
        [{"orderid": "G3E"}],  # filled quantity missing
        [{"orderid": "G3E", "filled_quantity": None}],
        [{"orderid": "G3E", "filled_quantity": "abc"}],
        [],  # order not on the book
        None,  # book unreadable
    ],
)
async def test_guard3_positive_or_unknown_fill_is_not_an_orphan(book):
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()
    tracker, pos, result, cancel, logs = await _guard3("G3E", book)
    assert result is False  # the tracked entry is kept
    assert tracker.tracked_count == 1
    cancel.assert_not_awaited()  # its stop is not cancelled
    assert not logs.has("ORPHANED POSITION", "ERROR")
    assert logs.has("NOT releasing as an orphan", "CRITICAL")
    key = ("RELIANCE", "NSE")
    assert key in executor.UNRESOLVED_BROKER_IDENTITIES and key in executor.UNRESOLVED_MANUAL_KEYS
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()


@pytest.mark.asyncio
async def test_guard3_no_entry_order_id_is_unknown_not_zero():
    tracker, pos, result, cancel, logs = await _guard3("", [])
    assert result is False and tracker.tracked_count == 1
    cancel.assert_not_awaited()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("zero", [0, "0"])
async def test_guard3_readable_exact_zero_keeps_the_existing_orphan_release(zero):
    tracker, pos, result, cancel, logs = await _guard3("G3E", [{"orderid": "G3E", "filled_quantity": zero}])
    assert result is True
    cancel.assert_awaited_once_with("SL_G3", pos.strategy)
    assert logs.has("ORPHANED POSITION", "ERROR")


@pytest.mark.asyncio
async def test_guard3_critical_is_rate_limited_and_nothing_is_resent():
    engine_ = _make_engine()
    engine_._state(ORB).open_positions = 1
    tracker = PositionTracker(engine_)
    tracker._last_realised_pnl = 0.0
    pos = _make_position(fill_price=0.0, entry_order_id="G3E")
    tracker.register(pos)
    with (
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=[{"orderid": "G3E"}])),  # unreadable quantity
        patch("signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0),
        patch("signal_engine.engine.tracker.cancel_order", new_callable=AsyncMock) as cancel,
        capturing() as logs,
    ):
        for _ in range(4):
            assert await tracker._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), None) is False
    assert logs.count("NOT releasing as an orphan", "CRITICAL") == 1
    cancel.assert_not_awaited()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()


# --- item 2b: main._abort_exit_on_rejected_entry ---------------------------------------------------


def _exit_signal():
    return Signal(strategy="ORB", direction=Direction.LONG, symbol="RELIANCE", entry=100.0, sl=99.0, tp=0.0)


async def _abort(status, filled):
    pos = _make_position(fill_price=0.0, entry_order_id="AE1")
    pos.sl_order_id = "SL_AE"
    pos.exit_pending = True
    tr = MagicMock()
    tr._entry_filled_quantity = AsyncMock(return_value=filled)
    tr._refuse_contradicted_zero = AsyncMock(return_value=False)  # round 4: no stop-fill evidence
    tr.unregister = MagicMock()
    risk = MagicMock()
    cancel = AsyncMock(return_value=True)
    with (
        patch.object(main, "fetch_order_status", AsyncMock(return_value=status)),
        patch.object(main, "tracker", tr),
        patch.object(main, "risk_engine", risk),
        patch.object(main, "cancel_order", cancel),
        patch.dict(main._sl_hit_unproven_alerted, {}, clear=True),
        capturing() as logs,
    ):
        result = await main._abort_exit_on_rejected_entry(_exit_signal(), pos)
        again = await main._abort_exit_on_rejected_entry(_exit_signal(), pos)
    return pos, result, again, tr, risk, cancel, logs


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "REJECTED", "cancel"])
@pytest.mark.parametrize("filled", [25, None])
async def test_abort_exit_positive_or_unknown_fill_keeps_the_entry(status, filled):
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()
    pos, result, again, tr, risk, cancel, logs = await _abort(status, filled)
    assert result is True and again is True  # the exit is abandoned, nothing is sent
    cancel.assert_not_awaited()  # the stop stays
    tr.unregister.assert_not_called()  # the entry stays tracked
    risk.record_rejection.assert_not_called()  # the slot is not released
    assert pos.exit_pending is False
    assert ("RELIANCE", "NSE") in executor.UNRESOLVED_BROKER_IDENTITIES
    assert ("RELIANCE", "NSE") in executor.UNRESOLVED_MANUAL_KEYS
    assert logs.count("exit abandoned", "CRITICAL") == 1  # rate limited (second call is silent)
    assert not logs.has("aborting exit (no real position)")
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()


@pytest.mark.asyncio
async def test_abort_exit_readable_zero_keeps_the_existing_behaviour():
    pos, result, again, tr, risk, cancel, logs = await _abort("rejected", 0)
    assert result is True
    cancel.assert_awaited_with("SL_AE", "ORB")
    tr.unregister.assert_called()
    risk.record_rejection.assert_called()
    assert logs.has("aborting exit (no real position)")


@pytest.mark.asyncio
async def test_abort_exit_does_not_read_the_fill_for_a_live_entry():
    pos, result, again, tr, risk, cancel, logs = await _abort("open", 0)
    assert result is False and again is False
    tr._entry_filled_quantity.assert_not_awaited()
