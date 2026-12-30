"""Fix round 1 for the late-entry hold MVP (reviewer findings B1-B3, M1-M3 and minors)."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import db, executor, main, order_reconcile, startup
from signal_engine.intake import ingest_outbox
from signal_engine.tests.risk_fixtures import _engine
from signal_engine.tests.engine.test_late_entry_hold import (  # noqa: F401 - fixtures + helpers
    KEY, _clean, _criticals, _hold, _no_real_sleep, _row, engine,
)
from signal_engine.common.timeutils import IST


def _stamp():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def _book_patches(book):
    return (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    )


# --- B1: a carried hold never auto-releases --------------------------------------------------------


@pytest.mark.asyncio
async def test_b1_carried_hold_is_not_released_by_todays_dead_row(engine):
    pending = _hold(engine, age=3 * 86400.0)
    book = [_row(status="cancelled", order_id="TODAY1", filled=0, stamp=_stamp())]
    p1, p2 = _book_patches(book)
    with p1, p2:
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    assert engine.pending_entries_for("BREAKOUT-PY") == 1
    assert not (db.get_timeout_hold(pending.row_id) or {}).get("resolution")


@pytest.mark.asyncio
async def test_b1_carried_hold_is_released_by_the_operator_only(engine):
    pending = _hold(engine, age=3 * 86400.0)
    ok, _ = ingest_outbox.resolve_entry_hold(
        pending.row_id, "NTPC", "NSE", "B1", "cancelled", "0", "checked at broker"
    )
    assert ok
    await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None


@pytest.mark.asyncio
async def test_b1_same_day_dead_zero_never_auto_releases(engine):
    # INVERTED (BUG-084): was test_b1_same_day_dead_zero_still_auto_releases. A same-day dead
    # zero-fill row is evidence only; the hold stays until the operator resolves it.
    pending = _hold(engine, age=60.0)
    book = [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]
    p1, p2 = _book_patches(book)
    with p1, p2:
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES


# --- B2: the tracker sweeps holds even with no tracked position ----------------------------------


async def _one_poll(trk, *, halted=False):
    """Run PositionTracker.start() for exactly one loop pass."""
    from signal_engine.engine import mode_guard
    from signal_engine.engine import tracker as tracker_mod

    async def stop(_s):
        trk._running = False

    sweep = AsyncMock()
    check = AsyncMock()
    with (
        patch.object(trk, "_load_realised_baseline", AsyncMock()),
        patch.object(trk, "check_positions", check),
        patch.object(trk, "_note_poll_ok", AsyncMock()),
        patch.object(tracker_mod.asyncio, "sleep", AsyncMock(side_effect=stop)),
        patch.object(main, "sweep_unresolved_orders", sweep),
        patch.object(mode_guard, "mode_halted", MagicMock(return_value=halted)),
    ):
        await trk.start()
    return sweep, check


@pytest.mark.asyncio
async def test_b2_hold_is_swept_with_zero_positions(engine):
    from signal_engine.engine import tracker as tracker_mod

    _hold(engine)
    trk = tracker_mod.PositionTracker(_engine(max_open_positions=3, max_trades_per_day=10))
    sweep, check = await _one_poll(trk)
    assert sweep.await_count == 1
    assert check.await_count == 0  # the rest of check_positions is not run without positions


@pytest.mark.asyncio
async def test_b2_no_hold_no_position_does_nothing(engine):
    from signal_engine.engine import tracker as tracker_mod

    trk = tracker_mod.PositionTracker(_engine(max_open_positions=3, max_trades_per_day=10))
    sweep, check = await _one_poll(trk)
    assert sweep.await_count == 0 and check.await_count == 0


@pytest.mark.asyncio
async def test_b2_halted_mode_skips_the_sweep_and_a_failing_sweep_keeps_the_loop(engine):
    from signal_engine.engine import tracker as tracker_mod

    _hold(engine)
    trk = tracker_mod.PositionTracker(_engine(max_open_positions=3, max_trades_per_day=10))
    sweep, _ = await _one_poll(trk, halted=True)
    assert sweep.await_count == 0

    trk2 = tracker_mod.PositionTracker(_engine(max_open_positions=3, max_trades_per_day=10))

    async def stop(_s):
        trk2._running = False

    boom = AsyncMock(side_effect=RuntimeError("book down"))
    from signal_engine.engine import mode_guard

    with (
        patch.object(trk2, "_load_realised_baseline", AsyncMock()),
        patch.object(trk2, "_note_poll_ok", AsyncMock()),
        patch.object(trk2, "_note_poll_failed", AsyncMock()) as failed,
        patch.object(tracker_mod.asyncio, "sleep", AsyncMock(side_effect=stop)),
        patch.object(main, "sweep_unresolved_orders", boom),
        patch.object(mode_guard, "mode_halted", MagicMock(return_value=False)),
    ):
        await trk2.start()  # must return normally
    assert boom.await_count == 1
    assert failed.await_count == 0  # the sweep failure is contained, the poll still counts as ok


# --- B3: reservations survive the in-process midnight rollover -----------------------------------


def test_b3_carried_hold_still_blocks_after_rollover_and_spares_trades_cap():
    eng = _engine(max_open_positions=1, max_trades_per_day=1)
    yesterday = (datetime.now(IST) - timedelta(days=1)).date()
    eng.reserve_entry("watch:BREAKOUT-PY:NTPC", "BREAKOUT-PY", "NTPC", since=yesterday)
    assert not eng.check_exposure("BREAKOUT-PY")
    eng._current_day = -1  # force the rollover branch
    eng._maybe_reset_daily()
    assert eng.pending_entries_for("BREAKOUT-PY") == 1
    assert not eng.check_exposure("BREAKOUT-PY")  # position cap 1 still consumed
    roomy = _engine(max_open_positions=3, max_trades_per_day=1)
    roomy.reserve_entry("watch:BREAKOUT-PY:NTPC", "BREAKOUT-PY", "NTPC", since=yesterday)
    roomy._current_day = -1
    roomy._maybe_reset_daily()
    assert roomy.check_exposure("BREAKOUT-PY")  # trades-per-day not consumed by the carried hold


def test_b3_same_day_hold_after_rollover_keeps_both_counts():
    eng = _engine(max_open_positions=3, max_trades_per_day=1)
    eng.reserve_entry("t", "BREAKOUT-PY", "NTPC", since=datetime.now(IST).date())
    eng._current_day = -1
    eng._maybe_reset_daily()
    assert not eng.check_exposure("BREAKOUT-PY")


def test_b3_pooled_live_key_also_follows_the_rollover():
    eng = _engine(max_open_positions=1, max_trades_per_day=10, trade_mode="live")
    assert not eng.isolates_per_strategy
    eng.reserve_entry("t", "BREAKOUT-PY", "NTPC")
    eng._current_day = -1
    eng._maybe_reset_daily()
    assert eng.pending_entries_for("BREAKOUT-PY") == 1


# --- M1: the registry key is released only when nothing else owns it -----------------------------


@pytest.mark.asyncio
async def test_m1_startup_derived_key_survives_a_dead_zero_sweep(engine):
    # INVERTED (BUG-084): was ..._survives_an_auto_release (the hold used to be released). Now the
    # hold stays AND the startup-derived key is untouched.
    pending = _hold(engine, age=60.0)
    executor.UNRESOLVED_STARTUP_KEYS.add(KEY)
    executor.UNRESOLVED_BROKER_IDENTITIES.add(KEY)
    try:
        book = [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]
        p1, p2 = _book_patches(book)
        with p1, p2:
            await main.sweep_unresolved_orders()
        assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
        assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    finally:
        executor.UNRESOLVED_STARTUP_KEYS.discard(KEY)


def test_m1_two_holds_share_the_key_until_the_last_is_released(engine):
    a = _hold(engine, strategy="BREAKOUT-PY")
    b = _hold(engine, strategy="ORB-PY")
    main._release_entry_hold(a, by="t", evidence="e", remove_registry=True)
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    main._release_entry_hold(b, by="t", evidence="e", remove_registry=True)
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES


def test_m1_plain_hold_key_is_removed_on_release(engine):
    a = _hold(engine)
    main._release_entry_hold(a, by="t", evidence="e", remove_registry=True)
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES


# --- M2: auto-release is compare-and-set ------------------------------------------------------------


@pytest.mark.asyncio
async def test_m2_operator_resolution_written_during_the_book_read_wins(engine):
    pending = _hold(engine)

    async def book_read():
        ok, _ = ingest_outbox.resolve_entry_hold(
            pending.row_id, "NTPC", "NSE", "B9", "complete", "961", "saw it filled"
        )
        assert ok
        return [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]

    messages, sink = _criticals()
    try:
        with (
            patch.object(main, "fetch_orderbook", AsyncMock(side_effect=book_read)),
            patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
        ):
            await main.sweep_unresolved_orders()
        first_pass_messages = list(messages)
        assert not any("MANUAL EXPOSURE" in m for m in first_pass_messages)  # not applied yet
        # CHANGED (BUG-084): with no auto-release the pass that read the book does not release (the
        # dead zero row is evidence only); the operator resolution stored meanwhile is applied by
        # the NEXT pass. Was: applied in the same pass through the auto-release compare-and-set.
        assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
        with patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])):
            await main.sweep_unresolved_orders()
        second_pass_messages = list(messages)
    finally:
        logger.remove(sink)
    # The sink stayed on through the second pass: the CRITICAL of the operator-confirmed fill.
    assert any("MANUAL EXPOSURE" in m and "NTPC" in m for m in second_pass_messages)
    res = db.get_timeout_hold(pending.row_id)["resolution"]
    assert res.get("by") != "auto" and res["status"] == "complete" and res["filled_qty"] == 961
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None  # operator release applied
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES  # manual exposure keeps the key
    assert not any("auto: dead order" in m for m in messages)


def test_m2_record_timeout_resolution_is_compare_and_set(engine):
    pending = _hold(engine)
    assert db.record_timeout_resolution(pending.row_id, {"by": "auto", "n": 1})
    assert not db.record_timeout_resolution(pending.row_id, {"by": "operator", "n": 2})
    assert db.get_timeout_hold(pending.row_id)["resolution"]["n"] == 1


# --- M3: restore filters by trade mode -------------------------------------------------------------


def test_m3_hold_is_restored_only_in_its_own_trade_mode(engine, monkeypatch):
    monkeypatch.setattr(db, "_TRADE_MODE", "paper")
    pending = _hold(engine)
    assert pending.row_id

    def restore():
        order_reconcile._uncertain.clear()
        executor.UNRESOLVED_BROKER_IDENTITIES.clear()
        return startup._restore_entry_holds(_engine(max_open_positions=3, max_trades_per_day=10))

    monkeypatch.setattr(db, "_TRADE_MODE", "live")
    assert restore() == []
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES
    monkeypatch.setattr(db, "_TRADE_MODE", "paper")
    assert len(restore()) == 1


def test_m3_row_without_a_stored_mode_is_still_restored(engine, monkeypatch):
    monkeypatch.setattr(db, "_TRADE_MODE", "paper")
    pending = _hold(engine)
    db._get_connection().execute("UPDATE trades SET trade_mode = NULL WHERE id = ?", (pending.row_id,))
    order_reconcile._uncertain.clear()
    monkeypatch.setattr(db, "_TRADE_MODE", "live")
    assert len(startup._restore_entry_holds(_engine(max_open_positions=3, max_trades_per_day=10))) == 1


# --- minors ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_resolution_is_skipped_not_fatal(engine):
    bad = _hold(engine, strategy="BREAKOUT-PY")
    good = _hold(engine, strategy="ORB-PY", symbol="TCS")
    assert db.update_timeout_hold(bad.row_id, {"resolution": {"status": "cancelled", "filled_qty": "x"}})
    assert db.update_timeout_hold(good.row_id, {"resolution": {
        "status": "cancelled", "filled_qty": 0, "operator": "o", "at": "t", "order_id": "B", "note": "n"}})
    messages, sink = _criticals()
    try:
        await main.sweep_unresolved_orders()  # must not raise
    finally:
        logger.remove(sink)
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is bad  # kept
    assert order_reconcile.get_uncertain("ORB-PY", "TCS") is None  # the later hold was still processed
    assert any("malformed" in m.lower() for m in messages)


def test_unpersisted_hold_logs_critical(engine):
    pending = _hold(engine, persist=False)
    messages, sink = _criticals()
    try:
        main._persist_entry_hold(pending, None)
    finally:
        logger.remove(sink)
    assert any("NO durable row" in m for m in messages)


def test_ascii_digit_only_filled_quantity_for_the_cli(engine):
    pending = _hold(engine)
    ok, _ = ingest_outbox.resolve_entry_hold(
        pending.row_id, "NTPC", "NSE", "B1", "cancelled", "\u0661", "n"
    )
    assert not ok
