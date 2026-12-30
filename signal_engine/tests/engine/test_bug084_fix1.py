"""BUG-084 fix round 1: no-progress guard for unfilled kept entries, CRITICAL wording naming the
stop, and Guard 3 leaving the realised-P&L baseline alone while an entry is kept."""

import ast
import inspect
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor, main, tracker as tracker_mod
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_bug084_corrections import _abort
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import BookEntry, PositionTracker

STOP_WORDS = "cancel the last known stop by hand or it can open a reverse position"


def _clear_registry():
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor.UNRESOLVED_MANUAL_KEYS.clear()


def _tracker(pos):
    engine_ = _make_engine()
    engine_._state(ORB).open_positions = 1
    tr = PositionTracker(engine_)
    tr._last_realised_pnl = 0.0
    tr.register(pos)
    return tr


# --- FIX A: no-progress never acts on an entry whose fill is not established -------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("seen,fill,acts", [(False, 0.0, False), (True, 0.0, True), (False, 2500.0, True)])
async def test_no_progress_skips_an_unfilled_kept_entry(seen, fill, acts):
    pos = _make_position(fill_price=fill, entry_order_id="NP1")
    pos.sl_order_id = "SL_NP"
    pos.ever_seen_nonzero_qty = seen
    pos.entry_time = datetime.now(IST) - timedelta(minutes=300)
    tr = _tracker(pos)
    book = {"RELIANCE": BookEntry(quantity=0, ltp=2490.0)}
    cancel = AsyncMock(return_value=True)
    applied = AsyncMock()
    with (
        patch.object(tr, "_evaluate_no_progress", return_value=("fired",)),
        patch.object(tr, "_apply_no_progress_action", applied),
        patch("signal_engine.engine.tracker.cancel_order", cancel),
    ):
        await tr._check_no_progress(book)
    if acts:
        applied.assert_awaited_once()
    else:
        applied.assert_not_awaited()
        cancel.assert_not_awaited()
        assert pos.sl_order_id == "SL_NP" and not pos.be_stop_applied and not pos.exit_pending


@pytest.mark.asyncio
async def test_no_progress_real_action_never_cancels_the_stop_of_an_unfilled_entry():
    pos = _make_position(
        fill_price=0.0, entry_order_id="NP2", entry_time=datetime.now(IST) - timedelta(minutes=300)
    )
    pos.sl_order_id = "SL_NP2"
    tr = _tracker(pos)
    cancel = AsyncMock(return_value=True)
    with patch("signal_engine.engine.tracker.cancel_order", cancel):
        await tr._check_no_progress({"RELIANCE": BookEntry(quantity=0, ltp=2490.0)})
    cancel.assert_not_awaited()


# --- FIX B: the three CRITICAL lines name the stop and say what to do ---------------------------------


async def _guard2_kept(sl_id):
    pos = _make_position(fill_price=0.0, entry_order_id="G2E")
    pos.sl_order_id = sl_id
    tr = _tracker(pos)
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=None)),
        capturing() as logs,
    ):
        await tr._verify_unconfirmed_fill("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock())
    return logs


@pytest.mark.asyncio
async def test_guard2_critical_names_the_stop():
    _clear_registry()
    logs = await _guard2_kept("SL_G2")
    text = logs.text("CRITICAL")
    assert "SL_G2" in text and STOP_WORDS in text
    _clear_registry()


@pytest.mark.asyncio
async def test_guard2_critical_without_a_stop_id_says_so():
    _clear_registry()
    text = (await _guard2_kept("")).text("CRITICAL")
    assert "no stop order id is known" in text and "it can open a reverse position" in text
    _clear_registry()


async def _guard3_kept(sl_id, book=None):
    pos = _make_position(fill_price=0.0, entry_order_id="G3E")
    pos.sl_order_id = sl_id
    tr = _tracker(pos)
    with (
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=book)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
        capturing() as logs,
    ):
        assert await tr._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), None) is False
    return logs


@pytest.mark.asyncio
async def test_guard3_critical_names_the_stop():
    _clear_registry()
    text = (await _guard3_kept("SL_G3")).text("CRITICAL")
    assert "SL_G3" in text and STOP_WORDS in text
    _clear_registry()


@pytest.mark.asyncio
async def test_abort_exit_critical_names_the_stop():
    _clear_registry()
    pos, result, again, tr, risk, cancel, logs = await _abort("cancelled", 25)
    text = logs.text("CRITICAL")
    assert result is True and "SL_AE" in text and STOP_WORDS in text
    cancel.assert_not_awaited()
    _clear_registry()


# --- FIX C: a kept entry does not move the baseline nor book a close ----------------------------------


@pytest.mark.asyncio
async def test_kept_entry_leaves_the_baseline_and_books_no_fake_close_for_another_strategys_pnl():
    _clear_registry()
    pos = _make_position(fill_price=0.0, entry_order_id="G3E")
    pos.sl_order_id = "SL_G3"
    tr = _tracker(pos)
    realised = AsyncMock(return_value=300.0)
    own_book = BookEntry(quantity=0, ltp=0.0, realised=0.0)
    with (
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=None)),
        patch("signal_engine.engine.tracker.fetch_realised_pnl", realised),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
        patch.object(tr, "_record_closed_trade", AsyncMock()) as record,
        patch.object(tr._risk_engine, "record_close") as risk_close,
        capturing() as logs,
    ):
        # Poll 1: portfolio realised moved by 300 (another strategy), this symbol reports 0.
        assert await tr._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), own_book) is False
        assert tr._last_realised_pnl == 0.0  # the other strategy's 300 was not swallowed
        # Poll 2: the other strategy closed the same symbol with -500; this entry sees that row.
        realised.return_value = -500.0
        other = BookEntry(quantity=0, ltp=0.0, realised=-500.0)
        for _ in range(3):
            assert await tr._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), other) is False
        assert tr._last_realised_pnl == 0.0
    record.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr.tracked_count == 1
    assert logs.count("NOT releasing as an orphan", "CRITICAL") == 1  # still rate limited
    _clear_registry()


@pytest.mark.asyncio
async def test_kept_entry_is_released_normally_once_the_fill_reads_as_exact_zero():
    _clear_registry()
    pos = _make_position(fill_price=0.0, entry_order_id="G3E")
    pos.sl_order_id = "SL_G3"
    tr = _tracker(pos)
    book = BookEntry(quantity=0, ltp=0.0, realised=0.0)
    with (
        patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)),
        # Round 5: the genuine zero needs the stop positively reported cancelled (not just unreadable).
        patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
        patch("signal_engine.engine.tracker.cancel_order", AsyncMock(return_value=True)),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=None)),
    ):
        assert await tr._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), book) is False
        with patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=[{"orderid": "G3E", "filled_quantity": 0}])):
            assert await tr._book_broker_close("RELIANCE:ORB", pos, timedelta(minutes=5), MagicMock(), book) is True
    _clear_registry()


# --- FIX F: callers of _release_entry_hold, not a source-text count ----------------------------------


def test_release_entry_hold_is_called_only_from_the_operator_resolution_path():
    tree = ast.parse(inspect.getsource(main))
    callers = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_release_entry_hold":
                    callers.add(fn.name)
    assert callers == {"_apply_hold_resolution"}
