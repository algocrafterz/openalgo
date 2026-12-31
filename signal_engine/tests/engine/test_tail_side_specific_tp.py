"""BREAKINGTRADE-TAIL side-specific TP1 booking (multi_tp_sides, 2027-01-01).

multi_tp_sides: [long] = LONG tails keep 50% at TP1 + the runner stop; SHORT tails book 100% at
TP1 in one exit (no runner stop, no TP2, 90-minute no-progress main gate stays off for both sides). Absent/empty key = every
side as before; no other strategy is affected. The decision is common.config.multi_tp_active
(cfg, strategy, direction), consulted by the engine and by tp_watch.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.common.config import (
    ConfigError,
    _parse_strategy_profiles,
    multi_tp_active,
    no_progress_main_gate_applies,
    settings,
    tp2_r_for,
)
from signal_engine.engine import main
from signal_engine.engine.main import _replace_runner_sl, _resolve_exit_qty
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.engine.tracker import BookEntry, PositionTracker
from signal_engine.tests.engine.test_tail_exit_changes import _pos
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position

TAIL = "BREAKINGTRADE-TAIL"
_IST = timezone(timedelta(hours=5, minutes=30))


def _cfg(sides="unset", **overrides):
    """Settings stand-in: the real tail profile with multi_tp_sides set (or removed if "unset")."""
    profile = dict(settings.strategy_profiles[TAIL], **overrides)
    profile.pop("multi_tp_sides", None)
    if sides != "unset":
        profile["multi_tp_sides"] = sides
    return SimpleNamespace(
        strategy_profiles=dict(settings.strategy_profiles, **{TAIL: profile}),
        tp1_runner_sl_buffer=settings.tp1_runner_sl_buffer,
        use_extended_runner_tiers=settings.use_extended_runner_tiers,
        bracket_enabled=True,
    )


def _exit_signal(strategy=TAIL, pct=0.5):
    return SimpleNamespace(exit_qty_pct=pct, strategy=strategy, tp_level="TP1")


class TestHelper:
    def test_real_config_is_long_only_for_the_tail(self):
        assert settings.strategy_profiles[TAIL]["multi_tp_sides"] == ["LONG"]
        assert multi_tp_active(settings, TAIL, Direction.LONG) is True
        assert multi_tp_active(settings, TAIL, Direction.SHORT) is False
        assert multi_tp_active(settings, TAIL, "SHORT") is False
        assert multi_tp_active(settings, TAIL) is True  # strategy-level switch only

    def test_no_other_profile_carries_the_key(self):
        for name, profile in settings.strategy_profiles.items():
            if name != TAIL:
                assert "multi_tp_sides" not in profile, name
                assert multi_tp_active(settings, name, Direction.SHORT) is True

    @pytest.mark.parametrize("sides", ["unset", []])
    @pytest.mark.parametrize("direction", [Direction.LONG, Direction.SHORT])
    def test_absent_or_empty_key_is_every_side(self, sides, direction):
        assert multi_tp_active(_cfg(sides), TAIL, direction) is True

    def test_switch_false_beats_the_sides(self):
        cfg = _cfg(["LONG"], multi_tp_enabled=False)
        assert multi_tp_active(cfg, TAIL, Direction.LONG) is False

    def test_side_helpers_follow_the_same_answer(self):
        cfg = _cfg(["LONG"], tp2_r=2.0)
        assert tp2_r_for(cfg, TAIL, Direction.LONG) == 2.0
        assert tp2_r_for(cfg, TAIL, Direction.SHORT) is None

    def test_main_gate_is_strategy_level_not_per_side(self):
        # multi_tp_sides [long] must not bring the 90-minute main gate back for shorts.
        assert no_progress_main_gate_applies(_cfg(["LONG"]), TAIL) is False
        assert no_progress_main_gate_applies(_cfg("unset"), TAIL) is False
        assert no_progress_main_gate_applies(_cfg(["LONG"], multi_tp_enabled=False), TAIL) is True

    def test_unknown_direction_with_sides_set_is_book_all(self):
        assert multi_tp_active(_cfg(["LONG"]), TAIL, "") is False

    def test_loader_normalises_and_validates(self):
        base = {"product": "MIS", "multi_tp_enabled": True}
        out = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, multi_tp_sides=["long"])}})
        assert out[TAIL]["multi_tp_sides"] == ["LONG"]
        empty = _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, multi_tp_sides=[])}})
        assert "multi_tp_sides" not in empty[TAIL]
        for bad in ("long", ["buy"], [1], {"long": 1}):
            with pytest.raises(ConfigError, match="multi_tp_sides"):
                _parse_strategy_profiles({"strategy_profiles": {TAIL: dict(base, multi_tp_sides=bad)}})
        with pytest.raises(ConfigError, match="multi_tp_sides"):
            _parse_strategy_profiles({"strategy_profiles": {"ORB": {"product": "MIS", "multi_tp_sides": ["long"]}}})


class TestEngineExitSizing:
    @pytest.mark.parametrize("qty", [1, 2, 5, 101])
    @pytest.mark.parametrize("pct", [0.5, None])
    def test_short_is_one_full_exit(self, qty, pct):
        with patch("signal_engine.engine.main.settings", _cfg(["LONG"])):
            assert _resolve_exit_qty(_exit_signal(pct=pct), _pos(qty, direction=Direction.SHORT)) == (qty, True)

    def test_long_keeps_the_half(self):
        with patch("signal_engine.engine.main.settings", _cfg(["LONG"])):
            assert _resolve_exit_qty(_exit_signal(), _pos(5, direction=Direction.LONG)) == (2, False)
            assert _resolve_exit_qty(_exit_signal(pct=None), _pos(5, direction=Direction.LONG)) == (2, False)

    @pytest.mark.parametrize("sides", ["unset", []])
    def test_key_absent_short_is_unchanged_half(self, sides):
        with patch("signal_engine.engine.main.settings", _cfg(sides)):
            assert _resolve_exit_qty(_exit_signal(), _pos(5, direction=Direction.SHORT)) == (2, False)

    def test_other_strategy_short_is_unchanged(self):
        sig = _exit_signal(strategy="ORB")
        with patch("signal_engine.engine.main.settings", _cfg(["LONG"])):
            assert _resolve_exit_qty(sig, _pos(5, strategy="ORB", direction=Direction.SHORT)) == (2, False)


class TestRunnerStop:
    @pytest.mark.asyncio
    async def test_short_gets_no_runner_stop(self):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        pos = _pos(3, direction=Direction.SHORT)
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings", _cfg(["LONG"])),
        ):
            await _replace_runner_sl(pos, 3, "TP1")
            await _replace_runner_sl(pos, 3, "TP1", override_sl=499.0)
        place.assert_not_called()

    @pytest.mark.asyncio
    async def test_long_places_the_runner_stop_at_entry(self):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        pos = _pos(3, direction=Direction.LONG)
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings", _cfg(["LONG"])),
        ):
            await _replace_runner_sl(pos, 3, "TP1")
        assert place.call_args.kwargs["sl_price"] == pytest.approx(500.0)

    @pytest.mark.asyncio
    async def test_key_absent_short_still_places_the_runner_stop(self):
        res = TradeResult(order_id="SL9", status=OrderStatus.SUCCESS, message="m")
        pos = _pos(3, direction=Direction.SHORT)
        with (
            patch("signal_engine.engine.main.place_sl_order", new_callable=AsyncMock, return_value=res) as place,
            patch("signal_engine.engine.main.settings", _cfg("unset")),
        ):
            await _replace_runner_sl(pos, 3, "TP1")
        place.assert_called_once()


def _late_pos(direction):
    pos = _pos(100, direction=direction)
    pos.fill_price = pos.entry_price
    pos.symbol, pos.sig_id = "DELHIVERY", "SIG1"
    pos.exchange, pos.product = "NSE", "MIS"
    return pos


class TestLatePartial:
    """A TP1 leg confirmed late: the runner stop (sl_after) is written only where multi-TP is on."""

    async def _late(self, direction, sides):
        pos = _late_pos(direction)
        original_sl = pos.sl
        pending = SimpleNamespace(quantity=50, tp_level="TP1")
        saved = []
        with (
            patch("signal_engine.engine.main.fetch_order_fill_price", new_callable=AsyncMock, return_value=None),
            patch("signal_engine.engine.main.settings", _cfg(sides)),
            patch("signal_engine.engine.main.save_late_partial_leg", side_effect=lambda **k: saved.append(k)),
        ):
            await main._apply_late_partial_exit(pos, pending, "OID1")
        return pos, original_sl, saved

    @pytest.mark.asyncio
    async def test_long_late_tp1_moves_the_stop_and_writes_sl_after(self):
        pos, original_sl, saved = await self._late(Direction.LONG, ["LONG"])
        assert pos.sl != original_sl and pos.sl == pytest.approx(500.0)
        assert len(saved) == 1 and saved[0]["sl_after"] == pytest.approx(500.0)
        assert "TP1" in pos.exit_types

    @pytest.mark.asyncio
    async def test_short_late_tp1_leaves_the_stop_and_writes_no_runner_row(self):
        pos, original_sl, saved = await self._late(Direction.SHORT, ["LONG"])
        assert pos.sl == original_sl
        assert saved == [] and "TP1" not in pos.exit_types

    @pytest.mark.asyncio
    async def test_key_absent_short_late_tp1_is_unchanged(self):
        pos, original_sl, saved = await self._late(Direction.SHORT, "unset")
        assert pos.sl != original_sl and len(saved) == 1


class TestTrackerMainGate:
    @pytest.mark.parametrize(
        "direction,sides,fires",
        [("LONG", ["LONG"], False), ("SHORT", ["LONG"], False), ("SHORT", "unset", False)],
    )
    def test_main_gate_by_side(self, direction, sides, fires):
        tracker = PositionTracker(_make_engine())
        pos = _make_position(
            symbol="SBIN", strategy=TAIL, entry_price=500.0, fill_price=500.0, sl=495.0, tp=505.0
        )
        pos.direction = Direction(direction)
        tracker.register(pos)
        pos.entry_time = datetime.now(_IST) - timedelta(minutes=100)
        gates = tracker._no_progress_gates(settings)
        real = _cfg(sides)
        with patch("signal_engine.engine.tracker.no_progress_main_gate_applies") as applies:
            applies.side_effect = lambda _s, strat, real=real: no_progress_main_gate_applies(real, strat)
            fired = tracker._evaluate_no_progress(
                pos, datetime.now(_IST), gates, {pos.symbol: BookEntry(1, 500.5)}, settings
            )
        assert (fired is not None and fired[5] == "main") is fires
