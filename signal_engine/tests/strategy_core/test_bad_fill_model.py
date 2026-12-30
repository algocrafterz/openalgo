"""Spec item 18: one bad-fill condition for the live guard, the SimSink and the backtest engine.

A fill worse than the signal by more than max_entry_slippage_r, or at or past TP1, is closed at the
fill-bar open: zero gross R, the realised cost is the loss, and the entry still counts as used.
"""

import pytest

from signal_engine.strategy_core import trade_policy as tp

LONG, SHORT = 1, -1


class TestBadFillCondition:
    """bad_fill(direction, signal_ref, sl, tp1, fill, max_slippage_r); R = |signal_ref - sl| = 2."""

    @pytest.mark.parametrize(
        "direction,ref,sl,tp1,fill,expected",
        [
            (LONG, 100.0, 98.0, 104.0, 100.0, ("", 0.0)),            # filled at the signal
            (LONG, 100.0, 98.0, 104.0, 100.9, ("", 0.45)),           # inside the 0.5R cap
            (LONG, 100.0, 98.0, 104.0, 101.0, ("", 0.5)),            # exactly 0.5R is allowed
            (LONG, 100.0, 98.0, 104.0, 101.1, (tp.SLIPPAGE, 0.55)),  # just over the cap
            (LONG, 100.0, 98.0, 104.0, 99.0, ("", -0.5)),            # a better fill is never bad
            (LONG, 100.0, 98.0, 104.0, 97.9, (tp.STOP_BREACHED, -1.05)),  # gap through the stop: its own event
            (LONG, 100.0, 98.0, 104.0, 98.0, (tp.STOP_BREACHED, -1.0)),    # at the stop counts
            (LONG, 100.0, 98.0, 104.0, 98.1, ("", -0.95)),           # just above the stop is a normal fill
            (SHORT, 100.0, 102.0, 96.0, 102.3, (tp.STOP_BREACHED, -1.15)),
            (LONG, 100.0, 98.0, 100.4, 100.45, (tp.TP_OVERSHOT, 0.225)),  # past TP1 within the cap
            (LONG, 100.0, 98.0, 100.4, 100.4, (tp.TP_OVERSHOT, 0.2)),     # at TP1 counts
            (SHORT, 100.0, 102.0, 96.0, 100.0, ("", 0.0)),
            (SHORT, 100.0, 102.0, 96.0, 99.0, ("", 0.5)),
            (SHORT, 100.0, 102.0, 96.0, 98.9, (tp.SLIPPAGE, 0.55)),
            (SHORT, 100.0, 102.0, 96.0, 101.0, ("", -0.5)),
            (SHORT, 100.0, 102.0, 99.6, 99.55, (tp.TP_OVERSHOT, 0.225)),
        ],
    )
    def test_table(self, direction, ref, sl, tp1, fill, expected):
        verdict = tp.bad_fill(direction, ref, sl, tp1, fill, 0.5)
        assert (verdict.kind, round(verdict.slippage_r, 3)) == (expected[0], round(expected[1], 3))
        assert verdict.violated == bool(expected[0])

    def test_a_cap_of_zero_disables_only_the_slippage_case(self):
        assert tp.bad_fill(LONG, 100.0, 98.0, 104.0, 103.0, 0.0).violated is False
        assert tp.bad_fill(LONG, 100.0, 98.0, 104.0, 104.5, 0.0).kind == tp.TP_OVERSHOT

    def test_an_unknown_fill_is_not_a_violation(self):
        assert tp.bad_fill(LONG, 100.0, 98.0, 104.0, None, 0.5).violated is False

    def test_the_kinds_are_the_ledger_exit_types(self):
        from signal_engine.engine import db

        assert tp.SLIPPAGE == db.EXIT_ENTRY_REJECTED_SLIPPAGE
        assert tp.STOP_BREACHED == db.EXIT_ENTRY_REJECTED_STOP_BREACHED
        assert tp.TP_OVERSHOT == db.EXIT_ENTRY_REJECTED_TP_OVERSHOT
