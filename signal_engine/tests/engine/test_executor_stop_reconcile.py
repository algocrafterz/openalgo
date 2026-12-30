"""2026-10-14 HINDALCO duplicate protective stop.

EVWAP-EARLY-PY entered HINDALCO at 10:35:59. The stop request timed out while the OpenAlgo
server was stalled. The verify reads found nothing, the retry was sent, then the stalled first
request landed 6 ms before the retry: two live SELL 319 SL-M orders. The 11:00 exit cancelled
only the tracked id, the other stop fired at 11:16 on a flat position and opened a 319 short.

The fix: reconcile the order book before and after a retry, remove duplicate stops, and cancel
every live protective order of the strategy on exit.
"""

import dataclasses
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.common.config import settings as _real_settings
from signal_engine.engine.models import Direction, OrderStatus, TradeResult

TIMEOUT = TradeResult(order_id="", status=OrderStatus.TIMEOUT, message="Request timed out")


def _ok(order_id):
    return TradeResult(order_id=order_id, status=OrderStatus.SUCCESS, message="ok")


def _stop(order_id, status="trigger pending", strategy="EVWAP-EARLY-PY", **extra):
    row = {
        "orderid": order_id,
        "symbol": "HINDALCO",
        "action": "SELL",
        "quantity": 319,
        "pricetype": "SL-M",
        "trigger_price": 893.7,
        "order_status": status,
        "strategy": strategy,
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
def _clean_unconfirmed():
    executor._UNCONFIRMED_SL.clear()
    yield
    executor._UNCONFIRMED_SL.clear()


async def _place(**kw):
    args = {
        "symbol": "HINDALCO", "exchange": "NSE", "direction": Direction.LONG, "quantity": 319,
        "sl_price": 893.6, "product": "MIS", "strategy_tag": "EVWAP-EARLY-PY",
    }
    args.update(kw)
    return await executor.place_sl_order(**args)


class TestProtectiveOrderSelection:
    def test_selects_only_live_stops_of_this_strategy_symbol_and_side(self):
        book = [
            _stop("A"),
            _stop("B", status="trigger pending"),
            _stop("DONE", status="complete"),
            _stop("GONE", status="cancelled"),
            _stop("OTHER-STRAT", strategy="BREAKOUT-PY"),
            _stop("OTHER-SIDE", action="BUY"),
            _stop("OTHER-SYM", symbol="LT"),
            _stop("ENTRY", pricetype="MARKET"),
            {k: v for k, v in _stop("UNTAGGED").items() if k != "strategy"},
        ]
        got = executor.protective_orders(book, "HINDALCO", "EVWAP-EARLY-PY", "SELL")
        assert [o["orderid"] for o in got] == ["A", "B"]

    def test_status_spelling_variants_count_as_live(self):
        book = [_stop("A", status="TRIGGER_PENDING"), _stop("B", status="open"),
                _stop("C", status="partially filled")]
        got = executor.protective_orders(book, "HINDALCO", "EVWAP-EARLY-PY", "SELL")
        assert {o["orderid"] for o in got} == {"A", "B", "C"}


class TestDuplicateStopAfterAmbiguousTimeout:
    @pytest.mark.asyncio
    async def test_late_landing_first_request_is_cancelled_and_the_retry_kept(self):
        """The incident: verify reads are empty, the retry succeeds, then BOTH are on the book."""
        send = AsyncMock(side_effect=[TIMEOUT, _ok("B")])
        book = AsyncMock(side_effect=[[], [], [], [_stop("A"), _stop("B")], [_stop("B")]])
        cancel = AsyncMock(return_value=True)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            result = await _place()
        assert result.status == OrderStatus.SUCCESS
        assert result.order_id == "B"
        cancel.assert_awaited_once_with("A", "EVWAP-EARLY-PY")
        assert not executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_other_strategys_stop_on_the_same_symbol_is_never_cancelled(self):
        send = AsyncMock(side_effect=[TIMEOUT, _ok("B")])
        book = AsyncMock(side_effect=[
            [], [], [],
            [_stop("A"), _stop("B"), _stop("P1", strategy="BREAKOUT-PY")],
            [_stop("B"), _stop("P1", strategy="BREAKOUT-PY")],
        ])
        cancel = AsyncMock(return_value=True)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            await _place()
        assert [c.args[0] for c in cancel.await_args_list] == ["A"]

    @pytest.mark.asyncio
    async def test_unreadable_book_after_timeout_stops_retrying(self):
        """Fail closed: a timeout is not a rejection, and with no book there is no proof."""
        send = AsyncMock(return_value=TIMEOUT)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)),
        ):
            result = await _place()
        assert result.status == OrderStatus.TIMEOUT
        assert send.await_count == 1
        assert ("EVWAP-EARLY-PY", "HINDALCO", "SELL") in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_next_call_adopts_the_order_that_landed_instead_of_resending(self):
        """The tracker's missing-stop retry calls place_sl_order again later."""
        executor._UNCONFIRMED_SL.add(("EVWAP-EARLY-PY", "HINDALCO", "SELL"))
        send = AsyncMock(return_value=_ok("NEW"))
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook",
                  AsyncMock(return_value=[_stop("A")])),
        ):
            result = await _place()
        assert result.order_id == "A"
        send.assert_not_awaited()
        assert not executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_next_call_does_not_send_while_the_book_is_unreadable(self):
        executor._UNCONFIRMED_SL.add(("EVWAP-EARLY-PY", "HINDALCO", "SELL"))
        send = AsyncMock(return_value=_ok("NEW"))
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)),
        ):
            result = await _place()
        assert result.status == OrderStatus.TIMEOUT
        send.assert_not_awaited()
        assert executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_next_call_sends_when_the_book_proves_nothing_landed(self):
        executor._UNCONFIRMED_SL.add(("EVWAP-EARLY-PY", "HINDALCO", "SELL"))
        send = AsyncMock(return_value=_ok("NEW"))
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook",
                  AsyncMock(side_effect=[[], [_stop("NEW")]])),
        ):
            result = await _place()
        assert result.order_id == "NEW"
        send.assert_awaited_once()
        assert not executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_clean_first_attempt_makes_no_extra_orderbook_reads(self):
        send = AsyncMock(return_value=_ok("SL1"))
        book = AsyncMock(return_value=[])
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
        ):
            result = await _place()
        assert result.order_id == "SL1"
        book.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_duplicate_that_cannot_be_cancelled_is_reported_not_hidden(self):
        send = AsyncMock(side_effect=[TIMEOUT, _ok("B")])
        book = AsyncMock(side_effect=[
            [], [], [], [_stop("A"), _stop("B")], [_stop("A"), _stop("B")], [_stop("A"), _stop("B")],
        ])
        cancel = AsyncMock(return_value=False)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
            patch.object(executor.asyncio, "sleep", AsyncMock()),
            patch.object(executor.logger, "error") as err,
        ):
            result = await _place()
        assert result.order_id == "B"
        assert any("duplicate" in str(c.args[0]).lower() for c in err.call_args_list)


class TestCancelLiveProtectiveOrders:
    @pytest.mark.asyncio
    async def test_cancels_every_live_stop_not_only_the_tracked_one(self):
        """HINDALCO 11:00: tracked B was cancelled, untracked A stayed live."""
        book = AsyncMock(side_effect=[[_stop("A"), _stop("B")], []])
        cancel = AsyncMock(return_value=True)
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL", fetch_book=book, cancel=cancel
        )
        assert sweep.clear is True
        assert sweep.cancelled == ("A", "B")
        assert [c.args[0] for c in cancel.await_args_list] == ["A", "B"]

    @pytest.mark.asyncio
    async def test_nothing_to_cancel_is_clear_without_a_second_read(self):
        book = AsyncMock(return_value=[_stop("DONE", status="complete")])
        cancel = AsyncMock()
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL", fetch_book=book, cancel=cancel
        )
        assert sweep.clear is True and sweep.cancelled == ()
        cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unreadable_book_is_not_clear_and_cancels_nothing(self):
        cancel = AsyncMock()
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(return_value=None), cancel=cancel,
        )
        assert sweep.clear is False
        cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_cancel_that_leaves_the_order_live_is_not_clear(self):
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(side_effect=[[_stop("A")], [_stop("A")], [_stop("A")]]),
            cancel=AsyncMock(return_value=False), settle_s=0,
        )
        assert sweep.clear is False

    @pytest.mark.asyncio
    async def test_unreadable_verification_read_is_not_clear(self):
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(side_effect=[[_stop("A")], None]),
            cancel=AsyncMock(return_value=True), settle_s=0,
        )
        assert sweep.clear is False
        assert sweep.readable is False

    @pytest.mark.asyncio
    async def test_stop_that_filled_during_the_cancel_is_reported_as_executed(self):
        """The cancel loses a race with a trigger: the position has changed."""
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(side_effect=[[_stop("A")], [_stop("A", status="complete")]]),
            cancel=AsyncMock(return_value=False),
        )
        assert sweep.clear is True
        assert sweep.executed == ("A",)

    @pytest.mark.asyncio
    async def test_partially_filled_stop_is_cancelled_and_reported(self):
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(side_effect=[
                [_stop("A", status="partially filled")], [_stop("A", status="complete")],
            ]),
            cancel=AsyncMock(return_value=True),
        )
        assert sweep.executed == ("A",)

    @pytest.mark.asyncio
    async def test_keep_id_is_left_alone(self):
        cancel = AsyncMock(return_value=True)
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL", keep_id="B",
            fetch_book=AsyncMock(side_effect=[[_stop("A"), _stop("B")], [_stop("B")]]),
            cancel=cancel,
        )
        assert sweep.clear is True
        assert [c.args[0] for c in cancel.await_args_list] == ["A"]


class TestReviewFixes:
    @pytest.mark.asyncio
    async def test_scan_never_adopts_another_strategys_stop(self):
        """ORB and BREAKOUT-PY with the same symbol, side, size and trigger."""
        executor._UNCONFIRMED_SL.add(("EVWAP-EARLY-PY", "HINDALCO", "SELL"))
        send = AsyncMock(return_value=_ok("MINE"))
        book = AsyncMock(side_effect=[
            [_stop("THEIRS", strategy="BREAKOUT-PY")],
            [_stop("THEIRS", strategy="BREAKOUT-PY"), _stop("MINE")],
        ])
        cancel = AsyncMock(return_value=True)
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", cancel),
        ):
            result = await _place()
        assert result.order_id == "MINE"
        send.assert_awaited_once()
        cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_scan_ignores_non_stop_orders_of_the_same_strategy(self):
        executor._UNCONFIRMED_SL.add(("EVWAP-EARLY-PY", "HINDALCO", "SELL"))
        send = AsyncMock(return_value=_ok("MINE"))
        book = AsyncMock(side_effect=[[_stop("MKT", pricetype="MARKET")], [_stop("MINE")]])
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
        ):
            result = await _place()
        assert result.order_id == "MINE"
        send.assert_awaited_once()

    def test_unconfirmed_flag_expires(self):
        reg = executor._UnconfirmedRegistry(ttl_s=0.0)
        reg.add(("S", "SYM", "SELL"))
        import time as _t
        _t.sleep(0.01)
        assert ("S", "SYM", "SELL") not in reg
        assert not reg

    def test_unconfirmed_flag_is_kept_inside_its_ttl(self):
        reg = executor._UnconfirmedRegistry(ttl_s=60.0)
        reg.add(("S", "SYM", "SELL"))
        assert ("S", "SYM", "SELL") in reg and reg

    @pytest.mark.asyncio
    async def test_lagging_book_that_shows_a_cancelled_stop_live_clears_on_the_reread(self):
        sweep = await executor.cancel_live_protective_orders(
            "HINDALCO", "EVWAP-EARLY-PY", "SELL",
            fetch_book=AsyncMock(side_effect=[[_stop("A")], [_stop("A")], []]),
            cancel=AsyncMock(return_value=True), settle_s=0,
        )
        assert sweep.clear is True


class TestInflightRefusalWording:
    """2026-12-01 PFC (BUG-042): the first stop request timed out, the next four sends were refused
    because the first copy was still being placed. The log claimed the stop failed and the
    position had no protection, though an earlier copy could still land. Wording only: the same
    five sends, the same delays and the same return value as before."""

    INFLIGHT = TradeResult(
        order_id="",
        status=OrderStatus.REJECTED,
        message=(
            "Duplicate order in flight: an identical BUY 503 PFC order is still being "
            "processed; this copy was not queued"
        ),
    )

    @pytest.mark.asyncio
    async def test_pfc_inflight_refusals_are_not_logged_as_a_failed_stop(self):
        """PFC 2026-12-01 under BUG-042: the first request timed out (13:27:20), the next was
        refused as in flight. The stop is held, not blind-retried, not reported as failed, and a
        resolver pass after the original lands (13:29:44, id 26120148584204) must not clear the
        flag, or the next placement sends a twin (26120148588471)."""
        for reg in (
            executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND,
            executor._INFLIGHT_SEEN,
            executor._EPISODE_START,
            executor._SCAN_BEFORE_CLEAR,
        ):
            reg.clear()
        key = ("EVWAP-EARLY-PY", "PFC", "SELL")
        send = AsyncMock(side_effect=[TIMEOUT] + [self.INFLIGHT] * 4)
        rows: list = []

        async def book():
            return [dict(r) for r in rows]

        sleep = AsyncMock()
        logged: list[tuple[str, str]] = []
        sink = executor.logger.add(lambda m: logged.append((m.record["level"].name, m.record["message"])))
        try:
            with (
                patch.object(executor, "settings", _cfg()),
                patch.object(executor, "send_order", send),
                patch.object(executor.asyncio, "sleep", sleep),
                patch("signal_engine.engine.api_client.fetch_orderbook", book),
                patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
            ):
                result = await _place(symbol="PFC", quantity=503, sl_price=250.0)
                # (1) timeout + first refusal = two sends; no blind five-send retry loop.
                assert send.await_count == 2
                assert result.status == OrderStatus.TIMEOUT
                assert result.message == executor.HOLD_MESSAGE
                text = "\n".join(m for _lvl, m in logged)
                # (2) says the stop is still being placed, never that it failed or is unprotected.
                assert "no SL protection" not in text
                assert "SL failed after" not in text
                assert "still being placed by an earlier request" in text
                # (3) the key stays flagged and watched.
                assert key in executor._UNCONFIRMED_SL
                assert key in executor._PENDING_DUPLICATE_STOPS

                # (4) the original lands; a resolver pass runs before the next placement.
                rows.append(
                    _stop(
                        "26120148584204", symbol="PFC", quantity=503,
                        trigger_price=executor.round_to_tick(250.0, "up"),
                    )
                )
                settled = await executor.resolve_pending_duplicate_stops(force=True)
                assert settled == []
                assert key in executor._UNCONFIRMED_SL
                assert key in executor._PENDING_DUPLICATE_STOPS

                # (5) the next placement reads the book, adopts the landed stop, sends no twin.
                again = await _place(symbol="PFC", quantity=503, sl_price=250.0)
        finally:
            executor.logger.remove(sink)
            for reg in (
                executor._PENDING_DUPLICATE_STOPS,
                executor._LAST_UNKNOWN_SEND,
                executor._INFLIGHT_SEEN,
                executor._EPISODE_START,
                executor._SCAN_BEFORE_CLEAR,
            ):
                reg.clear()
        assert again.status == OrderStatus.SUCCESS
        assert again.order_id == "26120148584204"
        assert send.await_count == 2  # 26120148588471 was never placed
        assert key not in executor._UNCONFIRMED_SL


class TestInflightDeferral:
    """BUG-042 R2: the resolver defers (no failure counted) while an earlier stop may land."""

    KEY = ("EVWAP-EARLY-PY", "HINDALCO", "SELL")

    @pytest.fixture(autouse=True)
    def _state(self):
        for reg in (
            executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND,
            executor._INFLIGHT_SEEN,
            executor._SCAN_BEFORE_CLEAR,
            executor._UNCONFIRMED_SL,
        ):
            reg.clear()
        yield
        for reg in (
            executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND,
            executor._INFLIGHT_SEEN,
            executor._SCAN_BEFORE_CLEAR,
            executor._UNCONFIRMED_SL,
        ):
            reg.clear()

    async def _pass(self, book):
        entry = executor._PENDING_DUPLICATE_STOPS.get(self.KEY)
        return await executor._reconcile_pending_key(self.KEY, entry, book, AsyncMock())

    @pytest.mark.asyncio
    async def test_empty_book_within_300s_is_deferred_and_counts_no_failure(self):
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        executor._INFLIGHT_SEEN[self.KEY] = real_time.monotonic() - 100
        with patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])):
            for _ in range(5):  # more passes than _ESCALATE_AFTER_FAILURES
                await executor.resolve_pending_duplicate_stops(force=True)
        assert self.KEY in executor._UNCONFIRMED_SL
        assert self.KEY in executor._PENDING_DUPLICATE_STOPS
        assert executor._PENDING_DUPLICATE_STOPS.get(self.KEY).failures == 0
        assert executor.escalations() == []

    @pytest.mark.asyncio
    async def test_empty_book_after_300s_clears_as_before(self):
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        executor._INFLIGHT_SEEN[self.KEY] = real_time.monotonic() - 301
        executor._LAST_UNKNOWN_SEND[self.KEY] = real_time.monotonic() - 301
        assert await self._pass([]) is True
        assert self.KEY not in executor._UNCONFIRMED_SL

    @pytest.mark.asyncio
    async def test_time_exit_key_behaves_as_today(self):
        """(9) A key the time exit marked (_SCAN_BEFORE_CLEAR) keeps its flag on an empty book
        and settles, exactly as before: the new age guard does not touch it."""
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._SCAN_BEFORE_CLEAR.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        executor._LAST_UNKNOWN_SEND[self.KEY] = real_time.monotonic()  # young stamp
        assert await self._pass([]) is True  # settled, not deferred
        assert self.KEY in executor._UNCONFIRMED_SL  # flag kept for place_sl_order to scan
        assert self.KEY in executor._SCAN_BEFORE_CLEAR

    @pytest.mark.asyncio
    async def test_lone_live_stop_with_no_kept_id_is_deferred_with_a_young_stamp(self):
        """Corrected under the BUG-042 review. This test used to pin that a lone live stop settles
        with a young stamp. That is the flaw: the original in-flight stop has landed but nothing
        adopted it, so settling dropped the flag and the next retry sent a twin (PFC and BSE
        2026-12-01). The key is now deferred until place_sl_order adopts the stop."""
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        stamp = real_time.monotonic() - 40
        executor._INFLIGHT_SEEN[self.KEY] = stamp
        assert await self._pass([_stop("ONLY")]) is None
        assert self.KEY in executor._UNCONFIRMED_SL
        assert self.KEY in executor._PENDING_DUPLICATE_STOPS
        assert executor._PENDING_DUPLICATE_STOPS.get(self.KEY).failures == 0
        assert executor._INFLIGHT_SEEN[self.KEY] == stamp  # bound still runs from the first refusal

    @pytest.mark.asyncio
    async def test_lone_live_stop_that_is_the_kept_stop_settles_and_clears_the_stamp(self):
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "ONLY")  # adopted: keep_id is known
        executor._INFLIGHT_SEEN[self.KEY] = real_time.monotonic()
        assert await self._pass([_stop("ONLY")]) is True
        assert self.KEY not in executor._UNCONFIRMED_SL
        assert self.KEY not in executor._INFLIGHT_SEEN

    @pytest.mark.asyncio
    async def test_original_lands_but_stamp_older_than_300s_settles_as_before(self):
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        executor._INFLIGHT_SEEN[self.KEY] = real_time.monotonic() - 301
        assert await self._pass([_stop("ONLY")]) is True
        assert self.KEY not in executor._UNCONFIRMED_SL
        assert self.KEY not in executor._INFLIGHT_SEEN

    @pytest.mark.asyncio
    async def test_a_settled_key_leaves_no_stamp_for_a_later_plain_timeout(self):
        """Old in-flight episode settles; a new plain TIMEOUT of the same key within 300 s of the
        old stamp gets today's 25 s grace and today's resolver clear, not a 300 s hold."""
        import time as real_time

        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "ONLY")
        executor._INFLIGHT_SEEN[self.KEY] = real_time.monotonic() - 60
        assert await self._pass([_stop("ONLY")]) is True
        executor._PENDING_DUPLICATE_STOPS.discard(self.KEY)
        assert not executor._inflight_pending(self.KEY)

        # New episode: a plain timeout, 26 s ago, nothing on the book.
        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._LAST_UNKNOWN_SEND[self.KEY] = real_time.monotonic() - 26
        send = AsyncMock(return_value=_ok("NEW"))
        with (
            patch.object(executor, "settings", _cfg()),
            patch.object(executor, "send_order", send),
            patch.object(executor.asyncio, "sleep", AsyncMock()),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
        ):
            res = await _place()
        assert send.await_count == 1  # grace (25 s) over: not held for 300 s
        assert res.order_id == "NEW"

        # And the resolver clears a plain-timeout key on an empty book, as it does today.
        executor._UNCONFIRMED_SL.add(self.KEY)
        executor._PENDING_DUPLICATE_STOPS.add(self.KEY, "")
        executor._LAST_UNKNOWN_SEND[self.KEY] = real_time.monotonic()
        assert await self._pass([]) is True
        assert self.KEY not in executor._UNCONFIRMED_SL


class TestTwoKeysDoNotInterfere:
    """PFC and BSE 2026-12-01 in flight together: each key is held, adopted and settled on its own."""

    PFC = ("EVWAP-EARLY-PY", "PFC", "SELL")
    BSE = ("EVWAP-EARLY-PY", "BSE", "SELL")

    @pytest.mark.asyncio
    async def test_pfc_and_bse_are_independent(self):
        regs = (
            executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND,
            executor._INFLIGHT_SEEN,
            executor._EPISODE_START,
            executor._SCAN_BEFORE_CLEAR,
        )
        for reg in regs:
            reg.clear()
        inflight = TradeResult(
            order_id="", status=OrderStatus.REJECTED, message="Duplicate order in flight: x", inflight=True
        )
        send = AsyncMock(side_effect=[TIMEOUT, inflight, TIMEOUT, inflight])
        rows: list = []

        async def book():
            return [dict(r) for r in rows]

        trig = executor.round_to_tick(250.0, "up")
        try:
            with (
                patch.object(executor, "settings", _cfg()),
                patch.object(executor, "send_order", send),
                patch.object(executor.asyncio, "sleep", AsyncMock()),
                patch("signal_engine.engine.api_client.fetch_orderbook", book),
                patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
            ):
                await _place(symbol="PFC", quantity=503, sl_price=250.0)
                await _place(symbol="BSE", quantity=100, sl_price=250.0)
                assert send.await_count == 4
                assert self.PFC in executor._UNCONFIRMED_SL and self.BSE in executor._UNCONFIRMED_SL

                rows.append(_stop("26120148584204", symbol="PFC", quantity=503, trigger_price=trig))
                assert await executor.resolve_pending_duplicate_stops(force=True) == []
                # BSE, still empty, is held without a send; PFC adopts its own stop.
                held = await _place(symbol="BSE", quantity=100, sl_price=250.0)
                assert held.message == executor.HOLD_MESSAGE
                pfc = await _place(symbol="PFC", quantity=503, sl_price=250.0)
                assert pfc.order_id == "26120148584204"
                assert send.await_count == 4
                assert self.BSE in executor._UNCONFIRMED_SL  # PFC settling did not touch BSE
                assert self.BSE in executor._INFLIGHT_SEEN

                rows.append(_stop("26120149014509", symbol="BSE", quantity=100, trigger_price=trig))
                bse = await _place(symbol="BSE", quantity=100, sl_price=250.0)
                assert bse.order_id == "26120149014509"
                assert send.await_count == 4  # 26120149015279 never placed
        finally:
            for reg in regs:
                reg.clear()
        assert self.PFC not in executor._UNCONFIRMED_SL and self.BSE not in executor._UNCONFIRMED_SL
