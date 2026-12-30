"""BUG-059: a runner stop re-placement whose outcome is unknown (KOTAKBANK [ORB-PY], 2026-12-04).

10:40:29.9 the TP1 partial exit cancelled the old stop (517.034 -> trigger 517.05) and
_place_runner_sl sent SELL 52 SL-M at 530.79 (trigger 530.8). The send timed out at 10:40:51 and
the retry was refused as still in flight. pos.sl stayed 517.034, so the tracker retried at
10:41:07 / 10:41:40 / 10:42:12 at the OLD level. The sandbox booked the runner stop
26120438506872 at 10:41:46.9; it was never adopted.

The fix is SANDBOX ONLY (executor.sandbox_stop_rules: startup phase "analyze", no mode flip).
Live behaviour is pinned by TestLiveUnchanged, whose expectations were taken from the unmodified
tip 207064ce and pass there unchanged.

Real PositionTracker, real executor, real main._place_runner_sl; only the broker edge is faked
(ShapeVenue: per-shape in-flight guard with the sandbox's 300 s bound).
"""

import dataclasses
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import executor, main, mode_guard
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.engine.test_stop_pending_duplicates import _FakeClock
from signal_engine.tests.engine.test_stop_reentry_episodes import (
    ShapeVenue,
    _clean,  # noqa: F401 - autouse registry wipe
    _stack,
    _wipe,
    trig,
)
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position

STRAT = "ORB-PY"
SYM = "KOTAKBANK"
QTY = 52
ENTRY_ID = "26120436900001"  # entry order id of the position (owner); value not in evidence
OLD_SL = 517.034  # trades.db close row sl
OLD_TRIGGER = 517.05
OLD_STOP_ID = "26120436945981"  # cancelled 10:40:30
NEW_SL = 530.79  # "Runner SL for KOTAKBANK: TP1 530.79"
NEW_TRIGGER = 530.8
LATE_ID = "26120438506872"  # booked 10:41:46.9
KEY = (STRAT, SYM, "SELL")


@pytest.fixture
def sandbox():
    mode_guard.reset()
    mode_guard.set_startup_phase("analyze")
    # getattr: the file also runs on the unmodified tip (no gate) to show which tests fail there.
    assert getattr(executor, "sandbox_stop_rules", lambda: True)()
    yield
    mode_guard.reset()
    getattr(executor, "_ADOPTED_LEVEL", {}).clear()


@pytest.fixture
def live():
    mode_guard.reset()
    mode_guard.set_startup_phase("live")
    # getattr: the same class runs on the unmodified tip, which has no gate.
    assert not getattr(executor, "sandbox_stop_rules", lambda: False)()
    yield
    mode_guard.reset()


def _positionbook(qty):
    return [{"symbol": SYM, "exchange": "NSE", "product": "MIS", "quantity": qty, "pnl": 0}]


class _Replay:
    def __init__(self, clock, venue):
        from signal_engine.engine.tracker import PositionTracker

        engine = _make_engine()
        engine._state(STRAT).open_positions = 1
        self.tracker = PositionTracker(engine)
        self.clock = clock
        self.venue = venue
        self.positionbook = _positionbook(QTY)

    def contexts(self):
        return (
            patch("signal_engine.engine.tracker.fetch_orderbook", self.venue.book),
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                AsyncMock(side_effect=lambda: list(self.positionbook)),
            ),
            patch.object(
                main, "settings", dataclasses.replace(main.settings, bracket_enabled=True)
            ),
        )

    async def poll(self):
        for k in executor._PENDING_DUPLICATE_STOPS.keys():
            executor._PENDING_DUPLICATE_STOPS.get(k).last_try = 0.0
        for p in self.tracker.tracked_positions():
            p.last_sl_retry_at = None
        self.tracker._last_stop_audit = None
        await self.tracker.check_positions()


def _runner_pos(sl=OLD_SL):
    # After the TP1 partial: 52 left, tracked stop id cleared by _finalize_partial_exit.
    return _make_position(
        symbol=SYM,
        strategy=STRAT,
        quantity=QTY,
        sl=sl,
        entry_price=527.75,
        tp=532.91,
        entry_order_id=ENTRY_ID,
        sl_order_id="",
        fill_price=527.75,
    )


def _old_stop_row(venue, status="cancelled", qty=QTY, trigger=OLD_TRIGGER):
    venue._row(OLD_STOP_ID, SYM, qty, trigger, "SELL")
    venue.rows[-1]["order_status"] = status


def _live_stop_qty(venue):
    return sum(
        int(r["quantity"])
        for r in venue.rows
        if r["symbol"] == SYM and r["order_status"] == "trigger pending"
    )


async def _timed_out_runner_replacement(v, clock, pos):
    """10:40:31 runner re-placement: send times out (stays in flight), retry refused -> HOLD."""
    v.timeout_next.add((STRAT, SYM, "SELL", QTY, NEW_TRIGGER))
    v.ids[SYM] = LATE_ID
    clock.at(10, 40, 31)
    await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")


def _unreadable_first_read(v):
    """The first order-book read fails (None), later reads are the venue's book."""
    reads = {"n": 0}
    real = v.book

    async def book():
        reads["n"] += 1
        return None if reads["n"] == 1 else await real()

    return book


def _enter(s, r, v, clock):
    s.enter_context(_stack(v, clock))
    for cm in r.contexts():
        s.enter_context(cm)


def _triggers(v):
    return [x[3] for x in v.sends]


# ------------------------------------------------------------------------------------------
# (1) the incident, sandbox
# ------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("sandbox")
class TestKotakbankSandbox:
    @pytest.mark.asyncio
    async def test_late_runner_stop_at_new_level_is_adopted_once(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v)  # cancelled 10:40:29.9
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            assert pos.sl == NEW_SL and pos.sl_order_id == ""
            for t in ((10, 41, 7), (10, 41, 40)):
                clock.at(*t)
                await r.poll()
            clock.at(10, 41, 46)
            assert v.land(SYM, QTY, NEW_TRIGGER) == LATE_ID
            for t in ((10, 42, 12), (10, 42, 44), (10, 43, 16)):
                clock.at(*t)
                await r.poll()
        assert pos.sl_order_id == LATE_ID
        assert executor.round_to_tick(pos.sl, "up") == NEW_TRIGGER
        assert _triggers(v) == [NEW_TRIGGER, NEW_TRIGGER]  # the timeout and the in-flight refusal
        assert v.live(SYM) == [LATE_ID]
        assert _live_stop_qty(v) == QTY
        assert v.cancel_calls == []

    # (2) clear refusal
    @pytest.mark.asyncio
    async def test_clear_rejection_keeps_old_level_and_retry_reprotects(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        rejected = TradeResult(order_id="", status=OrderStatus.REJECTED, message="RMS: rejected")
        real_send = v.send

        async def send(order):
            if order.trigger_price == NEW_TRIGGER:
                v.sends.append((clock.t, order.symbol, order.quantity, order.trigger_price))
                return rejected
            return await real_send(order)

        with ExitStack() as s:
            _enter(s, r, v, clock)
            s.enter_context(patch.object(executor, "send_order", send))
            pos = _runner_pos()
            r.tracker.register(pos)
            clock.at(10, 40, 31)
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")
            assert pos.sl == OLD_SL and pos.sl_order_id == ""
            clock.at(10, 41, 7)
            await r.poll()
        assert _triggers(v)[-1] == OLD_TRIGGER and pos.sl_order_id
        assert _live_stop_qty(v) == QTY

    # (3) timeout then a clear refusal in the same call
    @pytest.mark.asyncio
    async def test_timeout_then_rejection_in_same_call_is_ambiguous(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        real_send = v.send
        rejected = TradeResult(order_id="", status=OrderStatus.REJECTED, message="RMS: rejected")

        async def send(order):
            if order.trigger_price == NEW_TRIGGER and any(x[3] == NEW_TRIGGER for x in v.sends):
                v.sends.append((clock.t, order.symbol, order.quantity, order.trigger_price))
                return rejected  # a clear refusal, not an in-flight one
            return await real_send(order)

        with ExitStack() as s:
            _enter(s, r, v, clock)
            s.enter_context(patch.object(executor, "send_order", send))
            pos = _runner_pos()
            r.tracker.register(pos)
            v.timeout_next.add((STRAT, SYM, "SELL", QTY, NEW_TRIGGER))
            v.ids[SYM] = LATE_ID
            clock.at(10, 40, 31)
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")
            assert pos.sl == NEW_SL, "an earlier attempt's outcome is unknown: track the new level"
            assert pos.sl_order_id == ""
            clock.at(10, 40, 45)
            await r.poll()
            clock.at(10, 41, 46)
            v.land(SYM, QTY, NEW_TRIGGER)
            clock.at(10, 42, 12)
            await r.poll()
        assert OLD_TRIGGER not in _triggers(v)
        assert pos.sl_order_id == LATE_ID and v.live(SYM) == [LATE_ID]

    # (4) late acceptance after the 300 s hold
    @pytest.mark.asyncio
    async def test_late_acceptance_after_hold_is_adopted_not_duplicated(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            clock.at(10, 41, 7)
            await r.poll()
            clock.at(10, 45, 40)  # the in-flight hold (from 10:40:31) is over
            v.land(SYM, QTY, NEW_TRIGGER)
            clock.at(10, 45, 50)
            await r.poll()
            clock.at(10, 46, 22)
            await r.poll()
        assert len(v.sends) == 2 and pos.sl_order_id == LATE_ID
        assert v.live(SYM) == [LATE_ID] and _live_stop_qty(v) == QTY


# ------------------------------------------------------------------------------------------
# (5) the old stop is still live (its cancel did not take)
# ------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("sandbox")
class TestOldStopStillLive:
    @pytest.mark.asyncio
    async def test_runner_move_keeps_a_working_stop_of_the_right_quantity(self):
        """Owner rule: a working stop of the position's quantity is adopted at its own (looser)
        level; nothing is sent and nothing is cancelled to get the tighter level."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v, status="trigger pending")
            pos = _runner_pos()
            r.tracker.register(pos)
            clock.at(10, 40, 31)
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")
            await r.poll()
        assert v.sends == [] and v.cancel_calls == []
        assert pos.sl_order_id == OLD_STOP_ID and pos.sl == OLD_TRIGGER
        assert v.live(SYM) == [OLD_STOP_ID]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lands_before_first_retry", [False, True])
    async def test_old_52_and_late_new_52_keep_old_remove_copy(self, lands_before_first_retry):
        """52 + 52 on a 52 position: the working old stop is kept, the late copy is removed by the
        verified sweep. The tracked stop is never cancelled."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            # The guard's read at the runner move fails, so the send goes out as before.
            s.enter_context(
                patch("signal_engine.engine.api_client.fetch_orderbook", _unreadable_first_read(v))
            )
            _old_stop_row(v, status="trigger pending")
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            assert pos.sl == NEW_SL and pos.sl_order_id == ""
            if lands_before_first_retry:
                clock.at(10, 40, 50)
                v.land(SYM, QTY, NEW_TRIGGER)
            clock.at(10, 41, 7)
            await r.poll()
            if not lands_before_first_retry:
                assert pos.sl_order_id == OLD_STOP_ID and v.cancel_calls == []
                clock.at(10, 41, 46)
                v.land(SYM, QTY, NEW_TRIGGER)
            for t in ((10, 42, 12), (10, 42, 44)):
                clock.at(*t)
                await r.poll()
        assert pos.sl_order_id == OLD_STOP_ID and pos.sl == OLD_TRIGGER
        assert v.live(SYM) == [OLD_STOP_ID] and _live_stop_qty(v) == QTY
        assert v.cancel_calls == [LATE_ID]
        assert len(v.sends) == 2

    @pytest.mark.asyncio
    async def test_oversized_old_104_gives_way_to_the_new_52(self):
        """104 on a 52 position over-sells: not a valid protective stop. The correct-quantity new
        stop is kept and the 104 is cancelled by the verified sweep."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            s.enter_context(
                patch("signal_engine.engine.api_client.fetch_orderbook", _unreadable_first_read(v))
            )
            _old_stop_row(v, status="trigger pending", qty=104)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            clock.at(10, 41, 7)
            await r.poll()
            assert len(v.sends) == 2 and v.cancel_calls == []  # held: nothing sent beside the 104
            clock.at(10, 41, 46)
            v.land(SYM, QTY, NEW_TRIGGER)
            for t in ((10, 42, 12), (10, 42, 44)):
                clock.at(*t)
                await r.poll()
        assert pos.sl_order_id == LATE_ID and pos.sl == NEW_SL
        assert v.live(SYM) == [LATE_ID] and _live_stop_qty(v) == QTY
        assert v.cancel_calls == [OLD_STOP_ID]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("readable_first", [False, True])
    async def test_resolver_between_adoption_and_landing_keeps_the_hold(self, readable_first):
        """Dense polls: the resolver runs after the guard adopted the old 52 stop and before the
        late copy lands. It must not settle then. Settling forgets the key, and the copy would
        land beside the old stop as 104 on 52 with nothing left to remove it."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            if not readable_first:
                s.enter_context(
                    patch("signal_engine.engine.api_client.fetch_orderbook", _unreadable_first_read(v))
                )
            _old_stop_row(v, status="trigger pending")
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            for t in ((10, 41, 7), (10, 41, 20), (10, 41, 35)):
                clock.at(*t)
                await r.poll()
            clock.at(10, 41, 46)
            if (STRAT, SYM, "SELL", QTY, float(NEW_TRIGGER)) in v.inflight:
                v.land(SYM, QTY, NEW_TRIGGER)
            for t in ((10, 42, 0), (10, 42, 12), (10, 42, 44), (10, 46, 40), (10, 47, 10)):
                clock.at(*t)
                await r.poll()
                assert _live_stop_qty(v) >= QTY
        assert v.live(SYM) == [OLD_STOP_ID] and _live_stop_qty(v) == QTY
        assert OLD_STOP_ID not in v.cancel_calls


# ------------------------------------------------------------------------------------------
# (6) duplicate resolver
# ------------------------------------------------------------------------------------------


def _seed_open_episode(clock, owner=ENTRY_ID):
    executor._UNCONFIRMED_SL.add(KEY)
    executor._EPISODE_SHAPES[KEY] = executor._EpisodeShape("NSE", "MIS", [(QTY, NEW_TRIGGER)])
    executor._INFLIGHT_SEEN[KEY] = clock.t
    executor._LAST_UNKNOWN_SEND[KEY] = clock.t
    executor._PENDING_DUPLICATE_STOPS.add(KEY, "")


class TestResolver:
    async def _run(self, first, second, *, at_offset=10.0, sandbox_on=True):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        mode_guard.reset()
        mode_guard.set_startup_phase("analyze" if sandbox_on else "live")
        try:
            with _stack(v, clock):
                clock.at(10, 41, 0)
                _seed_open_episode(clock)
                for oid, qty, t in (first, second):
                    v._row(oid, SYM, qty, t, "SELL")
                clock.t += at_offset
                await executor.resolve_pending_duplicate_stops(force=True)
                v.still_pending = KEY in executor._PENDING_DUPLICATE_STOPS.keys()
                v.still_unconfirmed = KEY in executor._UNCONFIRMED_SL
        finally:
            mode_guard.reset()
        return v

    @pytest.mark.asyncio
    async def test_mixed_set_deferred_within_hold(self):
        v = await self._run((OLD_STOP_ID, QTY, OLD_TRIGGER), (LATE_ID, QTY, NEW_TRIGGER))
        assert v.cancel_calls == []
        assert v.still_pending and v.still_unconfirmed

    @pytest.mark.asyncio
    async def test_mixed_set_live_mode_is_resolved_as_before(self):
        v = await self._run(
            (OLD_STOP_ID, QTY, OLD_TRIGGER), (LATE_ID, QTY, NEW_TRIGGER), sandbox_on=False
        )
        assert v.cancel_calls == [LATE_ID]  # live: the first stop in the book is kept (tip rule)

    @pytest.mark.asyncio
    async def test_after_hold_never_cancels_a_valid_stop_for_a_tighter_one(self):
        # The copy is first in the book: the tip rule (live[0]) would keep it and cancel the old.
        v = await self._run(
            (LATE_ID, QTY, NEW_TRIGGER), (OLD_STOP_ID, QTY, OLD_TRIGGER), at_offset=400.0
        )
        assert v.cancel_calls == [LATE_ID] and v.live(SYM) == [OLD_STOP_ID]

    @pytest.mark.asyncio
    async def test_after_hold_oversized_recorded_stop_gives_way(self):
        executor._EPISODE_STOP[KEY] = (ENTRY_ID, OLD_STOP_ID)  # the 104 entry bracket stop
        v = await self._run(
            (OLD_STOP_ID, 104, OLD_TRIGGER), (LATE_ID, QTY, NEW_TRIGGER), at_offset=400.0
        )
        assert v.cancel_calls == [OLD_STOP_ID] and v.live(SYM) == [LATE_ID]

    @pytest.mark.asyncio
    async def test_exact_twins_unchanged(self):
        v = await self._run(("A", QTY, NEW_TRIGGER), ("B", QTY, NEW_TRIGGER))
        assert len(v.cancel_calls) == 1 and len(v.live(SYM)) == 1


# ------------------------------------------------------------------------------------------
# (7) crossed new level in the sandbox, (8) never lands, (9) restart
# ------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("sandbox")
class TestCrossedNeverLandsRestart:
    @pytest.mark.asyncio
    async def test_crossed_new_level_fills_at_once_and_nothing_else_is_sent(self):
        """The sandbox fills a crossed SL-M at once. The runner move succeeds with the stop's id,
        so the close is booked from that stop's own fill; no further stop, no MARKET order."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        real_send = v.send

        async def send(order):
            res = await real_send(order)
            v.rows[-1]["order_status"] = "complete"  # trigger already met: filled at LTP
            v.rows[-1]["average_price"] = 529.4
            return res

        with ExitStack() as s:
            _enter(s, r, v, clock)
            s.enter_context(patch.object(executor, "send_order", send))
            pos = _runner_pos()
            r.tracker.register(pos)
            v.ids[SYM] = LATE_ID
            clock.at(10, 40, 31)
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")
            assert pos.sl_order_id == LATE_ID and pos.sl == NEW_SL
            r.positionbook = _positionbook(0)
            with patch.object(r.tracker, "_check_one_position", AsyncMock(return_value=False)):
                await r.poll()
        assert _triggers(v) == [NEW_TRIGGER]
        assert all(x[3] > 0 for x in v.sends)  # every send is a stop, never MARKET

    @pytest.mark.asyncio
    async def test_late_copy_already_filled_is_adopted_as_the_closing_order(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            clock.at(10, 41, 46)
            v.land(SYM, QTY, NEW_TRIGGER)
            v.rows[-1]["order_status"] = "complete"  # crossed on landing: filled at once
            clock.at(10, 42, 12)
            await r.poll()
        assert pos.sl_order_id == LATE_ID
        assert _triggers(v) == [NEW_TRIGGER, NEW_TRIGGER] and v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_new_stop_never_lands_retried_at_the_new_level_only(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            clock.at(10, 41, 7)
            await r.poll()
            v.never_lands(SYM, QTY, NEW_TRIGGER)
            clock.at(10, 44, 0)
            await r.poll()
            assert len(v.sends) == 2  # still inside the hold: nothing sent
            clock.at(10, 46, 10)
            await r.poll()
            clock.at(10, 46, 42)
            await r.poll()
        assert _triggers(v) == [NEW_TRIGGER] * 3
        assert pos.sl_order_id and _live_stop_qty(v) == QTY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("landed_before_retry", [True, False])
    async def test_restart_mid_episode_documented_limit(self, landed_before_retry):
        """A restart forgets the episode and the tracked level. The position comes back at its
        recorded level (here the old one). If the late copy has landed, the guard adopts it;
        if it lands after the first retry, a stop at the restored level is already working and
        the copy sits beside it: 104 on 52, which no resolver knows to remove (limitation)."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            _wipe()  # restart: every in-memory registry is gone
            r.tracker._positions.clear()  # the tracker is rebuilt by startup recovery
            restored = _runner_pos(sl=OLD_SL)
            r.tracker.register(restored)
            if landed_before_retry:
                clock.at(10, 41, 0)
                v.land(SYM, QTY, NEW_TRIGGER)
            clock.at(10, 41, 7)
            await r.poll()
            if not landed_before_retry:
                clock.at(10, 41, 46)
                v.land(SYM, QTY, NEW_TRIGGER)
                clock.at(10, 42, 12)
                await r.poll()
        if landed_before_retry:
            assert restored.sl_order_id == LATE_ID and restored.sl == NEW_TRIGGER
            assert _live_stop_qty(v) == QTY
        else:
            assert _triggers(v)[-1] == OLD_TRIGGER
            assert _live_stop_qty(v) == 2 * QTY  # documented: restart loses the episode


# ------------------------------------------------------------------------------------------
# (10) live mode: identical to the unmodified tip
# ------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("live")
class TestLiveUnchanged:
    """Expectations recorded on 207064ce (no BUG-059 code). This class passes there unchanged,
    so it is a differential test: live behaviour is what it was."""

    @pytest.mark.asyncio
    async def test_kotakbank_sequence_live_matches_tip(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v)
            pos = _runner_pos()
            r.tracker.register(pos)
            await _timed_out_runner_replacement(v, clock, pos)
            assert pos.sl == OLD_SL and pos.sl_order_id == ""
            for t in ((10, 41, 7), (10, 41, 40)):
                clock.at(*t)
                await r.poll()
            clock.at(10, 41, 46)
            v.land(SYM, QTY, NEW_TRIGGER)
            for t in ((10, 42, 12), (10, 42, 44), (10, 46, 10), (10, 46, 42), (10, 47, 14)):
                clock.at(*t)
                await r.poll()
        assert pos.sl == OLD_SL
        trace = (_triggers(v), v.cancel_calls, v.live(SYM), pos.sl_order_id)
        assert trace == TIP_LIVE_TRACE, trace

    @pytest.mark.asyncio
    async def test_old_stop_live_runner_move_sends_as_before(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            _old_stop_row(v, status="trigger pending")
            pos = _runner_pos()
            r.tracker.register(pos)
            v.ids[SYM] = LATE_ID
            clock.at(10, 40, 31)
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")
        assert _triggers(v) == [NEW_TRIGGER]  # no guard in live: sent beside the old stop
        assert pos.sl == NEW_SL and pos.sl_order_id == LATE_ID

    @pytest.mark.asyncio
    async def test_reconcile_flag_reads_no_book_in_live(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        reads = AsyncMock(side_effect=v.book)
        with _stack(v, clock), patch("signal_engine.engine.api_client.fetch_orderbook", reads):
            res = await executor.place_sl_order(
                symbol=SYM,
                exchange="NSE",
                direction=Direction.LONG,
                quantity=QTY,
                sl_price=NEW_SL,
                product="MIS",
                strategy_tag=STRAT,
                reconcile=True,
            )
        assert res.status == OrderStatus.SUCCESS and reads.await_count == 0


#: Recorded from a run of this test on 207064ce (sends' triggers, cancels, live stops, tracked id).
#: Live keeps the defect: after the hold a stop at the OLD level is sent beside the late new one.
TIP_LIVE_TRACE = ([NEW_TRIGGER, NEW_TRIGGER, OLD_TRIGGER], [], [LATE_ID, f"{SYM}-2"], f"{SYM}-2")


# ------------------------------------------------------------------------------------------
# (11) quantity guard on every opted-in path, unreadable book, entry bracket unchanged
# ------------------------------------------------------------------------------------------


OTHER_ID = "OTHER-STOP"
OTHER_TRIGGER = 520.0


@pytest.mark.usefixtures("sandbox")
class TestQuantityGuard:
    def _setup(self, qty=QTY):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        r = _Replay(clock, v)
        v._row(OTHER_ID, SYM, qty, OTHER_TRIGGER, "SELL")  # an untracked stop already working
        return clock, v, r

    async def _path(self, name, r, pos):
        t = r.tracker
        if name == "tracker_retry":
            await r.poll()
        elif name == "adopt_late":
            return await t._adopt_late_stop(f"{SYM}:{STRAT}", pos)
        elif name == "restore_after_failed_exit":
            return await t._restore_stop_after_failed_exit(pos)
        elif name == "time_exit_restore":
            return await t._restore_stop(pos, SYM, QTY)
        elif name == "runner_move":
            await main._place_runner_sl(pos, QTY, "TP1", NEW_SL, "TP1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "tracker_retry",
            "adopt_late",
            "restore_after_failed_exit",
            "time_exit_restore",
            "runner_move",
        ],
    )
    async def test_working_stop_of_the_position_is_adopted_not_doubled(self, path):
        clock, v, r = self._setup()
        with ExitStack() as s:
            _enter(s, r, v, clock)
            pos = _runner_pos(sl=NEW_SL)
            r.tracker.register(pos)
            clock.at(10, 41, 0)
            await self._path(path, r, pos)
        assert v.sends == [] and v.cancel_calls == []
        assert pos.sl_order_id == OTHER_ID and pos.sl == OTHER_TRIGGER
        assert _live_stop_qty(v) == QTY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["tracker_retry", "restore_after_failed_exit", "runner_move"])
    async def test_oversized_working_stop_holds_the_send_and_cancels_nothing(self, path):
        clock, v, r = self._setup(qty=104)
        with ExitStack() as s:
            _enter(s, r, v, clock)
            pos = _runner_pos(sl=NEW_SL)
            r.tracker.register(pos)
            clock.at(10, 41, 0)
            await self._path(path, r, pos)
        assert v.sends == [] and v.cancel_calls == [] and pos.sl_order_id == ""

    @pytest.mark.asyncio
    async def test_earlier_positions_stop_is_never_adopted(self):
        """A stop a retired episode (an earlier entry, BUG-042) may still land is not adopted for
        this position: the send is held and the stray resolver owns that stop."""
        from datetime import datetime

        clock, v, r = self._setup()
        with ExitStack() as s:
            _enter(s, r, v, clock)
            clock.at(10, 41, 0)
            executor._STRAY_WATCH[KEY] = [
                executor.RetiredEpisode(
                    owner="EARLIER-ENTRY",
                    start=datetime(2026, 12, 4, 10, 0),
                    quantity=QTY,
                    trigger=OTHER_TRIGGER,
                    inflight_since=clock.t,
                    retired_at=clock.t,
                    shapes=((QTY, OTHER_TRIGGER),),
                )
            ]
            pos = _runner_pos(sl=NEW_SL)
            r.tracker.register(pos)
            res = await executor.place_sl_order(
                symbol=SYM,
                exchange="NSE",
                direction=Direction.LONG,
                quantity=QTY,
                sl_price=NEW_SL,
                product="MIS",
                strategy_tag=STRAT,
                owner=ENTRY_ID,
                reconcile=True,
            )
        assert res.message == executor.HOLD_MESSAGE and v.sends == [] and v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_unreadable_book_confirmed_key_sends(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        with (
            _stack(v, clock),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)),
        ):
            res = await executor.place_sl_order(
                symbol=SYM,
                exchange="NSE",
                direction=Direction.LONG,
                quantity=QTY,
                sl_price=NEW_SL,
                product="MIS",
                strategy_tag=STRAT,
                reconcile=True,
            )
        assert res.status == OrderStatus.SUCCESS and len(v.sends) == 1

    @pytest.mark.asyncio
    async def test_unreadable_book_unconfirmed_key_does_not_send(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        executor._UNCONFIRMED_SL.add(KEY)
        with (
            _stack(v, clock),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=None)),
        ):
            res = await executor.place_sl_order(
                symbol=SYM,
                exchange="NSE",
                direction=Direction.LONG,
                quantity=QTY,
                sl_price=NEW_SL,
                product="MIS",
                strategy_tag=STRAT,
                reconcile=True,
            )
        assert res.status == OrderStatus.TIMEOUT and v.sends == []

    @pytest.mark.asyncio
    async def test_entry_bracket_path_unchanged(self):
        """Without reconcile (the entry bracket) no book is read and the stop is sent."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=STRAT)
        v._row(OTHER_ID, SYM, QTY, OTHER_TRIGGER, "SELL")
        reads = AsyncMock(side_effect=v.book)
        with _stack(v, clock), patch("signal_engine.engine.api_client.fetch_orderbook", reads):
            res = await executor.place_sl_order(
                symbol=SYM,
                exchange="NSE",
                direction=Direction.LONG,
                quantity=QTY,
                sl_price=NEW_SL,
                product="MIS",
                strategy_tag=STRAT,
                owner=ENTRY_ID,
            )
        assert res.status == OrderStatus.SUCCESS and reads.await_count == 0 and len(v.sends) == 1


# ------------------------------------------------------------------------------------------
# (13) R limitation: the EXIT row's sl is the stop at close
# ------------------------------------------------------------------------------------------


def test_close_row_sl_is_the_stop_at_close_after_a_moved_runner():
    from signal_engine.engine.tracker import PositionTracker, _compute_r

    pos = _runner_pos(sl=NEW_SL)  # the runner stop was moved from 517.034 to 530.79
    with patch("signal_engine.engine.tracker.db.save_tracker_exit") as save:
        PositionTracker._save_close_row(
            pos, exit_price=530.8, total_pnl=158.6, exit_types=["SL"], order_id=LATE_ID
        )
    assert save.call_args.kwargs["sl"] == NEW_SL  # not the planned 517.034
    # The engine's logged R uses the same stop: the stop at close, not the planned one.
    assert _compute_r(158.6, QTY, 527.75, pos.sl) == pytest.approx(
        158.6 / (QTY * abs(527.75 - NEW_SL))
    )
