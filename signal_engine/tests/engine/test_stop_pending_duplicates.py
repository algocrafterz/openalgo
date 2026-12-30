"""Protective-stop lifecycle: failed cancels, pending duplicates, adoption.

2026-10-15 INFY (EVWAP-EARLY-PY, 48 shares): the OpenAlgo server stalled, every stop request
timed out and the verify reads found nothing, so nine SELL SL-M orders landed late on a 48-share
position. The duplicate cleanup's cancel requests also timed out, the log still said the
duplicates were "cancelled", and nothing ever looked at them again. LICI: a retry adopted one
resting stop and returned, leaving its four twins live until the exit.

Rules under test:
  * A cancel REQUEST result is not an order state. Only a fresh order-book read is.
  * A duplicate that is not proved gone stays on a pending list and is retried.
  * Cleanup never removes the last live stop of a position.
  * Stop submissions for one strategy/symbol/side are serialised.
  * Adopting a resting stop removes its twins.
"""

import asyncio
import dataclasses
import time as _real_time
from datetime import datetime as _datetime
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.common.config import settings as _real_settings
from signal_engine.engine.models import Direction, OrderStatus, TradeResult

TIMEOUT = TradeResult(order_id="", status=OrderStatus.TIMEOUT, message="Request timed out")
KEY = ("EVWAP-EARLY-PY", "INFY", "SELL")
_REAL_SLEEP = asyncio.sleep  # the autouse fixture below replaces asyncio.sleep


def _ok(order_id):
    return TradeResult(order_id=order_id, status=OrderStatus.SUCCESS, message="ok")


def _stop(order_id, status="trigger pending", **extra):
    row = {
        "orderid": order_id,
        "symbol": "INFY",
        "action": "SELL",
        "quantity": 48,
        "pricetype": "SL-M",
        "trigger_price": 1095.4,
        "order_status": status,
        "strategy": "EVWAP-EARLY-PY",
        "product": "MIS",
    }
    row.update(extra)
    return row


def _cfg(**kw):
    base = {
        "bracket_max_sl_retries": 5,
        "bracket_retry_delay": 0.0,
        "sl_timeout_verify_attempts": 3,
        "sl_timeout_settle_seconds": 0.0,
    }
    base.update(kw)
    return dataclasses.replace(_real_settings, **base)


@pytest.fixture(autouse=True)
def _clean_state():
    executor._UNCONFIRMED_SL.clear()
    executor._PENDING_DUPLICATE_STOPS.clear()
    executor._LAST_UNKNOWN_SEND.clear()
    executor._EPISODE_START.clear()
    yield
    executor._UNCONFIRMED_SL.clear()
    executor._PENDING_DUPLICATE_STOPS.clear()
    executor._LAST_UNKNOWN_SEND.clear()
    executor._EPISODE_START.clear()


@pytest.fixture(autouse=True)
def _no_real_sleep():
    with patch.object(executor.asyncio, "sleep", AsyncMock()):
        yield


async def _sweep(book, cancel, keep_id=""):
    return await executor.cancel_live_protective_orders(
        "INFY", "EVWAP-EARLY-PY", "SELL", keep_id=keep_id, fetch_book=book, cancel=cancel
    )


async def _place(**kw):
    args = {
        "symbol": "INFY",
        "exchange": "NSE",
        "direction": Direction.LONG,
        "quantity": 48,
        "sl_price": 1095.3,
        "product": "MIS",
        "strategy_tag": "EVWAP-EARLY-PY",
    }
    args.update(kw)
    return await executor.place_sl_order(**args)


class TestCancelResultIsNotOrderState:
    @pytest.mark.asyncio
    async def test_failed_cancel_request_but_book_shows_cancelled_is_confirmed(self):
        book = AsyncMock(
            side_effect=[[_stop("A"), _stop("K")], [_stop("A", "cancelled"), _stop("K")]]
        )
        sweep = await _sweep(book, AsyncMock(return_value=False), keep_id="K")
        assert sweep.clear is True
        assert sweep.confirmed_cancelled == ("A",)
        assert sweep.unresolved == ()

    @pytest.mark.asyncio
    async def test_successful_cancel_request_but_order_still_live_is_unresolved(self):
        live = [_stop("A"), _stop("K")]
        book = AsyncMock(side_effect=[live, live, live])
        sweep = await _sweep(book, AsyncMock(return_value=True), keep_id="K")
        assert sweep.clear is False
        assert sweep.confirmed_cancelled == ()
        assert sweep.unresolved == ("A",)

    @pytest.mark.asyncio
    async def test_unreadable_book_after_cancel_leaves_every_target_unresolved(self):
        book = AsyncMock(side_effect=[[_stop("A"), _stop("B"), _stop("K")], None])
        sweep = await _sweep(book, AsyncMock(return_value=True), keep_id="K")
        assert sweep.readable is False
        assert sweep.clear is False
        assert sweep.confirmed_cancelled == ()
        assert set(sweep.unresolved) == {"A", "B"}

    @pytest.mark.asyncio
    async def test_a_filled_target_is_neither_confirmed_cancelled_nor_unresolved(self):
        book = AsyncMock(
            side_effect=[[_stop("A"), _stop("K")], [_stop("A", "complete"), _stop("K")]]
        )
        sweep = await _sweep(book, AsyncMock(return_value=False), keep_id="K")
        assert sweep.executed == ("A",)
        assert sweep.confirmed_cancelled == ()
        assert sweep.unresolved == ()


class TestDuplicateCleanupNeverClaimsWhatItCannotProve:
    @pytest.mark.asyncio
    async def test_failed_cancels_are_not_logged_as_cancelled_and_stay_pending(self):
        live = [_stop("A"), _stop("B"), _stop("K")]
        with (
            patch.object(executor, "settings", _cfg()),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=live)),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
            patch.object(executor.logger, "warning") as warn,
            patch.object(executor.logger, "error") as err,
        ):
            await executor._remove_duplicate_stops("INFY", "EVWAP-EARLY-PY", "SELL", "K")
        assert not any("cancelled" in str(c.args[0]).lower() for c in warn.call_args_list)
        assert any("unresolved" in str(c.args[0]).lower() for c in err.call_args_list)
        assert executor._PENDING_DUPLICATE_STOPS.get(KEY).keep_id == "K"

    @pytest.mark.asyncio
    async def test_proved_cleanup_is_logged_as_confirmed_and_leaves_nothing_pending(self):
        book = AsyncMock(
            side_effect=[[_stop("A"), _stop("K")], [_stop("A", "cancelled"), _stop("K")]]
        )
        with (
            patch.object(executor, "settings", _cfg()),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
            patch.object(executor.logger, "warning") as warn,
        ):
            await executor._remove_duplicate_stops("INFY", "EVWAP-EARLY-PY", "SELL", "K")
        assert any("confirmed cancelled" in str(c.args[0]).lower() for c in warn.call_args_list)
        assert not executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_a_twin_that_filled_is_reported_critically(self):
        book = AsyncMock(
            side_effect=[[_stop("A"), _stop("K")], [_stop("A", "complete"), _stop("K")]]
        )
        with (
            patch.object(executor, "settings", _cfg()),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
            patch.object(executor.logger, "error") as err,
        ):
            await executor._remove_duplicate_stops("INFY", "EVWAP-EARLY-PY", "SELL", "K")
        assert any("filled" in str(c.args[0]).lower() for c in err.call_args_list)


class TestPendingDuplicateRecovery:
    def _pend(self, keep_id="K"):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, keep_id)

    @pytest.mark.asyncio
    async def test_retry_clears_the_duplicates_once_the_server_recovers(self):
        self._pend()
        book = AsyncMock(
            side_effect=[
                [_stop("A"), _stop("B"), _stop("K")],
                [_stop("A", "cancelled"), _stop("B", "cancelled"), _stop("K")],
            ]
        )
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert {c.args[0] for c in cancel.await_args_list} == {"A", "B"}
        assert done == [KEY]
        assert not executor._PENDING_DUPLICATE_STOPS
        assert book.await_count == 2  # the resolver's read is reused by the sweep

    @pytest.mark.asyncio
    async def test_unreadable_book_cancels_nothing_and_stays_pending(self):
        self._pend()
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        cancel.assert_not_awaited()
        assert done == []
        assert KEY in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_still_unproven_after_a_retry_stays_pending(self):
        self._pend()
        live = [_stop("A"), _stop("K")]
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=live)),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == []
        assert KEY in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_kept_stop_gone_promotes_a_duplicate_and_never_cancels_the_last_stop(self):
        """K was cancelled or filled meanwhile. A and B are the only live protection: keep one."""
        self._pend("K")
        book = AsyncMock(
            side_effect=[
                [_stop("K", "cancelled"), _stop("A"), _stop("B")],
                [_stop("K", "cancelled"), _stop("A"), _stop("B", "cancelled")],
            ]
        )
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            await executor.resolve_pending_duplicate_stops(force=True)
        assert [c.args[0] for c in cancel.await_args_list] == ["B"]

    @pytest.mark.asyncio
    async def test_a_single_live_stop_is_never_cancelled(self):
        self._pend("")
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[_stop("A")])),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        cancel.assert_not_awaited()
        assert done == [KEY]

    @pytest.mark.asyncio
    async def test_another_strategys_stop_is_never_cancelled(self):
        self._pend("K")
        live = [_stop("K"), _stop("A"), _stop("P1", strategy="BREAKOUT-PY")]
        after = [_stop("K"), _stop("A", "cancelled"), _stop("P1", strategy="BREAKOUT-PY")]
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(side_effect=[live, after])),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            await executor.resolve_pending_duplicate_stops(force=True)
        assert [c.args[0] for c in cancel.await_args_list] == ["A"]

    @pytest.mark.asyncio
    async def test_retries_are_rate_limited_per_key(self):
        self._pend()
        book = AsyncMock(return_value=[_stop("A"), _stop("K")])
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            await executor.resolve_pending_duplicate_stops()
            reads_after_first = book.await_count
            await executor.resolve_pending_duplicate_stops()
        assert book.await_count == reads_after_first

    @pytest.mark.asyncio
    async def test_empty_registry_costs_no_api_call(self):
        book = AsyncMock(return_value=[])
        with patch("signal_engine.engine.api_client.fetch_orderbook", book):
            assert await executor.resolve_pending_duplicate_stops() == []
        book.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_network_error_during_the_read_cancels_nothing_and_stays_pending(self):
        """Recovery after an interruption: an exception from the read leaves the key pending."""
        self._pend()
        cancel = AsyncMock(return_value=True)
        with (
            patch(
                "signal_engine.engine.api_client.fetch_orderbook",
                AsyncMock(side_effect=RuntimeError("net")),
            ),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            with pytest.raises(RuntimeError):
                await executor.resolve_pending_duplicate_stops(force=True)
        cancel.assert_not_awaited()
        assert KEY in executor._PENDING_DUPLICATE_STOPS


class TestStopsThatLandAfterTheClientGaveUp:
    @pytest.mark.asyncio
    async def test_exhausted_retries_leave_a_pending_entry_that_dedupes_late_landings(self):
        """INFY 09:45-09:47: every request timed out, none was visible, all landed late."""
        send = AsyncMock(return_value=TIMEOUT)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])),
        ):
            result = await _place()
        assert result.status != OrderStatus.SUCCESS
        assert executor._PENDING_DUPLICATE_STOPS.get(KEY).keep_id == ""

        landed = [_stop("S1"), _stop("S2"), _stop("S3")]
        book = AsyncMock(
            side_effect=[landed, [_stop("S1"), _stop("S2", "cancelled"), _stop("S3", "cancelled")]]
        )
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            await executor.resolve_pending_duplicate_stops(force=True)
        assert [c.args[0] for c in cancel.await_args_list] == ["S2", "S3"]
        assert not executor._PENDING_DUPLICATE_STOPS


class TestAdoptionRemovesTwins:
    @pytest.mark.asyncio
    async def test_adopting_one_resting_stop_cancels_the_rest(self):
        """LICI: five stops landed together; one was adopted and four stayed live."""
        executor._UNCONFIRMED_SL.add(KEY)
        live = [_stop("A"), _stop("B"), _stop("C")]
        after = [_stop("A"), _stop("B", "cancelled"), _stop("C", "cancelled")]
        cancel = AsyncMock(return_value=True)
        send = AsyncMock(return_value=_ok("NEW"))
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch(
                "signal_engine.engine.api_client.fetch_orderbook",
                AsyncMock(side_effect=[live, live, after]),
            ),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            result = await _place()
        assert result.order_id == "A"
        send.assert_not_awaited()
        assert {c.args[0] for c in cancel.await_args_list} == {"B", "C"}
        assert KEY not in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_adoption_with_unprovable_cleanup_keeps_the_pending_mark(self):
        executor._UNCONFIRMED_SL.add(KEY)
        live = [_stop("A"), _stop("B")]
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", AsyncMock()),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=live)),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            result = await _place()
        assert result.order_id == "A"
        assert KEY in executor._PENDING_DUPLICATE_STOPS


REJECTED = TradeResult(order_id="", status=OrderStatus.REJECTED, message="rejected by broker")


class TestUnknownOutcomeIsNotConfirmedFailure:
    """A timeout is UNKNOWN (the order may be live); a rejection is a CONFIRMED failure."""

    async def _run(self, send, book=None, **cfg):
        with (
            patch.object(executor, "settings", _cfg(**cfg)),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book or AsyncMock(return_value=[])),
        ):
            return await _place()

    @pytest.mark.asyncio
    async def test_unknown_outcomes_are_capped_per_cycle(self):
        send = AsyncMock(return_value=TIMEOUT)
        result = await self._run(send)
        assert result.status == OrderStatus.TIMEOUT
        assert send.await_count == executor._MAX_UNKNOWN_SENDS == 2
        assert KEY in executor._UNCONFIRMED_SL  # the next cycle reconciles before any resend
        assert KEY in executor._PENDING_DUPLICATE_STOPS  # and the key stays monitored

    @pytest.mark.asyncio
    async def test_the_cap_is_a_tunable_policy_value(self):
        send = AsyncMock(return_value=TIMEOUT)
        with patch.object(executor, "_MAX_UNKNOWN_SENDS", 3):
            await self._run(send)
        assert send.await_count == 3

    @pytest.mark.asyncio
    async def test_confirmed_failures_still_retry_to_exhaustion(self):
        send = AsyncMock(return_value=REJECTED)
        result = await self._run(send)
        assert result.status == OrderStatus.REJECTED
        assert send.await_count == 5
        assert KEY not in executor._UNCONFIRMED_SL
        assert KEY not in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_a_confirmed_failure_after_an_unknown_one_keeps_retrying_safely(self):
        send = AsyncMock(side_effect=[TIMEOUT, REJECTED, REJECTED, _ok("B")])
        book = AsyncMock(side_effect=lambda *a, **k: [_stop("B")] if send.await_count >= 4 else [])
        result = await self._run(send, book=book)
        assert result.order_id == "B"
        assert send.await_count == 4

    @pytest.mark.asyncio
    async def test_the_next_cycle_holds_while_the_last_unknown_send_is_recent(self):
        send = AsyncMock(return_value=TIMEOUT)
        await self._run(send)
        sent = send.await_count
        result = await self._run(send)
        assert result.status == OrderStatus.TIMEOUT
        assert result.message == executor.HOLD_MESSAGE
        assert send.await_count == sent

    @pytest.mark.asyncio
    async def test_after_the_grace_window_the_next_cycle_reconciles_then_sends(self):
        send = AsyncMock(side_effect=[TIMEOUT, TIMEOUT, _ok("LATE")])
        await self._run(send)
        executor._LAST_UNKNOWN_SEND[KEY] -= executor._RESEND_GRACE_S + 1
        result = await self._run(send)
        assert result.order_id == "LATE"
        assert send.await_count == 3
        assert KEY not in executor._LAST_UNKNOWN_SEND

    @pytest.mark.asyncio
    async def test_the_next_cycle_adopts_what_landed_while_it_held_and_removes_twins(self):
        send = AsyncMock(return_value=TIMEOUT)
        await self._run(send)
        sent = send.await_count
        landed = [_stop("A"), _stop("B")]
        after = [_stop("A"), _stop("B", "cancelled")]
        cancel = AsyncMock(return_value=True)
        with patch("signal_engine.engine.api_client.cancel_order", cancel):
            result = await self._run(send, book=AsyncMock(side_effect=[landed, landed, after]))
        assert result.order_id == "A"
        assert send.await_count == sent
        assert [c.args[0] for c in cancel.await_args_list] == ["B"]

    @pytest.mark.asyncio
    async def test_an_unreadable_book_never_leads_to_a_resend(self):
        send = AsyncMock(return_value=TIMEOUT)
        await self._run(send)
        executor._LAST_UNKNOWN_SEND[KEY] -= executor._RESEND_GRACE_S + 1
        sent = send.await_count
        result = await self._run(send, book=AsyncMock(return_value=None))
        assert result.status == OrderStatus.TIMEOUT
        assert send.await_count == sent


class TestAdoptRestingStopWithoutSending:
    """Reconcile-only recovery for a position whose stop retries are exhausted."""

    async def _adopt(self, book, cancel=None):
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(
                executor, "send_order", AsyncMock(side_effect=AssertionError("must not send"))
            ),
            patch("signal_engine.engine.api_client.cancel_order", cancel or AsyncMock(return_value=True)),
        ):
            return await executor.adopt_resting_stop(
                symbol="INFY",
                exchange="NSE",
                direction=Direction.LONG,
                quantity=48,
                sl_price=1095.3,
                product="MIS",
                strategy_tag="EVWAP-EARLY-PY",
                fetch_book=book,
            )

    @pytest.mark.asyncio
    async def test_adopts_a_stop_that_landed_late(self):
        got = await self._adopt(AsyncMock(return_value=[_stop("A")]))
        assert got.order_id == "A"

    @pytest.mark.asyncio
    async def test_returns_none_when_nothing_is_on_the_book(self):
        assert await self._adopt(AsyncMock(return_value=[])) is None

    @pytest.mark.asyncio
    async def test_returns_none_when_the_book_is_unreadable(self):
        assert await self._adopt(AsyncMock(return_value=None)) is None

    @pytest.mark.asyncio
    async def test_removes_twins_of_the_adopted_stop(self):
        cancel = AsyncMock(return_value=True)
        scan_read = AsyncMock(return_value=[_stop("A"), _stop("B")])
        cleanup_reads = AsyncMock(
            side_effect=[[_stop("A"), _stop("B")], [_stop("A"), _stop("B", "cancelled")]]
        )
        with patch("signal_engine.engine.api_client.fetch_orderbook", cleanup_reads):
            got = await self._adopt(scan_read, cancel)
        assert got.order_id == "A"
        assert [c.args[0] for c in cancel.await_args_list] == ["B"]


class TestRestartRecoveryFindsDuplicatesWithoutMemory:
    def test_exact_twins_are_grouped(self):
        book = [_stop("A"), _stop("B"), _stop("C", symbol="LT")]
        assert executor.find_duplicate_stop_groups(book) == {KEY: ["A", "B"]}

    def test_stops_that_differ_are_not_duplicates(self):
        assert not executor.find_duplicate_stop_groups(
            [_stop("A"), _stop("B", trigger_price=1090.0)]
        )
        assert not executor.find_duplicate_stop_groups([_stop("A"), _stop("B", quantity=24)])

    def test_a_key_with_twins_and_a_different_stop_is_left_alone(self):
        book = [_stop("A"), _stop("B"), _stop("C", trigger_price=1090.0)]
        assert not executor.find_duplicate_stop_groups(book)

    def test_dead_and_foreign_rows_are_ignored(self):
        book = [
            _stop("A"),
            _stop("B", "cancelled"),
            _stop("C", strategy="BREAKOUT-PY"),
            {k: v for k, v in _stop("D").items() if k != "strategy"},
        ]
        assert not executor.find_duplicate_stop_groups(book)

    @pytest.mark.asyncio
    async def test_flagged_groups_are_cleaned_by_the_resolver_after_a_restart(self):
        assert not executor._PENDING_DUPLICATE_STOPS  # a fresh process remembers nothing
        book = [_stop("A"), _stop("B"), _stop("C")]
        executor.flag_duplicate_stop_groups(book, keep_ids={KEY: "B"})
        after = [_stop("A", "cancelled"), _stop("B"), _stop("C", "cancelled")]
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(side_effect=[book, after])),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == [KEY]
        assert {c.args[0] for c in cancel.await_args_list} == {"A", "C"}

    def test_flagging_is_idempotent_and_prefers_the_tracked_stop(self):
        book = [_stop("A"), _stop("B")]
        executor.flag_duplicate_stop_groups(book, keep_ids={KEY: "B"})
        executor.flag_duplicate_stop_groups(book, keep_ids={})
        assert executor._PENDING_DUPLICATE_STOPS.get(KEY).keep_id == "B"


class TestKeepLagAndLastStop:
    @pytest.mark.asyncio
    async def test_a_lone_live_stop_with_the_kept_one_not_yet_visible_stays_pending(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        with patch(
            "signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[_stop("X")])
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == []
        assert KEY in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_the_kept_stop_arriving_later_leaves_two_and_one_is_removed(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        cancel = AsyncMock(return_value=True)
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[_stop("X")])),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            await executor.resolve_pending_duplicate_stops(force=True)
        landed = [_stop("X"), _stop("K")]
        after = [_stop("X", "cancelled"), _stop("K")]
        with (
            patch(
                "signal_engine.engine.api_client.fetch_orderbook", AsyncMock(side_effect=[landed, after])
            ),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == [KEY]
        assert [c.args[0] for c in cancel.await_args_list] == ["X"]

    @pytest.mark.asyncio
    async def test_a_terminal_kept_stop_lets_the_lone_live_stop_stand_and_settles(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        cancel = AsyncMock(return_value=True)
        book = [_stop("K", "cancelled"), _stop("X")]
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=book)),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == [KEY]
        cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_watch_is_dropped_loudly_once_the_ttl_passes(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        executor._PENDING_DUPLICATE_STOPS.get(KEY).since -= executor._KEEP_LAG_TTL_S + 1
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[_stop("X")])),
            patch.object(executor.logger, "error") as err,
        ):
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == [KEY]
        assert any("never appeared" in str(c.args[0]) for c in err.call_args_list)


class TestEscalation:
    @pytest.mark.asyncio
    async def test_repeated_failures_escalate_once_and_the_key_stays_pending(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        live = [_stop("A"), _stop("K")]
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=live)),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            for _ in range(executor._ESCALATE_AFTER_FAILURES):
                assert executor.escalations() == []
                await executor.resolve_pending_duplicate_stops(force=True)
        assert executor.escalations() == [KEY]
        assert executor.escalations() == []  # handed out once
        assert KEY in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_unreadable_books_also_count_as_failures(self):
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        with patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)):
            for _ in range(executor._ESCALATE_AFTER_FAILURES):
                await executor.resolve_pending_duplicate_stops(force=True)
        assert executor.escalations() == [KEY]


class TestUnconfirmedFlagIsKeptUntilCleanupIsProven:
    @pytest.mark.asyncio
    async def test_adoption_with_unprovable_cleanup_keeps_the_flag(self):
        executor._UNCONFIRMED_SL.add(KEY)
        live = [_stop("A"), _stop("B")]
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", AsyncMock()),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=live)),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            await _place()
        assert KEY in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_a_successful_send_with_unprovable_cleanup_keeps_the_flag(self):
        send = AsyncMock(side_effect=[TIMEOUT, _ok("B")])
        live = [_stop("A"), _stop("B")]
        book = AsyncMock(side_effect=[[], [], [], live, live, live, live, live, live])
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=False)),
        ):
            result = await _place()
        assert result.order_id == "B"
        assert KEY in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_proved_cleanup_clears_the_flag(self):
        executor._UNCONFIRMED_SL.add(KEY)
        live = [_stop("A"), _stop("B")]
        after = [_stop("A"), _stop("B", "cancelled")]
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", AsyncMock()),
            patch(
                "signal_engine.engine.api_client.fetch_orderbook",
                AsyncMock(side_effect=[live, live, after]),
            ),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
        ):
            await _place()
        assert KEY not in executor._UNCONFIRMED_SL


class TestStopThatFiredDuringTheTimeout:
    """A stop that landed and was triggered before the verify read must be adopted: a new stop on
    a position the broker already closed would open a fresh one when price moves."""

    async def _run(self, send, book):
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
        ):
            return await _place()

    @pytest.mark.asyncio
    async def test_a_stop_that_already_fired_is_adopted_not_resent(self):
        send = AsyncMock(return_value=TIMEOUT)
        fired = [_stop("A", "complete", timestamp="2099-01-01 09:47:51")]
        result = await self._run(send, AsyncMock(return_value=fired))
        assert result.order_id == "A"
        assert send.await_count == 1

    @pytest.mark.asyncio
    async def test_a_completed_stop_from_before_this_episode_is_not_adopted(self):
        send = AsyncMock(side_effect=[TIMEOUT, _ok("NEW")])
        old = [_stop("OLD", "complete", timestamp="2000-01-01 09:20:00")]
        result = await self._run(send, AsyncMock(return_value=old))
        assert result.order_id == "NEW"

    @pytest.mark.asyncio
    async def test_a_completed_stop_without_a_timestamp_is_not_adopted(self):
        send = AsyncMock(side_effect=[TIMEOUT, _ok("NEW")])
        result = await self._run(send, AsyncMock(return_value=[_stop("A", "complete")]))
        assert result.order_id == "NEW"

    @pytest.mark.asyncio
    async def test_a_stop_that_fires_between_cycles_is_adopted_by_the_next_cycle(self):
        send = AsyncMock(return_value=TIMEOUT)
        await self._run(send, AsyncMock(return_value=[]))
        sent = send.await_count
        executor._LAST_UNKNOWN_SEND[KEY] -= executor._RESEND_GRACE_S + 1
        fired = [_stop("A", "complete", timestamp="2099-01-01 09:49:00")]
        result = await self._run(send, AsyncMock(return_value=fired))
        assert result.order_id == "A"
        assert send.await_count == sent


class _FakeBroker:
    """A stateful broker: stops land late, cancels may time out client-side yet still apply."""

    def __init__(self):
        self.orders = []
        self.cancel_calls = []
        self.apply_cancels_from_call = 0  # cancel requests before this many calls are ignored
        self.cancel_ok = False  # what the client sees from cancel_order

    def land(self, *ids):
        self.orders.extend(_stop(i) for i in ids)

    def live(self):
        return [o["orderid"] for o in self.orders if o["order_status"] == "trigger pending"]

    async def fetch_orderbook(self):
        return [dict(o) for o in self.orders]

    async def cancel_order(self, order_id, strategy):
        self.cancel_calls.append(order_id)
        if len(self.cancel_calls) > self.apply_cancels_from_call:
            for o in self.orders:
                if o["orderid"] == order_id:
                    o["order_status"] = "cancelled"
        return self.cancel_ok


class TestInfyScenarioAgainstAStatefulBroker:
    @pytest.mark.asyncio
    async def test_nine_late_stops_end_as_exactly_one_even_though_cancels_report_failure(self):
        broker = _FakeBroker()
        send = AsyncMock(return_value=TIMEOUT)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", broker.fetch_orderbook),
            patch("signal_engine.engine.api_client.cancel_order", broker.cancel_order),
        ):
            result = await _place()
            assert result.status != OrderStatus.SUCCESS
            broker.land(*[f"S{i}" for i in range(9)])  # the stalled server catches up
            assert len(broker.live()) == 9
            done = await executor.resolve_pending_duplicate_stops(force=True)
        assert done == [KEY]
        assert len(broker.live()) == 1  # never zero: the last stop is never cancelled
        assert not executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_cancels_that_only_apply_on_a_later_pass_are_retried_until_proven(self):
        broker = _FakeBroker()
        broker.land("A", "B", "K")
        broker.apply_cancels_from_call = 2  # the first two cancel requests are lost
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", broker.fetch_orderbook),
            patch("signal_engine.engine.api_client.cancel_order", broker.cancel_order),
        ):
            first = await executor.resolve_pending_duplicate_stops(force=True)
            assert first == []
            assert KEY in executor._PENDING_DUPLICATE_STOPS
            second = await executor.resolve_pending_duplicate_stops(force=True)
        assert second == [KEY]
        assert broker.live() == ["K"]

    @pytest.mark.asyncio
    async def test_a_late_ack_after_a_second_pass_does_not_create_a_second_cleanup(self):
        broker = _FakeBroker()
        broker.land("A", "K")
        executor._PENDING_DUPLICATE_STOPS.add(KEY, "K")
        with (
            patch("signal_engine.engine.api_client.fetch_orderbook", broker.fetch_orderbook),
            patch("signal_engine.engine.api_client.cancel_order", broker.cancel_order),
        ):
            await executor.resolve_pending_duplicate_stops(force=True)
            calls = len(broker.cancel_calls)
            again = await executor.resolve_pending_duplicate_stops(force=True)
        assert again == []  # nothing pending any more
        assert len(broker.cancel_calls) == calls
        assert broker.live() == ["K"]


class TestStopSubmissionIsSerialised:
    @pytest.mark.asyncio
    async def test_two_concurrent_submissions_for_one_key_never_overlap(self):
        in_flight = 0
        peak = 0
        gate = asyncio.get_running_loop().create_future()

        async def slow_send(order):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await gate
            in_flight -= 1
            return _ok("X")

        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", slow_send),
        ):
            first = asyncio.ensure_future(_place())
            second = asyncio.ensure_future(_place())
            for _ in range(5):
                await _REAL_SLEEP(0)
            gate.set_result(None)
            await asyncio.gather(first, second)
        assert peak == 1


class TestTrackerPollRetriesPendingDuplicates:
    @pytest.mark.asyncio
    async def test_the_poll_runs_the_retry_even_when_the_positionbook_cannot_be_read(self):
        from unittest.mock import MagicMock

        from signal_engine.engine.tracker import PositionTracker

        t = PositionTracker(MagicMock())
        t._note_positionbook_failure = AsyncMock()
        retry = AsyncMock(return_value=[])
        with (
            patch("signal_engine.engine.main.sweep_unresolved_orders", AsyncMock()),
            patch("signal_engine.engine.tracker.resolve_pending_duplicate_stops", retry),
            patch("signal_engine.engine.tracker.fetch_positionbook", AsyncMock(return_value=None)),
        ):
            await t.check_positions()
        retry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failing_retry_does_not_break_the_poll(self):
        from unittest.mock import MagicMock

        from signal_engine.engine.tracker import PositionTracker

        t = PositionTracker(MagicMock())
        t._note_positionbook_failure = AsyncMock()
        with (
            patch("signal_engine.engine.main.sweep_unresolved_orders", AsyncMock()),
            patch(
                "signal_engine.engine.tracker.resolve_pending_duplicate_stops",
                AsyncMock(side_effect=RuntimeError("x")),
            ),
            patch("signal_engine.engine.tracker.fetch_positionbook", AsyncMock(return_value=None)),
        ):
            await t.check_positions()
        t._note_positionbook_failure.assert_awaited_once()


# ---------------------------------------------------------------------------
# BUG-042 R1/R2: an in-flight refusal is an unknown outcome, not a failure.
# PFC 2026-12-01 13:27 and BSE 13:36: the first stop timed out, the core refused the re-sends
# because the first copy was still being placed, the old code treated the refusals as plain
# failures, cleared the flag within about 30 s and sent a twin once the original landed.
# ---------------------------------------------------------------------------

INFLIGHT = TradeResult(
    order_id="",
    status=OrderStatus.REJECTED,
    message="Duplicate order in flight: an identical order is still being placed",
    inflight=True,
)
STRAT = "EVWAP-EARLY-PY"


def _hms(h, m, s):
    return h * 3600 + m * 60 + s


class _FakeClock:
    """Stands in for the `time` module inside executor (it only calls monotonic)."""

    def __init__(self):
        # Anchored at the real monotonic clock so registry stamps made under the fake clock are
        # never "old" once the patch is gone.
        self.base = _real_time.monotonic()
        self.t = self.base

    def monotonic(self):
        return self.t

    def at(self, h, m, s):
        self.t = self.base + _hms(h, m, s) - _hms(13, 0, 0)


class _Venue:
    """A broker that times out the first send and refuses every later one as in-flight."""

    def __init__(self, clock, symbol, qty, trigger, script=None):
        self.clock = clock
        self.symbol = symbol
        self.qty = qty
        self.trigger = trigger
        self.sends = []  # (clock time, order)
        self.rows = []
        self.script = script  # list of results, then INFLIGHT forever

    async def send(self, order):
        self.sends.append(self.clock.t)
        if self.script and len(self.sends) <= len(self.script):
            return self.script[len(self.sends) - 1]
        return INFLIGHT

    async def book(self):
        return [dict(r) for r in self.rows]

    def land(self, order_id):
        self.rows.append(
            {
                "orderid": order_id,
                "symbol": self.symbol,
                "action": "SELL",
                "quantity": self.qty,
                "pricetype": "SL-M",
                "trigger_price": self.trigger,
                "order_status": "trigger pending",
                "strategy": STRAT,
                "product": "MIS",
            }
        )


@pytest.fixture
def inflight_state():
    for reg in (executor._INFLIGHT_SEEN,):
        reg.clear()
    yield
    executor._INFLIGHT_SEEN.clear()


def _env(venue, clock):
    return (
        patch.object(executor, "settings", _cfg()),
        patch.object(executor, "send_order", venue.send),
        patch.object(executor, "time", clock),
        patch("signal_engine.engine.api_client.fetch_orderbook", venue.book),
        patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
    )


async def _place_sym(symbol, qty, sl):
    return await executor.place_sl_order(
        symbol=symbol,
        exchange="NSE",
        direction=Direction.LONG,
        quantity=qty,
        sl_price=sl,
        product="MIS",
        strategy_tag=STRAT,
    )


class TestInflightRefusalHoldsTheStop:
    @pytest.mark.asyncio
    async def test_timeout_then_inflight_refusal_stops_the_loop_and_holds(self, inflight_state):
        clock = _FakeClock()
        clock.at(13, 27, 20)
        key = (STRAT, "PFC", "SELL")
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            result = await _place_sym("PFC", 100, 250.0)
        # attempt 1 timed out, attempt 2 was refused: nothing further is sent.
        assert len(venue.sends) == 2
        assert result.status == OrderStatus.TIMEOUT
        assert result.message == executor.HOLD_MESSAGE
        assert key in executor._UNCONFIRMED_SL
        assert key in executor._EPISODE_START
        assert key in executor._INFLIGHT_SEEN
        assert key in executor._LAST_UNKNOWN_SEND
        assert key in executor._PENDING_DUPLICATE_STOPS

    @pytest.mark.asyncio
    async def test_inflight_marker_without_flag_is_recognised(self, inflight_state):
        marker_only = TradeResult(
            status=OrderStatus.REJECTED, message="DUPLICATE ORDER IN FLIGHT for PFC"
        )
        assert executor.is_inflight_rejection(marker_only) is True
        assert executor.is_inflight_rejection(INFLIGHT) is True
        plain = TradeResult(status=OrderStatus.REJECTED, message="Insufficient funds")
        assert executor.is_inflight_rejection(plain) is False
        assert executor.is_inflight_rejection(TIMEOUT) is False

    @pytest.mark.asyncio
    async def test_genuine_rejection_still_retries_as_before(self, inflight_state):
        """Control (8): a non-inflight REJECTED is retried up to the attempt limit, no hold."""
        clock = _FakeClock()
        clock.at(13, 27, 20)
        rejected = TradeResult(status=OrderStatus.REJECTED, message="Insufficient funds")
        venue = _Venue(clock, "PFC", 100, 250.0, script=[rejected] * 5)
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            result = await _place_sym("PFC", 100, 250.0)
        assert len(venue.sends) == 5
        assert result.message != executor.HOLD_MESSAGE
        assert (STRAT, "PFC", "SELL") not in executor._INFLIGHT_SEEN
        assert (STRAT, "PFC", "SELL") not in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_pfc_replay_original_lands_and_is_adopted_with_no_twin(self, inflight_state):
        clock = _FakeClock()
        trig = executor.round_to_tick(250.0, "up")
        venue = _Venue(clock, "PFC", 100, trig, script=[TIMEOUT])
        key = (STRAT, "PFC", "SELL")
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 27, 20)
            first = await _place_sym("PFC", 100, 250.0)  # attempt 1 timeout, 13:27:30 refusal
            assert first.message == executor.HOLD_MESSAGE
            sends_after_first = len(venue.sends)
            assert sends_after_first == 2
            for h, m, s in ((13, 27, 34), (13, 28, 7), (13, 28, 41), (13, 29, 17)):
                clock.at(h, m, s)
                await executor.resolve_pending_duplicate_stops(force=True)
                assert key in executor._UNCONFIRMED_SL, f"flag cleared at {h}:{m}:{s}"
                assert key in executor._PENDING_DUPLICATE_STOPS
                held = await _place_sym("PFC", 100, 250.0)  # the tracker's missing-stop retry
                assert held.message == executor.HOLD_MESSAGE
            assert len(venue.sends) == sends_after_first  # nothing sent during the polls
            assert executor._PENDING_DUPLICATE_STOPS.get(key).failures == 0
            assert executor.escalations() == []

            clock.at(13, 29, 44)
            venue.land("26120148584204")
            clock.at(13, 29, 48)
            adopted = await _place_sym("PFC", 100, 250.0)
        assert adopted.status == OrderStatus.SUCCESS
        assert adopted.order_id == "26120148584204"
        assert len(venue.sends) == sends_after_first  # 26120148588471 was never placed
        assert [r["orderid"] for r in venue.rows] == ["26120148584204"]
        assert key not in executor._UNCONFIRMED_SL  # (6) _end_episode cleared it
        assert key not in executor._INFLIGHT_SEEN
        assert key not in executor._LAST_UNKNOWN_SEND

    @pytest.mark.asyncio
    async def test_bse_replay_original_lands_and_is_adopted_with_no_second_send(
        self, inflight_state
    ):
        clock = _FakeClock()
        trig = executor.round_to_tick(80.0, "up")
        venue = _Venue(clock, "BSE", 50, trig, script=[TIMEOUT])
        key = (STRAT, "BSE", "SELL")
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 36, 6)
            first = await _place_sym("BSE", 50, 80.0)
            assert first.message == executor.HOLD_MESSAGE
            sends = len(venue.sends)
            clock.at(13, 36, 17)
            assert (await _place_sym("BSE", 50, 80.0)).message == executor.HOLD_MESSAGE
            clock.at(13, 36, 40)
            await executor.resolve_pending_duplicate_stops(force=True)
            assert (await _place_sym("BSE", 50, 80.0)).message == executor.HOLD_MESSAGE
            clock.at(13, 36, 54)
            venue.land("26120149014509")
            adopted = await _place_sym("BSE", 50, 80.0)
        assert adopted.order_id == "26120149014509"
        assert len(venue.sends) == sends
        assert [r["orderid"] for r in venue.rows] == ["26120149014509"]
        assert key not in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_original_never_lands_resend_after_300_seconds(self, inflight_state):
        """(5) bounded fallback: the hold ends 300 s after the first refusal."""
        clock = _FakeClock()
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        key = (STRAT, "PFC", "SELL")
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 27, 20)
            await _place_sym("PFC", 100, 250.0)
            first_refusal = clock.t
            sends = len(venue.sends)
            clock.t = first_refusal + 299
            await executor.resolve_pending_duplicate_stops(force=True)
            assert key in executor._UNCONFIRMED_SL
            assert (await _place_sym("PFC", 100, 250.0)).message == executor.HOLD_MESSAGE
            assert len(venue.sends) == sends
            # Past 300 s: the resolver clears the flag and a re-place is sent again.
            clock.t = first_refusal + 301
            settled = await executor.resolve_pending_duplicate_stops(force=True)
            assert key in settled
            assert key not in executor._UNCONFIRMED_SL
            venue.script = [_ok("NEWSTOP")]
            venue.sends.clear()
            result = await _place_sym("PFC", 100, 250.0)
        assert result.order_id == "NEWSTOP"
        assert len(venue.sends) == 1

    @pytest.mark.asyncio
    async def test_resend_resumes_after_300s_even_without_the_resolver(self, inflight_state):
        clock = _FakeClock()
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 27, 20)
            await _place_sym("PFC", 100, 250.0)
            clock.t += 301
            venue.script = [_ok("LATE")]
            venue.sends.clear()
            result = await _place_sym("PFC", 100, 250.0)
        assert result.order_id == "LATE"
        assert len(venue.sends) == 1

    @pytest.mark.asyncio
    async def test_cancel_sweep_keeps_flag_on_empty_book_within_300s_only(self, inflight_state):
        clock = _FakeClock()
        key = (STRAT, "PFC", "SELL")
        clock.at(13, 27, 30)
        executor._UNCONFIRMED_SL.add(key)
        executor._INFLIGHT_SEEN[key] = clock.t
        empty = AsyncMock(return_value=[])
        with patch.object(executor, "time", clock):
            clock.t += 60
            sweep = await executor.cancel_live_protective_orders(
                "PFC", STRAT, "SELL", fetch_book=empty, cancel=AsyncMock()
            )
            assert sweep.clear is True  # the book read itself is unchanged
            assert key in executor._UNCONFIRMED_SL
            clock.t += 300
            await executor.cancel_live_protective_orders(
                "PFC", STRAT, "SELL", fetch_book=empty, cancel=AsyncMock()
            )
        assert key not in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_restart_state_unchanged_r5_not_implemented(self, inflight_state):
        """(7) R5 (restart seeding) is NOT implemented. The registries live in memory, so after
        a restart the first retry sends: the same as before this change."""
        clock = _FakeClock()
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 27, 20)
            await _place_sym("PFC", 100, 250.0)
            # simulated restart: every module registry is empty
            executor._UNCONFIRMED_SL.clear()
            executor._PENDING_DUPLICATE_STOPS.clear()
            executor._LAST_UNKNOWN_SEND.clear()
            executor._EPISODE_START.clear()
            executor._INFLIGHT_SEEN.clear()
            venue.script = [_ok("AFTER-RESTART")]
            venue.sends.clear()
            clock.at(13, 27, 40)
            result = await _place_sym("PFC", 100, 250.0)
        assert result.order_id == "AFTER-RESTART"
        assert len(venue.sends) == 1  # sent straight away: nothing remembers the refusal

    @pytest.mark.asyncio
    async def test_first_seen_stamp_is_not_refreshed_but_an_expired_one_restarts(
        self, inflight_state
    ):
        clock = _FakeClock()
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        key = (STRAT, "PFC", "SELL")
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            clock.at(13, 27, 20)
            await _place_sym("PFC", 100, 250.0)
            first = executor._INFLIGHT_SEEN[key]
            clock.t += 40  # past the resend grace but inside the hold: no send, stamp kept
            await _place_sym("PFC", 100, 250.0)
            assert executor._INFLIGHT_SEEN[key] == first
            clock.t = first + 301  # hold over: a re-send is refused again, a new episode starts
            await _place_sym("PFC", 100, 250.0)
            assert executor._INFLIGHT_SEEN[key] == first + 301


# ---------------------------------------------------------------------------
# BUG-042 review corrections: the in-flight stamp dies with its flag; a new in-flight episode
# forgets an older episode's kept id.
# ---------------------------------------------------------------------------

PFC_KEY = (STRAT, "PFC", "SELL")


def _pfc_row(order_id, status="trigger pending"):
    return {
        "orderid": order_id,
        "symbol": "PFC",
        "action": "SELL",
        "quantity": 100,
        "pricetype": "SL-M",
        "trigger_price": executor.round_to_tick(250.0, "up"),
        "order_status": status,
        "strategy": STRAT,
        "product": "MIS",
    }


def _stamp_in_flight(clock):
    """The state an in-flight refusal leaves, 60 s ago."""
    executor._UNCONFIRMED_SL.add(PFC_KEY)
    executor._INFLIGHT_SEEN[PFC_KEY] = clock.t - 60
    executor._LAST_UNKNOWN_SEND[PFC_KEY] = clock.t - 60
    executor._EPISODE_START.setdefault(PFC_KEY, _datetime.now())


async def _later_plain_timeout_behaves_as_before(clock):
    """A plain timeout of the same key, 30 s after its send and inside the old 300 s stamp.

    Before the stamp is cleared this is held for up to 300 s; as at HEAD it gets the 25 s grace
    only, so the resolver clears it on an empty book and the next place sends.
    """
    executor._UNCONFIRMED_SL.add(PFC_KEY)
    executor._LAST_UNKNOWN_SEND[PFC_KEY] = clock.t - 30
    executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "")
    settled = await executor.resolve_pending_duplicate_stops(force=True)
    assert PFC_KEY in settled
    assert PFC_KEY not in executor._UNCONFIRMED_SL


class TestInflightStampDiesWithItsFlag:
    @pytest.mark.asyncio
    async def test_resolver_settle_with_the_stop_on_the_book_drops_the_stamp(self, inflight_state):
        clock = _FakeClock()
        _stamp_in_flight(clock)
        executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "26120148584204")
        book = AsyncMock(return_value=[_pfc_row("26120148584204")])
        with (
            patch.object(executor, "time", clock),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
        ):
            settled = await executor.resolve_pending_duplicate_stops(force=True)
            assert PFC_KEY in settled
            assert PFC_KEY not in executor._UNCONFIRMED_SL
            assert PFC_KEY not in executor._INFLIGHT_SEEN
            executor._PENDING_DUPLICATE_STOPS.discard(PFC_KEY)
            book.return_value = []
            await _later_plain_timeout_behaves_as_before(clock)

    @pytest.mark.asyncio
    async def test_cancel_sweep_after_cancel_drops_the_stamp(self, inflight_state):
        clock = _FakeClock()
        _stamp_in_flight(clock)
        reads = [[_pfc_row("26120148584204"), _pfc_row("26120148588471")], []]
        book = AsyncMock(side_effect=lambda: reads.pop(0) if len(reads) > 1 else reads[0])
        with patch.object(executor, "time", clock):
            sweep = await executor.cancel_live_protective_orders(
                "PFC", STRAT, "SELL", fetch_book=book, cancel=AsyncMock(return_value=True)
            )
            assert sweep.clear is True
            assert PFC_KEY not in executor._UNCONFIRMED_SL
            assert PFC_KEY not in executor._INFLIGHT_SEEN
            executor._PENDING_DUPLICATE_STOPS.discard(PFC_KEY)
            with patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])):
                await _later_plain_timeout_behaves_as_before(clock)

    @pytest.mark.asyncio
    async def test_cancel_sweep_with_only_the_kept_stop_drops_the_stamp(self, inflight_state):
        clock = _FakeClock()
        _stamp_in_flight(clock)
        book = AsyncMock(return_value=[_pfc_row("26120148584204")])
        with patch.object(executor, "time", clock):
            sweep = await executor.cancel_live_protective_orders(
                "PFC", STRAT, "SELL", keep_id="26120148584204", fetch_book=book, cancel=AsyncMock()
            )
            assert sweep.clear is True
            assert PFC_KEY not in executor._UNCONFIRMED_SL
            assert PFC_KEY not in executor._INFLIGHT_SEEN
            executor._PENDING_DUPLICATE_STOPS.discard(PFC_KEY)
            with patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])):
                await _later_plain_timeout_behaves_as_before(clock)

    @pytest.mark.asyncio
    async def test_cancel_sweep_keeps_the_stamp_while_the_flag_is_kept(self, inflight_state):
        """Control: an empty book inside the 300 s hold keeps flag AND stamp (R2 unchanged)."""
        clock = _FakeClock()
        _stamp_in_flight(clock)
        with patch.object(executor, "time", clock):
            await executor.cancel_live_protective_orders(
                "PFC", STRAT, "SELL", fetch_book=AsyncMock(return_value=[]), cancel=AsyncMock()
            )
        assert PFC_KEY in executor._UNCONFIRMED_SL
        assert PFC_KEY in executor._INFLIGHT_SEEN

    @pytest.mark.asyncio
    async def test_end_episode_drops_the_stamp(self, inflight_state):
        clock = _FakeClock()
        _stamp_in_flight(clock)
        executor._end_episode(PFC_KEY)
        assert PFC_KEY not in executor._INFLIGHT_SEEN
        assert PFC_KEY not in executor._LAST_UNKNOWN_SEND

    @pytest.mark.asyncio
    async def test_a_time_exit_key_keeps_flag_and_stamp(self, inflight_state):
        """The wrapper's exception: a _SCAN_BEFORE_CLEAR flag stays, so its stamp stays."""
        clock = _FakeClock()
        _stamp_in_flight(clock)
        executor._SCAN_BEFORE_CLEAR.add(PFC_KEY)
        try:
            executor._clear_unconfirmed(PFC_KEY)
            assert PFC_KEY in executor._UNCONFIRMED_SL
            assert PFC_KEY in executor._INFLIGHT_SEEN
        finally:
            executor._SCAN_BEFORE_CLEAR.discard(PFC_KEY)

    @pytest.mark.asyncio
    async def test_a_new_in_flight_episode_after_a_clear_starts_a_fresh_stamp(self, inflight_state):
        clock = _FakeClock()
        clock.at(13, 27, 20)
        old = clock.t - 100
        executor._INFLIGHT_SEEN[PFC_KEY] = old
        executor._UNCONFIRMED_SL.add(PFC_KEY)
        executor._clear_unconfirmed(PFC_KEY)
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            result = await _place_sym("PFC", 100, 250.0)
        assert result.message == executor.HOLD_MESSAGE
        assert executor._INFLIGHT_SEEN[PFC_KEY] == clock.t  # fresh, not the cleared one


class TestStaleKeptIdDoesNotBypassTheLoneStopDeferral:
    async def _sequence(self):
        """Old episode kept 26120100000001; a new in-flight episode of the same key follows,
        then its original stop lands alone on the book and the resolver runs."""
        clock = _FakeClock()
        clock.at(13, 27, 20)
        executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "26120100000001")  # earlier episode
        venue = _Venue(clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT])
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            held = await _place_sym("PFC", 100, 250.0)
            assert held.message == executor.HOLD_MESSAGE
            venue.land("26120148584204")
            clock.t += 20
            settled = await executor.resolve_pending_duplicate_stops(force=True)
        return settled

    @pytest.mark.asyncio
    async def test_resolver_defers_and_keeps_the_flag(self, inflight_state):
        settled = await self._sequence()
        assert settled == []  # deferred: place_sl_order adopts the landed stop first
        assert PFC_KEY in executor._UNCONFIRMED_SL
        assert PFC_KEY in executor._PENDING_DUPLICATE_STOPS
        assert executor._PENDING_DUPLICATE_STOPS.get(PFC_KEY).keep_id == ""
        assert executor._PENDING_DUPLICATE_STOPS.get(PFC_KEY).failures == 0

    @pytest.mark.asyncio
    async def test_plain_timeout_registration_still_keeps_an_existing_kept_id(self, inflight_state):
        """Control, as at HEAD: add(key, "") never overwrites or clears an existing kept id."""
        executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "26120100000001")
        executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "")
        assert executor._PENDING_DUPLICATE_STOPS.get(PFC_KEY).keep_id == "26120100000001"
        clock = _FakeClock()
        venue = _Venue(
            clock, "PFC", 100, executor.round_to_tick(250.0, "up"), script=[TIMEOUT, TIMEOUT]
        )
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            await _place_sym("PFC", 100, 250.0)  # plain timeouts only, no in-flight refusal
        assert PFC_KEY not in executor._INFLIGHT_SEEN
        assert executor._PENDING_DUPLICATE_STOPS.get(PFC_KEY).keep_id == "26120100000001"


# ---------------------------------------------------------------------------
# BUG-042 known exposures, pinned as they are TODAY (not fixed). Each test below documents
# current behaviour; change or delete it when the corresponding fix lands.
# ---------------------------------------------------------------------------

REENTRY_KEY = (STRAT, "PFC", "BUY")  # a short position: its protective stop is a BUY


def _pfc_buy_row(order_id, qty, trigger, status="trigger pending"):
    return {
        "orderid": order_id,
        "symbol": "PFC",
        "action": "BUY",
        "quantity": qty,
        "pricetype": "SL-M",
        "trigger_price": trigger,
        "order_status": status,
        "strategy": STRAT,
        "product": "MIS",
    }


class _BuyVenue(_Venue):
    """_Venue for a short position: a SUCCESS send puts a live BUY stop on the book."""

    async def send(self, order):
        result = await super().send(order)
        if result.status == OrderStatus.SUCCESS:
            self.rows.append(_pfc_buy_row(result.order_id, order.quantity, order.trigger_price))
        return result


async def _place_short(qty, sl, owner=""):
    return await executor.place_sl_order(
        symbol="PFC",
        exchange="NSE",
        direction=Direction.SHORT,
        quantity=qty,
        sl_price=sl,
        product="MIS",
        strategy_tag=STRAT,
        owner=owner,
    )


@pytest.fixture
def episode_state():
    """The BUG-042 episode registries, cleared around each test."""

    def wipe():
        executor._INFLIGHT_SEEN.clear()
        for reg in (
            executor._EPISODE_OWNER,
            executor._EPISODE_SHAPES,
            executor._EPISODE_STOP,
            executor._STRAY_WATCH,
            executor._COLLISION,
            executor._STRAY_SEEN,
            executor._STRAY_FAILURES,
            executor._STRAY_ALERTED,
        ):
            reg.clear()
        executor._ADOPTION_AUDIT.clear()

    wipe()
    yield
    wipe()


class TestReentryWhileOldStopInFlight:
    """BUG-042 re-entry fix, policy A (owner-approved). These two tests replaced the
    characterization tests that pinned the unfixed exposure (a re-entry with a different stop
    held without a stop until the 300 s bound; an old stop landing on the closed position left
    live and settled beside the new one). The episode belongs to the position (owner = entry
    order id); the old episode is retired, the new stop goes out at once, and a late old stop on a
    flat position is cancelled within two passes. The empty-owner path keeps the old hold (see
    test_stop_reentry_episodes.py).
    """

    @pytest.mark.asyncio
    async def test_reentry_with_a_different_stop_is_sent_at_once(
        self, inflight_state, episode_state
    ):
        clock = _FakeClock()
        clock.at(13, 27, 20)
        venue = _BuyVenue(
            clock,
            "PFC",
            100,
            executor.round_to_tick(250.0, "down"),
            script=[TIMEOUT, INFLIGHT, _ok("REENTRY-STOP")],
        )
        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            # Old position E1: first send timed out, the next was refused as in flight.
            old = await _place_short(100, 250.0, owner="E1")
            assert old.message == executor.HOLD_MESSAGE
            assert REENTRY_KEY in executor._INFLIGHT_SEEN
            # The old position is exited: the sweep sees an empty book and keeps the flag.
            clock.t += 20
            sweep = await executor.cancel_live_protective_orders(
                "PFC", STRAT, "BUY", fetch_book=venue.book, cancel=AsyncMock()
            )
            assert sweep.clear is True
            # Re-entry E2 with a different size and trigger, 40 s later: sent at once.
            clock.t += 40
            sends_before = len(venue.sends)
            sent = await _place_short(60, 260.0, owner="E2")
        assert sent.status == OrderStatus.SUCCESS and sent.order_id == "REENTRY-STOP"
        assert len(venue.sends) == sends_before + 1
        assert REENTRY_KEY not in executor._INFLIGHT_SEEN
        assert REENTRY_KEY not in executor._UNCONFIRMED_SL
        assert [w.owner for w in executor._STRAY_WATCH[REENTRY_KEY]] == ["E1"]
        assert executor._EPISODE_STOP[REENTRY_KEY] == ("E2", "REENTRY-STOP")

    @pytest.mark.asyncio
    async def test_old_stop_landing_on_the_flat_position_is_cancelled_within_two_passes(
        self, inflight_state, episode_state
    ):
        clock = _FakeClock()
        clock.at(13, 27, 20)
        venue = _BuyVenue(clock, "PFC", 100, executor.round_to_tick(250.0, "down"), script=[TIMEOUT])
        cancelled: list = []

        async def cancel(order_id, strategy=None):
            cancelled.append(order_id)
            for r in venue.rows:
                if r["orderid"] == order_id:
                    r["order_status"] = "cancelled"
            return True

        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            await _place_short(100, 250.0, owner="E1")  # timeout, then in-flight refusal
            clock.t += 20
            await executor.cancel_live_protective_orders(  # exit sweep, empty book
                "PFC", STRAT, "BUY", fetch_book=venue.book, cancel=AsyncMock()
            )
            # The position closes: tracker.unregister retires the episode.
            assert executor.retire_episode(REENTRY_KEY, "E1", "position closed") is True
            assert REENTRY_KEY not in executor._UNCONFIRMED_SL  # no hold left for the next entry
            # The old stop now lands, on a position that is already closed (stamped after the
            # episode started: only a stop provably from the retired episode is a target).
            late = _pfc_buy_row("OLD-STOP", 100, executor.round_to_tick(250.0, "down"))
            late["timestamp"] = _datetime.now(executor.IST).strftime("%Y-%m-%d %H:%M:%S")
            venue.rows.append(late)
            first = await executor.resolve_stray_stops(
                positions={}, flat={REENTRY_KEY}, fetch_book=venue.book, cancel=cancel
            )
            assert [(a.order_id, a.action) for a in first] == [("OLD-STOP", "seen")]
            assert cancelled == []  # one pass is not enough on a flat position
            clock.t += 5
            second = await executor.resolve_stray_stops(
                positions={}, flat={REENTRY_KEY}, fetch_book=venue.book, cancel=cancel
            )
        assert [(a.order_id, a.action) for a in second] == [("OLD-STOP", "cancelled")]
        assert cancelled == ["OLD-STOP"]
        live = [r["orderid"] for r in venue.rows if r["order_status"] == "trigger pending"]
        assert live == []
        assert len(venue.sends) == 2  # the first send and the refused one; nothing more


class TestKeptIdResetWithLiveTwinsPriorKeep:
    """BUG-042 prior_keep fix (owner-approved; these tests replaced the characterization tests
    that pinned the unfixed behaviour). An in-flight refusal still forgets the kept id (R1), but
    remembers it as prior_keep. With two live stops the resolver keeps prior_keep when it is live,
    so the tracked stop is never the one cancelled, whatever the order of the book.
    """

    TRIGGER = executor.round_to_tick(250.0, "up")

    async def _refuse_then_resolve(self, order, audit_first=False):
        clock = _FakeClock()
        clock.at(13, 27, 20)
        venue = _Venue(clock, "PFC", 100, self.TRIGGER)  # every send is refused as in flight
        venue.rows = [_pfc_row(i) for i in order]
        cancelled: list = []

        async def cancel(order_id, strategy=None):
            cancelled.append(order_id)
            venue.rows = [r for r in venue.rows if r["orderid"] != order_id]
            return True

        from contextlib import ExitStack

        with ExitStack() as stack:
            for cm in _env(venue, clock):
                stack.enter_context(cm)
            stack.enter_context(patch("signal_engine.engine.api_client.cancel_order", cancel))
            executor._PENDING_DUPLICATE_STOPS.add(PFC_KEY, "KEEP1")  # the tracked stop
            held = await _place_sym("PFC", 100, 250.0)  # a third copy, refused as in flight
            assert held.message == executor.HOLD_MESSAGE
            entry = executor._PENDING_DUPLICATE_STOPS.get(PFC_KEY)
            kept_after_refusal, prior_after_refusal = entry.keep_id, entry.prior_keep
            if audit_first:
                executor.flag_duplicate_stop_groups(
                    await venue.book(), keep_ids={PFC_KEY: "KEEP1"}
                )
            clock.t += 20
            await executor.resolve_pending_duplicate_stops(force=True)
        return (
            kept_after_refusal,
            prior_after_refusal,
            cancelled,
            [r["orderid"] for r in venue.rows],
        )

    @pytest.mark.asyncio
    async def test_prior_keep_tracked_stop_kept_when_a_twin_is_listed_first(self, inflight_state):
        kept, prior, cancelled, left = await self._refuse_then_resolve(["TWIN2", "KEEP1"])
        assert kept == ""  # the refusal forgot the tracked id ...
        assert prior == "KEEP1"  # ... and remembered it as prior_keep
        assert cancelled == ["TWIN2"]  # the twin goes, never the TRACKED stop
        assert left == ["KEEP1"]

    @pytest.mark.asyncio
    async def test_prior_keep_tracked_stop_kept_when_it_is_listed_first(self, inflight_state):
        kept, prior, cancelled, left = await self._refuse_then_resolve(["KEEP1", "TWIN2"])
        assert (kept, prior) == ("", "KEEP1")
        assert cancelled == ["TWIN2"]
        assert left == ["KEEP1"]

    @pytest.mark.asyncio
    async def test_prior_keep_twin_audit_before_the_resolver_gives_the_same_result(
        self, inflight_state
    ):
        kept, prior, cancelled, left = await self._refuse_then_resolve(
            ["TWIN2", "KEEP1"], audit_first=True
        )
        assert (kept, prior) == ("", "KEEP1")
        assert cancelled == ["TWIN2"]
        assert left == ["KEEP1"]

    @pytest.mark.asyncio
    async def test_prior_keep_not_live_falls_back_to_the_first_live_stop(self, inflight_state):
        """KEEP1 is gone (not on the book): existing behaviour, the first live stop is kept."""
        kept, prior, cancelled, left = await self._refuse_then_resolve(["TWIN2", "TWIN3"])
        assert prior == "KEEP1"
        assert cancelled == ["TWIN3"] and left == ["TWIN2"]

    def test_prior_keep_add_is_unchanged_and_a_second_reset_does_not_wipe_it(self):
        reg = executor._PendingDuplicateRegistry()
        reg.add(PFC_KEY, "KEEP1")
        reg.reset_keep(PFC_KEY)
        reg.reset_keep(PFC_KEY)  # a second refusal of the same episode
        entry = reg.get(PFC_KEY)
        assert (entry.keep_id, entry.prior_keep) == ("", "KEEP1")
        reg.add(PFC_KEY, "")  # add() with no id changes nothing, as before
        assert (entry.keep_id, entry.prior_keep) == ("", "KEEP1")
        reg.add(PFC_KEY, "NEW")
        assert entry.keep_id == "NEW"
