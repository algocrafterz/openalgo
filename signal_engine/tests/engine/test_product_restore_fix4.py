"""Restore fix round 4.

B1: a broker row the startup restore declined to track (unknown product, product mismatch,
    ambiguous or unattributed) blocks untracked-exit recovery for its (symbol, exchange).
M1: the startup booking decision keys on (symbol, product), not on the symbol alone.
M2: a success answer without a position list is UNKNOWN (None), never an empty book.

Real reconcile_open_positions and real main handler; no database, broker or network. Every
destructive call is a recording mock and each test asserts none was made.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import api_client
from signal_engine.engine import executor as executor_module
from signal_engine.engine import main as main_module
from signal_engine.engine.models import Direction
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_order_scope_pre_cancel import _MainHarness
from signal_engine.tests.engine.test_product_restore import A, B, SYM, _entry, _only, _row
from signal_engine.tests.engine.test_product_restore_fix3 import (
    _critical, _entry_order, _local, _nothing_destructive, _run,
)
from signal_engine.tests.engine.test_product_runtime import _cfg
from signal_engine.engine.tracker import PositionTracker

KEY = (SYM, "NSE")


def _registry():
    return getattr(executor_module, "UNRESOLVED_BROKER_IDENTITIES", set())


@pytest.fixture(autouse=True)
def _clean_registry():
    _registry().clear()
    yield
    _registry().clear()


def _exit_signal(strategy=A, symbol=SYM):
    return MagicMock(symbol=symbol, strategy=strategy, exchange="NSE", product=None, tp_level="EXIT")


async def _exit_alert(r, strategy=A, qty=10):
    """Run the real EXIT handler for an untracked leg against the startup run's tracker."""
    fetch = AsyncMock(return_value=qty)
    h = _MainHarness(r.tracker, qty, True)
    with patch.object(main_module, "settings", _cfg("MIS")), \
         patch.object(r.tracker, "fetch_own_position", fetch), \
         patch.object(main_module, "_recover_entry_context", lambda s: (100.0, 98.0, 104.0, "E-1")):
        found = await h.run(_exit_signal(strategy))
    return h, fetch, found


def _assert_blocked(h, fetch, found, strategy=A):
    fetch.assert_not_called()  # no read-and-rebuild
    for mock in h.sends():
        mock.assert_not_called()  # no order, no cancel, no stop, no save, no booking
    crit = [m for m in found.messages("CRITICAL") if "unresolved broker position" in m]
    assert len(crit) == 1, found.messages("CRITICAL")
    for needle in (SYM, "NSE", strategy):
        assert needle in crit[0], crit[0]


# ----------------------------------------------------------------------------- B1
class TestUnresolvedBlocksRecovery:
    @pytest.mark.asyncio
    async def test_reviewer_probe_shared_mis_row_with_cnc_entry_orders(self):
        r = await _run(
            [_row(10, "MIS")], locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(5, "E-A"), (SYM, B): _entry(5, "E-B")},
            orderbook=[_entry_order("E-A", "CNC"), _entry_order("E-B", "CNC")],
        )
        assert _only(r.tracker) == []
        h, fetch, found = await _exit_alert(r, A)
        _assert_blocked(h, fetch, found, A)
        assert KEY in _registry()
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_unknown_product_row(self):
        r = await _run([_row(10, "NRML")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert KEY in _registry()
        h, fetch, found = await _exit_alert(r, A)
        _assert_blocked(h, fetch, found, A)

    @pytest.mark.asyncio
    async def test_unattributed_canonical_row(self):
        r = await _run([_row(10, "MIS")], locally=[_local(B, symbol="OTHER")])
        assert KEY in _registry()
        h, fetch, found = await _exit_alert(r, A)
        _assert_blocked(h, fetch, found, A)

    @pytest.mark.asyncio
    async def test_ambiguous_row(self):
        # Two strategies entered 7 and 8 but the broker holds 10: nothing explains it.
        r = await _run(
            [_row(10, "MIS")], locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(7, "E-A"), (SYM, B): _entry(8, "E-B")},
        )
        assert _only(r.tracker) == []
        assert KEY in _registry()
        h, fetch, found = await _exit_alert(r, A)
        _assert_blocked(h, fetch, found, A)

    @pytest.mark.asyncio
    async def test_row_without_exchange_uses_the_configured_one(self):
        row = _row(10, "NRML")
        row.pop("exchange")
        await _run([row], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _registry() == {KEY}

    @pytest.mark.asyncio
    async def test_lowercase_symbol_and_exchange_in_the_alert_still_match(self):
        await _run([_row(10, "NRML")])
        sig = MagicMock(symbol=SYM.lower(), strategy=A, exchange="nse", product=None)
        fetch = AsyncMock(return_value=10)
        with patch.object(main_module, "settings", _cfg("MIS")), \
             patch.object(main_module, "tracker", MagicMock(fetch_own_position=fetch)), \
             capturing() as found:
            assert await main_module._recover_position_from_broker(sig) is None
        fetch.assert_not_called()
        assert len(found.messages("CRITICAL")) == 1

    @pytest.mark.asyncio
    async def test_other_symbol_is_unaffected(self):
        await _run([_row(10, "NRML")])
        # Fix 5: recovery needs ownership evidence (a broker row of the resolved product, an
        # open entry of this strategy), not just the net quantity; the shape of the test stays.
        book = AsyncMock(return_value=[_row(7, "MIS", symbol="TCS")])
        tr = MagicMock(tracked_positions=lambda: [], other_strategy_exit_in_flight=lambda *a: False)
        sig = MagicMock(symbol="TCS", strategy=A, exchange="NSE", product=None)
        with patch.object(main_module, "settings", _cfg("MIS")), \
             patch.object(main_module, "tracker", tr), \
             patch.object(main_module, "fetch_positionbook", book), \
             patch.object(main_module, "fetch_last_entry_trade", lambda *a, **k: _entry(7, "E")), \
             patch.object(main_module, "fetch_all_open_positions", lambda: []):
            pos = await main_module._recover_position_from_broker(sig)
        assert pos is not None and pos.quantity == 7 and pos.symbol == "TCS"
        book.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_set_is_cleared_by_the_next_reconcile_run(self):
        await _run([_row(10, "NRML")])
        assert _registry() == {KEY}
        await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _registry() == set()
        await _run([_row(10, "NRML")])
        await _run([])  # an empty but real book
        assert _registry() == set()

    @pytest.mark.asyncio
    async def test_unreadable_book_keeps_the_previous_runs_set(self):
        await _run([_row(10, "NRML")])
        await _run(None)
        assert _registry() == {KEY}

    @pytest.mark.asyncio
    async def test_tracked_leg_is_not_blocked_and_nothing_registered(self):
        r = await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
                       orderbook=[_entry_order("E-1", "MIS")])
        assert [p.strategy for p in _only(r.tracker)] == [A]
        assert _registry() == set()


class TestOtherRebuildPaths:
    def test_only_one_caller_rebuilds_from_the_broker(self):
        import inspect

        src = inspect.getsource(main_module)
        # the single caller of the recovery function, and the single TrackedPosition rebuild
        # that reads the broker for an untracked exit
        assert src.count("await _recover_position_from_broker(") == 1


# ----------------------------------------------------------------------------- M1
def _flat(product, pnl, symbol=SYM):
    return {"symbol": symbol, "exchange": "NSE", "product": product, "quantity": 0,
            "today_realized_pnl": pnl, "pnl": pnl, "ltp": 99.0}


class TestIdentityKeyedBooking:
    @pytest.mark.asyncio
    async def test_flat_mis_leg_is_booked_while_cnc_leg_stays_open(self):
        r = await _run(
            [_flat("MIS", -250.0), _row(10, "CNC")],
            locally=[_local(A), _local(B)], today={(SYM, B): _entry(10, "E-B")},
            products={A: "MIS", B: "CNC"},
        )
        assert r.exits.call_count == 1
        assert r.exits.call_args[0][0] == A
        assert r.exits.call_args[0][7] == -250.0
        r.closes.assert_called_once()
        assert r.closes.call_args.kwargs.get("strategy") == A
        assert [m for m in _critical(r) if "flat at the broker" in m] == []
        assert r.calls == []
        assert [(p.strategy, p.product) for p in _only(r.tracker)] == [(B, "CNC")]

    @pytest.mark.asyncio
    async def test_open_row_of_another_product_alone_authorises_nothing(self):
        r = await _run([_row(10, "CNC")], locally=[_local(A)], products={A: "MIS"})
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert [m for m in _critical(r) if "flat at the broker" in m] == []

    @pytest.mark.asyncio
    async def test_two_legs_of_the_same_product_and_one_row_stay_unresolved(self):
        r = await _run(
            [_flat("MIS", -250.0)], locally=[_local(A), _local(B)], products={A: "MIS", B: "MIS"},
        )
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert any("both show it open" in m for m in _critical(r))
        assert r.calls == []

    @pytest.mark.asyncio
    async def test_flat_row_of_the_other_product_does_not_close_this_leg(self):
        # A is MIS but only a flat CNC row exists: a flat row of another product proves nothing.
        r = await _run([_flat("CNC", 40.0)], locally=[_local(A)], products={A: "MIS"})
        r.exits.assert_not_called()
        r.closes.assert_not_called()


# ----------------------------------------------------------------------------- M2
class TestPositionbookUnknownNotEmpty:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [
        {"status": "success"},
        {"status": "success", "data": None},
        {"status": "success", "data": {"symbol": "X"}},
        {"status": "success", "data": "[]"},
        {"status": "success", "data": 0},
    ])
    async def test_malformed_success_answer_is_none(self, answer):
        with patch.object(api_client, "_post_json", AsyncMock(return_value=answer)), \
             patch.object(api_client, "_auth", lambda: {}):
            assert await api_client.fetch_positionbook() is None

    @pytest.mark.asyncio
    async def test_real_empty_list_stays_empty_and_rows_are_returned(self):
        rows = [{"symbol": "X", "quantity": 1}]
        with patch.object(api_client, "_auth", lambda: {}):
            with patch.object(api_client, "_post_json",
                              AsyncMock(return_value={"status": "success", "data": []})):
                assert await api_client.fetch_positionbook() == []
            with patch.object(api_client, "_post_json",
                              AsyncMock(return_value={"status": "success", "data": rows})):
                assert await api_client.fetch_positionbook() == rows

    @pytest.mark.asyncio
    async def test_retries_unchanged_for_exceptions(self):
        post = AsyncMock(side_effect=RuntimeError("boom"))
        sleep = AsyncMock()
        with patch.object(api_client, "_post_json", post), patch.object(api_client, "_auth", lambda: {}), \
             patch.object(api_client.asyncio, "sleep", sleep):
            assert await api_client.fetch_positionbook() is None
        assert post.call_count == 3
        assert [c.args[0] for c in sleep.call_args_list] == [2.0, 2.0]

    @pytest.mark.asyncio
    async def test_startup_treats_none_as_failure(self):
        from signal_engine.tests.tracker_fixtures import _make_engine

        engine = _make_engine(trade_mode="live")
        engine.set_open_positions("live", 1)
        r = await _run(
            None, locally=[_local(A)], today={(SYM, A): _entry(10)}, engine=engine,
            positionbook=AsyncMock(return_value=None),
        )
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert r.calls == []
        assert r.engine.open_positions_for("live") == 1  # counter not reset
        assert _only(r.tracker) == []

    @pytest.mark.asyncio
    async def test_tracker_poll_books_no_close_on_a_dataless_answer(self):
        from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
        from signal_engine.engine.strategies import ORB

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        tracker.register(_make_position())
        with patch.object(api_client, "_post_json",
                          AsyncMock(return_value={"status": "success"})), \
             patch.object(api_client, "_auth", lambda: {}), \
             patch.object(engine, "record_close") as record_close:
            await tracker.check_positions()
        assert tracker.tracked_count == 1
        assert engine.open_positions_for(ORB) == 1
        record_close.assert_not_called()


# ----------------------------------------------------------------------------- destructive risk
class TestNoDestructiveCallForUnresolvedIdentities:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("positions,kw", [
        ([_row(10, "NRML")], dict(locally=[_local(A)], today={(SYM, A): _entry(10)})),
        ([_row(10, "MIS")], dict(locally=[_local(B, symbol="OTHER")])),
        ([_row(10, "MIS")], dict(
            locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(5, "E-A"), (SYM, B): _entry(5, "E-B")},
            orderbook=[_entry_order("E-A", "CNC"), _entry_order("E-B", "CNC")])),
        ([_row(10, "MIS")], dict(
            locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(7, "E-A"), (SYM, B): _entry(8, "E-B")})),
    ])
    async def test_startup_and_exit_alert_cancel_order_stop_close_never_called(self, positions, kw):
        r = await _run(positions, **kw)
        _nothing_destructive(r)
        for strategy in (A, B):
            h, fetch, found = await _exit_alert(r, strategy)
            _assert_blocked(h, fetch, found, strategy)
        assert _only(r.tracker) == []
