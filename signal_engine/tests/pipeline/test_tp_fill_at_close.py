"""Spec item 12: a touched TP1 exits at the CLOSE of the touching bar (owner decision 2026-10-07).

The stop is still checked first: a bar that reaches both takes the stop. The three-leg ladder keeps
its target-price fills (tp_fill="target"); only the v1.0 plan tp1_only uses the bar close.
"""

import pytest

from signal_engine.pipeline.exit_driver import PLANS, plan_for
from signal_engine.strategy_core.exits import ExitPlan, Ladder


class TestLadderFill:
    def test_tp1_only_fills_at_the_close_of_the_touching_bar(self):
        lad = Ladder(1, 100.0, 98.0, (104.0,), PLANS["tp1_only"])
        lad.step(100.0, 105.0, 99.5, 103.0)  # touches 104, closes at 103
        assert lad.done and lad.fills[-1].price == 103.0 and lad.fills[-1].reason == "TP1"

    def test_the_close_can_be_above_the_target_too(self):
        lad = Ladder(1, 100.0, 98.0, (104.0,), PLANS["tp1_only"])
        lad.step(100.0, 106.0, 99.5, 105.5)
        assert lad.fills[-1].price == 105.5

    def test_a_short_target_fills_at_the_close(self):
        lad = Ladder(-1, 100.0, 102.0, (96.0,), PLANS["tp1_only"])
        lad.step(100.0, 100.5, 95.0, 97.0)
        assert lad.fills[-1].price == 97.0

    def test_a_bar_that_reaches_the_stop_and_the_target_takes_the_stop(self):
        lad = Ladder(1, 100.0, 98.0, (104.0,), PLANS["tp1_only"])
        lad.step(100.0, 105.0, 97.5, 103.0)
        assert lad.fills[-1].reason == "SL" and lad.fills[-1].price == 98.0

    def test_a_bar_that_does_not_touch_the_target_does_nothing(self):
        lad = Ladder(1, 100.0, 98.0, (104.0,), PLANS["tp1_only"])
        lad.step(100.0, 103.9, 99.0, 103.5)
        assert not lad.done

    def test_the_three_leg_ladder_still_fills_at_the_target_price(self):
        lad = Ladder(1, 100.0, 98.0, (104.0, 108.0, 112.0), PLANS["ladder_30_35_35"])
        lad.step(100.0, 105.0, 99.5, 103.0)
        assert lad.fills[0].price == 104.0

    def test_the_close_is_required_under_bar_close(self):
        lad = Ladder(1, 100.0, 98.0, (104.0,), PLANS["tp1_only"])
        with pytest.raises(ValueError, match="bar close"):
            lad.step(100.0, 105.0, 99.5)

    def test_an_unknown_fill_mode_is_refused(self):
        with pytest.raises(ValueError, match="tp_fill"):
            ExitPlan((1.0,), "none", tp_fill="midpoint")

    def test_the_v1_0_plan_is_bar_close(self):
        assert plan_for("tp1_only").tp_fill == "bar_close"
        assert plan_for("ladder_30_35_35").tp_fill == "target"
