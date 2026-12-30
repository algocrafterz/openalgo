"""Ladder.ambiguous guards ported from the removed backtest suite (engine case dropped)."""

from __future__ import annotations

from signal_engine.strategy_core.exits import ExitPlan, Ladder


class TestLadder:
    PLAN = ExitPlan((0.5, 0.5), "none")

    def test_ladder_step_flags_a_stop_and_target_in_one_bar(self):
        lad = Ladder(1, 100.0, 95.0, (105.0, 110.0), self.PLAN)
        lad.step(100.0, 106.0, 94.0, 100.0)
        assert lad.fills[-1].reason == "SL" and lad.ambiguous is True

    def test_ladder_step_gap_through_stop_is_not_ambiguous(self):
        lad = Ladder(1, 100.0, 95.0, (105.0, 110.0), self.PLAN)
        lad.step(90.0, 106.0, 89.0, 100.0)
        assert lad.fills[-1].reason == "SL_GAP" and lad.ambiguous is False

    def test_target_hit_then_same_bar_stop_is_flagged(self):
        plan = ExitPlan((0.5, 0.5), "breakeven", same_bar_stop=True)
        lad = Ladder(1, 100.0, 95.0, (105.0, 110.0), plan)
        lad.step(100.0, 106.0, 99.0, 100.0)  # TP1, stop to 100, low 99 <= 100
        assert lad.done and lad.ambiguous is True

    def test_clean_target_bar_is_not_flagged(self):
        lad = Ladder(1, 100.0, 95.0, (105.0, 110.0), self.PLAN)
        lad.step(100.0, 106.0, 99.0, 100.0)
        assert lad.ambiguous is False
