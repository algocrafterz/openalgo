"""trade_policy.classify_exit table, ported from the removed exit_views suite."""

from __future__ import annotations

import pytest

from signal_engine.strategy_core import trade_policy as tp


class TestClassifyExit:
    @pytest.mark.parametrize(
        "reason,expected",
        [("SL", tp.STRATEGY_EXIT), ("SL_GAP", tp.STRATEGY_EXIT), ("TP", tp.STRATEGY_EXIT),
         ("TIME_EXIT", tp.TIME_EXIT), ("EOD", tp.TIME_EXIT), ("DATA_GAP", tp.DATA_GAP),
         ("BAD_FILL_CLOSE", tp.BAD_FILL_CLOSE), ("SL_GAP_ENTRY", tp.BAD_FILL_CLOSE)],
    )
    def test_table(self, reason, expected):
        assert tp.classify_exit(reason) == expected
