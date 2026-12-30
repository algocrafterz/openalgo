"""Position sizing: modes, capital basis, price filters, slippage, SL caps."""

import pytest

from signal_engine.engine.models import Direction
from signal_engine.engine.risk import RiskEngine
from signal_engine.tests.conftest import make_signal as _make_signal
from signal_engine.tests.risk_fixtures import _engine


class TestFixedFractionalSizing:
    def test_basic_calculation(self):
        # risk_amount = 100000 * 0.01 = 1000, risk_per_share = 15, qty = 66
        engine = _engine()
        qty = engine.calculate_quantity(_make_signal(entry=2500, sl=2485), capital=100_000)
        assert qty == 66

    def test_with_different_capital(self):
        # risk_amount = 200000 * 0.01 = 2000, risk_per_share = 15, qty = 133
        engine = _engine()
        qty = engine.calculate_quantity(_make_signal(entry=2500, sl=2485), capital=200_000)
        assert qty == 133

    def test_short_direction(self):
        # risk_per_share = 30, qty = floor(1000/30) = 33
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(direction=Direction.SHORT, entry=3800, sl=3830, tp=3750),
            capital=100_000,
        )
        assert qty == 33

    def test_returns_zero_when_risk_exceeds_budget(self):
        # risk_per_share = 2000, qty = floor(1000/2000) = 0 -> skip
        engine = _engine()
        qty = engine.calculate_quantity(_make_signal(entry=2500, sl=500), capital=100_000)
        assert qty == 0


class TestRiskFullyHonored:
    """Core guarantee: every trade risks exactly risk_per_trade % of capital."""

    def test_small_capital_expensive_stock(self):
        # The JINDALSTEL case: capital=10000, entry=1187.9, sl=1182.16
        # risk_amount = 100, risk_per_share = 5.74
        # qty = floor(100/5.74) = 17, actual_risk = 17*5.74 = 97.58 (~1%)
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=1187.9, sl=1182.16, tp=1194.79),
            capital=10_000,
        )
        assert qty == 17
        actual_risk = qty * abs(1187.9 - 1182.16)
        assert actual_risk == pytest.approx(97.58, abs=0.01)
        assert actual_risk / 10_000 == pytest.approx(0.01, abs=0.003)

    def test_small_capital_cheap_stock(self):
        # capital=10000, entry=50, sl=48, risk_per_share=2
        # risk_amount = 100, qty = floor(100/2) = 50
        # actual_risk = 50*2 = 100 = exactly 1%
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=50, sl=48, tp=56),
            capital=10_000,
        )
        assert qty == 50
        actual_risk = qty * 2
        assert actual_risk == 100  # exactly 1% of 10000

    def test_small_capital_tight_sl(self):
        # capital=10000, entry=500, sl=498, risk_per_share=2
        # risk_amount = 100, qty = floor(100/2) = 50
        # position_value = 50*500 = 25000 (250% of capital!)
        # This is fine — SL controls the risk, not position value.
        # Broker margin requirements are the external constraint.
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=500, sl=498, tp=506),
            capital=10_000,
        )
        assert qty == 50
        position_value = qty * 500
        assert position_value == 25_000  # 250% of capital — risk is still only 1%
        actual_risk = qty * 2
        assert actual_risk == 100  # 1% of capital

    def test_small_capital_wide_sl(self):
        # capital=10000, entry=500, sl=450, risk_per_share=50
        # risk_amount = 100, qty = floor(100/50) = 2
        # position_value = 2*500 = 1000 (10% of capital)
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=500, sl=450, tp=600),
            capital=10_000,
        )
        assert qty == 2
        actual_risk = qty * 50
        assert actual_risk == 100  # 1% of capital

    def test_large_capital(self):
        # capital=500000, entry=1187.9, sl=1182.16, risk_per_share=5.74
        # risk_amount = 5000, qty = floor(5000/5.74) = 871
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=1187.9, sl=1182.16, tp=1194.79),
            capital=500_000,
        )
        assert qty == 871
        actual_risk = qty * 5.74
        assert actual_risk == pytest.approx(5000, abs=6)  # ~1%


class TestPctOfCapitalSizing:
    def test_basic_calculation(self):
        # allocation = 100000 * 0.05 = 5000, qty = floor(5000/2500) = 2
        engine = _engine(sizing_mode="pct_of_capital")
        qty = engine.calculate_quantity(_make_signal(entry=2500), capital=100_000)
        assert qty == 2

    def test_with_different_capital(self):
        # allocation = 200000 * 0.05 = 10000, qty = floor(10000/2500) = 4
        engine = _engine(sizing_mode="pct_of_capital")
        qty = engine.calculate_quantity(_make_signal(entry=2500), capital=200_000)
        assert qty == 4

    def test_returns_zero_when_too_expensive(self):
        # allocation = 100000 * 0.01 = 1000, entry = 50000
        # qty = floor(1000/50000) = 0 -> skip
        engine = _engine(sizing_mode="pct_of_capital", pct_of_capital=0.01)
        qty = engine.calculate_quantity(_make_signal(entry=50_000), capital=100_000)
        assert qty == 0


class TestDayStartCapital:
    """use_day_start_capital: caches first capital fetch for equal risk per trade."""

    STRATEGY = "ORB"

    def test_caches_first_capital(self):
        engine = _engine(use_day_start_capital=True)
        # First call caches 100K
        assert engine.get_sizing_capital(100_000, self.STRATEGY) == 100_000
        # Second call with different live capital returns cached value
        assert engine.get_sizing_capital(80_000, self.STRATEGY) == 100_000
        assert engine.get_sizing_capital(50_000, self.STRATEGY) == 100_000

    def test_disabled_returns_live_capital(self):
        engine = _engine(use_day_start_capital=False)
        assert engine.get_sizing_capital(100_000, self.STRATEGY) == 100_000
        assert engine.get_sizing_capital(80_000, self.STRATEGY) == 80_000
        assert engine.get_sizing_capital(50_000, self.STRATEGY) == 50_000

    def test_equal_sizing_across_trades(self):
        # With day-start capital, all trades get same qty
        engine = _engine(use_day_start_capital=True)
        signal = _make_signal(entry=380, sl=377.57, tp=385)
        # Simulate: first trade gets 100K, subsequent get less (margin blocked)
        capitals = [100_000, 80_000, 60_000, 40_000, 20_000]
        quantities = []
        for cap in capitals:
            sizing_cap = engine.get_sizing_capital(cap, self.STRATEGY)
            qty = engine.calculate_quantity(signal, capital=sizing_cap)
            quantities.append(qty)
        # All should be identical (using cached 100K)
        assert all(q == quantities[0] for q in quantities)
        # risk = 100K * 1% = 1000, risk_per_share = 2.43, qty = floor(1000/2.43) = 411
        assert quantities[0] == 411

    def test_resets_on_new_day(self):
        engine = _engine(use_day_start_capital=True)
        engine.get_sizing_capital(100_000, self.STRATEGY)
        assert engine._state(self.STRATEGY).day_start_capital == 100_000

        # Simulate new day
        engine._state(self.STRATEGY).day_start_capital = 0.0

        # New day, new capital
        engine.get_sizing_capital(120_000, self.STRATEGY)
        assert engine._state(self.STRATEGY).day_start_capital == 120_000

    def test_different_capital_levels(self):
        # 15K capital: risk=150, risk_per_share=15, qty=10
        e1 = _engine(use_day_start_capital=True)
        cap1 = e1.get_sizing_capital(15_000, self.STRATEGY)
        assert e1.calculate_quantity(_make_signal(entry=2500, sl=2485), capital=cap1) == 10

        # 1L capital: risk=1000, qty=66
        e2 = _engine(use_day_start_capital=True)
        cap2 = e2.get_sizing_capital(100_000, self.STRATEGY)
        assert e2.calculate_quantity(_make_signal(entry=2500, sl=2485), capital=cap2) == 66


class TestPriceFilter:
    """Filter stocks by price band to control tradeable universe."""

    def test_reject_below_min_price(self):
        engine = _engine(min_entry_price=50, max_entry_price=1500)
        qty = engine.calculate_quantity(
            _make_signal(entry=30, sl=28, tp=35),
            capital=100_000,
        )
        assert qty == 0

    def test_reject_above_max_price(self):
        engine = _engine(min_entry_price=50, max_entry_price=1500)
        qty = engine.calculate_quantity(
            _make_signal(entry=2000, sl=1990, tp=2030),
            capital=100_000,
        )
        assert qty == 0

    def test_allow_within_range(self):
        engine = _engine(min_entry_price=50, max_entry_price=1500)
        qty = engine.calculate_quantity(
            _make_signal(entry=500, sl=490, tp=520),
            capital=100_000,
        )
        assert qty == 100  # floor(1000/10) = 100

    def test_allow_at_boundaries(self):
        engine = _engine(min_entry_price=50, max_entry_price=1500)
        # At min boundary
        qty = engine.calculate_quantity(
            _make_signal(entry=50, sl=48, tp=55),
            capital=100_000,
        )
        assert qty == 500  # floor(1000/2) = 500
        # At max boundary
        qty = engine.calculate_quantity(
            _make_signal(entry=1500, sl=1490, tp=1530),
            capital=100_000,
        )
        assert qty == 100  # floor(1000/10) = 100

    def test_disabled_when_zero(self):
        # Default: both 0 = no filter
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=5000, sl=4990, tp=5030),
            capital=100_000,
        )
        assert qty == 100  # floor(1000/10) = 100

    def test_only_min_set(self):
        engine = _engine(min_entry_price=100, max_entry_price=0)
        # Below min -> reject
        qty = engine.calculate_quantity(
            _make_signal(entry=50, sl=48, tp=55),
            capital=100_000,
        )
        assert qty == 0
        # Above min -> allow (no max)
        qty = engine.calculate_quantity(
            _make_signal(entry=5000, sl=4990, tp=5030),
            capital=100_000,
        )
        assert qty == 100

    def test_only_max_set(self):
        engine = _engine(min_entry_price=0, max_entry_price=500)
        # Below max -> allow
        qty = engine.calculate_quantity(
            _make_signal(entry=200, sl=190, tp=220),
            capital=100_000,
        )
        assert qty == 100
        # Above max -> reject
        qty = engine.calculate_quantity(
            _make_signal(entry=600, sl=590, tp=620),
            capital=100_000,
        )
        assert qty == 0


class TestPerStrategyPriceBand:
    """A strategy_profiles override replaces the global band for that strategy only - added so
    a scanner-selected universe (BreakingTrade) is not silently bound by a band calibrated for
    a fixed-universe strategy (ORB) sharing the same engine."""

    def test_strategy_override_widens_the_band(self):
        engine = _engine(
            min_entry_price=300,
            max_entry_price=5000,
            strategy_profiles={"BREAKINGTRADE": {"min_entry_price": 0, "max_entry_price": 0}},
        )
        # Global band would reject this (above 5000); the strategy override disables it.
        qty = engine.calculate_quantity(
            _make_signal(
                strategy="BREAKINGTRADE", entry=12694, sl=12750, tp=12600, direction=Direction.SHORT
            ),
            capital=100_000,
        )
        assert qty > 0

    def test_other_strategies_keep_the_global_band(self):
        engine = _engine(
            min_entry_price=300,
            max_entry_price=5000,
            strategy_profiles={"BREAKINGTRADE": {"min_entry_price": 0, "max_entry_price": 0}},
        )
        # ORB has no override - the global band still applies to it.
        qty = engine.calculate_quantity(
            _make_signal(strategy="ORB", entry=12694, sl=12650, tp=12750),
            capital=100_000,
        )
        assert qty == 0

    def test_override_can_set_a_different_band_not_just_disable(self):
        engine = _engine(
            min_entry_price=300,
            max_entry_price=5000,
            strategy_profiles={"CUSTOM": {"min_entry_price": 50, "max_entry_price": 100}},
        )
        qty = engine.calculate_quantity(
            _make_signal(strategy="CUSTOM", entry=200, sl=190, tp=220),
            capital=100_000,
        )
        assert qty == 0

    def test_no_strategy_profiles_configured_falls_back_to_global(self):
        engine = _engine(min_entry_price=300, max_entry_price=5000)
        qty = engine.calculate_quantity(
            _make_signal(strategy="BREAKINGTRADE", entry=12694, sl=12650, tp=12750),
            capital=100_000,
        )
        assert qty == 0


class TestZeroRiskPerShareReturnsZero:
    """Bug fix: risk_per_share=0 or entry<=0 must return 0, not 1."""

    def test_fixed_fractional_zero_risk_returns_zero(self):
        # entry == sl -> risk_per_share = 0 -> should skip, not force 1 share
        engine = _engine()
        qty = engine.calculate_quantity(
            _make_signal(entry=100, sl=100, tp=110),
            capital=100_000,
        )
        assert qty == 0

    def test_pct_of_capital_zero_entry_returns_zero(self):
        # entry = 0 -> division by zero -> should skip
        engine = _engine(sizing_mode="pct_of_capital")
        qty = engine.calculate_quantity(
            _make_signal(entry=0, sl=0, tp=0),
            capital=100_000,
        )
        assert qty == 0


class TestSlippageBuffer:
    """Slippage widens effective risk per share, reducing qty."""

    def test_slippage_reduces_quantity(self):
        # Without slippage: risk/share=10, qty=floor(1000/10)=100
        # With 5% slippage: adj_risk=10*1.05=10.5, qty=floor(1000/10.5)=95
        engine = _engine(slippage_factor=0.05)
        qty = engine.calculate_quantity(
            _make_signal(entry=500, sl=490, tp=520),
            capital=100_000,
        )
        assert qty == 95

    def test_zero_slippage_unchanged(self):
        # slippage_factor=0 -> same as before
        engine = _engine(slippage_factor=0)
        qty = engine.calculate_quantity(
            _make_signal(entry=500, sl=490, tp=520),
            capital=100_000,
        )
        assert qty == 100

    def test_slippage_with_small_capital(self):
        # capital=10000, risk=100, risk/share=5.74
        # adj_risk = 5.74 * 1.05 = 6.027
        # qty = floor(100/6.027) = 16 (was 17 without slippage)
        engine = _engine(slippage_factor=0.05)
        qty = engine.calculate_quantity(
            _make_signal(entry=1187.9, sl=1182.16, tp=1194.79),
            capital=10_000,
        )
        assert qty == 16

    def test_slippage_only_affects_fixed_fractional(self):
        # pct_of_capital mode is not risk-based, slippage doesn't apply
        engine = _engine(sizing_mode="pct_of_capital", slippage_factor=0.05)
        qty = engine.calculate_quantity(
            _make_signal(entry=2500, sl=2485, tp=2540),
            capital=100_000,
        )
        assert qty == 2  # same as without slippage


class TestMaxSlPctForSizing:
    """max_sl_pct_for_sizing caps the effective SL distance used in position sizing.

    The real SL ORDER still goes at signal.sl — only qty calculation is affected.
    When actual SL > entry × max_sl_pct, qty is computed as if SL = entry × max_sl_pct.
    """

    def _engine_capped(self, cap: float = 0.015) -> RiskEngine:
        return _engine(slippage_factor=0.0, max_sl_pct_for_sizing=cap)

    def test_wide_sl_qty_is_capped(self):
        # JSWENERGY-like: entry=490.8, sl=470.29 (SL dist=20.51, 4.18% of entry)
        # With cap=1.5%: effective_sl = 490.8 × 0.015 = 7.362
        # risk_amount = 15000 × 0.01 = 150
        # qty = floor(150 / 7.362) = 20
        engine = _engine(risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.015)
        sig = _make_signal(entry=490.8, sl=470.29, tp=505.2)
        qty = engine.calculate_quantity(sig, capital=15_000)
        expected_sl = 490.8 * 0.015  # 7.362
        expected = int(150 / expected_sl)
        assert qty == expected

    def test_tight_sl_unchanged(self):
        # SL = 1.0% of entry < 1.5% cap → no capping
        # entry=500, sl=495 → dist=5, cap_dist=7.5 → actual dist used = 5
        engine = _engine(risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.015)
        sig = _make_signal(entry=500.0, sl=495.0, tp=515.0)
        qty_capped = engine.calculate_quantity(sig, capital=100_000)
        engine_no_cap = _engine(risk_per_trade=0.01, slippage_factor=0.0)
        qty_no_cap = engine_no_cap.calculate_quantity(sig, capital=100_000)
        assert qty_capped == qty_no_cap  # no change when SL within cap

    def test_cap_exactly_at_threshold_no_change(self):
        # SL = exactly cap → no capping applied (equal, not greater)
        # entry=500, cap=1.5%, sl_dist=7.5 → sl=492.5
        engine = _engine(risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.015)
        sl_at_cap = 500.0 - (500.0 * 0.015)  # = 492.5
        sig = _make_signal(entry=500.0, sl=sl_at_cap, tp=515.0)
        qty_capped = engine.calculate_quantity(sig, capital=100_000)
        engine_no_cap = _engine(risk_per_trade=0.01, slippage_factor=0.0)
        qty_no_cap = engine_no_cap.calculate_quantity(sig, capital=100_000)
        assert qty_capped == qty_no_cap

    def test_cap_disabled_when_zero(self):
        # max_sl_pct_for_sizing=0 means disabled — wide SL is not capped
        engine_cap0 = _engine(risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.0)
        engine_default = _engine(risk_per_trade=0.01, slippage_factor=0.0)
        sig = _make_signal(entry=490.8, sl=470.29, tp=505.2)
        assert engine_cap0.calculate_quantity(
            sig, capital=15_000
        ) == engine_default.calculate_quantity(sig, capital=15_000)

    def test_cap_improves_capital_utilisation(self):
        # With cap: wide-SL stock should produce more shares than without
        sig = _make_signal(entry=490.8, sl=470.29, tp=505.2)  # 4.18% SL
        engine_capped = _engine(
            risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.015
        )
        engine_uncapped = _engine(risk_per_trade=0.01, slippage_factor=0.0)
        qty_capped = engine_capped.calculate_quantity(sig, capital=15_000)
        qty_uncapped = engine_uncapped.calculate_quantity(sig, capital=15_000)
        assert qty_capped > qty_uncapped

    def test_short_direction_capping(self):
        # SHORT: entry=500, sl=520 → dist=20 (4% of entry)
        # With cap=1.5%: effective_dist=7.5 → qty=floor(1000/7.5)=133
        engine = _engine(risk_per_trade=0.01, slippage_factor=0.0, max_sl_pct_for_sizing=0.015)
        sig = _make_signal(entry=500.0, sl=520.0, tp=480.0, direction=Direction.SHORT)
        qty = engine.calculate_quantity(sig, capital=100_000)
        expected = int(1000 / (500.0 * 0.015))
        assert qty == expected

    def test_with_slippage_factor_combined(self):
        # Slippage applied after SL cap
        # entry=490.8, cap=1.5% → eff_sl=7.362, slip=10% → adjusted=8.098
        # risk_amount=150, qty=floor(150/8.098)=18
        engine = _engine(risk_per_trade=0.01, slippage_factor=0.10, max_sl_pct_for_sizing=0.015)
        sig = _make_signal(entry=490.8, sl=470.29, tp=505.2)
        qty = engine.calculate_quantity(sig, capital=15_000)
        expected_rps = 490.8 * 0.015 * 1.10
        expected = int(150 / expected_rps)
        assert qty == expected


class TestZeroQuantityReason:
    """The decline message names the real cause (ORB TATASTEEL 169.10, 2026-10-26)."""

    def test_below_the_minimum_price(self):
        engine = _engine(min_entry_price=300, max_entry_price=5000)
        signal = _make_signal(entry=169.1, sl=165.25, tp=172.18)
        assert engine.calculate_quantity(signal, capital=100_000) == 0
        assert engine.zero_quantity_reason(signal) == (
            "entry 169.10 is below the strategy's minimum price 300"
        )

    def test_above_the_maximum_price(self):
        engine = _engine(min_entry_price=300, max_entry_price=5000)
        signal = _make_signal(entry=6000, sl=5990, tp=6020)
        assert engine.zero_quantity_reason(signal) == (
            "entry 6000.00 is above the strategy's maximum price 5000"
        )

    def test_inside_the_band_is_the_risk_budget(self):
        engine = _engine()
        signal = _make_signal(entry=50_000, sl=40_000, tp=60_000)
        assert engine.zero_quantity_reason(signal).startswith("risk budget buys less than 1 share")
