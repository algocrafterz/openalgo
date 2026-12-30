"""Characterization tests for main.py exit and entry branches.

These tests pin the CURRENT observable behaviour of branches that had no
coverage before the maintainability refactor. They are deliberately written
against observable effects (which broker calls fire, in what order, which
notifications are sent, how tracker/risk state changes) rather than internal
structure, so they survive the code being reorganised.

If one of these fails during a refactor, behaviour changed — that is the signal.
"""

from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine.main import _handle_entry, _handle_exit
from signal_engine.engine.models import (
    Action,
    Direction,
    Order,
    OrderStatus,
    Signal,
    TradeResult,
)
from signal_engine.tests.log_capture import capture
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker, TrackedPosition

# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------


def _settings_stub(**overrides):
    """Stand-in for signal_engine.common.config.settings with every attribute main.py reads."""
    base = {
        "exchange": "NSE",
        "product": "MIS",
        "mis_margin_pct": 0.20,
        "strategy_profiles": {"ORB": {"tp_levels": {"TP1": 1.0}}},
        "bracket_tp_exit_retries": 1,
        "bracket_retry_delay": 0.0,
        "bracket_enabled": True,
        "bracket_cnc_sl_enabled": False,
        "max_trades_per_day": 8,
        "tp1_runner_sl_buffer": 0.1,
        "use_extended_runner_tiers": False,
        "max_entry_slippage_r": 0.5,
        "broker_mis_rejected": set(),
        "min_capital_for_entry": 0.0,
        "risk_per_trade": 0.01,
        "max_sl_pct_for_sizing": 0.0,
        "slippage_factor": 0.10,
        "test_qty_cap": 0,
        "allow_off_hours_testing": False,
        "entry_timeout_recovery_attempts": 1,
        "entry_timeout_recovery_delay_seconds": 0,
        # main._entry_rejected_by_trade_policy reads the runner strategy table; none = no policy
        "runner": SimpleNamespace(strategies={}),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _order_stub():
    return Order(
        symbol="RELIANCE",
        exchange="NSE",
        action=Action.SELL,
        quantity=1,
        price=0.0,
        order_type="MARKET",
        product="MIS",
        strategy_tag="ORB",
    )


def _ok(order_id="X1"):
    return TradeResult(order_id=order_id, status=OrderStatus.SUCCESS, message="ok")


def _fail(msg="broker down"):
    return TradeResult(order_id="", status=OrderStatus.ERROR, message=msg)


def _risk_stub():
    """Mock RiskEngine with the attributes main.py and PositionTracker read."""
    risk = MagicMock()
    risk.open_positions = 0
    risk.max_open_positions = 2
    risk._last_known_capital = 100000.0
    risk.get_sizing_capital.return_value = 100000.0
    risk.calculate_quantity.return_value = 10
    risk.check_exposure.return_value = True
    risk.can_trade_symbol.return_value = True
    risk.can_trade_sector.return_value = True
    risk.capacity_status.return_value = "1/2 slots"
    return risk


def _real_tracker():
    """PositionTracker backed by a mock risk engine — real register/unregister/counters."""
    return PositionTracker(_risk_stub(), poll_interval=30)


def _position(**overrides) -> TrackedPosition:
    defaults = {
        "symbol": "RELIANCE",
        "strategy": "ORB",
        "exchange": "NSE",
        "product": "MIS",
        "entry_price": 2500.0,
        "quantity": 50,
        "sl": 2485.0,
        "tp": 2540.0,
        "direction": Direction.LONG,
        "entry_order_id": "E1",
        "sl_order_id": "SL1",
        "fill_price": 2500.0,
    }
    defaults.update(overrides)
    return TrackedPosition(**defaults)


def _exit_signal(**overrides) -> Signal:
    defaults = {
        "strategy": "ORB",
        "direction": Direction.EXIT,
        "symbol": "RELIANCE",
        "entry": 0.0,
        "sl": 0.0,
        "tp": 0.0,
        "raw_message": "exit",
    }
    defaults.update(overrides)
    return Signal(**defaults)


def _entry_signal(**overrides) -> Signal:
    defaults = {
        "strategy": "ORB",
        "direction": Direction.LONG,
        "symbol": "RELIANCE",
        "entry": 2500.0,
        "sl": 2485.0,
        "tp": 2540.0,
        "raw_message": "entry",
    }
    defaults.update(overrides)
    return Signal(**defaults)


class Harness:
    """Patched view of main.py's module-level collaborators."""

    def __init__(self, stack: ExitStack, settings, tracker, risk_engine):
        self.stack = stack
        self.settings = settings
        self.tracker = tracker
        self.risk = risk_engine
        self.calls: list[str] = []

    def record(self, name):
        """Wrap an AsyncMock so its invocation order is captured in self.calls."""

        def _hook(*_a, **_kw):
            self.calls.append(name)

        return _hook


def harness(settings=None, tracker=None, **stubs):
    """Patch every main.py collaborator. Returns an ExitStack-managed Harness.

    Any keyword overrides a default stub, e.g. send_order=AsyncMock(...).
    """
    settings = settings or _settings_stub()
    tracker = tracker if tracker is not None else _real_tracker()
    risk_engine = tracker._risk_engine if isinstance(tracker, PositionTracker) else _risk_stub()

    defaults = {
        "cancel_order": AsyncMock(return_value=True),
        "send_order": AsyncMock(return_value=_ok("EX1")),
        "fetch_realised_pnl": AsyncMock(return_value=0.0),
        "fetch_open_position": AsyncMock(return_value=0),
        "fetch_order_status": AsyncMock(return_value="complete"),
        "fetch_order_fill_price": AsyncMock(return_value=2500.0),
        "fetch_orderbook": AsyncMock(return_value=[]),
        "fetch_available_capital": AsyncMock(return_value=100000.0),
        # Analyze-mode affordability gate (main._sandbox_can_fund). Plenty, so the gate is a
        # no-op here - the tests that exercise it live in test_sandbox_affordability.py.
        "fetch_funds_available": AsyncMock(return_value=1_000_000.0),
        "fetch_trading_mode": AsyncMock(return_value=("live", False)),
        "fetch_margin": AsyncMock(return_value=10000.0),
        "place_sl_order": AsyncMock(return_value=_ok("SL2")),
        "send_bracket_legs": AsyncMock(return_value=(_ok("SL2"), None)),
        "fetch_last_entry_trade": MagicMock(return_value=None),
        "fetch_order_ids_today": MagicMock(return_value=set()),
        "build_exit_order": MagicMock(return_value=_order_stub()),
        "build_order": MagicMock(return_value=_order_stub()),
        "save": MagicMock(),
        "_is_be_series": MagicMock(return_value=False),
    }
    defaults.update(stubs)
    # main no longer reads the broker's position directly: the tracker returns this strategy's
    # share of it via api_client.fetch_net_position. `fetch_open_position` stays as the way a
    # test states what the broker reports (-1 = API error, as before).
    legacy_qty = defaults["fetch_open_position"]

    async def _net_position(*args, **kwargs):
        qty = await legacy_qty(*args, **kwargs)
        return None if qty == -1 else qty

    stack = ExitStack()
    h = Harness(stack, settings, tracker, risk_engine)
    stack.enter_context(patch("signal_engine.engine.main.settings", settings))
    stack.enter_context(patch("signal_engine.engine.main.tracker", tracker))
    stack.enter_context(patch("signal_engine.engine.main.risk_engine", risk_engine))
    # The failure lines main logs (once Telegram alerts; outgoing notifications were removed in
    # November 2026) are captured so a test can assert that the failure is still recorded.
    h.logged = capture(stack)
    stack.enter_context(patch("signal_engine.engine.tracker.fetch_net_position", _net_position))
    for name, stub in defaults.items():
        if name == "fetch_open_position":
            h.fetch_open_position = stub
            continue
        setattr(h, name, stack.enter_context(patch(f"signal_engine.engine.main.{name}", stub)))
    return h


# --------------------------------------------------------------------------
# Exit path: guards that abort before any broker order
# --------------------------------------------------------------------------


class TestExitGuards:
    @pytest.mark.asyncio
    async def test_time_exit_in_progress_aborts_exit(self):
        """A TP signal arriving during time_exit_all() must place no order at all."""
        tracker = _real_tracker()
        tracker._time_exit_active = True
        tracker.register(_position())

        h = harness(tracker=tracker)
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()
            h.cancel_order.assert_not_awaited()
        # position stays registered — time_exit owns the close
        assert tracker.find_position("RELIANCE", "ORB") is not None

    @pytest.mark.asyncio
    async def test_duplicate_exit_signal_is_dropped(self):
        """exit_pending guards against a second concurrent TP alert."""
        tracker = _real_tracker()
        tracker.register(_position(exit_pending=True))

        h = harness(tracker=tracker)
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_position_anywhere_stops(self):
        """Tracker miss + broker flat -> no order."""
        h = harness(tracker=_real_tracker(), fetch_open_position=AsyncMock(return_value=0))
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_broker_api_error_treated_as_no_position(self):
        """fetch_open_position returning -1 (API error) must NOT place an exit order."""
        h = harness(tracker=_real_tracker(), fetch_open_position=AsyncMock(return_value=-1))
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejected_entry_blocks_exit_and_releases_slot(self):
        """Phantom-exit guard: never SELL against an entry the broker rejected."""
        tracker = _real_tracker()
        tracker.register(_position(fill_price=0.0, entry_order_id="E1", sl_order_id="SL1"))

        h = harness(tracker=tracker, fetch_order_status=AsyncMock(return_value="REJECTED"))
        # BUG-084: the entry's filled quantity is read before the entry counts as unfilled; a
        # readable exact zero keeps this existing behaviour (positive / unknown: new test file).
        h.stack.enter_context(
            patch(
                "signal_engine.engine.tracker.fetch_orderbook",
                AsyncMock(return_value=[{"orderid": "E1", "filled_quantity": 0}]),
            )
        )
        # Round 5: a readable exact zero is released only when the stop is positively cancelled.
        h.stack.enter_context(
            patch("signal_engine.engine.tracker.fetch_order_status", AsyncMock(return_value="cancelled"))
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()
            h.cancel_order.assert_awaited_once_with("SL1", "ORB")
            h.risk.record_rejection.assert_called_once_with(strategy="ORB", symbol="RELIANCE")
            assert h.logged.count("aborting exit (no real position)") == 1
        assert tracker.find_position("RELIANCE", "ORB") is None


# --------------------------------------------------------------------------
# Exit path: engine-restart recovery
# --------------------------------------------------------------------------


def _with_ownership_evidence(h, row_qty):
    """Fix 5: untracked-exit recovery needs the startup readiness flag, a positionbook row of
    the resolved product (MIS) and the strategy's own open entry. This sets up the first two and
    that no other strategy holds the symbol; the entry comes from h.fetch_last_entry_trade."""
    row = {"symbol": "RELIANCE", "exchange": "NSE", "product": "MIS", "quantity": row_qty}
    h.stack.enter_context(patch("signal_engine.engine.executor.UNRESOLVED_REGISTRY_READY", True))
    h.stack.enter_context(
        patch("signal_engine.engine.main.fetch_positionbook", AsyncMock(return_value=[row]))
    )
    h.stack.enter_context(patch("signal_engine.engine.main.fetch_all_open_positions", return_value=[]))


class TestExitRestartRecovery:
    @pytest.mark.asyncio
    async def test_recovers_entry_context_from_trades_db(self):
        """Tracker lost state: entry/sl/tp/order_id come from the audit trail."""
        recovered = {"entry": 2500.0, "sl": 2485.0, "tp": 2540.0, "order_id": "E9",
                     "quantity": 40, "direction": Direction.LONG,
                     "executed_at": datetime.now(IST).replace(tzinfo=None).isoformat()}
        h = harness(
            tracker=_real_tracker(),
            fetch_last_entry_trade=MagicMock(return_value=recovered),
        )
        _with_ownership_evidence(h, 40)
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.fetch_last_entry_trade.assert_called_once_with("RELIANCE", "ORB", any_day=True)
            # exit sized from the broker's reported quantity
            assert h.build_exit_order.call_args.kwargs["quantity"] == 40

    @pytest.mark.asyncio
    async def test_negative_broker_qty_recovers_as_short(self):
        """A negative positionbook qty means SHORT; qty is the absolute value."""
        short = {"entry": 2500.0, "sl": 2515.0, "tp": 2460.0, "order_id": "E9",
                 "quantity": 30, "direction": Direction.SHORT,
                 "executed_at": datetime.now(IST).replace(tzinfo=None).isoformat()}
        h = harness(
            tracker=_real_tracker(),
            fetch_last_entry_trade=MagicMock(return_value=short),
        )
        _with_ownership_evidence(h, -30)
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            kwargs = h.build_exit_order.call_args.kwargs
            assert kwargs["quantity"] == 30
            assert kwargs["direction"] == Direction.SHORT

    @pytest.mark.asyncio
    async def test_missing_audit_trail_refuses_the_untracked_exit(self):
        """Fix 5 (was: falls back to the zero signal prices and exits): with no open entry of
        this strategy in trades.db there is no evidence the broker quantity is ITS, so nothing
        is sent."""
        h = harness(
            tracker=_real_tracker(),
            fetch_last_entry_trade=MagicMock(return_value=None),
        )
        _with_ownership_evidence(h, 25)
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_not_awaited()
            h.cancel_order.assert_not_awaited()
            assert h.logged.count("not recovered", "CRITICAL") == 1


# --------------------------------------------------------------------------
# Exit path: SL HIT reconcile (broker already closed the position)
# --------------------------------------------------------------------------


class TestSlHitReconcile:
    @pytest.mark.asyncio
    async def test_sl_hit_places_no_order_and_closes_books(self):
        """tp_level='SL' means the broker SL-M already filled — never send another SELL."""
        tracker = _real_tracker()
        tracker.register(_position())
        tracker._last_realised_pnl = 0.0

        # P&L comes from the stop order's own fill (2485 vs entry 2500 on 50 shares), not the
        # portfolio delta, which would also absorb other strategies' closes.
        h = harness(
            tracker=tracker,
            fetch_realised_pnl=AsyncMock(return_value=-1.0),
            fetch_order_fill_price=AsyncMock(return_value=2485.0),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="SL"))

            h.send_order.assert_not_awaited()
            h.cancel_order.assert_awaited_once_with("SL1", "ORB")
            h.risk.record_close.assert_called_once_with(
                pnl=-750.0, strategy="ORB", symbol="RELIANCE"
            )

        assert tracker.find_position("RELIANCE", "ORB") is None
        assert tracker._day_trades == 1
        assert tracker._day_losses == 1
        assert len(tracker._completed_trades) == 1
        assert tracker._completed_trades[0].exit_types == ["SL"]

    @pytest.mark.asyncio
    async def test_sl_hit_exit_price_is_the_stops_real_fill(self):
        tracker = _real_tracker()
        tracker.register(_position(sl=2485.0))
        h = harness(
            tracker=tracker,
            fetch_realised_pnl=AsyncMock(return_value=-750.0),
            fetch_order_fill_price=AsyncMock(return_value=2484.4),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="SL"))
        assert tracker._completed_trades[0].exit_price == 2484.4

    @pytest.mark.asyncio
    async def test_sl_hit_without_a_fill_falls_back_to_stop_price_and_delta(self):
        tracker = _real_tracker()
        tracker.register(_position(sl=2485.0))
        h = harness(
            tracker=tracker,
            fetch_realised_pnl=AsyncMock(return_value=-750.0),
            fetch_order_fill_price=AsyncMock(return_value=None),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="SL"))
        assert tracker._completed_trades[0].exit_price == 2485.0
        assert tracker._completed_trades[0].total_pnl == -750.0


# --------------------------------------------------------------------------
# Exit path: order placement, retries, failure handling
# --------------------------------------------------------------------------


class TestExitOrderPlacement:
    @pytest.mark.asyncio
    async def test_failed_sl_cancel_does_not_block_the_exit(self):
        """Losing the SL cancel is logged but the exit MUST still be attempted.

        The stop is still working (not filled); a filled stop is covered by
        test_main_exit_stop_sweep.TestTrackedStopAlreadyFilled.
        """
        tracker = _real_tracker()
        tracker.register(_position())
        h = harness(
            tracker=tracker,
            cancel_order=AsyncMock(return_value=False),
            fetch_order_status=AsyncMock(return_value="trigger pending"),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            h.send_order.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exit_retries_then_succeeds(self):
        """A transient failure is retried up to bracket_tp_exit_retries."""
        tracker = _real_tracker()
        tracker.register(_position())
        send = AsyncMock(side_effect=[_fail("timeout"), _ok("EX2")])
        h = harness(
            tracker=tracker,
            settings=_settings_stub(bracket_tp_exit_retries=3, bracket_retry_delay=0.0),
            send_order=send,
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
        assert send.await_count == 2
        assert tracker.find_position("RELIANCE", "ORB") is None

    @pytest.mark.asyncio
    async def test_exit_exhausts_retries_and_broker_flat_leaves_the_close_for_the_poll(self):
        """All retries failed but broker qty is 0 -> the stop fired; don't alarm.

        The handler no longer unregisters the position and records a close of 0.0: that dropped
        a real loss from the ledger and from the daily-loss counter (invariant I4). It releases
        the position and leaves it registered, so the tracker poll books the stop hit with the
        stop's own fill and P&L. See test_close_single_booking.py for the booking itself.
        """
        tracker = _real_tracker()
        pos = _position()
        tracker.register(pos)
        h = harness(
            tracker=tracker,
            settings=_settings_stub(bracket_tp_exit_retries=2, bracket_retry_delay=0.0),
            send_order=AsyncMock(return_value=_fail()),
            fetch_open_position=AsyncMock(return_value=0),
        )
        # Flat is proven by a position-book row at quantity 0, not by a bare zero read.
        flat_book = AsyncMock(return_value=[{"symbol": "RELIANCE", "quantity": 0}])
        with h.stack, patch("signal_engine.engine.tracker.fetch_positionbook", flat_book):
            await _handle_exit(_exit_signal(tp_level="TP1"))
            assert not h.logged.has("EXIT FAILED ", level="ERROR")
            h.risk.record_close.assert_not_called()  # no 0.0 close; the poll books the real one
        assert tracker.find_position("RELIANCE", "ORB") is pos  # still tracked
        assert pos.exit_pending is False  # released, so the poll can book it

    @pytest.mark.asyncio
    async def test_exit_failure_with_open_position_alerts_and_allows_retry(self):
        """Broker still holds the position -> alert the trader and clear exit_pending."""
        tracker = _real_tracker()
        pos = _position()
        tracker.register(pos)
        h = harness(
            tracker=tracker,
            settings=_settings_stub(bracket_tp_exit_retries=1, bracket_retry_delay=0.0),
            send_order=AsyncMock(return_value=_fail("rejected")),
            fetch_open_position=AsyncMock(return_value=50),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
            assert h.logged.count("EXIT FAILED ", level="ERROR") == 1
        assert tracker.find_position("RELIANCE", "ORB") is pos
        assert pos.exit_pending is False


# --------------------------------------------------------------------------
# Exit path: partial exits
# --------------------------------------------------------------------------


class TestPartialExitEdges:
    @pytest.mark.asyncio
    async def test_invalid_remainder_converts_to_full_exit(self):
        """Defensive branch: a partial that leaves <=0 shares closes the trade instead."""
        tracker = _real_tracker()
        tracker.register(_position(quantity=1))
        h = harness(
            tracker=tracker,
            settings=_settings_stub(
                strategy_profiles={"ORB": {"tp_levels": {"TP1": 0.5}}},
            ),
            fetch_realised_pnl=AsyncMock(return_value=200.0),
        )
        with h.stack:
            # qty=1, 50% -> floor(0.5)=0 -> clamped to 1 -> equals quantity -> full exit
            await _handle_exit(_exit_signal(tp_level="TP1"))
        assert tracker.find_position("RELIANCE", "ORB") is None

    @pytest.mark.asyncio
    async def test_pinescript_exit_pct_overrides_config(self):
        """signal.exit_qty_pct is the source of truth over strategy_profiles."""
        tracker = _real_tracker()
        tracker.register(_position(quantity=100))
        h = harness(
            tracker=tracker,
            settings=_settings_stub(
                strategy_profiles={"ORB": {"tp_levels": {"TP1": 1.0}}},
            ),
            fetch_realised_pnl=AsyncMock(return_value=300.0),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1", exit_qty_pct=0.25))
            assert h.build_exit_order.call_args.kwargs["quantity"] == 25
        pos = tracker.find_position("RELIANCE", "ORB")
        assert pos is not None and pos.quantity == 75

    @pytest.mark.asyncio
    async def test_partial_exit_failed_sl_replacement_alerts(self):
        """Runner left unprotected after a failed SL re-place must raise an alert."""
        tracker = _real_tracker()
        tracker.register(_position(quantity=100))
        h = harness(
            tracker=tracker,
            fetch_realised_pnl=AsyncMock(return_value=300.0),
            place_sl_order=AsyncMock(return_value=_fail("sl rejected")),
        )
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1", exit_qty_pct=0.5))
            assert h.logged.count("position unprotected until TP1.5/time-exit", level="ERROR") == 1
        pos = tracker.find_position("RELIANCE", "ORB")
        assert pos is not None and pos.sl_order_id == ""


# --------------------------------------------------------------------------
# Entry path: pre-flight rejections
# --------------------------------------------------------------------------


class TestEntryPreflightRejections:
    @pytest.mark.asyncio
    async def test_be_series_symbol_rejected_for_mis(self):
        h = harness(_is_be_series=MagicMock(return_value=True))
        with h.stack:
            await _handle_entry(_entry_signal())
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_broker_mis_reject_list_short_circuits(self):
        h = harness(settings=_settings_stub(broker_mis_rejected={"RELIANCE"}))
        with h.stack:
            await _handle_entry(_entry_signal())
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_be_series_check_skipped_for_cnc(self):
        """T2T restriction only applies to MIS — CNC entries bypass the lookup."""
        h = harness(_is_be_series=MagicMock(return_value=True))
        with h.stack:
            await _handle_entry(_entry_signal(product="CNC"))
            h._is_be_series.assert_not_called()

    @pytest.mark.asyncio
    async def test_capital_below_floor_blocks_entry(self):
        h = harness(
            settings=_settings_stub(min_capital_for_entry=50000.0),
            fetch_available_capital=AsyncMock(return_value=20000.0),
        )
        with h.stack:
            await _handle_entry(_entry_signal())
            assert h.logged.count("Insufficient capital for new entry") == 1
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_zero_capital_aborts_without_notification(self):
        """Capital fetch failure is a log-only abort."""
        h = harness(fetch_available_capital=AsyncMock(return_value=0.0))
        with h.stack:
            await _handle_entry(_entry_signal())
            assert not h.logged.has("Insufficient capital for new entry")
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sizing_zero_rejects_entry(self):
        h = harness()
        h.risk.calculate_quantity.return_value = 0
        h.risk.get_sizing_capital.return_value = 100000.0
        with h.stack:
            await _handle_entry(_entry_signal())
            h.send_order.assert_not_awaited()


# --------------------------------------------------------------------------
# Entry path: margin handling
# --------------------------------------------------------------------------


class TestEntryMargin:
    @pytest.mark.asyncio
    async def test_margin_api_error_aborts_the_trade(self):
        from signal_engine.engine.main import MarginAPIError

        h = harness()
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = 10
        with h.stack:
            with patch(
                "signal_engine.engine.main.adjust_qty_for_margin",
                new=AsyncMock(side_effect=MarginAPIError("span down")),
            ):
                await _handle_entry(_entry_signal())
            assert h.logged.count("Margin API failed: span down", level="ERROR") == 1
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_margin_floor_rejects_when_qty_scales_to_zero(self):
        h = harness()
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = 10
        with h.stack:
            with patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock(return_value=0)):
                await _handle_entry(_entry_signal())
            assert h.logged.count("Insufficient capital after margin check") == 1
            h.send_order.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_margin_floor_rejection_leaves_a_declined_row(self):
        """Every other pre-order refusal writes a DECLINED row; this one used to leave none."""
        h = harness()
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = 10
        with h.stack:
            with (
                patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock(return_value=0)),
                patch("signal_engine.engine.main._decline", new=AsyncMock()) as decline,
            ):
                await _handle_entry(_entry_signal())
        decline.assert_awaited_once()
        assert decline.call_args.kwargs["stage"] == "margin"

    @pytest.mark.asyncio
    async def test_analyze_mode_skips_margin_check_entirely(self):
        h = harness(fetch_trading_mode=AsyncMock(return_value=("analyze", True)))
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = 10
        with h.stack:
            with patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock()) as adj:
                await _handle_entry(_entry_signal())
            adj.assert_not_awaited()
            h.send_order.assert_awaited()

    @pytest.mark.asyncio
    async def test_test_qty_cap_clamps_quantity(self):
        h = harness(settings=_settings_stub(test_qty_cap=3))
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = 50
        with h.stack:
            with patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock(return_value=50)):
                await _handle_entry(_entry_signal())
            assert h.build_order.call_args[0][1] == 3


# --------------------------------------------------------------------------
# Entry path: post-fill handling
# --------------------------------------------------------------------------


class TestEntryPostFill:
    def _sized(self, h, qty=10):
        h.risk.get_sizing_capital.return_value = 100000.0
        h.risk.calculate_quantity.return_value = qty
        return patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock(return_value=qty))

    @pytest.mark.asyncio
    async def test_bracket_sl_failure_alerts_but_keeps_position(self):
        tracker = _real_tracker()
        h = harness(
            tracker=tracker,
            send_bracket_legs=AsyncMock(return_value=(_fail("sl rejected"), None)),
        )
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
            assert h.logged.count("SL FAILED | RELIANCE [ORB]", level="ERROR") == 1
        assert tracker.find_position("RELIANCE", "ORB") is not None

    @pytest.mark.asyncio
    async def test_cnc_entry_skips_bracket_when_disabled(self):
        h = harness(settings=_settings_stub(bracket_cnc_sl_enabled=False))
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal(product="CNC"))
            h.send_bracket_legs.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_off_hours_analyze_mode_overrides_mis_to_cnc(self):
        h = harness(
            settings=_settings_stub(allow_off_hours_testing=True),
            fetch_trading_mode=AsyncMock(return_value=("analyze", True)),
        )
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal(product="MIS"))
            assert h.build_order.call_args.kwargs["product"] == "CNC"

    @pytest.mark.asyncio
    async def test_rejected_entry_order_notifies_and_tracks_nothing(self):
        tracker = _real_tracker()
        h = harness(tracker=tracker, send_order=AsyncMock(return_value=_fail("no funds")))
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
            assert h.logged.count("Order ERROR for RELIANCE [ORB]: no funds") == 1
        assert tracker.tracked_count == 0

    @pytest.mark.asyncio
    async def test_fill_price_unavailable_still_registers_position(self):
        tracker = _real_tracker()
        h = harness(tracker=tracker, fetch_order_fill_price=AsyncMock(return_value=None))
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
        pos = tracker.find_position("RELIANCE", "ORB")
        assert pos is not None and pos.fill_price == 0.0

    @pytest.mark.asyncio
    async def test_entry_timeout_with_broker_fill_is_recovered_and_tracked(self):
        """2026-09-24: NAUKRI/SOLARINDS both timed out client-side yet filled on the
        broker seconds later. A matching completed order in the orderbook must recover
        the position instead of leaving it orphaned (no SL, no tracking)."""
        tracker = _real_tracker()
        timeout_result = TradeResult(
            order_id="", status=OrderStatus.TIMEOUT, message="Request timed out"
        )
        # build_order is globally stubbed to _order_stub(): symbol=RELIANCE, action=SELL, qty=1.
        from datetime import datetime, timedelta

        from signal_engine.common.timeutils import IST

        matching_order = {
            "symbol": "RELIANCE",
            "action": "SELL",
            "quantity": 1,
            "order_status": "complete",
            "orderid": "RECOVERED1",
            # A readable stamp just after the send: required since 2026-10-26.
            "timestamp": (datetime.now(IST) + timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        h = harness(
            tracker=tracker,
            settings=_settings_stub(
                entry_timeout_recovery_attempts=2, entry_timeout_recovery_delay_seconds=0
            ),
            send_order=AsyncMock(return_value=timeout_result),
            fetch_orderbook=AsyncMock(return_value=[matching_order]),
        )
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
        # POLICY CHANGE (late-entry MVP): a matching completed order is reported as evidence, not
        # adopted: nothing is tracked and the entry stays an unresolved hold.
        from signal_engine.engine import order_reconcile as _oc

        pending = _oc.get_uncertain("ORB", "RELIANCE")
        try:
            assert tracker.find_position("RELIANCE", "ORB") is None
            assert pending is not None and "RECOVERED1" in pending.evidence
        finally:
            _oc.clear_uncertain("ORB", "RELIANCE")

    @pytest.mark.asyncio
    async def test_entry_timeout_with_no_broker_fill_is_treated_as_rejected(self):
        """No matching completed order in the orderbook -> genuine failure, unchanged
        behaviour: the rejection is logged, nothing tracked."""
        tracker = _real_tracker()
        timeout_result = TradeResult(
            order_id="", status=OrderStatus.TIMEOUT, message="Request timed out"
        )
        h = harness(
            tracker=tracker,
            settings=_settings_stub(
                entry_timeout_recovery_attempts=2, entry_timeout_recovery_delay_seconds=0
            ),
            send_order=AsyncMock(return_value=timeout_result),
            fetch_orderbook=AsyncMock(return_value=[]),
        )
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
            assert h.logged.count("Order TIMEOUT for RELIANCE") == 1
        assert tracker.tracked_count == 0

    @pytest.mark.asyncio
    async def test_entry_timeout_recovery_ignores_already_tracked_order_id(self):
        """A matching order id already owned by another tracked position must never be
        adopted a second time — guards against a same-quantity coincidence."""
        tracker = _real_tracker()
        tracker.register(
            _position(symbol="RELIANCE", strategy="BREAKOUT-PY", entry_order_id="ALREADY_TRACKED")
        )
        timeout_result = TradeResult(
            order_id="", status=OrderStatus.TIMEOUT, message="Request timed out"
        )
        # build_order is globally stubbed to _order_stub(): symbol=RELIANCE, action=SELL, qty=1.
        matching_order = {
            "symbol": "RELIANCE",
            "action": "SELL",
            "quantity": 1,
            "order_status": "complete",
            "orderid": "ALREADY_TRACKED",
        }
        h = harness(
            tracker=tracker,
            settings=_settings_stub(
                entry_timeout_recovery_attempts=1, entry_timeout_recovery_delay_seconds=0
            ),
            send_order=AsyncMock(return_value=timeout_result),
            fetch_orderbook=AsyncMock(return_value=[matching_order]),
        )
        with h.stack, self._sized(h):
            await _handle_entry(_entry_signal())
            assert h.logged.count("Order TIMEOUT for RELIANCE") == 1
        # still exactly the one pre-existing tracked position — no duplicate registered
        assert tracker.tracked_count == 1


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


class TestAdjustQtyForMargin:
    @pytest.mark.asyncio
    async def test_equity_within_margin_returns_full_qty(self):
        from signal_engine.engine.main import adjust_qty_for_margin

        sig = _entry_signal(exchange="NSE")
        with patch("signal_engine.engine.main.settings", _settings_stub(mis_margin_pct=0.20)):
            # 10 * 2500 * 0.20 = 5,000 <= 50,000
            assert await adjust_qty_for_margin(sig, 10, 50000.0) == 10

    @pytest.mark.asyncio
    async def test_equity_over_margin_is_binary_reject_not_scaled(self):
        """Equity never scales down — a part-sized position is not worth the costs."""
        from signal_engine.engine.main import adjust_qty_for_margin

        sig = _entry_signal(exchange="NSE")
        with patch("signal_engine.engine.main.settings", _settings_stub(mis_margin_pct=0.20)):
            # 100 * 2500 * 0.20 = 50,000 > 10,000
            assert await adjust_qty_for_margin(sig, 100, 10000.0) == 0

    @pytest.mark.asyncio
    async def test_derivatives_within_margin_returns_full_qty(self):
        from signal_engine.engine.main import adjust_qty_for_margin

        sig = _entry_signal(exchange="NFO")
        with (
            patch("signal_engine.engine.main.settings", _settings_stub()),
            patch("signal_engine.engine.main.fetch_margin", new=AsyncMock(return_value=8000.0)),
        ):
            assert await adjust_qty_for_margin(sig, 50, 20000.0) == 50

    @pytest.mark.asyncio
    async def test_derivatives_over_margin_scales_proportionally(self):
        """Unlike equity, derivatives DO scale down — margin is linear with qty."""
        from signal_engine.engine.main import adjust_qty_for_margin

        sig = _entry_signal(exchange="NFO")
        with (
            patch("signal_engine.engine.main.settings", _settings_stub()),
            patch("signal_engine.engine.main.fetch_margin", new=AsyncMock(return_value=40000.0)),
        ):
            # floor(50 * 10000 / 40000) = 12
            assert await adjust_qty_for_margin(sig, 50, 10000.0) == 12

    @pytest.mark.asyncio
    async def test_derivatives_margin_api_error_propagates(self):
        from signal_engine.engine.main import MarginAPIError, adjust_qty_for_margin

        sig = _entry_signal(exchange="NFO")
        with (
            patch("signal_engine.engine.main.settings", _settings_stub()),
            patch(
                "signal_engine.engine.main.fetch_margin",
                new=AsyncMock(side_effect=MarginAPIError("span down")),
            ),
        ):
            with pytest.raises(MarginAPIError):
                await adjust_qty_for_margin(sig, 50, 10000.0)


class TestResolveExitQty:
    def _resolve(self, signal, pos, settings=None):
        from signal_engine.engine.main import _resolve_exit_qty

        with patch("signal_engine.engine.main.settings", settings or _settings_stub()):
            return _resolve_exit_qty(signal, pos)

    def test_no_hint_anywhere_defaults_to_full_exit(self):
        pos = _position(quantity=50)
        assert self._resolve(_exit_signal(), pos) == (50, True)

    def test_pct_below_one_share_clamps_to_one(self):
        pos = _position(quantity=3)
        # floor(3 * 0.1) = 0 -> clamped to 1
        assert self._resolve(_exit_signal(exit_qty_pct=0.1), pos) == (1, False)

    def test_pct_at_or_above_full_qty_is_a_full_exit(self):
        pos = _position(quantity=2)
        # floor(2 * 0.9) = 1 -> partial; but 0.99 of 2 also floors to 1
        assert self._resolve(_exit_signal(exit_qty_pct=1.0), pos) == (2, True)

    def test_config_tp_levels_used_when_signal_has_no_pct(self):
        pos = _position(quantity=100)
        settings = _settings_stub(strategy_profiles={"ORB": {"tp_levels": {"TP1": 0.4}}})
        assert self._resolve(_exit_signal(tp_level="TP1"), pos, settings) == (40, False)

    def test_unknown_tp_level_in_config_falls_back_to_full_exit(self):
        pos = _position(quantity=100)
        settings = _settings_stub(strategy_profiles={"ORB": {"tp_levels": {"TP1": 0.4}}})
        assert self._resolve(_exit_signal(tp_level="TP9"), pos, settings) == (100, True)


class TestComputeNextTpEdges:
    def test_zero_r_distance_returns_none(self):
        from signal_engine.engine.main import compute_next_tp

        pos = _position(entry_price=2500.0, tp=2500.0)
        assert compute_next_tp(pos, "TP1") is None

    def test_tp2_returns_tp3(self):
        """TP2 -> TP3 at 3R: only reachable once TP2 becomes a partial exit under extended
        runner tiers (previously TP2 always closed the position outright)."""
        from signal_engine.engine.main import compute_next_tp

        pos = _position()  # entry=2500.0, tp=2540.0 -> R=40
        assert compute_next_tp(pos, "TP2") == ("TP3", 2620.0)

    def test_terminal_level_returns_none(self):
        from signal_engine.engine.main import compute_next_tp

        assert compute_next_tp(_position(), "TP3") is None

    def test_short_next_tp_is_below_entry(self):
        from signal_engine.engine.main import compute_next_tp

        pos = _position(direction=Direction.SHORT, entry_price=2500.0, tp=2460.0)
        label, price = compute_next_tp(pos, "TP1")
        assert label == "TP1.5"
        assert price == pytest.approx(2440.0)


class TestBeSeriesLookup:
    def test_db_error_fails_open_and_allows_the_trade(self):
        """A bad symtoken lookup must never silently block a valid trade."""
        from signal_engine.engine.main import _is_be_series

        with patch("signal_engine.engine.main.sqlite3.connect", side_effect=OSError("locked")):
            assert _is_be_series("RELIANCE", "NSE") is False


class TestSizingLogBranches:
    @pytest.mark.asyncio
    async def test_wide_sl_is_capped_for_sizing(self):
        """max_sl_pct_for_sizing caps the risk-per-share used in the sizing log."""
        h = harness(settings=_settings_stub(max_sl_pct_for_sizing=0.002))
        with h.stack:
            with patch("signal_engine.engine.main.adjust_qty_for_margin", new=AsyncMock(return_value=10)):
                # risk/share = 15.0, cap = 2500 * 0.002 = 5.0 -> capped
                await _handle_entry(_entry_signal())
            h.send_order.assert_awaited()


class TestPartialExitDefensiveGuard:
    @pytest.mark.asyncio
    async def test_non_positive_remainder_is_converted_to_a_full_exit(self):
        """Defensive branch: _resolve_exit_qty should never yield this, but if it does
        the position must be closed and unregistered rather than left with qty<=0."""
        tracker = _real_tracker()
        tracker.register(_position(quantity=10))
        h = harness(
            tracker=tracker,
            fetch_realised_pnl=AsyncMock(return_value=400.0),
            fetch_order_fill_price=AsyncMock(return_value=2540.0),
        )
        with h.stack:
            # Force the impossible combination: partial flag with a full-size qty
            with patch("signal_engine.engine.main._resolve_exit_qty", return_value=(10, False)):
                await _handle_exit(_exit_signal(tp_level="TP1"))
            h.risk.record_close.assert_called_once_with(
                pnl=400.0, strategy="ORB", symbol="RELIANCE"
            )
        assert tracker.find_position("RELIANCE", "ORB") is None
        assert tracker._day_trades == 1


class TestFullExitDayContext:
    """A full exit counts the closing trade in the day counters; a partial leg does not.

    The close notification that carried these counters was removed in November 2026; the
    counters themselves are unchanged.
    """

    @pytest.mark.asyncio
    async def test_winning_full_exit_counts_itself_in_day_context(self):
        tracker = _real_tracker()
        tracker.register(_position(quantity=50))
        h = harness(tracker=tracker, fetch_order_fill_price=AsyncMock(return_value=2518.0))
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
        assert tracker._day_trades == 1
        assert tracker._day_wins == 1
        assert tracker._day_losses == 0

    @pytest.mark.asyncio
    async def test_losing_full_exit_counts_itself_as_a_loss(self):
        tracker = _real_tracker()
        tracker.register(_position(quantity=50))
        h = harness(tracker=tracker, fetch_order_fill_price=AsyncMock(return_value=2492.0))
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1"))
        assert tracker._day_trades == 1
        assert tracker._day_losses == 1
        assert tracker._day_pnl == -400.0

    @pytest.mark.asyncio
    async def test_partial_exit_does_not_count_a_trade(self):
        """Only the final close counts; a partial leg banks P&L only."""
        tracker = _real_tracker()
        tracker.register(_position(quantity=100))
        h = harness(tracker=tracker, fetch_order_fill_price=AsyncMock(return_value=2506.0))
        with h.stack:
            await _handle_exit(_exit_signal(tp_level="TP1", exit_qty_pct=0.5))
        assert tracker._day_trades == 0
        assert tracker._day_pnl == 300.0
