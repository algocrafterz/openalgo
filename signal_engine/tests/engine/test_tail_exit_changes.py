"""BREAKINGTRADE-TAIL exit changes (2026-12-30): 50% at TP1, runner stop at the plan entry, no
no-progress MAIN gate (loss-cut kept). Every other strategy must behave exactly as before."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.common import config as cfgmod
from signal_engine.common.config import (
    ConfigError,
    _parse_strategy_profiles,
    multi_tp_active,
    no_progress_main_gate_applies,
    runner_sl_buffer,
    settings,
    tp2_r_for,
)
from signal_engine.engine.main import _finalize_partial_exit, _replace_runner_sl, _resolve_exit_qty
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import BookEntry, PositionTracker

_IST = timezone(timedelta(hours=5, minutes=30))
TAIL = "BREAKINGTRADE-TAIL"


def _pos(qty, strategy=TAIL, direction=Direction.LONG, entry=500.0, risk=5.0):
    sign = 1 if direction == Direction.LONG else -1
    pos = MagicMock()
    pos.symbol, pos.strategy, pos.exchange, pos.product = "SBIN", strategy, "NSE", "MIS"
    pos.quantity = qty
    pos.entry_price = entry
    pos.tp = entry + sign * risk
    pos.sl = entry - sign * risk
    pos.direction = direction
    pos.sl_order_id = "SL1"
    pos.context = {"source": "tail_watch", "tpo": "B", "tail_side": "buy"}
    pos.realized_pnl = 0.0
    pos.exit_types = []
    return pos


class TestConfig:
    def test_real_config_tail_only(self):
        assert settings.strategy_profiles[TAIL]["tp_levels"] == {"TP1": 0.5}
        assert no_progress_main_gate_applies(settings, TAIL) is False
        assert runner_sl_buffer(settings, TAIL) == 1.0
        for name, profile in settings.strategy_profiles.items():
            if name == TAIL:
                continue
            assert "no_progress_main_gate_enabled" not in profile, name
            assert "tp1_runner_sl_buffer" not in profile, name
            assert no_progress_main_gate_applies(settings, name) is True
            assert runner_sl_buffer(settings, name) == settings.tp1_runner_sl_buffer
        assert settings.no_progress_loss_cut_enabled is True
        assert settings.no_progress_check_after_minutes == 90  # global value unchanged

    @pytest.mark.parametrize("bad", ["false", 0, None, "no"])
    def test_main_gate_switch_must_be_a_boolean(self, bad):
        with pytest.raises(ConfigError, match="no_progress_main_gate_enabled"):
            _parse_strategy_profiles(
                {"strategy_profiles": {"X": {"product": "MIS", "no_progress_main_gate_enabled": bad}}}
            )

    @pytest.mark.parametrize("bad", [-0.1, 1.5, "1", True, None])
    def test_runner_buffer_must_be_a_fraction(self, bad):
        with pytest.raises(ConfigError, match="tp1_runner_sl_buffer"):
            _parse_strategy_profiles(
                {"strategy_profiles": {"X": {"product": "MIS", "tp1_runner_sl_buffer": bad}}}
            )

    def test_absent_keys_inherit(self):
        out = _parse_strategy_profiles({"strategy_profiles": {"X": {"product": "MIS"}}})
        assert "no_progress_main_gate_enabled" not in out["X"]
        assert "tp1_runner_sl_buffer" not in out["X"]


class TestPartialQuantity:
    """exit = floor(qty x 0.5), at least 1; an exit that would take everything is a full exit."""

    @staticmethod
    def _resolve(qty):
        signal = SimpleNamespace(exit_qty_pct=0.5, strategy=TAIL, tp_level="TP1")
        return _resolve_exit_qty(signal, _pos(qty))

    @pytest.mark.parametrize(
        "qty, exit_qty, full",
        [(1, 1, True), (2, 1, False), (3, 1, False), (4, 2, False), (5, 2, False), (7, 3, False)],
    )
    def test_odd_lots(self, qty, exit_qty, full):
        assert self._resolve(qty) == (exit_qty, full)

    def test_never_oversells_never_orphans_over_1_to_500(self):
        for qty in range(1, 501):
            exit_qty, full = self._resolve(qty)
            remaining = qty - exit_qty
            assert 1 <= exit_qty <= qty
            if full:
                assert qty == 1 and remaining == 0  # whole position gone, nothing left behind
            else:
                assert remaining >= 1 and remaining >= exit_qty  # runner is the larger half

    def test_poller_sends_50_percent_for_the_real_profile(self):
        from signal_engine.analysis.breakingtrade import tp_watch

        levels, split = tp_watch._levels_for(TAIL)
        assert levels == ("TP1",)
        assert tp_watch._exit_qty_pct_of_remaining(split, 0) == 50.0


class TestRunnerStop:
    @staticmethod
    async def _run(pos, strategy_profiles=None):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings") as st,
        ):
            st.bracket_enabled = True
            st.tp1_runner_sl_buffer = settings.tp1_runner_sl_buffer
            st.use_extended_runner_tiers = settings.use_extended_runner_tiers
            st.strategy_profiles = strategy_profiles or settings.strategy_profiles
            await _replace_runner_sl(pos, pos.quantity, "TP1")
        return place

    @pytest.mark.asyncio
    async def test_tail_long_runner_stop_is_the_entry(self):
        pos = _pos(3)
        place = await self._run(pos)
        assert place.call_args.kwargs["sl_price"] == pytest.approx(500.0)
        assert place.call_args.kwargs["quantity"] == 3
        assert pos.sl == pytest.approx(500.0)

    @pytest.mark.asyncio
    async def test_tail_short_runner_stop_is_the_entry(self):
        # multi_tp_sides (2027-01-01) turns the short's runner stop off in the real config; with
        # the key absent a short still gets it (the stop arithmetic is unchanged).
        pos = _pos(3, direction=Direction.SHORT)
        profiles = dict(settings.strategy_profiles)
        profiles[TAIL] = {k: v for k, v in profiles[TAIL].items() if k != "multi_tp_sides"}
        place = await self._run(pos, strategy_profiles=profiles)
        assert place.call_args.kwargs["sl_price"] == pytest.approx(500.0)

    @pytest.mark.asyncio
    async def test_another_strategy_keeps_the_global_buffer(self):
        pos = _pos(3, strategy="BREAKINGTRADE-RI")
        place = await self._run(pos)
        assert place.call_args.kwargs["sl_price"] == pytest.approx(505.0 - 0.3 * 5.0)  # 503.5

    @pytest.mark.asyncio
    async def test_stop_is_replaced_for_the_remaining_quantity(self):
        pos = _pos(5)
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings") as st,
        ):
            st.bracket_enabled = True
            st.tp1_runner_sl_buffer = settings.tp1_runner_sl_buffer
            st.use_extended_runner_tiers = settings.use_extended_runner_tiers
            st.strategy_profiles = settings.strategy_profiles
            await _finalize_partial_exit(pos, "TP1", 2, 3, 10.0, 500.0, 20)
        assert pos.quantity == 3
        assert place.call_args.kwargs["quantity"] == 3
        assert place.call_args.kwargs["sl_price"] == pytest.approx(500.0)
        assert pos.sl_order_id == "SL9"


class TestRemainderExitsAtTimeExit:
    @pytest.mark.asyncio
    async def test_time_exit_closes_exactly_the_remaining_quantity(self):
        tracker = PositionTracker(_make_engine())
        pos = _make_position(symbol="SBIN", strategy=TAIL, quantity=5)
        tracker.register(pos)
        pos.quantity = 3  # after the 2-share partial at TP1
        with patch("signal_engine.engine.tracker.fetch_net_position", new_callable=AsyncMock, return_value=3):
            qty = await tracker._own_close_qty(tracker._key(pos.symbol, pos.strategy), pos)
        assert qty == 3

    def test_tail_has_no_own_eod_time_so_the_global_1445_applies(self):
        assert "time_exit_hour" not in settings.strategy_profiles[TAIL]
        assert (settings.time_exit_hour, settings.time_exit_minute) == (14, 45)


def _np(tracker, pos, minutes, progress_ltp):
    pos.entry_time = datetime.now(_IST) - timedelta(minutes=minutes)
    gates = tracker._no_progress_gates(settings)
    return tracker._evaluate_no_progress(
        pos, datetime.now(_IST), gates, {pos.symbol: BookEntry(1, progress_ltp)}, settings
    )


class TestNoProgressMainGate:
    """entry 500, TP1 505 (R = 5). progress = (ltp - 500) / 5."""

    @staticmethod
    def _tracked(strategy):
        tracker = PositionTracker(_make_engine())
        pos = _make_position(
            symbol="SBIN", strategy=strategy, entry_price=500.0, fill_price=500.0, sl=495.0, tp=505.0
        )
        tracker.register(pos)
        return tracker, pos

    def test_other_strategy_main_gate_fires_at_90_minutes(self):
        tracker, pos = self._tracked("BREAKINGTRADE-RI")
        fired = _np(tracker, pos, 100, 500.5)  # progress 0.10 < 0.20
        assert fired is not None and fired[5] == "main"

    def test_tail_main_gate_does_not_fire_at_100_minutes(self):
        tracker, pos = self._tracked(TAIL)
        assert _np(tracker, pos, 100, 500.5) is None
        assert _np(tracker, pos, 100, 499.0) is None  # progress -0.2: neither gate

    def test_tail_loss_cut_still_fires_after_20_minutes(self):
        tracker, pos = self._tracked(TAIL)
        fired = _np(tracker, pos, 25, 495.5)  # progress -0.90 < -0.80
        assert fired is not None and fired[5] == "loss-cut"
        assert _np(tracker, pos, 10, 495.5) is None  # under the 20 minute minimum age

    def test_tail_loss_cut_still_fires_late(self):
        tracker, pos = self._tracked(TAIL)
        fired = _np(tracker, pos, 120, 495.5)
        assert fired is not None and fired[5] == "loss-cut"

    def test_other_strategy_loss_cut_unchanged(self):
        tracker, pos = self._tracked("ORB")
        fired = _np(tracker, pos, 25, 495.5)
        assert fired is not None and fired[5] == "loss-cut"

    def test_gate_list_is_not_mutated(self):
        tracker, pos = self._tracked(TAIL)
        before = tracker._no_progress_gates(settings)
        _np(tracker, pos, 100, 500.5)
        assert [g[2] for g in tracker._no_progress_gates(settings)] == [g[2] for g in before]
        assert "main" in [g[2] for g in before]


def _cfg(**overrides):
    """A settings stand-in whose tail profile is the real one with `overrides` applied."""
    profile = dict(settings.strategy_profiles[TAIL], **overrides)
    profiles = dict(settings.strategy_profiles, **{TAIL: profile})
    return SimpleNamespace(
        strategy_profiles=profiles,
        tp1_runner_sl_buffer=settings.tp1_runner_sl_buffer,
        use_extended_runner_tiers=settings.use_extended_runner_tiers,
        bracket_enabled=True,
    )


class TestMultiTpSwitchLoader:
    def test_real_config_has_the_switch_on_and_tp2_off(self):
        assert settings.strategy_profiles[TAIL]["multi_tp_enabled"] is True
        assert "tp2_r" not in settings.strategy_profiles[TAIL]  # null = off
        assert multi_tp_active(settings, TAIL) is True
        assert tp2_r_for(settings, TAIL) is None

    def test_no_other_profile_carries_the_switch(self):
        for name, profile in settings.strategy_profiles.items():
            if name != TAIL:
                assert "multi_tp_enabled" not in profile and "tp2_r" not in profile, name
                assert multi_tp_active(settings, name) is True

    @pytest.mark.parametrize("bad", ["true", "false", 0, 1, None])
    def test_switch_must_be_a_real_bool(self, bad):
        with pytest.raises(ConfigError, match="multi_tp_enabled"):
            _parse_strategy_profiles({"strategy_profiles": {TAIL: {"product": "MIS", "multi_tp_enabled": bad}}})

    def test_switch_is_required_for_tail(self):
        with pytest.raises(ConfigError, match="multi_tp_enabled"):
            _parse_strategy_profiles({"strategy_profiles": {TAIL: {"product": "MIS"}}})

    @pytest.mark.parametrize("value", [True, False])
    def test_switch_is_stored(self, value):
        out = _parse_strategy_profiles(
            {"strategy_profiles": {TAIL: {"product": "MIS", "multi_tp_enabled": value}}}
        )
        assert out[TAIL]["multi_tp_enabled"] is value

    def test_switch_and_tp2_are_rejected_on_other_strategies(self):
        for key, val in (("multi_tp_enabled", True), ("tp2_r", 2.0)):
            with pytest.raises(ConfigError, match=key):
                _parse_strategy_profiles({"strategy_profiles": {"ORB": {"product": "MIS", key: val}}})

    @pytest.mark.parametrize("bad", [1.0, 0.5, 11, "2", True])
    def test_tp2_r_must_be_a_multiple_above_one(self, bad):
        with pytest.raises(ConfigError, match="tp2_r"):
            _parse_strategy_profiles(
                {"strategy_profiles": {TAIL: {"product": "MIS", "multi_tp_enabled": True, "tp2_r": bad}}}
            )

    def test_tp2_r_null_and_number(self):
        base = {"product": "MIS", "multi_tp_enabled": True}
        off = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, tp2_r=None)}})
        assert "tp2_r" not in off[TAIL]
        on = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, tp2_r=2)}})
        assert on[TAIL]["tp2_r"] == 2.0


class TestMultiTpSwitchFalse:
    """false = the pre-2026-12-30 behaviour: full exit at TP1, no runner stop, 90-minute gate on."""

    @pytest.mark.parametrize("qty", [1, 2, 3, 4, 5, 7, 101])
    @pytest.mark.parametrize("pct", [0.5, None, 1.0])
    def test_every_quantity_is_a_full_exit(self, qty, pct):
        signal = SimpleNamespace(exit_qty_pct=pct, strategy=TAIL, tp_level="TP1")
        with patch("signal_engine.engine.main.settings", _cfg(multi_tp_enabled=False)):
            assert _resolve_exit_qty(signal, _pos(qty)) == (qty, True)

    def test_true_still_halves_and_keeps_qty_1_whole(self):
        signal = SimpleNamespace(exit_qty_pct=None, strategy=TAIL, tp_level="TP1")  # config fallback
        with patch("signal_engine.engine.main.settings", _cfg(multi_tp_enabled=True)):
            assert _resolve_exit_qty(signal, _pos(5)) == (2, False)
            assert _resolve_exit_qty(signal, _pos(1)) == (1, True)

    def test_other_strategy_partial_unaffected(self):
        signal = SimpleNamespace(exit_qty_pct=0.5, strategy="ORB", tp_level="TP1")
        with patch("signal_engine.engine.main.settings", _cfg(multi_tp_enabled=False)):
            assert _resolve_exit_qty(signal, _pos(5, strategy="ORB")) == (2, False)

    @pytest.mark.asyncio
    async def test_no_runner_stop_is_placed(self):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        pos = _pos(3)
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings", _cfg(multi_tp_enabled=False)),
        ):
            await _replace_runner_sl(pos, 3, "TP1")
            await _replace_runner_sl(pos, 3, "TP1", override_sl=501.0)
        place.assert_not_called()

    @pytest.mark.asyncio
    async def test_true_places_the_runner_stop_at_entry(self):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        pos = _pos(3)
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings", _cfg(multi_tp_enabled=True)),
        ):
            await _replace_runner_sl(pos, 3, "TP1")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(500.0)

    def test_main_gate_helper(self):
        assert no_progress_main_gate_applies(_cfg(multi_tp_enabled=True), TAIL) is False
        assert no_progress_main_gate_applies(_cfg(multi_tp_enabled=False), TAIL) is True
        assert tp2_r_for(_cfg(multi_tp_enabled=False, tp2_r=2.0), TAIL) is None
        assert tp2_r_for(_cfg(multi_tp_enabled=True, tp2_r=2.0), TAIL) == 2.0

    def test_tracker_main_gate_fires_at_100_minutes_only_when_false(self):
        for flag, expect_fire in ((True, False), (False, True)):
            tracker = PositionTracker(_make_engine())
            pos = _make_position(
                symbol="SBIN", strategy=TAIL, entry_price=500.0, fill_price=500.0, sl=495.0, tp=505.0
            )
            tracker.register(pos)
            pos.entry_time = datetime.now(_IST) - timedelta(minutes=100)
            gates = tracker._no_progress_gates(settings)
            real = _cfg(multi_tp_enabled=flag)
            with patch("signal_engine.engine.tracker.no_progress_main_gate_applies") as applies:
                applies.side_effect = lambda _s, strat, real=real: no_progress_main_gate_applies(real, strat)
                fired = tracker._evaluate_no_progress(
                    pos, datetime.now(_IST), gates, {pos.symbol: BookEntry(1, 500.5)}, settings
                )
            assert (fired is not None and fired[5] == "main") is expect_fire

    def test_poller_sends_100_percent(self):
        from signal_engine.analysis.breakingtrade import tp_watch

        with patch("signal_engine.common.config.settings", _cfg(multi_tp_enabled=False, tp2_r=2.0)):
            levels, split = tp_watch._levels_for(TAIL)
        assert levels == ("TP1",) and tp_watch._exit_qty_pct_of_remaining(split, 0) == 100.0
