"""BUG-042 re-entry: a protective stop's in-flight hold belongs to the position, not the key.

PFC 2026-12-01 13:27:20 and BSE 13:36: a stop timed out, the sandbox refused the re-sends as
"duplicate order in flight" and the engine held the key for up to 300 s (R1/R2). The hold was
keyed on (strategy, symbol, action), so a re-entry on the same key waited behind the old
position's stop (Opus probe: nothing sent at 13:28:30, 13:30:00 or 13:32:10; the new stop only at
13:32:21), and an old stop landing on the closed position stayed live.

Policy A (owner-approved): the episode owner is the entry order id of the position the stop
protects. A new owner retires a sandbox in-flight episode into a bounded stray watch and sends its
own stop at once; a late old stop is cancelled by resolve_stray_stops (verified, CRITICAL and no
order if it filled); a stop of exactly the old shape is adopted explicitly with an audit record
and a data-quality flag. An empty owner and plain timeouts (live brokers) behave as before.

The venue is closer to the sandbox core than test_stop_pending_duplicates._Venue: its in-flight
guard keys on strategy/symbol/side/quantity/trigger (sandbox/order_manager._inflight_key), so a
different-shape stop is accepted at once and only an identical shape is refused while the first
copy is being placed (bound 300 s).
"""

import asyncio
import dataclasses
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.common.config import settings as _real_settings
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.engine.test_stop_pending_duplicates import (
    INFLIGHT,
    STRAT,
    TIMEOUT,
    _FakeClock,
    _ok,
)
from signal_engine.tests.tracker_fixtures import ORB, _make_engine, _make_position
from signal_engine.common.timeutils import IST

CORE_INFLIGHT_MAX_AGE_S = 300.0
# _stack patches asyncio.sleep; a test that must let another task run keeps the real one.
_REAL_SLEEP = asyncio.sleep
# Real ids from the 2026-12-01 sandbox book (PFC 13:29:44 late original, BSE 13:36:54).
PFC_OLD = "26120148584204"
BSE_OLD = "26120149014509"


def _cfg(**kw):
    base = {
        "bracket_max_sl_retries": 5,
        "bracket_retry_delay": 0.0,
        "sl_timeout_verify_attempts": 3,
        "sl_timeout_settle_seconds": 0.0,
    }
    base.update(kw)
    return dataclasses.replace(_real_settings, **base)


class ShapeVenue:
    """Sandbox-like venue: per-shape in-flight guard, late landing, cancel, fills."""

    def __init__(self, clock, strategy=STRAT):
        self.clock = clock
        self.strategy = strategy
        self.sends = []  # (t, symbol, qty, trigger)
        self.rows = []
        self.inflight = {}  # shape -> (started, order id it will book under)
        self.timeout_next = set()  # shapes whose next accepted send times out (stays in flight)
        self.always_timeout = False  # live-broker style: every send times out, no in-flight guard
        self.ids = {}  # symbol -> id the next in-flight copy books under
        self.cancel_calls = []
        self.cancel_fail = set()
        self.cancel_fills = set()
        self._n = 0

    def shape(self, o):
        return (
            o.strategy_tag.upper(),
            o.symbol.upper(),
            o.action.value,
            int(o.quantity),
            float(o.trigger_price),
        )

    async def send(self, order):
        self.sends.append((self.clock.t, order.symbol, order.quantity, order.trigger_price))
        if self.always_timeout:
            return TIMEOUT
        sh = self.shape(order)
        held = self.inflight.get(sh)
        if held is not None and self.clock.t - held[0] < CORE_INFLIGHT_MAX_AGE_S:
            return INFLIGHT
        self._n += 1
        oid = self.ids.pop(order.symbol, f"{order.symbol}-{self._n}")
        if sh in self.timeout_next:
            self.timeout_next.discard(sh)
            self.inflight[sh] = (self.clock.t, oid)
            return TIMEOUT
        self._row(oid, order.symbol, order.quantity, order.trigger_price, order.action.value)
        return _ok(oid)

    def land(self, symbol, qty, trigger, action="SELL"):
        """The in-flight copy of this shape returns and books its order."""
        _started, oid = self.inflight.pop((self.strategy, symbol, action, int(qty), float(trigger)))
        self._row(oid, symbol, qty, trigger, action)
        return oid

    def never_lands(self, symbol, qty, trigger, action="SELL"):
        self.inflight.pop((self.strategy, symbol, action, int(qty), float(trigger)), None)

    def _row(self, oid, symbol, qty, trigger, action):
        self.rows.append(
            {
                "orderid": oid,
                "symbol": symbol,
                "action": action,
                "quantity": qty,
                "pricetype": "SL-M",
                "trigger_price": trigger,
                "order_status": "trigger pending",
                "strategy": self.strategy,
                "product": "MIS",
                "timestamp": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    async def book(self):
        return [dict(r) for r in self.rows]

    async def cancel(self, order_id, strategy=None):
        self.cancel_calls.append(order_id)
        for r in self.rows:
            if r["orderid"] == order_id and r["order_status"] == "trigger pending":
                if order_id in self.cancel_fills:
                    r["order_status"] = "complete"
                    return False
                if order_id in self.cancel_fail:
                    return False
                r["order_status"] = "cancelled"
                return True
        return False

    def live(self, symbol=None):
        return [
            r["orderid"]
            for r in self.rows
            if r["order_status"] == "trigger pending" and (symbol is None or r["symbol"] == symbol)
        ]


def _stack(venue, clock):
    stack = ExitStack()
    for cm in (
        patch.object(executor, "settings", _cfg()),
        patch.object(executor, "send_order", venue.send),
        patch.object(executor, "time", clock),
        patch.object(executor.asyncio, "sleep", AsyncMock()),
        patch("signal_engine.engine.api_client.fetch_orderbook", venue.book),
        patch("signal_engine.engine.api_client.cancel_order", venue.cancel),
    ):
        stack.enter_context(cm)
    return stack


async def place(symbol, qty, sl, owner="", strategy=STRAT):
    return await executor.place_sl_order(
        symbol=symbol,
        exchange="NSE",
        direction=Direction.LONG,
        quantity=qty,
        sl_price=sl,
        product="MIS",
        strategy_tag=strategy,
        owner=owner,
    )


def trig(sl):
    return executor.round_to_tick(sl, "up")


def key(symbol, strategy=STRAT):
    return (strategy, symbol, "SELL")


def _ps(owner, qty, sl, sl_order_id=""):
    return executor.PositionStop(
        owner=owner, quantity=qty, trigger=trig(sl), sl_order_id=sl_order_id
    )


def _wipe():
    executor._UNCONFIRMED_SL.clear()
    executor._PENDING_DUPLICATE_STOPS.clear()
    for d in (
        executor._LAST_UNKNOWN_SEND,
        executor._EPISODE_START,
        executor._INFLIGHT_SEEN,
        executor._EPISODE_OWNER,
        executor._EPISODE_SHAPES,
        executor._EPISODE_STOP,
        executor._STRAY_WATCH,
        executor._COLLISION,
        executor._STRAY_SEEN,
        executor._STRAY_FAILURES,
    ):
        d.clear()
    executor._SCAN_BEFORE_CLEAR.clear()
    executor._STRAY_ALERTED.clear()
    executor._ADOPTION_AUDIT.clear()


@pytest.fixture(autouse=True)
def _clean():
    _wipe()
    yield
    _wipe()


async def _old_episode(venue, clock, symbol="PFC", qty=100, sl=250.0, owner="E1", oid=None):
    """Entry E1's stop: the first send times out (stays in flight at the core), the retry is
    refused as in flight, so the key is held (13:27:20, as PFC on 2026-12-01)."""
    venue.timeout_next.add((venue.strategy, symbol, "SELL", qty, float(trig(sl))))
    if oid:
        venue.ids[symbol] = oid
    clock.at(13, 27, 20)
    res = await place(symbol, qty, sl, owner=owner, strategy=venue.strategy)
    assert res.message == executor.HOLD_MESSAGE
    return res


async def _exit_sweep(venue, symbol="PFC"):
    return await executor.cancel_live_protective_orders(
        symbol, venue.strategy, "SELL", fetch_book=venue.book, cancel=venue.cancel
    )


# ------------------------------------------------------------------------------------------
# Different shape: sent at once; a late old stop is cancelled, only it
# ------------------------------------------------------------------------------------------


class TestDifferentShapeReentry:
    @pytest.mark.asyncio
    async def test_opus_probe_reentry_is_protected_at_once_not_at_13_32_21(self):
        """Old behaviour: 0 sends at 13:28:30, 13:30:00, 13:32:10; the new stop only at 13:32:21."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            n = len(v.sends)
            clock.at(13, 28, 30)
            res = await place("PFC", 60, 245.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS
        assert len(v.sends) == n + 1
        assert v.live("PFC") == [res.order_id]
        assert key("PFC") not in executor._INFLIGHT_SEEN
        assert key("PFC") not in executor._UNCONFIRMED_SL
        watch = executor._STRAY_WATCH[key("PFC")]
        assert [(w.owner, w.quantity, w.trigger) for w in watch] == [("E1", 100, trig(250.0))]
        assert executor._EPISODE_STOP[key("PFC")] == ("E2", res.order_id)

    @pytest.mark.asyncio
    async def test_old_stop_lands_after_reentry_only_it_is_cancelled_and_no_twin_is_sent(
        self, logged
    ):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 30)
            new = await place("PFC", 60, 245.0, owner="E2")
            n = len(v.sends)
            clock.at(13, 29, 44)
            old = v.land("PFC", 100, trig(250.0))
            acts = await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E2", 60, 245.0, new.order_id)}, flat=set()
            )
            await executor.resolve_pending_duplicate_stops(force=True)
        assert old == PFC_OLD
        assert [(a.order_id, a.action) for a in acts] == [(PFC_OLD, "cancelled")]
        assert v.cancel_calls == [PFC_OLD]
        assert v.live("PFC") == [new.order_id]
        assert len(v.sends) == n  # no send while cleaning up
        assert logged.has(f"Stop {PFC_OLD} for PFC")

    @pytest.mark.asyncio
    async def test_new_position_not_yet_tracked_its_stop_is_never_the_target(self):
        """The bracket is placed before tracker.register: the executor's own record protects it."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 30)
            new = await place("PFC", 60, 245.0, owner="E2")
            clock.at(13, 30, 0)
            v.land("PFC", 100, trig(250.0))
            await executor.resolve_stray_stops(positions={}, flat=set())
        assert new.order_id not in v.cancel_calls
        assert v.live("PFC") == [new.order_id]

    @pytest.mark.asyncio
    async def test_same_shape_new_stop_after_the_core_marker_expired_is_never_the_target(self):
        """Same shape as the retired episode: only the executor's own record tells them apart."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 33, 0)  # past the core's 300 s marker: the same shape is accepted
            new = await place("PFC", 100, 250.0, owner="E2")
            assert new.status == OrderStatus.SUCCESS and new.order_id != PFC_OLD
            clock.at(13, 34, 0)
            sh = (STRAT, "PFC", "SELL", 100, float(trig(250.0)))
            v.inflight[sh] = (clock.t, PFC_OLD)  # the original E1 copy, still to land
            v.land("PFC", 100, trig(250.0))
            acts = await executor.resolve_stray_stops(positions={}, flat=set())  # not tracked yet
        assert [(a.order_id, a.action) for a in acts] == [(PFC_OLD, "cancelled")]
        assert new.order_id not in v.cancel_calls
        assert v.live("PFC") == [new.order_id]

    @pytest.mark.asyncio
    async def test_duplicate_resolver_keeps_the_new_stop_not_the_first_in_the_book(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            clock.at(13, 28, 30)
            new = await place("PFC", 60, 245.0, owner="E2")
            entry = executor._PENDING_DUPLICATE_STOPS.get(key("PFC"))
            assert entry is not None and entry.keep_id == new.order_id
            # Old lands and is listed FIRST; the duplicate resolver alone must keep the new stop.
            clock.at(13, 29, 0)
            old = v.land("PFC", 100, trig(250.0))
            v.rows.sort(key=lambda r: r["orderid"] != old)
            await executor.resolve_pending_duplicate_stops(force=True)
        assert v.live("PFC") == [new.order_id]
        assert executor.escalations() == []

    @pytest.mark.asyncio
    async def test_old_stop_never_lands_new_protected_watch_expires_without_a_cancel(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            v.never_lands("PFC", 100, trig(250.0))
            clock.at(13, 28, 30)
            res = await place("PFC", 60, 245.0, owner="E2")
            assert res.status == OrderStatus.SUCCESS
            clock.t += executor._STRAY_WATCH_TTL_S - 10
            await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E2", 60, 245.0, res.order_id)}, flat=set()
            )
            assert executor._STRAY_WATCH.get(key("PFC"))  # still watched inside the bound
            clock.t += 11
            acts = await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E2", 60, 245.0, res.order_id)}, flat=set()
            )
        assert acts == []
        assert not executor._STRAY_WATCH.get(key("PFC"))  # bounded memory
        assert v.live("PFC") == [res.order_id] and v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_watch_is_bounded_to_four_episodes_per_key(self):
        clock = _FakeClock()
        clock.at(13, 0, 0)
        with patch.object(executor, "time", clock):
            for i in range(6):
                k = key("PFC")
                executor._EPISODE_OWNER[k] = f"E{i}"
                executor._INFLIGHT_SEEN[k] = clock.t
                assert executor.retire_episode(k, f"E{i}", "position closed") is True
        assert [w.owner for w in executor._STRAY_WATCH[key("PFC")]] == ["E2", "E3", "E4", "E5"]


# ------------------------------------------------------------------------------------------
# Flat position: two-pass rule, verify, CRITICAL on a fill, escalation
# ------------------------------------------------------------------------------------------


class TestStrayOnFlatPosition:
    @pytest.mark.asyncio
    async def test_old_stop_lands_before_any_reentry_cancelled_within_two_polls(self, logged):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            assert executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            assert key("PFC") not in executor._UNCONFIRMED_SL  # no hold left for the next entry
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            first = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert [(a.order_id, a.action) for a in first] == [(PFC_OLD, "seen")]
            assert v.cancel_calls == []
            clock.t += 5
            second = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
        assert [(a.order_id, a.action) for a in second] == [(PFC_OLD, "cancelled")]
        assert v.live("PFC") == [] and v.cancel_calls == [PFC_OLD]
        assert logged.has("is live on a closed position")
        assert logged.has("was cancelled (confirmed by the order book)")

    @pytest.mark.asyncio
    async def test_flat_needs_two_consecutive_passes(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            v.land("PFC", 100, trig(250.0))
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            await executor.resolve_stray_stops(positions={}, flat=set())  # not proved flat
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert v.cancel_calls == []  # the run of passes was broken
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
        assert len(v.cancel_calls) == 1

    @pytest.mark.asyncio
    async def test_flat_key_stop_of_another_shape_is_never_cancelled_only_escalated(self):
        """Only a stop of a retired episode's shape is a target; any other is escalated."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            v.never_lands("PFC", 100, trig(250.0))
            v._row("OTHER-1", "PFC", 30, trig(240.0), "SELL")
            for _ in range(3):
                clock.t += 5
                acts = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
                assert [(a.order_id, a.action) for a in acts] == [("OTHER-1", "escalate_only")]
            assert executor.escalations() == [key("PFC")]
        assert v.cancel_calls == [] and v.live("PFC") == ["OTHER-1"]

    @pytest.mark.asyncio
    async def test_busy_key_without_a_current_stop_is_not_escalated(self):
        """A new position's same-shape stop is being held/carried over: left to place_sl_order."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            clock.at(13, 28, 30)
            held = await place("PFC", 100, 250.0, owner="E2")  # same shape, old copy in flight
            assert held.message == executor.HOLD_MESSAGE
            v.land("PFC", 100, trig(250.0))
            for _ in range(4):
                clock.t += 5
                assert await executor.resolve_stray_stops(positions={}, flat=set()) == []
            assert executor.escalations() == []
        assert v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_stray_filled_is_critical_no_order_and_never_retried(self, logged):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            v.cancel_fills.add(PFC_OLD)
            n = len(v.sends)
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            acts = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            later = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
        assert [(a.order_id, a.action) for a in acts] == [(PFC_OLD, "filled")]
        assert later == []
        assert len(v.sends) == n  # no automatic order
        assert v.cancel_calls == [PFC_OLD]  # the one cancel request; nothing after the fill
        assert logged.has("STRAY STOP FILLED", level="CRITICAL")

    @pytest.mark.asyncio
    async def test_cancel_failing_three_times_escalates_once(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            old = v.land("PFC", 100, trig(250.0))
            v.cancel_fail.add(old)
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})  # pass 1: seen
            for _ in range(2):
                clock.t += 20
                await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert executor.escalations() == []  # two failures
            clock.t += 20
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert key("PFC") in executor.escalations()
            assert executor.escalations() == []  # handed out once
            clock.t += 20
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
        assert executor.escalations() == []  # keeps retrying, no second alert
        assert v.live("PFC") == [old]
        assert v.cancel_calls == [old] * 4

    @pytest.mark.asyncio
    async def test_unknown_position_state_is_never_cancelled(self):
        """Watched, not tracked, not proved flat: escalate only."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            old = v.land("PFC", 100, trig(250.0))
            for _ in range(3):
                acts = await executor.resolve_stray_stops(positions={}, flat=set())
                assert [(a.order_id, a.action) for a in acts] == [(old, "escalate_only")]
            assert executor.escalations() == [key("PFC")]
        assert v.cancel_calls == [] and v.live("PFC") == [old]

    @pytest.mark.asyncio
    async def test_unreadable_book_cancels_nothing(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            v.land("PFC", 100, trig(250.0))
            for _ in range(3):
                acts = await executor.resolve_stray_stops(
                    positions={},
                    flat={key("PFC")},
                    fetch_book=AsyncMock(return_value=None),
                    cancel=v.cancel,
                )
                assert acts == []
        assert v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_a_key_whose_stop_lock_is_held_is_skipped(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            v.land("PFC", 100, trig(250.0))
            async with executor._stop_lock(key("PFC")):
                for _ in range(3):
                    assert await executor.resolve_stray_stops(positions={}, flat={key("PFC")}) == []
        assert v.cancel_calls == []

    @pytest.mark.asyncio
    async def test_nothing_watched_and_nothing_flat_reads_no_book(self):
        book = AsyncMock(return_value=[])
        acts = await executor.resolve_stray_stops(
            positions={key("PFC"): _ps("E2", 60, 245.0, "S1")},
            flat=set(),
            fetch_book=book,
            cancel=AsyncMock(),
        )
        assert acts == [] and book.await_count == 0


# ------------------------------------------------------------------------------------------
# Same shape: explicit audited carry-over (policy A)
# ------------------------------------------------------------------------------------------


class TestSameShapeCarryOver:
    @pytest.mark.asyncio
    async def test_old_landed_before_reentry_is_adopted_explicitly_with_audit_and_flag(
        self, logged
    ):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        flag = patch("signal_engine.engine.db.flag_data_quality", return_value=1)
        with _stack(v, clock), flag as flagged:
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            clock.at(13, 28, 40)
            v.land("PFC", 100, trig(250.0))
            n = len(v.sends)
            clock.at(13, 29, 0)
            res = await place("PFC", 100, 250.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS and res.order_id == PFC_OLD
        assert len(v.sends) == n and v.cancel_calls == []
        assert v.live("PFC") == [PFC_OLD]
        rec = executor.adoption_audit()[-1]
        assert (rec.order_id, rec.from_owner, rec.to_owner) == (PFC_OLD, "E1", "E2")
        assert (rec.quantity, rec.trigger) == (100, trig(250.0))
        assert logged.has(
            f"STOP CARRIED OVER | PFC [{STRAT}]: stop {PFC_OLD} placed for entry E1 now protects entry E2"
        )
        from signal_engine.engine import db

        flagged.assert_called_once()
        args = flagged.call_args.args
        assert args[0] == "E2" and args[1] == db.DATA_QUALITY_EXECUTION_ISSUE
        assert executor._EPISODE_STOP[key("PFC")] == ("E2", PFC_OLD)

    @pytest.mark.asyncio
    async def test_old_in_flight_new_send_refused_held_with_the_old_stamp_then_adopted(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with (
            _stack(v, clock),
            patch("signal_engine.engine.db.flag_data_quality", return_value=1) as flagged,
        ):
            await _old_episode(v, clock, oid=PFC_OLD)
            old_stamp = executor._INFLIGHT_SEEN[key("PFC")]
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            clock.at(13, 28, 30)
            n = len(v.sends)
            res = await place("PFC", 100, 250.0, owner="E2")
            assert res.message == executor.HOLD_MESSAGE  # the core refuses the identical copy
            assert len(v.sends) == n + 1 and v.live("PFC") == []
            assert executor._INFLIGHT_SEEN[key("PFC")] == old_stamp  # inherited, not restarted
            assert executor._EPISODE_OWNER[key("PFC")] == "E2"
            clock.at(13, 29, 0)
            held = await place("PFC", 100, 250.0, owner="E2")
            assert held.message == executor.HOLD_MESSAGE and len(v.sends) == n + 1
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            res = await place("PFC", 100, 250.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS and res.order_id == PFC_OLD
        assert len(v.sends) == n + 1 and v.cancel_calls == []
        assert executor.adoption_audit()[-1].from_owner == "E1"
        flagged.assert_called_once()

    @pytest.mark.asyncio
    async def test_old_never_lands_the_hold_ends_with_the_core_marker(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            old_stamp = executor._INFLIGHT_SEEN[key("PFC")]
            clock.at(13, 28, 30)
            assert (await place("PFC", 100, 250.0, owner="E2")).message == executor.HOLD_MESSAGE
            clock.t = old_stamp + executor._INFLIGHT_HOLD_S + 1  # the core's marker is gone too
            res = await place("PFC", 100, 250.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS
        assert v.live("PFC") == [res.order_id]

    @pytest.mark.asyncio
    async def test_flag_raising_does_not_break_the_stop_path(self, logged):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        boom = patch("signal_engine.engine.db.flag_data_quality", side_effect=RuntimeError("db locked"))
        with _stack(v, clock), boom:
            await _old_episode(v, clock, oid=PFC_OLD)
            v.land("PFC", 100, trig(250.0))
            res = await place("PFC", 100, 250.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS and res.order_id == PFC_OLD
        assert executor.adoption_audit()[-1].to_owner == "E2"
        assert logged.has("Could not flag entry E2", level="ERROR")

    @pytest.mark.asyncio
    async def test_db_write_failing_inside_the_flag_is_logged_and_the_stop_is_kept(self, logged):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        nodb = patch("signal_engine.engine.db._get_connection", side_effect=OSError("disk I/O error"))
        with _stack(v, clock), nodb:
            await _old_episode(v, clock, oid=PFC_OLD)
            v.land("PFC", 100, trig(250.0))
            res = await place("PFC", 100, 250.0, owner="E2")
        assert res.status == OrderStatus.SUCCESS and res.order_id == PFC_OLD
        assert logged.has("flag_data_quality failed for order_id='E2'", level="ERROR")

    @pytest.mark.asyncio
    async def test_adoption_refused_for_a_tracked_stop_or_a_stop_older_than_the_episode(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            clock.at(13, 29, 0)
            old = v.land("PFC", 100, trig(250.0))
            book = await v.book()
            assert executor.may_adopt_across_owner(key("PFC"), old, "E2", set(), book) is True
            assert executor.may_adopt_across_owner(key("PFC"), old, "E2", {old}, book) is False
            assert executor.may_adopt_across_owner(key("PFC"), old, "E1", set(), book) is False
            assert (
                executor.may_adopt_across_owner(key("PFC"), old, "E2", set(), book, quantity=60)
                is False
            )
            stale = [dict(r, timestamp="2026-11-30 13:00:00") for r in book]
            assert executor.may_adopt_across_owner(key("PFC"), old, "E2", set(), stale) is False
            undated = [{k: val for k, val in r.items() if k != "timestamp"} for r in book]
            assert executor.may_adopt_across_owner(key("PFC"), old, "E2", set(), undated) is False

    @pytest.mark.asyncio
    async def test_core_marker_expired_new_stop_sent_late_old_twin_cancelled(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 33, 0)  # past the core and engine bounds
            new = await place("PFC", 100, 250.0, owner="E2")
            assert new.status == OrderStatus.SUCCESS and new.order_id != PFC_OLD
            clock.at(13, 34, 0)
            sh = (STRAT, "PFC", "SELL", 100, float(trig(250.0)))
            v.inflight[sh] = (clock.t, PFC_OLD)  # the original E1 copy, still to land
            v.land("PFC", 100, trig(250.0))
            await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E2", 100, 250.0, new.order_id)}, flat=set()
            )
        assert v.live("PFC") == [new.order_id] and v.cancel_calls == [PFC_OLD]
        assert executor.adoption_audit() == []


# ------------------------------------------------------------------------------------------
# Unchanged paths: empty owner, plain timeout (live brokers), same owner
# ------------------------------------------------------------------------------------------


class TestUnchangedPaths:
    @pytest.mark.asyncio
    async def test_empty_owner_keeps_the_old_hold_exactly(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, owner="")
            n = len(v.sends)
            for t in ((13, 28, 30), (13, 30, 0), (13, 32, 10)):
                clock.at(*t)
                res = await place("PFC", 60, 245.0, owner="")
                assert res.message == executor.HOLD_MESSAGE and len(v.sends) == n
            assert executor.retire_episode(key("PFC"), "", "position closed") is False
            assert key("PFC") in executor._UNCONFIRMED_SL
        assert not executor._STRAY_WATCH.get(key("PFC"))

    @pytest.mark.asyncio
    async def test_episode_recorded_without_owner_then_new_owner_keeps_the_old_hold(self):
        """A restored position with an empty entry id started the episode: nothing is retired."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, owner="")
            n = len(v.sends)
            clock.at(13, 28, 30)
            res = await place("PFC", 60, 245.0, owner="E2")
        assert res.message == executor.HOLD_MESSAGE and len(v.sends) == n
        assert not executor._STRAY_WATCH.get(key("PFC"))

    @pytest.mark.asyncio
    async def test_plain_timeout_with_a_different_owner_is_not_retired(self):
        """Live brokers never refuse as in flight: their episodes are plain timeouts, unchanged."""

        async def run(owner2):
            _wipe()
            clock = _FakeClock()
            v = ShapeVenue(clock)
            v.always_timeout = True
            with _stack(v, clock):
                clock.at(13, 27, 20)
                first = await place("PFC", 100, 250.0, owner="E1" if owner2 else "")
                clock.at(13, 27, 30)
                second = await place("PFC", 60, 245.0, owner=owner2)
            state = (
                key("PFC") in executor._UNCONFIRMED_SL,
                key("PFC") in executor._INFLIGHT_SEEN,
                bool(executor._STRAY_WATCH),
                key("PFC") in executor._PENDING_DUPLICATE_STOPS,
            )
            return first.status, second.status, second.message, len(v.sends), state

        with_owner = await run("E2")
        without = await run("")
        assert with_owner == without
        assert with_owner[2] == executor.HOLD_MESSAGE  # held by the 25 s grace, as before
        assert with_owner[4] == (True, False, False, True)

    @pytest.mark.asyncio
    async def test_same_owner_keeps_its_own_in_flight_hold(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            n = len(v.sends)
            clock.at(13, 28, 30)
            res = await place("PFC", 60, 245.0, owner="E1")  # e.g. a runner stop of E1
        assert res.message == executor.HOLD_MESSAGE and len(v.sends) == n
        assert not executor._STRAY_WATCH.get(key("PFC"))

    @pytest.mark.asyncio
    async def test_same_owner_resolver_deferral_is_not_a_failure(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            for s in range(0, 240, 20):
                clock.at(13, 28, 0)
                clock.t += s
                await executor.resolve_pending_duplicate_stops(force=True)
                await executor.resolve_stray_stops(positions={}, flat=set())
            entry = executor._PENDING_DUPLICATE_STOPS.get(key("PFC"))
        assert entry is not None and entry.failures == 0
        assert executor.escalations() == []

    @pytest.mark.asyncio
    async def test_wrong_owner_from_a_caller_retires_its_own_episode(self):
        """Documented effect: a caller passing another id for the SAME position retires that
        position's in-flight episode. Its new stop goes out at once and protects the position;
        the old copy, if it lands, is cancelled as a stray beside it. Never two stops kept."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 30)
            res = await place("PFC", 60, 245.0, owner="WRONG")
            assert res.status == OrderStatus.SUCCESS
            v.land("PFC", 100, trig(250.0))
            await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E1", 60, 245.0, res.order_id)}, flat=set()
            )
        assert v.live("PFC") == [res.order_id] and v.cancel_calls == [PFC_OLD]


# ------------------------------------------------------------------------------------------
# Two keys, restart limit
# ------------------------------------------------------------------------------------------


class TestTwoKeysAndRestart:
    @pytest.mark.asyncio
    async def test_pfc_different_shape_and_bse_same_shape_at_once(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock), patch("signal_engine.engine.db.flag_data_quality", return_value=1):
            await _old_episode(v, clock, "PFC", 100, 250.0, owner="P1", oid=PFC_OLD)
            await _old_episode(v, clock, "BSE", 10, 2500.0, owner="B1", oid=BSE_OLD)
            clock.at(13, 28, 30)
            pfc = await place("PFC", 60, 245.0, owner="P2")
            bse = await place("BSE", 10, 2500.0, owner="B2")
            assert pfc.status == OrderStatus.SUCCESS
            assert bse.message == executor.HOLD_MESSAGE
            clock.at(13, 29, 0)
            v.land("PFC", 100, trig(250.0))
            v.land("BSE", 10, trig(2500.0))
            bse = await place("BSE", 10, 2500.0, owner="B2")
            await executor.resolve_stray_stops(
                positions={
                    key("PFC"): _ps("P2", 60, 245.0, pfc.order_id),
                    key("BSE"): _ps("B2", 10, 2500.0, bse.order_id),
                },
                flat=set(),
            )
        assert v.live("PFC") == [pfc.order_id] and v.cancel_calls == [PFC_OLD]
        assert bse.order_id == BSE_OLD and v.live("BSE") == [BSE_OLD]

    @pytest.mark.asyncio
    async def test_restart_mid_episode_documented_limit(self):
        """Registries are in memory (R5 not implemented). After a restart nothing proves which
        episode a stop came from, so nothing is cancelled: a stop on a key the caller proves flat
        and an unknown different-shape stop beside a tracked stop on an OPEN position are both
        escalated only. The tracker names flat keys only from the in-memory watch, so after a
        restart it names none."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            _wipe()  # restart
            assert executor.stray_watch_keys() == {}
            v._row("BSE-8", "BSE", 10, trig(2500.0), "SELL")  # tracked BSE stop
            v._row("BSE-9", "BSE", 7, trig(2400.0), "SELL")  # unknown different-shape BSE stop
            v._row(PFC_OLD, "PFC", 100, trig(250.0), "SELL")  # lands after the restart, PFC flat
            for _ in range(2):
                clock.t += 5
                acts = await executor.resolve_stray_stops(
                    positions={key("BSE"): _ps("B2", 10, 2500.0, "BSE-8")}, flat={key("PFC")}
                )
        assert v.cancel_calls == []
        assert v.live("PFC") == [PFC_OLD]
        assert "BSE-9" in v.live("BSE") and "BSE-8" in v.live("BSE")
        assert any(a.order_id == "BSE-9" and a.action == "escalate_only" for a in acts)
        assert any(a.order_id == PFC_OLD and a.action == "escalate_only" for a in acts)


# ------------------------------------------------------------------------------------------
# Call sites pass the owner
# ------------------------------------------------------------------------------------------


class TestCallSitesPassOwner:
    @pytest.mark.asyncio
    async def test_send_bracket_legs_passes_the_entry_order_id(self):
        from signal_engine.tests.conftest import make_signal

        place_mock = AsyncMock(return_value=_ok("S1"))
        with patch.object(executor, "place_sl_order", place_mock):
            await executor.send_bracket_legs(make_signal(), 10, "E-123")
        assert place_mock.await_args.kwargs["owner"] == "E-123"

    @pytest.mark.asyncio
    async def test_runner_stop_passes_the_entry_order_id(self):
        from types import SimpleNamespace

        from signal_engine.engine import main

        pos = SimpleNamespace(
            symbol="PFC",
            exchange="NSE",
            direction=Direction.LONG,
            product="MIS",
            strategy=STRAT,
            entry_price=255.0,
            entry_order_id="E-7",
            sl=250.0,
            sl_order_id="",
            tp=260.0,
        )
        place_mock = AsyncMock(return_value=_ok("S2"))
        with (
            patch.object(main, "place_sl_order", place_mock),
            patch.object(
                main, "settings", dataclasses.replace(main.settings, bracket_enabled=True)
            ),
        ):
            await main._place_runner_sl(pos, 50, "TP1", 252.0, "entry")
        assert place_mock.await_args.kwargs["owner"] == "E-7"


# ------------------------------------------------------------------------------------------
# Through the real tracker: check_positions -> _reconcile_stops -> _retry_missing_sl
# ------------------------------------------------------------------------------------------


def _positionbook(symbol, qty):
    return [{"symbol": symbol, "exchange": "NSE", "product": "MIS", "quantity": qty, "pnl": 0}]


class _TrackerReplay:
    """Real PositionTracker and real executor; only the broker edge is faked. The duplicate
    resolver and the missing-stop retry are due on every poll."""

    def __init__(self, clock, venue):
        from signal_engine.engine.tracker import PositionTracker

        engine = _make_engine()
        engine._state(ORB).open_positions = 1
        self.tracker = PositionTracker(engine)
        self.clock = clock
        self.venue = venue
        self.positionbook = []

    def contexts(self):
        return (
            patch("signal_engine.engine.tracker.fetch_orderbook", self.venue.book),
            patch(
                "signal_engine.engine.tracker.fetch_positionbook",
                AsyncMock(side_effect=lambda: list(self.positionbook)),
            ),
        )

    async def poll(self):
        for k in executor._PENDING_DUPLICATE_STOPS.keys():
            executor._PENDING_DUPLICATE_STOPS.get(k).last_try = 0.0
        for p in self.tracker.tracked_positions():
            p.last_sl_retry_at = None
        self.tracker._last_stop_audit = None
        await self.tracker.check_positions()


def _tracked(owner, qty, sl):
    return _make_position(
        symbol="PFC",
        quantity=qty,
        sl=sl,
        entry_price=sl + 5,
        entry_order_id=owner,
        sl_order_id="",
        fill_price=sl + 5,
    )


class TestThroughTheTracker:
    @pytest.mark.asyncio
    async def test_opus_probe_regression_reentry_protected_and_late_old_stop_cancelled(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=ORB)
        r = _TrackerReplay(clock, v)
        with _stack(v, clock), ExitStack() as s:
            for cm in r.contexts():
                s.enter_context(cm)
            e1 = _tracked("E1", 100, 250.0)
            r.tracker.register(e1)
            r.positionbook = _positionbook("PFC", 100)
            await _old_episode(v, clock, owner="E1", oid=PFC_OLD)
            clock.at(13, 28, 0)
            r.tracker.unregister("PFC", ORB)  # E1 closed by its exit
            r.positionbook = _positionbook("PFC", 60)
            e2 = _tracked("E2", 60, 245.0)
            r.tracker.register(e2)
            n = len(v.sends)
            clock.at(13, 28, 30)
            await r.poll()
            assert e2.sl_order_id and len(v.sends) == n + 1  # protected at once
            new_id = e2.sl_order_id
            for t in ((13, 29, 0), (13, 29, 30)):
                clock.at(*t)
                await r.poll()
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            for t in ((13, 29, 50), (13, 30, 0)):
                clock.at(*t)
                await r.poll()
        assert v.live("PFC") == [new_id]
        assert v.cancel_calls == [PFC_OLD]
        assert len(v.sends) == n + 1  # no duplicate stop sent
        assert e2.sl_order_id == new_id

    @pytest.mark.asyncio
    async def test_old_stop_on_a_flat_position_is_cancelled_within_two_polls(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=ORB)
        r = _TrackerReplay(clock, v)
        with _stack(v, clock), ExitStack() as s:
            for cm in r.contexts():
                s.enter_context(cm)
            r.tracker.register(_tracked("E1", 100, 250.0))
            await _old_episode(v, clock, owner="E1", oid=PFC_OLD)
            r.tracker.unregister("PFC", ORB)
            r.positionbook = _positionbook("PFC", 0)  # proved flat by a readable row
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            await r.poll()
            assert v.cancel_calls == []
            await r.poll()
        assert v.cancel_calls == [PFC_OLD] and v.live("PFC") == []

    @pytest.mark.asyncio
    async def test_flat_not_proved_when_the_position_row_is_missing(self):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=ORB)
        r = _TrackerReplay(clock, v)
        with _stack(v, clock), ExitStack() as s:
            for cm in r.contexts():
                s.enter_context(cm)
            r.tracker.register(_tracked("E1", 100, 250.0))
            await _old_episode(v, clock, owner="E1", oid=PFC_OLD)
            r.tracker.unregister("PFC", ORB)
            r.positionbook = []  # no row: unknown, not zero
            v.land("PFC", 100, trig(250.0))
            for _ in range(3):
                await r.poll()
        assert v.cancel_calls == [] and v.live("PFC") == [PFC_OLD]

    @pytest.mark.asyncio
    async def test_same_shape_reentry_adopted_by_the_tracker_retry_with_audit(self, logged):
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=ORB)
        r = _TrackerReplay(clock, v)
        with (
            _stack(v, clock),
            ExitStack() as s,
            patch("signal_engine.engine.db.flag_data_quality", return_value=1) as flagged,
        ):
            for cm in r.contexts():
                s.enter_context(cm)
            r.tracker.register(_tracked("E1", 100, 250.0))
            await _old_episode(v, clock, owner="E1", oid=PFC_OLD)
            clock.at(13, 28, 0)
            r.tracker.unregister("PFC", ORB)
            e2 = _tracked("E2", 100, 250.0)
            r.tracker.register(e2)
            r.positionbook = _positionbook("PFC", 100)
            n = len(v.sends)
            clock.at(13, 28, 30)
            await r.poll()
            assert e2.sl_order_id == "" and e2.sl_retry_count == 0  # held, not a used re-attempt
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            await r.poll()
        assert e2.sl_order_id == PFC_OLD
        assert len(v.sends) == n + 1  # only the refused copy
        assert v.cancel_calls == [] and v.live("PFC") == [PFC_OLD]
        assert flagged.call_args.args[0] == "E2"
        assert logged.has("STOP CARRIED OVER")


# ------------------------------------------------------------------------------------------
# Review findings (2026-12-03): kept id after unregister, cancel under the stop lock, the
# unregister path's in-flight guard, escalating again
# ------------------------------------------------------------------------------------------


class TestReviewFindings:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("old_first", [True, False])
    async def test_new_stop_after_unregister_is_kept_when_a_stray_cancel_fails(self, old_first):
        """tracker.unregister retires the episode before the new bracket, so the new stop must
        still become the kept id; otherwise the duplicate cleanup keeps live[0], the old stop."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            assert executor.retire_episode(key("PFC"), "E1", "position closed")  # unregister
            clock.at(13, 28, 10)
            new = await place("PFC", 60, 245.0, owner="E2")
            assert new.status == OrderStatus.SUCCESS
            assert executor._PENDING_DUPLICATE_STOPS.get(key("PFC")).keep_id == new.order_id
            clock.at(13, 29, 44)
            old = v.land("PFC", 100, trig(250.0))
            v.rows.sort(key=lambda r: (r["orderid"] != old) if old_first else (r["orderid"] == old))
            v.cancel_fail.add(old)
            acts = await executor.resolve_stray_stops(
                positions={key("PFC"): _ps("E2", 60, 245.0, new.order_id)}, flat=set()
            )
            assert [(a.order_id, a.action) for a in acts] == [(old, "unresolved")]
            v.cancel_fail.discard(old)
            await executor.resolve_pending_duplicate_stops(force=True)
        assert new.order_id not in v.cancel_calls
        assert v.live("PFC") == [new.order_id]

    @pytest.mark.asyncio
    async def test_resolver_keeps_the_recorded_current_stop_over_the_first_in_the_book(self):
        """No kept id and no prior_keep: the executor's recorded stop wins over live[0]."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            clock.at(13, 0, 0)
            v._row("OLD-1", "PFC", 100, trig(250.0), "SELL")
            v._row("NEW-1", "PFC", 60, trig(245.0), "SELL")
            executor._EPISODE_STOP[key("PFC")] = ("E2", "NEW-1")
            executor._PENDING_DUPLICATE_STOPS.add(key("PFC"), "")
            await executor.resolve_pending_duplicate_stops(force=True)
        assert v.cancel_calls == ["OLD-1"]
        assert v.live("PFC") == ["NEW-1"]

    @pytest.mark.asyncio
    async def test_stray_cancel_and_a_same_shape_bracket_cannot_both_act(self):
        """The stray resolver decided to cancel the old copy; while that cancel is in flight a
        new entry's bracket of the same shape runs. It must not take over the order being
        cancelled: it waits for the cancel and then sends its own stop."""
        clock = _FakeClock()
        v = ShapeVenue(clock)
        out = {}
        with _stack(v, clock), patch("signal_engine.engine.db.flag_data_quality", return_value=1):
            await _old_episode(v, clock, oid=PFC_OLD)
            clock.at(13, 28, 0)
            await _exit_sweep(v)
            executor.retire_episode(key("PFC"), "E1", "position closed")
            clock.at(13, 29, 44)
            v.land("PFC", 100, trig(250.0))
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})  # pass 1: seen

            async def racing_cancel(oid, strategy=None):
                out["task"] = asyncio.ensure_future(place("PFC", 100, 250.0, owner="E2"))
                for _ in range(50):
                    await _REAL_SLEEP(0)  # let the bracket run as far as it can
                return await v.cancel(oid, strategy)

            clock.at(13, 30, 0)
            acts = await executor.resolve_stray_stops(
                positions={}, flat={key("PFC")}, fetch_book=v.book, cancel=racing_cancel
            )
            e2 = await out["task"]
        assert [(a.order_id, a.action) for a in acts] == [(PFC_OLD, "cancelled")]
        assert e2.status == OrderStatus.SUCCESS and e2.order_id != PFC_OLD
        assert v.live("PFC") == [e2.order_id]
        assert executor._EPISODE_STOP[key("PFC")] == ("E2", e2.order_id)

    @pytest.mark.asyncio
    async def test_unregister_does_not_retire_a_plain_timeout_episode(self, logged):
        """Live brokers: tracker.unregister calls retire_episode with the episode's own owner.
        Only the in-flight stamp stops it; the hold and the pending check stay as before."""
        clock = _FakeClock()
        v = ShapeVenue(clock, strategy=ORB)
        v.always_timeout = True
        r = _TrackerReplay(clock, v)
        with _stack(v, clock), ExitStack() as s:
            for cm in r.contexts():
                s.enter_context(cm)
            r.tracker.register(_tracked("E1", 100, 250.0))
            clock.at(13, 27, 20)
            await place("PFC", 100, 250.0, owner="E1", strategy=ORB)
            k = key("PFC", ORB)
            assert executor._EPISODE_OWNER.get(k) == "E1" and k not in executor._INFLIGHT_SEEN
            r.tracker.unregister("PFC", ORB)
            assert k in executor._UNCONFIRMED_SL
            assert not executor._STRAY_WATCH.get(k)
            n = len(v.sends)
            clock.at(13, 27, 30)
            res = await place("PFC", 60, 245.0, owner="E2", strategy=ORB)
        assert res.message == executor.HOLD_MESSAGE and len(v.sends) == n
        assert not logged.has("Could not retire the stop episode")

    @pytest.mark.asyncio
    async def test_escalated_key_escalates_again_after_a_new_episode_is_retired(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            old = v.land("PFC", 100, trig(250.0))
            v.cancel_fail.add(old)
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})  # pass 1: seen
            for _ in range(3):
                clock.t += 20
                await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert executor.escalations() == [key("PFC")]
            executor._EPISODE_OWNER[key("PFC")] = "E2"
            executor._INFLIGHT_SEEN[key("PFC")] = clock.t
            assert executor.retire_episode(key("PFC"), "E2", "position closed")
            for _ in range(2):
                clock.t += 20
                await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert executor.escalations() == []  # counting again from zero
            clock.t += 20
            await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
            assert executor.escalations() == [key("PFC")]
        assert executor.escalations() == []  # once again, not on every pass

    @pytest.mark.asyncio
    async def test_escalated_key_escalates_again_after_its_watch_is_gone(self):
        clock = _FakeClock()
        v = ShapeVenue(clock)
        with _stack(v, clock):
            await _old_episode(v, clock)
            executor.retire_episode(key("PFC"), owner="E1", reason="position closed")
            old = v.land("PFC", 100, trig(250.0))
            for _ in range(3):
                await executor.resolve_stray_stops(positions={}, flat=set())
            assert executor.escalations() == [key("PFC")]
            clock.t += executor._STRAY_WATCH_TTL_S + 1
            for _ in range(3):
                acts = await executor.resolve_stray_stops(positions={}, flat={key("PFC")})
                assert [(a.order_id, a.action) for a in acts] == [(old, "escalate_only")]
            assert not executor._STRAY_WATCH.get(key("PFC"))
            assert executor.escalations() == [key("PFC")]
        assert v.cancel_calls == []
