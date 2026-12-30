"""BUG-053: an exit on a symbol another strategy also holds must book its own fill, not the
account-wide realised change.

2026-12-03 BHARTIARTL: EVWAP-EARLY-PY and EVWAP-EARLY-PY-CAP4 were both short 35. The baseline's
exit, order 26120336056803, filled at 2030.10 against a 2034.30 entry (+147.00 true), but the
first fill-price read found the order not yet complete. The status read then said the exit may
be booked, and _book_exit_result booked the account-wide realised change instead: 0.00, because
CAP4's close had already moved the snapshot. The core table had the correct +147.00.

Fixed behaviour: a second, single, order-specific read is made once the order may be complete;
when that also gives no price and another strategy holds the symbol, the realised change cannot
be split between the two, so nothing is booked against this leg: the exit is held, and the sweep
plus the tracker poll book the close later from the order's own fill. With no other holder the
change is this leg's, and booking it is unchanged.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import main, order_reconcile
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker

SYM = "BHARTIARTL"
BASE, CAP4 = "EVWAP-EARLY-PY", "EVWAP-EARLY-PY-CAP4"
OID = "26120336056803"
ENTRY, EXIT, QTY = 2034.30, 2030.10, 35
OWN_PNL = 147.0  # (2034.30 - 2030.10) * 35, short
CAP4_PNL = 140.0  # CAP4's own close, (2034.10 - 2030.10) * 35


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    tables = (
        order_reconcile._uncertain,
        order_reconcile._last_checked,
        order_reconcile._last_alerted,
    )
    for t in tables:
        t.clear()
    monkeypatch.setattr(main, "_exit_locks", {})
    from signal_engine.engine import db

    monkeypatch.setattr(db, "_TRADE_MODE", "analyze")
    yield
    for t in tables:
        t.clear()


def _short(strategy, fill):
    return _make_position(
        symbol=SYM, strategy=strategy, quantity=QTY, entry_price=fill, fill_price=fill,
        direction=Direction.SHORT, sl=2040.0, tp=2020.0, sl_order_id=f"STOP-{strategy}",
        ever_seen_nonzero_qty=True,
    )  # fmt: skip


class _Env:
    """The baseline's short 35, optionally CAP4's too, and every broker edge stubbed."""

    def __init__(self, *, reads, other_holder=True, status="complete", delta=0.0, own=0):
        self.tracker = PositionTracker(_make_engine())
        self.pos = _short(BASE, ENTRY)
        self.pos.exit_pending = True
        self.tracker.register(self.pos)
        if other_holder:
            self.tracker.register(_short(CAP4, 2034.10))
        self.fill = AsyncMock(side_effect=reads)
        self.status = AsyncMock(return_value=status)
        self.own = AsyncMock(return_value=own)
        self.delta = AsyncMock(return_value=(delta, 976.40))
        self.risk = MagicMock()
        self.save = MagicMock()

    def __enter__(self):
        self._patches = (
            patch.object(main, "tracker", self.tracker),
            patch.object(main, "risk_engine", self.risk),
            patch.object(main, "fetch_order_fill_price", self.fill),
            patch.object(main, "fetch_order_status", self.status),
            patch.object(main, "_book_realised_pnl_delta", self.delta),
            patch.object(PositionTracker, "fetch_own_position_proven", self.own),
            patch("signal_engine.engine.tracker.db.save_tracker_exit", self.save),
            patch.object(self.tracker, "maybe_send_day_summary", AsyncMock()),
            patch.object(self.tracker, "_maybe_send_day_summary", AsyncMock()),
        )
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *_exc):
        for p in self._patches:
            p.stop()

    async def book(self):
        signal = MagicMock(symbol=SYM, strategy=BASE, tp=2020.0)
        result = TradeResult(status=OrderStatus.SUCCESS, order_id=OID)
        exit_order = main.build_exit_order(
            symbol=SYM, exchange=self.pos.exchange, quantity=QTY, product=self.pos.product,
            strategy_tag=BASE, direction=Direction.SHORT,
        )  # fmt: skip
        return await main._book_exit_result(
            signal, self.pos, "TRAILING_STOP", QTY, True, result, exit_order=exit_order,
            sent_at=main.datetime.now(main.IST) - timedelta(seconds=20),
        )  # fmt: skip

    def booked_pnl(self):
        assert self.risk.record_close.call_count == 1
        return self.risk.record_close.call_args.kwargs["pnl"]


@pytest.mark.asyncio
async def test_second_read_books_the_orders_own_fill_not_the_account_change():
    with _Env(reads=[None, EXIT], delta=0.0) as env:
        assert await env.book() is True
    assert env.booked_pnl() == pytest.approx(OWN_PNL)
    assert env.save.call_args.kwargs["exit_price"] == pytest.approx(EXIT)
    assert env.fill.await_count == 2
    # The second read is one order-specific call: no retry loop, no sleep.
    assert env.fill.await_args_list[1].kwargs.get("max_attempts") == 1


@pytest.mark.asyncio
async def test_second_read_runs_when_the_position_proves_the_exit_while_status_is_open():
    with _Env(reads=[None, EXIT], status="open", own=0, delta=CAP4_PNL) as env:
        assert await env.book() is True
    assert env.booked_pnl() == pytest.approx(OWN_PNL)


@pytest.mark.asyncio
async def test_both_reads_fail_with_another_holder_books_nothing_and_holds_the_exit(logged):
    with _Env(reads=[None, None], delta=CAP4_PNL) as env:
        assert await env.book() is False
    env.risk.record_close.assert_not_called()
    env.save.assert_not_called()
    env.delta.assert_not_awaited()  # the realised snapshot is left for the close that owns it
    assert env.tracker.find_position(SYM, BASE) is env.pos
    held = order_reconcile.get_uncertain(BASE, SYM)
    assert held is not None and held.kind == "EXIT" and held.quantity == QTY
    assert logged.has("another strategy also holds BHARTIARTL")


@pytest.mark.asyncio
async def test_a_second_read_that_raises_is_treated_as_no_price(logged):
    with _Env(reads=[None, RuntimeError("connection reset")], delta=CAP4_PNL) as env:
        assert await env.book() is False
    env.risk.record_close.assert_not_called()
    assert order_reconcile.get_uncertain(BASE, SYM) is not None
    assert logged.has("another strategy also holds BHARTIARTL")


@pytest.mark.asyncio
async def test_the_held_exit_is_booked_later_from_the_orders_own_fill():
    with _Env(reads=[None, None], delta=CAP4_PNL) as env:
        assert await env.book() is False
        row = {
            "orderid": OID, "symbol": SYM, "action": "BUY", "quantity": QTY,
            "order_status": "complete", "strategy": BASE,
            "timestamp": main.datetime.now(main.IST).strftime("%Y-%m-%d %H:%M:%S"),
        }  # fmt: skip
        with (
            patch.object(main, "fetch_orderbook", AsyncMock(return_value=[row])),
            patch.object(main, "_booked_ids_today", MagicMock(return_value=frozenset())),
        ):
            await main.sweep_unresolved_orders()
        assert order_reconcile.get_uncertain(BASE, SYM) is None
        assert env.pos.sl_order_id == OID
        # The tracker poll then sees the leg closed and books it from that order's fill.
        own_fill = AsyncMock(return_value=EXIT)
        with (
            patch("signal_engine.engine.tracker.fetch_order_fill_price", own_fill),
            patch.object(
                env.tracker,
                "_advance_realised_baseline",
                AsyncMock(return_value=(CAP4_PNL, 976.40)),
            ),
        ):
            key = env.tracker._key(SYM, BASE)
            await env.tracker._book_broker_close(key, env.pos, timedelta(minutes=30), main.settings)
    own_fill.assert_awaited_once()
    assert own_fill.await_args.args[0] == OID
    assert env.save.call_args.kwargs["pnl"] == pytest.approx(OWN_PNL)
    assert env.save.call_args.kwargs["order_id"] == OID


@pytest.mark.asyncio
async def test_both_reads_fail_with_no_other_holder_still_books_the_realised_change():
    """Unchanged: with no other strategy on the symbol the change is attributed to this leg."""
    with _Env(reads=[None, None], other_holder=False, delta=OWN_PNL) as env:
        assert await env.book() is True
    assert env.booked_pnl() == pytest.approx(OWN_PNL)
    assert order_reconcile.get_uncertain(BASE, SYM) is None


@pytest.mark.asyncio
async def test_a_first_read_price_is_booked_with_one_read_as_before():
    with _Env(reads=[EXIT], delta=0.0) as env:
        assert await env.book() is True
    assert env.booked_pnl() == pytest.approx(OWN_PNL)
    assert env.fill.await_count == 1
    env.status.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_exit_still_makes_no_second_read():
    with (
        _Env(reads=[None, EXIT], status="rejected") as env,
        patch.object(main, "_handle_exit_order_failure", AsyncMock()) as failed,
    ):
        assert await env.book() is False
    failed.assert_awaited_once()
    assert env.fill.await_count == 1
    env.risk.record_close.assert_not_called()


@pytest.mark.asyncio
async def test_sibling_unregistered_during_awaits_still_holds(logged):
    """The incident ordering: the sibling is registered at the first read and gone by the second."""
    with _Env(reads=[None, None], delta=0.0) as env:

        async def status_then_unregister(*_a, **_k):
            env.tracker.unregister(SYM, CAP4)
            return "complete"

        env.status.side_effect = status_then_unregister
        assert await env.book() is False
    env.risk.record_close.assert_not_called()
    env.delta.assert_not_awaited()
    assert order_reconcile.get_uncertain(BASE, SYM) is not None
    assert logged.has("appears to be filled but its fill price")
    assert logged.has("realised P&L cannot be split")
