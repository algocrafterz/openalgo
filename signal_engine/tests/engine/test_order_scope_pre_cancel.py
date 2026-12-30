"""Phase S: legs the sender refuses are decided BEFORE their stop is cancelled; CNC stays out of EOD.

The sender accepts NSE+MIS and NSE+CNC. A leg it would refuse (BSE, NRML ...) must reach neither
cancel_order nor send_order nor place_sl_order; its stop id, registration and bookings stay
untouched, and exactly one CRITICAL line names strategy, symbol, exchange and product. Accepted
legs (MIS and CNC) keep today's order of calls in the exit handler and no-progress action: cancel,
then send. The MIS time exit closes NSE+MIS legs only: a CNC leg is kept without a CRITICAL, no
close is sent for it and none of its orders is cancelled.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import main as main_module
from signal_engine.engine import tracker as tracker_module
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.log_capture import capturing
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker, TrackedPosition

INELIGIBLE = [("BSE", "MIS"), ("NSE", "NRML"), ("BSE", "CNC")]  # refused by the sender
ACCEPTED = [("NSE", "MIS"), ("NSE", "CNC")]  # accepted by the sender
STRATEGY = "BREAKOUT-PY"


def _pos(symbol="SBIN", exchange="NSE", product="MIS", strategy=STRATEGY) -> TrackedPosition:
    return TrackedPosition(
        symbol=symbol, strategy=strategy, exchange=exchange, product=product,
        entry_price=800.0, quantity=100, sl=790.0, tp=820.0, direction=Direction.LONG,
        entry_order_id="E1", sl_order_id="SL1", fill_price=800.0, ever_seen_nonzero_qty=True,
        entry_time=datetime.now(IST) - timedelta(minutes=120),
    )


def _tracker(*positions) -> PositionTracker:
    t = PositionTracker(MagicMock())
    for p in positions:
        t.register(p)
    return t


def _criticals(found, pos=None):
    lines = found.messages("CRITICAL")
    if pos is None:
        return lines
    return [
        m for m in lines
        if pos.strategy in m and pos.symbol in m
        and repr(pos.exchange) in m and repr(pos.product) in m
    ]


def _assert_untouched(pos, tracker, mocks):
    for m in mocks:
        m.assert_not_called()
    assert pos.sl_order_id == "SL1"
    assert tracker.find_position(pos.symbol, pos.strategy) is pos
    assert pos.exit_pending is False
    assert pos.claimed_exit == ""
    assert pos.quantity == 100
    tracker._risk_engine.record_close.assert_not_called()


# --------------------------------------------------------------------------------------------
# main._handle_exit_locked: signal exit (full), TP partial
# --------------------------------------------------------------------------------------------
class _MainHarness:
    def __init__(self, tracker, exit_qty, is_full):
        self.order = []
        self.cancel_sl = AsyncMock(side_effect=self._rec("cancel", True))
        self.place_exit = AsyncMock(side_effect=self._place)
        self.place_sl = AsyncMock()
        self.send_order = AsyncMock()
        self.cancel_order = AsyncMock()
        self.save = MagicMock()
        self.book = AsyncMock(return_value=True)
        self.failure = AsyncMock()
        self.tracker = tracker
        self.exit_qty, self.is_full = exit_qty, is_full

    def _rec(self, name, value):
        async def _f(*a, **kw):
            self.order.append(name)
            return value
        return _f

    async def _place(self, pos, qty):
        self.order.append("send")
        return MagicMock(name="exit_order"), TradeResult(status=OrderStatus.REJECTED, message="x")

    async def run(self, signal):
        with patch.object(main_module, "tracker", self.tracker), \
             patch.object(main_module, "_cancel_sl_before_exit", self.cancel_sl), \
             patch.object(main_module, "_place_exit_order", self.place_exit), \
             patch.object(main_module, "place_sl_order", self.place_sl), \
             patch.object(main_module, "send_order", self.send_order), \
             patch.object(main_module, "cancel_order", self.cancel_order), \
             patch.object(main_module, "save", self.save), \
             patch.object(main_module, "_book_exit_result", self.book), \
             patch.object(main_module, "_handle_exit_order_failure", self.failure), \
             patch.object(main_module, "_resolve_exit_qty", lambda s, p: (self.exit_qty, self.is_full)), \
             capturing() as found:
            await main_module._handle_exit_locked(signal)
        return found

    def sends(self):
        return [self.place_exit, self.send_order, self.place_sl, self.cancel_order, self.cancel_sl,
                self.save, self.book, self.failure]


def _signal(pos, tp_level):
    return MagicMock(symbol=pos.symbol, strategy=pos.strategy, tp_level=tp_level, tp=820.0)


class TestSignalExit:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("exchange,product", INELIGIBLE)
    @pytest.mark.parametrize("tp_level,qty,full", [("EXIT", 100, True), ("TP1", 50, False)])
    async def test_ineligible_leg_cancels_and_sends_nothing(self, exchange, product, tp_level, qty, full):
        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        h = _MainHarness(tracker, qty, full)
        found = await h.run(_signal(pos, tp_level))
        _assert_untouched(pos, tracker, h.sends())
        assert h.order == []
        assert len(_criticals(found)) == 1
        assert len(_criticals(found, pos)) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exchange,product", INELIGIBLE)
    async def test_ineligible_exit_driver_label_is_also_refused(self, exchange, product):
        # trail / exit-driver / missed-stop safety all arrive here with their own tp_level label
        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        h = _MainHarness(tracker, 100, True)
        found = await h.run(_signal(pos, main_module.trade_policy.MISSED_STOP_SAFETY))
        _assert_untouched(pos, tracker, h.sends())
        assert len(_criticals(found, pos)) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exchange,product", ACCEPTED)
    @pytest.mark.parametrize("tp_level,qty,full", [("EXIT", 100, True), ("TP1", 50, False)])
    async def test_accepted_leg_cancels_before_sending_with_the_same_arguments(
        self, exchange, product, tp_level, qty, full
    ):
        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        h = _MainHarness(tracker, qty, full)
        found = await h.run(_signal(pos, tp_level))
        assert h.order == ["cancel", "send"]
        h.cancel_sl.assert_awaited_once_with(pos)
        h.place_exit.assert_awaited_once_with(pos, qty)
        assert _criticals(found) == []


# --------------------------------------------------------------------------------------------
# tracker no-progress action: market exit and break-even
# --------------------------------------------------------------------------------------------
def _np_settings():
    return MagicMock(no_progress_profit_lock_ratio=0.5, time_exit_enabled=True)


_FIRED = (timedelta(minutes=120), 799.0, -0.05, 800.0, 0.2, "main")


class _NpHarness:
    def __init__(self, tracker):
        self.tracker = tracker
        self.order = []
        self.cancel = AsyncMock(side_effect=self._rec("cancel", True))
        self.place_sl = AsyncMock(side_effect=self._rec("place_sl", MagicMock(status=OrderStatus.SUCCESS,
                                                                              order_id="BE1", message="")))
        self.send_order = AsyncMock(side_effect=self._rec(
            "send", TradeResult(status=OrderStatus.SUCCESS, order_id="X1")))
        self.sweep = AsyncMock(return_value=None)

    def _rec(self, name, value):
        async def _f(*a, **kw):
            self.order.append(name)
            return value
        return _f

    def patches(self, market: bool):
        return (
            patch.object(tracker_module, "cancel_order", self.cancel),
            patch.object(tracker_module, "place_sl_order", self.place_sl),
            patch.object(main_module, "send_order", self.send_order),
            patch.object(tracker_module, "fetch_order_fill_price", AsyncMock(return_value=None)),
            patch.object(PositionTracker, "_cancel_untracked_stops", self.sweep),
            patch.object(PositionTracker, "_should_market_exit", staticmethod(lambda *a, **k: market)),
        )

    async def apply(self, pos, market):
        from contextlib import ExitStack

        with ExitStack() as stack, capturing() as found:
            for p in self.patches(market):
                stack.enter_context(p)
            await self.tracker._apply_no_progress_action(pos, datetime.now(IST), _FIRED, _np_settings())
        return found


class TestNoProgress:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("market", [True, False], ids=["market-exit", "break-even"])
    @pytest.mark.parametrize("exchange,product", INELIGIBLE)
    async def test_ineligible_leg_does_nothing_but_log_and_mark(self, exchange, product, market):
        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        h = _NpHarness(tracker)
        found = await h.apply(pos, market)
        _assert_untouched(pos, tracker, [h.cancel, h.place_sl, h.send_order, h.sweep])
        assert tracker._day_no_progress_exits == 0  # the counter never moved
        assert pos.be_stop_applied is True
        assert pos.exit_types == [] or "NO-PROGRESS" not in pos.exit_types
        assert len(_criticals(found)) == 1 and len(_criticals(found, pos)) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("market", [True, False], ids=["market-exit", "break-even"])
    @pytest.mark.parametrize("exchange,product", INELIGIBLE)
    async def test_critical_once_across_consecutive_polls(self, exchange, product, market):
        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        h = _NpHarness(tracker)
        with patch.object(tracker_module, "_ladder_owns_exits", lambda *a: False), \
             patch.object(PositionTracker, "_no_progress_gates", lambda self, s: []), \
             patch.object(PositionTracker, "_evaluate_no_progress", lambda self, *a: _FIRED), \
             patch("signal_engine.common.config.settings", _np_settings()), \
             capturing() as found:
            from contextlib import ExitStack

            with ExitStack() as stack:
                for p in h.patches(market):
                    stack.enter_context(p)
                for _ in range(4):
                    await tracker._check_no_progress({})
        _assert_untouched(pos, tracker, [h.cancel, h.place_sl, h.send_order])
        assert len(_criticals(found, pos)) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("product", ["MIS", "CNC"])
    async def test_accepted_market_exit_cancels_before_sending(self, product):
        pos = _pos(product=product)
        tracker = _tracker(pos)
        h = _NpHarness(tracker)
        found = await h.apply(pos, True)
        assert h.order[:2] == ["cancel", "send"]
        h.cancel.assert_awaited_once_with("SL1", STRATEGY)
        assert tracker._day_no_progress_exits == 1
        assert _criticals(found) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("product", ["MIS", "CNC"])
    async def test_accepted_break_even_cancels_before_placing_the_new_stop(self, product):
        pos = _pos(product=product)
        tracker = _tracker(pos)
        h = _NpHarness(tracker)
        found = await h.apply(pos, False)
        assert h.order[:2] == ["cancel", "place_sl"]
        h.cancel.assert_awaited_once_with("SL1", STRATEGY)
        h.send_order.assert_not_called()
        assert _criticals(found) == []


# --------------------------------------------------------------------------------------------
# time exit
# --------------------------------------------------------------------------------------------
def _time_exit_patches(stack, square_off):
    stack.enter_context(patch.object(PositionTracker, "_square_off_strategies", square_off))
    stack.enter_context(patch.object(PositionTracker, "_verify_positions_closed", AsyncMock(return_value=set())))
    stack.enter_context(patch.object(PositionTracker, "_confirm_orders_cancelled", AsyncMock()))
    stack.enter_context(patch.object(PositionTracker, "_book_time_exit_trades", AsyncMock()))
    stack.enter_context(patch.object(PositionTracker, "send_day_summary", AsyncMock()))
    stack.enter_context(patch.object(PositionTracker, "_exit_uncertain", lambda self, p: False))
    cancel = AsyncMock()
    stack.enter_context(patch.object(tracker_module, "cancel_order", cancel))
    return cancel


def _row(order_id, symbol, status="trigger pending", strategy=STRATEGY):
    return {"orderid": order_id, "symbol": symbol, "strategy": strategy, "order_status": status,
            "product": "MIS", "action": "SELL"}


class _FakeBroker:
    """An order book that cancel_order edits; `refuse` {id: n} makes the first n cancels of id fail."""

    def __init__(self, rows, refuse=None):
        self.rows = list(rows)
        self.refuse = dict(refuse or {})
        self.cancelled: list[str] = []

    def working_ids(self):
        return [r["orderid"] for r in self.rows if r["order_status"] in ("trigger pending", "open", "pending")]

    async def fetch_orderbook(self):
        return [dict(r) for r in self.rows]

    async def cancel_order(self, order_id, strategy):
        self.cancelled.append(order_id)
        if self.refuse.get(order_id, 0) > 0:
            self.refuse[order_id] -= 1
            return False
        for r in self.rows:
            if r["orderid"] == order_id:
                r["order_status"] = "cancelled"
        return True

    async def fetch_order_status(self, order_id, strategy):
        return ""


def _real_cancel_patches(fake):
    """Patch only the lowest layers (order book, cancel, status, exit sender); returns the sent list."""
    from contextlib import ExitStack, contextmanager

    @contextmanager
    def _cm():
        sent = []

        async def _send(order, pos):
            sent.append((order.symbol, order.exchange, order.product))
            return TradeResult(status=OrderStatus.SUCCESS, order_id="C-" + order.symbol)

        with ExitStack() as stack:
            stack.enter_context(patch.object(tracker_module, "fetch_orderbook", fake.fetch_orderbook))
            stack.enter_context(patch.object(tracker_module, "cancel_order", fake.cancel_order))
            stack.enter_context(patch.object(tracker_module, "fetch_order_status", fake.fetch_order_status))
            stack.enter_context(patch.object(tracker_module, "fetch_order_detail", AsyncMock(
                return_value={"order_status": "cancelled", "filled_quantity": 0})))
            stack.enter_context(patch.object(main_module, "_send_exit_with_retries", _send))
            stack.enter_context(patch.object(PositionTracker, "_own_close_qty", AsyncMock(return_value=100)))
            stack.enter_context(patch.object(PositionTracker, "_can_begin", lambda self, *a, **k: True))
            stack.enter_context(patch.object(PositionTracker, "_work_left", lambda self, s=None: 1000.0))
            stack.enter_context(patch.object(PositionTracker, "_past_hard_deadline", lambda self: False))
            stack.enter_context(patch.object(PositionTracker, "_exit_uncertain", lambda self, p: False))
            stack.enter_context(patch.object(PositionTracker, "_verify_positions_closed", AsyncMock(return_value=set())))
            stack.enter_context(patch.object(PositionTracker, "_book_time_exit_trades", AsyncMock()))
            stack.enter_context(patch.object(PositionTracker, "send_day_summary", AsyncMock()))
            yield sent

    return _cm()


class TestTimeExit:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("exchange,product", INELIGIBLE)
    async def test_ineligible_leg_alone_is_kept_with_one_critical(self, exchange, product):
        from contextlib import ExitStack

        pos = _pos(exchange=exchange, product=product)
        tracker = _tracker(pos)
        square_off = AsyncMock(return_value=(set(), set()))
        with ExitStack() as stack, capturing() as found:
            cancel = _time_exit_patches(stack, square_off)
            await tracker.time_exit_all()
        square_off.assert_not_called()
        cancel.assert_not_called()
        assert tracker.find_position(pos.symbol, pos.strategy) is pos
        assert pos.sl_order_id == "SL1"
        assert len(_criticals(found)) == 1 and len(_criticals(found, pos)) == 1

    @pytest.mark.asyncio
    async def test_cnc_leg_alone_is_untouched_and_the_pass_ends_cleanly(self):
        from contextlib import ExitStack

        pos = _pos(product="CNC")
        pos.tp_order_id = "TP1"
        tracker = _tracker(pos)
        square_off = AsyncMock(return_value=(set(), set()))
        summary = AsyncMock()
        with ExitStack() as stack, capturing() as found:
            cancel = _time_exit_patches(stack, square_off)
            stack.enter_context(patch.object(PositionTracker, "send_day_summary", summary))
            await tracker.time_exit_all()
        square_off.assert_not_called()
        cancel.assert_not_called()
        summary.assert_awaited_once()
        assert tracker.find_position(pos.symbol, pos.strategy) is pos
        assert pos.sl_order_id == "SL1" and pos.quantity == 100
        assert tracker._time_exit_active is not True
        assert found.messages("CRITICAL") == []
        assert not any("refus" in m.lower() for lvl in ("WARNING", "ERROR") for m in found.messages(lvl))

    @pytest.mark.asyncio
    async def test_mixed_book_only_eligible_legs_are_cancelled_and_closed(self):
        """Real cancel pass, clear and confirm routines; only the order book and the sender are faked.

        SBIN NSE/MIS is closed; RELIANCE BSE/MIS (refused by the sender) and INFY NSE/CNC (valid
        for the sender, not for the MIS end of day) are kept, none of their orders cancelled.
        """
        good = _pos("SBIN")
        bse = _pos("RELIANCE", exchange="BSE")
        cnc = _pos("INFY", product="CNC")
        for p, sl in ((good, "S-SBIN"), (bse, "S-REL"), (cnc, "S-INFY")):
            p.sl_order_id = sl
        tracker = _tracker(good, bse, cnc)
        fake = _FakeBroker(
            [_row("S-SBIN", "SBIN"), _row("S-REL", "RELIANCE"), _row("T-REL", "RELIANCE", "open"),
             _row("S-INFY", "INFY"), _row("T-INFY", "INFY", "open")]
        )
        with _real_cancel_patches(fake) as sent, capturing() as found:
            await tracker.time_exit_all()
        assert fake.cancelled == ["S-SBIN"]
        assert sorted(fake.working_ids()) == ["S-INFY", "S-REL", "T-INFY", "T-REL"]  # never cancelled
        assert bse.sl_order_id == "S-REL" and cnc.sl_order_id == "S-INFY"
        assert tracker.find_position("RELIANCE", STRATEGY) is bse
        assert tracker.find_position("INFY", STRATEGY) is cnc
        # one CRITICAL, for the sender-refused leg only; the CNC leg is a normal keep
        assert len(_criticals(found)) == 1
        assert len(_criticals(found, bse)) == 1 and _criticals(found, cnc) == []
        assert not any("INFY" in m for m in found.messages("CRITICAL"))
        assert not any("INFY" in m and "refus" in m.lower() for m in found.messages("WARNING"))
        assert sent == [("SBIN", "NSE", "MIS")]  # SBIN's exit sent exactly once

    @pytest.mark.asyncio
    async def test_repeated_cancel_rounds_never_touch_kept_legs(self):
        """A second cancel round (the verify loop's re-cancel and the confirm routine) skips them too."""
        good = _pos("SBIN")
        bse = _pos("RELIANCE", exchange="BSE")
        cnc = _pos("INFY", product="CNC")
        for p, sl in ((good, "S-SBIN"), (bse, "S-REL"), (cnc, "S-INFY")):
            p.sl_order_id = sl
        tracker = _tracker(good, bse, cnc)
        fake = _FakeBroker(
            [_row("S-SBIN", "SBIN"), _row("S-REL", "RELIANCE"), _row("T-REL", "RELIANCE", "open"),
             _row("S-INFY", "INFY")],
            refuse={"S-SBIN": 1},  # the first cancel of SBIN's stop is refused, so a second round is needed
        )
        with _real_cancel_patches(fake), capturing():
            first = await tracker._cancel_strategy_pass(STRATEGY, {"SBIN"})
            second = await tracker._cancel_strategy_pass(STRATEGY, {"SBIN"})
            await tracker._confirm_orders_cancelled({"k": good}, set())
        assert first[0] is False and second[0] is True
        assert fake.cancelled == ["S-SBIN", "S-SBIN"]
        assert sorted(fake.working_ids()) == ["S-INFY", "S-REL", "T-REL"]
        assert bse.sl_order_id == "S-REL" and cnc.sl_order_id == "S-INFY"

    @pytest.mark.asyncio
    async def test_close_strategy_never_sends_for_a_kept_leg(self):
        good = _pos("SBIN")
        bse = _pos("RELIANCE", exchange="BSE")
        cnc = _pos("HDFCBANK", product="CNC")
        tracker = _tracker(good, bse, cnc)
        sent = []

        async def _send(order, pos):
            sent.append((order.symbol, order.exchange, order.product))
            return TradeResult(status=OrderStatus.SUCCESS, order_id="C1")

        with patch.object(main_module, "_send_exit_with_retries", _send), \
             patch.object(PositionTracker, "_own_close_qty", AsyncMock(return_value=100)), \
             patch.object(PositionTracker, "_can_begin", lambda self, *a: True), \
             patch.object(PositionTracker, "_work_left", lambda self, s: 1000.0), \
             capturing() as found:
            await tracker._close_strategy(STRATEGY, {"SBIN", "RELIANCE", "HDFCBANK"})
        assert sent == [("SBIN", "NSE", "MIS")]
        assert found.messages("CRITICAL") == []  # time_exit_all already logged the kept legs once


class TestTwoStrategiesSameSymbol:
    """Strategy A is eligible on SBIN, strategy B holds an ineligible SBIN leg."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("b_exchange,b_product", [("BSE", "MIS"), ("NSE", "CNC")])
    async def test_untagged_stop_of_eligible_strategy_is_cancelled_before_its_exit(self, b_exchange, b_product):
        a = _pos("SBIN", strategy="STRAT-A")
        b = _pos("SBIN", exchange=b_exchange, product=b_product, strategy="STRAT-B")
        a.sl_order_id = "S-A"
        b.sl_order_id = "S-B"
        tracker = _tracker(a, b)
        fake = _FakeBroker(
            [
                {"orderid": "U-A", "symbol": "SBIN", "strategy": "", "order_status": "trigger pending",
                 "product": "MIS", "action": "SELL"},
                _row("S-A", "SBIN", strategy="STRAT-A"),
                _row("S-B", "SBIN", strategy="STRAT-B"),
            ]
        )
        events = []
        with _real_cancel_patches(fake) as sent, capturing():
            real_cancel = fake.cancel_order

            async def _cancel(order_id, strategy):
                events.append(("cancel", order_id))
                return await real_cancel(order_id, strategy)

            async def _send(order, pos):
                events.append(("send", order.symbol, pos.strategy))
                sent.append((order.symbol, order.exchange, order.product))
                return TradeResult(status=OrderStatus.SUCCESS, order_id="C-" + order.symbol)

            with patch.object(tracker_module, "cancel_order", _cancel), \
                 patch.object(main_module, "_send_exit_with_retries", _send):
                await tracker.time_exit_all()
        # REVISED (EOD frozen design): only the leg's OWN stop id is cancelled; an untagged order
        # on the book is never touched (was: A's untagged stop U-A cancelled before the exit).
        assert "U-A" not in fake.cancelled
        assert "S-B" not in fake.cancelled  # B's tagged stop is never cancelled
        assert ("send", "SBIN", "STRAT-A") in events
        send_at = events.index(("send", "SBIN", "STRAT-A"))
        assert ("cancel", "S-A") in events[:send_at]  # A's own stop is cancelled before A's exit
        assert sent == [("SBIN", "NSE", "MIS")]
        assert b.sl_order_id == "S-B"
        assert tracker.find_position("SBIN", "STRAT-B") is b

    @pytest.mark.asyncio
    @pytest.mark.parametrize("b_exchange,b_product", [("BSE", "MIS"), ("NSE", "CNC")])
    async def test_tagged_stops_only_the_eligible_strategys_is_cancelled(self, b_exchange, b_product):
        a = _pos("SBIN", strategy="STRAT-A")
        b = _pos("SBIN", exchange=b_exchange, product=b_product, strategy="STRAT-B")
        a.sl_order_id = "S-A"
        b.sl_order_id = "S-B"
        tracker = _tracker(a, b)
        fake = _FakeBroker(
            [_row("S-A", "SBIN", strategy="STRAT-A"), _row("S-B", "SBIN", strategy="STRAT-B")]
        )
        with _real_cancel_patches(fake), capturing():
            await tracker._cancel_strategy_pass("STRAT-A", {"SBIN"})
            await tracker._confirm_orders_cancelled({"k": a}, set())
        assert fake.cancelled == ["S-A"]
        assert fake.working_ids() == ["S-B"]
        assert b.sl_order_id == "S-B"
        assert tracker.find_position("SBIN", "STRAT-B") is b
