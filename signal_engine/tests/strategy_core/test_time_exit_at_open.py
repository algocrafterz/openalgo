"""Spec item 19: the time exit is the OPEN of the first bar at or after 14:45.

The 14:40 bar is the last bar managed normally (stop first, then TP at the close). The 14:45 bar is
not evaluated for stop or target. With no bar in the window the close is the DATA_GAP exception.
"""

import pytest

from signal_engine.strategy_core import trade_policy as tp

TE, SQ = 14 * 60 + 45, 15 * 60


class TestVerdict:
    @pytest.mark.parametrize(
        "bar,expected",
        [(14 * 60 + 40, ""), (14 * 60 + 45, "TIME_EXIT"), (14 * 60 + 55, "TIME_EXIT"),
         (15 * 60, "DATA_GAP"), (15 * 60 + 10, "DATA_GAP")],
    )
    def test_table(self, bar, expected):
        assert tp.time_exit_verdict(bar, TE, SQ) == expected
