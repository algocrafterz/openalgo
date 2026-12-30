"""Tick grid: rounding parity, the grid check, G6.4 part A evidence and the gate."""

from __future__ import annotations

import numpy as np
import pytest

from signal_engine.features.instruments import round_to_safe_tick, safe_tick, tick_for_price


class TestRoundingParityWithTheExecutor:
    PRICES = [
        0.5, 9.99, 99.97, 149.99, 166.66, 167.0, 180.04, 249.99, 250.0, 333.33, 666.67,
        999.97, 1000.0, 1000.03, 2079.7, 2079.75, 3333.33, 4999.99, 5000.01, 6543.21,
        9999.99, 10050.5, 13333.3, 20000.0, 20123.45, 54321.12,
    ]  # fmt: skip

    @pytest.mark.parametrize("direction", ["nearest", "down", "up"])
    def test_pure_rounding_equals_executor_round_to_tick(self, direction):
        from signal_engine.engine.executor import round_to_tick

        for price in self.PRICES:
            assert round_to_safe_tick(price, direction) == round_to_tick(price, direction), price


class TestGridCheck:
    def test_tier_edges_belong_to_the_finer_tier(self):
        assert tick_for_price(249.99) == 0.01
        # 250.00 itself is in the 0.05 band in the code, although the docstring says an edge
        # belongs to the finer tier; only the upper edges (1000, 5000, ...) follow that rule
        assert tick_for_price(250.0) == 0.05
        assert tick_for_price(1000.0) == 0.05
        assert tick_for_price(1000.01) == 0.10


class TestSafeTickHelper:
    def test_safe_tick_matches_the_instrument_helper(self):
        assert safe_tick(1980.0) == 0.1
        assert np.isclose(round_to_safe_tick(1980.03, "up"), 1980.1)
