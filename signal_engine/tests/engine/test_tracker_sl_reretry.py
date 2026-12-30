"""Poll-loop SL re-retry: recovers positions left unprotected after the initial bracket
placement (executor.place_sl_order's 5-attempt window) exhausts inside a transient
broker-side outage (e.g. a rate-limit window). See tracker.py's _retry_missing_sl.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine.models import OrderStatus, TradeResult
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _AGED, _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker


def _book(qty: int = 50) -> list:
    return [{"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": qty, "pnl": 0}]


class TestSlReretry:
    @pytest.mark.asyncio
    async def test_retries_and_succeeds(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(sl_order_id="")  # initial bracket already exhausted
        tracker.register(pos)

        success = TradeResult(order_id="SL123", status=OrderStatus.SUCCESS)
        with (
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                new_callable=AsyncMock,
                return_value=_book(),
            ),
            patch(
                "signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock, return_value=success
            ) as mock_sl,
        ):
            await tracker.check_positions()

        mock_sl.assert_awaited_once()
        assert pos.sl_order_id == "SL123"
        assert pos.sl_retry_count == 1

    @pytest.mark.asyncio
    async def test_respects_cooldown_between_attempts(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(sl_order_id="")
        tracker.register(pos)

        failure = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        with (
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                new_callable=AsyncMock,
                return_value=_book(),
            ),
            patch(
                "signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock, return_value=failure
            ) as mock_sl,
        ):
            await tracker.check_positions()  # attempt 1
            await tracker.check_positions()  # too soon — cooldown not elapsed

        assert mock_sl.await_count == 1
        assert pos.sl_retry_count == 1

    @pytest.mark.asyncio
    async def test_gives_up_and_logs_after_max_reretries(self):
        from signal_engine.common.config import settings

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(
            sl_order_id="",
            sl_retry_count=settings.bracket_max_sl_reretries - 1,
            last_sl_retry_at=_AGED - timedelta(hours=1),
        )
        tracker.register(pos)

        failure = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        with (
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                new_callable=AsyncMock,
                return_value=_book(),
            ),
            patch(
                "signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock, return_value=failure
            ),
            capturing() as logs,
        ):
            await tracker.check_positions()

        assert pos.sl_retry_count == settings.bracket_max_sl_reretries
        # No message goes out: giving up is one SL FAILED error line naming the exhausted re-retry.
        failed = [m for m in logs.messages("ERROR") if m.startswith("SL FAILED |")]
        assert len(failed) == 1
        assert "re-retry exhausted" in failed[0]

    @pytest.mark.asyncio
    async def test_skips_positions_that_already_have_an_sl(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(sl_order_id="SL_ALREADY_PLACED")
        tracker.register(pos)

        with (
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                new_callable=AsyncMock,
                return_value=_book(),
            ),
            patch("signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock) as mock_sl,
        ):
            await tracker.check_positions()

        mock_sl.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_positions_not_yet_confirmed_open(self):
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(sl_order_id="")
        tracker.register(pos)

        with (
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                new_callable=AsyncMock,
                return_value=_book(qty=0),
            ),
            patch(
                "signal_engine.engine.tracker.fetch_realised_pnl", new_callable=AsyncMock, return_value=0.0
            ),
            patch("signal_engine.engine.tracker.place_sl_order", new_callable=AsyncMock) as mock_sl,
        ):
            await tracker.check_positions()

        mock_sl.assert_not_awaited()


class TestInflightHeldStopDoesNotUseUpReretries:
    """BUG-042: a stop held because an earlier copy is still being placed is not a failed
    re-attempt. Runs the real executor.place_sl_order under the tracker's missing-stop retry."""

    @pytest.mark.asyncio
    async def test_held_polls_send_nothing_then_the_landed_stop_is_adopted(self):
        import dataclasses

        from signal_engine.engine import executor
        from signal_engine.common.config import settings as real_settings
        from signal_engine.engine.models import Direction

        for reg in (
            executor._UNCONFIRMED_SL,
            executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND,
            executor._EPISODE_START,
            executor._INFLIGHT_SEEN,
        ):
            reg.clear()
        inflight = TradeResult(
            status=OrderStatus.REJECTED, message="Duplicate order in flight", inflight=True
        )
        timeout = TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")
        sends = []
        script = [timeout]

        async def send(order):
            sends.append(order)
            return script[len(sends) - 1] if len(sends) <= len(script) else inflight

        rows: list = []

        async def book():
            return [dict(r) for r in rows]

        cfg = dataclasses.replace(
            real_settings,
            bracket_max_sl_retries=5,
            bracket_retry_delay=0.0,
            sl_timeout_settle_seconds=0.0,
        )
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        tracker = PositionTracker(engine)
        pos = _make_position(sl_order_id="")
        tracker.register(pos)
        side_key = (pos.strategy.upper(), pos.symbol.upper(), "SELL")

        with (
            patch.object(executor, "settings", cfg),
            patch.object(executor, "send_order", send),
            patch.object(executor.asyncio, "sleep", AsyncMock()),
            patch("signal_engine.engine.api_client.fetch_orderbook", book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.fetch_positionbook", AsyncMock(return_value=_book())),
        ):
            # The initial bracket: attempt 1 timed out, attempt 2 was refused as in flight.
            first = await executor.place_sl_order(
                symbol=pos.symbol,
                exchange=pos.exchange,
                direction=Direction.LONG,
                quantity=pos.quantity,
                sl_price=pos.sl,
                product=pos.product,
                strategy_tag=pos.strategy,
            )
            assert first.message == executor.HOLD_MESSAGE
            sent = len(sends)
            for _ in range(4):  # the tracker polls while the original is still being placed
                pos.last_sl_retry_at = None
                await tracker.check_positions()
            assert len(sends) == sent
            assert pos.sl_retry_count == 0  # held polls used up no re-attempt
            assert pos.sl_order_id == ""

            rows.append(
                {
                    "orderid": "26120148584204",
                    "symbol": pos.symbol,
                    "action": "SELL",
                    "quantity": pos.quantity,
                    "pricetype": "SL-M",
                    "trigger_price": executor.round_to_tick(pos.sl, "up"),
                    "order_status": "trigger pending",
                    "strategy": pos.strategy,
                    "product": pos.product,
                }
            )
            pos.last_sl_retry_at = None
            await tracker.check_positions()
        assert pos.sl_order_id == "26120148584204"
        assert len(sends) == sent  # no twin
        assert side_key not in executor._UNCONFIRMED_SL
        for reg in (executor._PENDING_DUPLICATE_STOPS, executor._INFLIGHT_SEEN):
            reg.clear()


class _Replay:
    """Drives the real tracker.check_positions() and the real executor.place_sl_order for one
    position, with the duplicate-stop resolver due on every poll (the 15 s resolver runs before
    the tracker's 30 s retry). Only the broker edge is faked."""

    def __init__(self, landed_id: str, twin_id: str):
        import dataclasses

        from signal_engine.engine import executor
        from signal_engine.common.config import settings as real_settings

        self.executor = executor
        self.landed_id = landed_id
        self.twin_id = twin_id
        self.rows: list = []
        self.sends: list = []
        self.script = [TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out")]
        self.inflight = TradeResult(
            status=OrderStatus.REJECTED,
            message="Duplicate order in flight: an identical order is still being processed",
            inflight=True,
        )
        self.cfg = dataclasses.replace(
            real_settings, bracket_max_sl_retries=5, bracket_retry_delay=0.0,
            sl_timeout_settle_seconds=0.0,
        )
        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        self.tracker = PositionTracker(engine)
        self.pos = _make_position(sl_order_id="")
        self.tracker.register(self.pos)
        self.key = (self.pos.strategy.upper(), self.pos.symbol.upper(), "SELL")
        for reg in (
            executor._UNCONFIRMED_SL, executor._PENDING_DUPLICATE_STOPS,
            executor._LAST_UNKNOWN_SEND, executor._EPISODE_START, executor._INFLIGHT_SEEN,
            executor._SCAN_BEFORE_CLEAR,
        ):
            reg.clear()

    async def _send(self, order):
        self.sends.append(order)
        n = len(self.sends)
        return self.script[n - 1] if n <= len(self.script) else self.inflight

    async def _book(self):
        return [dict(r) for r in self.rows]

    def contexts(self):
        ex = self.executor
        return (
            patch.object(ex, "settings", self.cfg),
            patch.object(ex, "send_order", self._send),
            patch.object(ex.asyncio, "sleep", AsyncMock()),
            patch("signal_engine.engine.api_client.fetch_orderbook", self._book),
            patch("signal_engine.engine.api_client.cancel_order", AsyncMock(return_value=True)),
            patch("signal_engine.engine.tracker.fetch_positionbook", AsyncMock(return_value=_book())),
        )

    async def first_bracket(self):
        from signal_engine.engine.models import Direction

        p = self.pos
        res = await self.executor.place_sl_order(
            symbol=p.symbol, exchange=p.exchange, direction=Direction.LONG, quantity=p.quantity,
            sl_price=p.sl, product=p.product, strategy_tag=p.strategy,
        )
        assert res.message == self.executor.HOLD_MESSAGE
        return len(self.sends)

    async def poll(self):
        entry = self.executor._PENDING_DUPLICATE_STOPS.get(self.key)
        if entry is not None:
            entry.last_try = 0.0  # resolver due on this poll
        self.pos.last_sl_retry_at = None  # retry due on this poll
        await self.tracker.check_positions()

    def land(self, status="trigger pending"):
        self.rows.append(
            {
                "orderid": self.landed_id, "symbol": self.pos.symbol, "action": "SELL",
                "quantity": self.pos.quantity, "pricetype": "SL-M",
                "trigger_price": self.executor.round_to_tick(self.pos.sl, "up"),
                "order_status": status, "strategy": self.pos.strategy, "product": self.pos.product,
            }
        )

    def age_past_bound(self):
        self.executor._INFLIGHT_SEEN[self.key] -= self.executor._INFLIGHT_HOLD_S + 1
        self.executor._LAST_UNKNOWN_SEND[self.key] -= self.executor._INFLIGHT_HOLD_S + 1

    def reset(self):
        ex = self.executor
        for reg in (
            ex._UNCONFIRMED_SL, ex._PENDING_DUPLICATE_STOPS, ex._LAST_UNKNOWN_SEND,
            ex._EPISODE_START, ex._INFLIGHT_SEEN, ex._SCAN_BEFORE_CLEAR,
        ):
            reg.clear()


class TestInflightReplayWithDueResolver:
    """BUG-042 review: the resolver runs before the tracker's retry. When the original lands, the
    resolver must not settle the key, or the retry skips the book scan and sends a twin."""

    @pytest.mark.parametrize(
        "landed,twin,when",
        [
            ("26120148584204", "26120148588471", "PFC 2026-12-01 13:29:44"),
            ("26120149014509", "26120149015279", "BSE 2026-12-01 13:36:54"),
        ],
        ids=["PFC", "BSE"],
    )
    @pytest.mark.asyncio
    async def test_original_lands_resolver_runs_then_retry_adopts_without_a_twin(
        self, landed, twin, when
    ):
        from contextlib import ExitStack

        r = _Replay(landed, twin)
        try:
            with ExitStack() as stack:
                for cm in r.contexts():
                    stack.enter_context(cm)
                sent = await r.first_bracket()
                for _ in range(3):
                    await r.poll()  # original still being placed
                assert len(r.sends) == sent
                r.land()
                r.script = [None] * len(r.sends) + [
                    TradeResult(order_id=twin, status=OrderStatus.SUCCESS, message="ok")
                ]
                await r.poll()  # resolver (due) first, then the retry
            assert r.pos.sl_order_id == landed, when
            assert len(r.sends) == sent  # the twin was never placed
            assert r.key not in r.executor._UNCONFIRMED_SL
        finally:
            r.reset()

    @pytest.mark.asyncio
    async def test_original_never_lands_flag_clears_after_300s_and_a_replace_is_sent(self):
        from contextlib import ExitStack

        r = _Replay("26120148584204", "26120148588471")
        try:
            with ExitStack() as stack:
                for cm in r.contexts():
                    stack.enter_context(cm)
                sent = await r.first_bracket()
                for _ in range(3):
                    await r.poll()
                assert len(r.sends) == sent and r.key in r.executor._UNCONFIRMED_SL
                r.age_past_bound()
                r.script = [None] * len(r.sends) + [
                    TradeResult(order_id="REPLACED", status=OrderStatus.SUCCESS, message="ok")
                ]
                await r.poll()
            assert len(r.sends) == sent + 1
            assert r.pos.sl_order_id == "REPLACED"
            assert r.key not in r.executor._UNCONFIRMED_SL
        finally:
            r.reset()

    @pytest.mark.asyncio
    async def test_original_lands_as_a_rejected_row_the_hold_runs_to_the_bound(self):
        """Accepted trade-off: a rejected row is not a live stop, so the hold cannot tell it from
        an order still in flight. Nothing is sent for up to 300 s from the first refusal; then the
        flag clears and a re-place goes out."""
        from contextlib import ExitStack

        r = _Replay("26120148584204", "26120148588471")
        try:
            with ExitStack() as stack:
                for cm in r.contexts():
                    stack.enter_context(cm)
                sent = await r.first_bracket()
                r.land(status="rejected")
                for _ in range(4):
                    await r.poll()
                assert len(r.sends) == sent  # still holding
                assert r.key in r.executor._UNCONFIRMED_SL
                r.age_past_bound()
                r.script = [None] * len(r.sends) + [
                    TradeResult(order_id="REPLACED", status=OrderStatus.SUCCESS, message="ok")
                ]
                await r.poll()
            assert len(r.sends) == sent + 1 and r.pos.sl_order_id == "REPLACED"
        finally:
            r.reset()


class TestStaleKeptIdThroughCheckPositions:
    """BUG-042 review: the stale-kept-id case through the real tracker.check_positions(), with the
    duplicate-stop resolver due on every poll. An earlier episode of the key left a pending entry
    that names kept stop 'OLD'. A new in-flight episode must forget it (reset_keep), or the
    resolver finds 'OLD' listed on the book (cancelled), settles the key and drops the flag, and
    the tracker's retry sends a second stop beside the landed original."""

    @pytest.mark.asyncio
    async def test_old_kept_id_does_not_let_the_retry_send_a_twin(self):
        from contextlib import ExitStack

        landed, twin = "26120148584204", "26120148588471"
        r = _Replay(landed, twin)
        try:
            with ExitStack() as stack:
                for cm in r.contexts():
                    stack.enter_context(cm)
                r.executor._PENDING_DUPLICATE_STOPS.add(r.key, "OLD")  # earlier episode
                # The old kept stop was cancelled by that episode's exit and is still listed.
                r.rows.append(
                    {
                        "orderid": "OLD", "symbol": r.pos.symbol, "action": "SELL",
                        "quantity": r.pos.quantity, "pricetype": "SL-M",
                        "trigger_price": r.executor.round_to_tick(r.pos.sl, "up"),
                        "order_status": "cancelled", "strategy": r.pos.strategy,
                        "product": r.pos.product,
                    }
                )
                sent = await r.first_bracket()  # new in-flight episode: timeout, then refusal
                assert r.executor._PENDING_DUPLICATE_STOPS.get(r.key).keep_id == ""
                for _ in range(3):
                    await r.poll()  # original still being placed: nothing sent
                assert len(r.sends) == sent
                r.land()  # the original lands and is the only live stop
                r.script = [None] * len(r.sends) + [
                    TradeResult(order_id=twin, status=OrderStatus.SUCCESS, message="ok")
                ]
                await r.poll()  # resolver (due) defers, then the retry adopts
            assert r.pos.sl_order_id == landed
            assert len(r.sends) == sent  # the twin (26120148588471) was never placed
            assert [row["orderid"] for row in r.rows] == ["OLD", landed]  # no twin on the book
            assert r.key not in r.executor._UNCONFIRMED_SL
        finally:
            r.reset()
