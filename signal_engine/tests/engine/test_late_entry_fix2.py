"""Fix round 2 for the late-entry hold MVP: manual-exposure key kept; zero-position sweep entry-only."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import db, executor, main, order_reconcile
from signal_engine.tests.engine.test_late_entry_hold import (  # noqa: F401 - fixtures + helpers
    KEY, _clean, _hold, _no_real_sleep, _row, engine,
)
from signal_engine.common.timeutils import IST


def _stamp():
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.asyncio
async def test_manual_exposure_key_survives_a_later_hold_release(engine):
    a = _hold(engine, strategy="BREAKOUT-PY")
    db.record_timeout_resolution(a.row_id, {"operator": "x", "at": "t", "order_id": "B9",
                                            "status": "complete", "filled_qty": 961, "note": "n"})
    await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    _hold(engine, strategy="OTHER-STRAT")
    # BUG-084: a later hold is no longer auto-released by a dead zero row; release it through
    # the operator path and check the manual-exposure key survives that release.
    other = order_reconcile.get_uncertain("OTHER-STRAT", "NTPC")
    main._release_entry_hold(other, by="operator", evidence="t", remove_registry=True)
    assert order_reconcile.get_uncertain("OTHER-STRAT", "NTPC") is None
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES


def test_manual_keys_are_snapshotted_by_conftest_and_cleared_at_startup():
    assert hasattr(executor, "UNRESOLVED_MANUAL_KEYS")
    assert executor.UNRESOLVED_MANUAL_KEYS == set()
    import inspect
    from signal_engine.engine import startup
    assert "UNRESOLVED_MANUAL_KEYS.clear()" in inspect.getsource(startup)


@pytest.mark.asyncio
async def test_zero_position_sweep_runs_only_the_entry_hold_sweep(engine):
    from signal_engine.engine.tracker import PositionTracker

    _hold(engine)
    t = PositionTracker(MagicMock())
    book = [_row(status="cancelled", order_id="D1", filled=0, stamp=_stamp())]
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
        patch.object(main, "_sweep_late_duplicates", AsyncMock()) as dup,
        patch.object(main, "_handle_duplicate_exit_fills", AsyncMock()) as dupfill,
        patch.object(main, "_absent_exit_decision", AsyncMock()) as absent,
        patch.object(main, "_restore_stop_after_absent_exit", AsyncMock()) as restore,
        patch.object(main, "_sweep_entry_hold", AsyncMock()) as entry,
        patch("signal_engine.engine.tracker.PositionTracker._check_mode_flip", AsyncMock()),
    ):
        await t._sweep_holds_only()
    entry.assert_awaited_once()
    dup.assert_not_awaited()
    dupfill.assert_not_awaited()
    absent.assert_not_awaited()
    restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_position_sweep_leaves_an_exit_hold_untouched(engine):
    from signal_engine.engine.tracker import PositionTracker

    pending = _hold(engine)
    pending.kind = "EXIT"
    t = PositionTracker(MagicMock())
    with (
        patch.object(main, "fetch_orderbook", AsyncMock()) as fob,
        patch.object(main, "_sweep_late_duplicates", AsyncMock()) as dup,
        patch("signal_engine.engine.tracker.PositionTracker._check_mode_flip", AsyncMock()),
    ):
        await t._sweep_holds_only()
    fob.assert_not_awaited()
    dup.assert_not_awaited()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending


@pytest.mark.asyncio
async def test_zero_position_sweep_still_picks_up_an_operator_resolution(engine):
    from signal_engine.engine.tracker import PositionTracker

    a = _hold(engine)
    db.record_timeout_resolution(a.row_id, {"operator": "x", "at": "t", "order_id": "B1",
                                            "status": "cancelled", "filled_qty": 0, "note": "n"})
    t = PositionTracker(MagicMock())
    with patch("signal_engine.engine.tracker.PositionTracker._check_mode_flip", AsyncMock()):
        await t._sweep_holds_only()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
