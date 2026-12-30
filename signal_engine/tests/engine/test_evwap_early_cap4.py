"""EVWAP-EARLY-PY-CAP4: the baseline strategy plus at most 4 open positions per direction.

The variant is a second, independent paper book. Its one rule (runner.strategies
max_open_per_direction) is checked and claimed in main._entry_passes_risk_gates with no await in
between, counts this tag's tracked positions plus its in-flight and watched entries, and never
looks at another tag. Every other strategy, the baseline included, has no cap and no claim.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from signal_engine.engine import main
from signal_engine.common.config import ConfigError, RunnerStrategy, has_no_take_profit, settings
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.pipeline import pretrade, service, single_source
from signal_engine.pipeline.strategies.ema_vwap_early import EarlyDisplacementStrategy
from signal_engine.pipeline.trail_driver import TrailExitDriver
from signal_engine.engine.strategies import EVWAP_EARLY_PY, EVWAP_EARLY_PY_CAP4, REGISTRY
from signal_engine.tests.risk_fixtures import _engine
from signal_engine.tests.engine.test_main_characterization import (
    _entry_signal,
    _ok,
    _position,
    _settings_stub,
    harness,
)
from signal_engine.tests.common.test_pipeline_config import load
from signal_engine.tests.engine.test_time_exit_own_legs import _close
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker, _ladder_owns_exits

BASE, CAP4 = EVWAP_EARLY_PY, EVWAP_EARLY_PY_CAP4
SYMBOLS = [f"SYM{i:02d}" for i in range(20)]

TRAIL = {
    "signal_source": "python",
    "exit_plan": "trailing_stop",
    "exit_owner": "strategy",
    "paper_only": True,
    "supersedes_pine_tag": None,
    "paper_limits": "mode",
    "max_entries_per_direction_per_day": None,
}


@pytest.fixture(autouse=True)
def _no_leftover_claims():
    main._direction_claims.clear()
    yield
    main._direction_claims.clear()


def _shipped_config() -> dict:
    with open("signal_engine/config.yaml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# --------------------------------------------------------------------------
# (1) (2) registration, config and the unchanged baseline
# --------------------------------------------------------------------------


class TestRegistration:
    def test_both_tags_registered_paper_only_with_strategy_owned_exits(self):
        for tag in (BASE, CAP4):
            assert tag in REGISTRY and REGISTRY[tag].tradeable is False
            assert REGISTRY[tag].channel_base is None
            entry = settings.runner.strategies[tag]
            assert (entry.signal_source, entry.exit_plan, entry.exit_owner) == (
                "python",
                "trailing_stop",
                "strategy",
            )
            assert entry.paper_only is True
        single_source.check_consistency(settings.runner, REGISTRY.keys())

    def test_factory_builds_each_with_identical_default_parameters(self):
        base = service.STRATEGY_FACTORIES[BASE]()
        cap4 = service.STRATEGY_FACTORIES[CAP4]()
        assert isinstance(base, EarlyDisplacementStrategy) and isinstance(
            cap4, EarlyDisplacementStrategy
        )
        assert (base.name, cap4.name) == (BASE, CAP4)
        assert cap4.params == base.params
        assert cap4.warmup_sessions == base.warmup_sessions
        assert cap4.entry_window_min == base.entry_window_min
        assert (
            service.STRATEGY_FACTORIES[BASE] is EarlyDisplacementStrategy
        )  # baseline factory untouched
        assert CAP4 not in service.SPEC_BOUND_TAGS

    def test_live_mode_does_not_start_cap4(self):
        kept = service._without_live_paper_only(settings.runner, "live")
        assert CAP4 not in kept.strategies and BASE not in kept.strategies
        assert CAP4 in service._without_live_paper_only(settings.runner, "analyze").strategies

    def test_paper_only_is_also_enforced_per_signal_by_the_sink(self):
        sink = service.build_sink(settings.runner, CAP4, AsyncMock())
        assert sink.paper_only is True


class TestBaselineUnchanged:
    def test_cap4_block_is_the_baseline_block_plus_the_cap_only(self):
        now = _shipped_config()
        base, cap4 = now["runner"]["strategies"][BASE], dict(now["runner"]["strategies"][CAP4])
        assert cap4.pop("max_open_per_direction") == 4
        assert cap4 == base
        assert now["strategy_profiles"][CAP4] == now["strategy_profiles"][BASE]
        assert now["strategy_profiles"][CAP4]["min_sl_pct"] == 0.004
        loaded_base = settings.runner.strategies[BASE]
        loaded_cap4 = settings.runner.strategies[CAP4]
        assert loaded_cap4.max_open_per_direction == 4
        assert replace(loaded_cap4, max_open_per_direction=None) == loaded_base

    def test_other_strategies_have_no_cap(self):
        for tag, entry in settings.runner.strategies.items():
            if tag != CAP4:
                assert entry.max_open_per_direction is None, tag


class TestConfigKey:
    def _with(self, **over):
        def mutate(runner):
            runner["strategies"][CAP4] = {**TRAIL, **over}

        return mutate

    def test_absent_key_means_no_cap(self, tmp_path, monkeypatch):
        entry = load(tmp_path, monkeypatch, self._with()).runner.strategies[CAP4]
        assert entry.max_open_per_direction is None

    def test_null_means_no_cap(self, tmp_path, monkeypatch):
        entry = load(
            tmp_path, monkeypatch, self._with(max_open_per_direction=None)
        ).runner.strategies[CAP4]
        assert entry.max_open_per_direction is None

    def test_whole_number_loads(self, tmp_path, monkeypatch):
        entry = load(tmp_path, monkeypatch, self._with(max_open_per_direction=4)).runner.strategies[
            CAP4
        ]
        assert entry.max_open_per_direction == 4

    @pytest.mark.parametrize("bad", [0, -1, 2.5, "4", True])
    def test_bad_values_are_rejected(self, tmp_path, monkeypatch, bad):
        with pytest.raises(ConfigError, match="max_open_per_direction"):
            load(tmp_path, monkeypatch, self._with(max_open_per_direction=bad))


# --------------------------------------------------------------------------
# Entry harness
# --------------------------------------------------------------------------


def _runner_settings(cap=4):
    return SimpleNamespace(
        strategies={
            BASE: RunnerStrategy("python", "trailing_stop", "strategy"),
            CAP4: RunnerStrategy("python", "trailing_stop", "strategy", max_open_per_direction=cap),
            "ORB-PY": RunnerStrategy("python", "orb_tp1_tp15", "targets"),
        }
    )


def _harness(tracker=None, **stubs):
    h = harness(settings=_settings_stub(runner=_runner_settings()), tracker=tracker, **stubs)
    h.declined = h.stack.enter_context(patch("signal_engine.engine.main.save_declined", MagicMock()))
    return h


def _sig(symbol, strategy=CAP4, direction=Direction.LONG):
    if direction == Direction.LONG:
        return _entry_signal(strategy=strategy, symbol=symbol, direction=direction)
    return _entry_signal(
        strategy=strategy, symbol=symbol, direction=direction, sl=2515.0, tp=2460.0
    )


def _cap_declines(h) -> list[str]:
    return [
        c.kwargs["reason"]
        for c in h.declined.call_args_list
        if "same-direction position limit" in c.kwargs.get("reason", "")
    ]


def _tracked(tracker, strategy, direction):
    return {
        p.symbol
        for p in tracker.tracked_positions()
        if p.strategy == strategy and p.direction == direction
    }


def _hold(h, symbol, strategy=CAP4, direction=Direction.LONG):
    h.tracker.register(_position(symbol=symbol, strategy=strategy, direction=direction))


# --------------------------------------------------------------------------
# (3) the cap on open positions
# --------------------------------------------------------------------------


class TestOpenPositionCap:
    @pytest.mark.asyncio
    async def test_fifth_long_is_refused_with_four_long_open(self):
        h = _harness()
        for s in SYMBOLS[:4]:
            _hold(h, s)
        with h.stack:
            await main._handle_entry(_sig(SYMBOLS[4]))
        h.send_order.assert_not_awaited()
        reasons = _cap_declines(h)
        assert len(reasons) == 1 and "4 of 4 LONG" in reasons[0]
        assert h.declined.call_args.kwargs["stage"] == "risk_gates"
        assert main._direction_claims == {}

    @pytest.mark.asyncio
    async def test_fifth_short_is_refused_with_four_short_open(self):
        h = _harness()
        for s in SYMBOLS[:4]:
            _hold(h, s, direction=Direction.SHORT)
        with h.stack:
            await main._handle_entry(_sig(SYMBOLS[4], direction=Direction.SHORT))
        h.send_order.assert_not_awaited()
        assert "4 of 4 SHORT" in _cap_declines(h)[0]

    @pytest.mark.asyncio
    async def test_four_long_and_four_short_coexist(self):
        h = _harness(send_order=AsyncMock(side_effect=[_ok(f"E{i}") for i in range(8)]))
        with h.stack:
            for s in SYMBOLS[:4]:
                await main._handle_entry(_sig(s))
            for s in SYMBOLS[4:8]:
                await main._handle_entry(_sig(s, direction=Direction.SHORT))
        assert h.send_order.await_count == 8 and _cap_declines(h) == []
        assert len(_tracked(h.tracker, CAP4, Direction.LONG)) == 4
        assert len(_tracked(h.tracker, CAP4, Direction.SHORT)) == 4
        assert main._direction_claims == {}

    @pytest.mark.asyncio
    async def test_closing_one_frees_a_slot(self):
        h = _harness(send_order=AsyncMock(return_value=_ok("E9")))
        for s in SYMBOLS[:4]:
            _hold(h, s)
        with h.stack:
            await main._handle_entry(_sig(SYMBOLS[4]))
            assert h.send_order.await_count == 0
            h.tracker.unregister(SYMBOLS[0], CAP4)
            await main._handle_entry(_sig(SYMBOLS[5]))
        assert h.send_order.await_count == 1
        assert SYMBOLS[5] in _tracked(h.tracker, CAP4, Direction.LONG)

    @pytest.mark.asyncio
    async def test_restored_positions_count(self):
        """A leg restored after a restart is a tracked position: it counts like any other."""
        h = _harness()
        for s in SYMBOLS[:4]:
            h.tracker.register(
                _position(symbol=s, strategy=CAP4, entry_order_id="", sl_order_id="SLR")
            )
        with h.stack:
            await main._handle_entry(_sig(SYMBOLS[4]))
        h.send_order.assert_not_awaited()


# --------------------------------------------------------------------------
# (4) in-flight, claimed and watched entries count; every ending releases the claim
# --------------------------------------------------------------------------


class _Gate:
    """send_order that holds every order in flight until released, then answers `result`."""

    def __init__(self, result):
        self.result = result
        self.release = asyncio.Event()
        self.in_flight = 0

    async def send(self, _order):
        self.in_flight += 1
        await self.release.wait()
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class TestInFlightEntries:
    @pytest.mark.asyncio
    async def test_in_flight_entries_count_and_the_fifth_is_declined_not_queued(self):
        gate = _Gate(TradeResult(status=OrderStatus.REJECTED, message="margin"))
        h = _harness(send_order=AsyncMock(side_effect=gate.send))
        with h.stack:
            tasks = [asyncio.create_task(main._handle_entry(_sig(s))) for s in SYMBOLS[:4]]
            while gate.in_flight < 4:
                await asyncio.sleep(0)
            assert len(main._direction_claims) == 4
            await main._handle_entry(_sig(SYMBOLS[4]))
            assert len(_cap_declines(h)) == 1
            gate.release.set()
            await asyncio.gather(*tasks)
            # every refused dispatch released its claim, and the declined signal was never sent
            assert main._direction_claims == {}
            assert h.send_order.await_count == 4
            await main._handle_entry(_sig(SYMBOLS[5]))
        assert h.send_order.await_count == 5

    @pytest.mark.asyncio
    async def test_a_send_that_raises_releases_the_claim(self):
        gate = _Gate(RuntimeError("network"))
        gate.release.set()
        h = _harness(send_order=AsyncMock(side_effect=gate.send))
        with h.stack, pytest.raises(RuntimeError):
            await main._handle_entry(_sig(SYMBOLS[0]))
        assert main._direction_claims == {}

    @pytest.mark.asyncio
    async def test_claim_is_held_until_the_position_is_registered(self):
        """Between the order's acceptance and tracker.register (stop placement, fill read) the
        entry must still count: the claim is released only after _establish_position returns."""
        seen = []

        async def _bracket(*_a, **_kw):
            seen.append(len(main._same_direction_symbols(CAP4, Direction.LONG)))
            return "SL1"

        h = _harness(send_order=AsyncMock(return_value=_ok("E1")))
        with h.stack, patch("signal_engine.engine.main._place_entry_bracket", _bracket):
            await main._handle_entry(_sig(SYMBOLS[0]))
        assert seen == [1]
        assert main._direction_claims == {}
        assert _tracked(h.tracker, CAP4, Direction.LONG) == {SYMBOLS[0]}

    def test_watched_entry_counts_until_its_hold_is_cleared(self):
        h = _harness()
        with h.stack:
            for s in SYMBOLS[:4]:
                main._hold_watched_entry_slot(_sig(s))
            assert len(main._same_direction_symbols(CAP4, Direction.LONG)) == 4
            # timed-out entry found absent / never filled / dropped: the hold is cleared
            main._clear_unresolved(CAP4, SYMBOLS[0])
            assert len(main._same_direction_symbols(CAP4, Direction.LONG)) == 3
            main._clear_unresolved(CAP4, SYMBOLS[0])  # idempotent
            assert len(main._same_direction_symbols(CAP4, Direction.LONG)) == 3

    @pytest.mark.asyncio
    async def test_watched_entries_block_a_new_entry(self):
        h = _harness()
        with h.stack:
            for s in SYMBOLS[:4]:
                main._hold_watched_entry_slot(_sig(s))
            await main._handle_entry(_sig(SYMBOLS[4]))
        h.send_order.assert_not_awaited()
        assert len(_cap_declines(h)) == 1

    @pytest.mark.asyncio
    async def test_late_fill_adoption_keeps_the_slot_until_registered(self):
        """A watched entry found filled is adopted: the watch claim is released and the adoption
        claim taken with no await in between, and released once the position is tracked."""
        seen = []

        async def _establish(signal, *_a, **_kw):
            seen.append(main._same_direction_symbols(CAP4, Direction.LONG))
            h.tracker.register(_position(symbol=signal.symbol, strategy=CAP4))
            return True

        h = _harness()
        sig = _sig(SYMBOLS[0])
        pending = SimpleNamespace(
            strategy=CAP4,
            symbol=SYMBOLS[0],
            signal=sig,
            order=MagicMock(quantity=10),
            action="BUY",
            quantity=10,
        )
        with h.stack, patch("signal_engine.engine.main._establish_position", _establish), patch(
            "signal_engine.engine.order_reconcile.LATE_ADOPTION_ENABLED", True  # gated path, off in production
        ):
            main._hold_watched_entry_slot(sig)
            main._clear_unresolved(CAP4, SYMBOLS[0])
            await main._adopt_untracked_entry(pending, "E1")
        assert seen == [{SYMBOLS[0]}]
        assert main._direction_claims == {}
        assert _tracked(h.tracker, CAP4, Direction.LONG) == {SYMBOLS[0]}

    @pytest.mark.asyncio
    async def test_failed_adoption_releases_its_claim(self):
        h = _harness()
        sig = _sig(SYMBOLS[0])
        pending = SimpleNamespace(
            strategy=CAP4,
            symbol=SYMBOLS[0],
            signal=sig,
            order=MagicMock(quantity=10),
            action="BUY",
            quantity=10,
        )
        with (
            h.stack,
            patch(
                "signal_engine.engine.main._establish_position", AsyncMock(side_effect=RuntimeError("x"))
            ),
        ):
            await main._adopt_untracked_entry(pending, "E1")
        assert main._direction_claims == {}


# --------------------------------------------------------------------------
# (5) many signals at once: never more than 4 admitted
# --------------------------------------------------------------------------


class TestConcurrentSignals:
    N = 16

    async def _burst(self, direction):
        barrier = asyncio.Barrier(self.N)

        async def _at_barrier(_signal):
            # Every signal is held here, just before the risk gates, until all N have arrived,
            # so they all check the cap in the same scheduling round.
            await barrier.wait()
            return False

        gate = _Gate(_ok("E"))
        h = _harness(send_order=AsyncMock(side_effect=gate.send))
        with h.stack, patch("signal_engine.engine.main._entry_rejected_by_trade_policy", _at_barrier):
            tasks = [
                asyncio.create_task(main._handle_entry(_sig(s, direction=direction)))
                for s in SYMBOLS[: self.N]
            ]
            for _ in range(200):
                await asyncio.sleep(0)
            peak_claims = len(main._direction_claims)
            gate.release.set()
            await asyncio.gather(*tasks)
        return h, peak_claims

    @pytest.mark.asyncio
    @pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
    async def test_sixteen_simultaneous_signals_admit_exactly_four(self, direction):
        h, peak_claims = await self._burst(direction)
        assert peak_claims == 4
        assert h.send_order.await_count == 4
        assert len(_cap_declines(h)) == self.N - 4
        assert len(_tracked(h.tracker, CAP4, direction)) == 4
        assert main._direction_claims == {}


# --------------------------------------------------------------------------
# (6) tag isolation of the cap
# --------------------------------------------------------------------------


class TestCapIsolation:
    @pytest.mark.asyncio
    async def test_baseline_positions_do_not_count_toward_cap4(self):
        h = _harness(send_order=AsyncMock(return_value=_ok("E1")))
        for s in SYMBOLS[:6]:
            _hold(h, s, strategy=BASE)
        with h.stack:
            await main._handle_entry(_sig(SYMBOLS[10]))
        assert h.send_order.await_count == 1 and _cap_declines(h) == []

    @pytest.mark.asyncio
    async def test_cap4_positions_do_not_limit_the_baseline(self):
        h = _harness(send_order=AsyncMock(side_effect=[_ok(f"E{i}") for i in range(6)]))
        for s in SYMBOLS[:4]:
            _hold(h, s)
        with h.stack:
            for s in SYMBOLS[10:16]:
                await main._handle_entry(_sig(s, strategy=BASE))
        assert h.send_order.await_count == 6 and _cap_declines(h) == []
        assert main._direction_claims == {}  # the baseline never takes a claim

    @pytest.mark.asyncio
    async def test_same_symbol_held_by_both_tags(self):
        h = _harness(send_order=AsyncMock(return_value=_ok("E1")))
        _hold(h, "RELIANCE", strategy=BASE)
        with h.stack:
            await main._handle_entry(_sig("RELIANCE"))
            assert main._same_direction_symbols(BASE, Direction.LONG) == {"RELIANCE"}
            assert main._same_direction_symbols(CAP4, Direction.LONG) == {"RELIANCE"}
            h.tracker.unregister("RELIANCE", BASE)  # the baseline closes; CAP4's leg is untouched
            assert main._same_direction_symbols(CAP4, Direction.LONG) == {"RELIANCE"}
        assert h.send_order.await_count == 1
        assert h.tracker.find_position("RELIANCE", CAP4) is not None

    def test_symbol_and_sector_limits_are_per_tag(self):
        """max_positions_per_symbol (1 here) does not stop the other tag taking the symbol."""
        engine = _engine(max_positions_per_symbol=1, max_positions_per_sector=1)
        engine.record_trade(strategy=BASE, symbol="HDFCBANK")
        assert not engine.can_trade_symbol("HDFCBANK", BASE)
        assert engine.can_trade_symbol("HDFCBANK", CAP4)
        assert engine.can_trade_sector("SBIN", CAP4)
        engine.reserve_entry("t", CAP4, "HDFCBANK")
        assert not engine.can_trade_symbol("HDFCBANK", CAP4)
        assert engine.check_exposure(BASE)

    @pytest.mark.asyncio
    async def test_cap_absent_for_other_strategies(self):
        h = _harness(send_order=AsyncMock(side_effect=[_ok(f"E{i}") for i in range(8)]))
        for s in SYMBOLS[:8]:
            _hold(h, s, strategy="ORB-PY")
        with h.stack:
            for s in SYMBOLS[10:18]:
                await main._handle_entry(_sig(s, strategy="ORB-PY"))
        assert h.send_order.await_count == 8 and _cap_declines(h) == []
        assert main._direction_claims == {}


# --------------------------------------------------------------------------
# (7) tracker, exits, trailing and reporting stay per tag on a shared symbol
# --------------------------------------------------------------------------


class TestExitIsolation:
    def test_tracker_stands_down_for_both(self):
        assert _ladder_owns_exits(settings, BASE) and _ladder_owns_exits(settings, CAP4)

    def test_no_take_profit_and_same_price_band_and_stop_floor(self):
        from signal_engine.intake.validator import _min_sl_pct_for

        assert has_no_take_profit(CAP4)
        assert pretrade.price_band(CAP4) == pretrade.price_band(BASE)
        assert _min_sl_pct_for(CAP4) == _min_sl_pct_for(BASE) == 0.004

    def test_cap4_gets_its_own_trail_driver_on_a_shared_symbol(self):
        tracker = PositionTracker(_make_engine())
        tracker.register(_make_position(symbol="RELIANCE", strategy=BASE, quantity=40))
        drivers = {}
        for tag in (BASE, CAP4):
            drivers[tag] = service.build_exits(
                settings.runner,
                tag,
                tracker,
                None,
                strategy=service.STRATEGY_FACTORIES[tag](),
                context=object(),
                manage_until_min=service.manage_until_min(14, 45),
            )
        assert isinstance(drivers[CAP4], TrailExitDriver) and drivers[CAP4].strategy == CAP4
        assert drivers[BASE].strategy == BASE
        assert drivers[BASE].holds("RELIANCE") and not drivers[CAP4].holds("RELIANCE")
        tracker.register(_make_position(symbol="RELIANCE", strategy=CAP4, quantity=25))
        assert drivers[CAP4].holds("RELIANCE")
        tracker.unregister("RELIANCE", BASE)
        assert (
            drivers[CAP4].holds("RELIANCE")
            and tracker.find_position("RELIANCE", CAP4).quantity == 25
        )

    @pytest.mark.asyncio
    async def test_time_exit_closes_only_cap4s_own_quantity_on_a_shared_symbol(self):
        tracker = PositionTracker(_make_engine())
        tracker.register(_make_position(symbol="RELIANCE", strategy=BASE, quantity=40))
        tracker.register(_make_position(symbol="RELIANCE", strategy=CAP4, quantity=25))
        send, close_all, _ = await _close(tracker, CAP4, {"RELIANCE"}, net=65)
        close_all.assert_not_awaited()
        order, pos = send.await_args.args
        assert pos.strategy == CAP4 and order.quantity == 25 and order.strategy_tag == CAP4

    def test_reporting_keys_differ(self):
        from signal_engine.analysis import evwap_early_report

        assert evwap_early_report.TAG == BASE  # the baseline report never reads CAP4 rows
        assert f"{CAP4.lower()}_diagnostics" != f"{BASE.lower()}_diagnostics"
