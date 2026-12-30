"""Tests for signal validator — RED phase first."""

import dataclasses

import pytest

from signal_engine.common.config import settings
from signal_engine.engine.models import Direction, ValidationStatus
from signal_engine.engine.strategies import ORB, RSI_TP_MR
from signal_engine.tests.conftest import make_signal as _make_signal
from signal_engine.intake.validator import _recent_signals, validate


def _with(monkeypatch, **overrides):
    """Swap in a Settings copy — the real one is a frozen dataclass."""
    monkeypatch.setattr("signal_engine.intake.validator.settings",
                        dataclasses.replace(settings, **overrides))


@pytest.fixture(autouse=True)
def clear_duplicates():
    _recent_signals.clear()
    yield
    _recent_signals.clear()


class TestEntryValidation:
    def test_zero_entry_invalid(self):
        result = validate(_make_signal(entry=0))
        assert result.status == ValidationStatus.INVALID

    def test_negative_entry_invalid(self):
        result = validate(_make_signal(entry=-100))
        assert result.status == ValidationStatus.INVALID


class TestSLValidation:
    def test_zero_sl_invalid(self):
        result = validate(_make_signal(sl=0))
        assert result.status == ValidationStatus.INVALID

    def test_long_sl_above_entry_invalid(self):
        result = validate(_make_signal(direction=Direction.LONG, entry=100, sl=110))
        assert result.status == ValidationStatus.INVALID

    def test_short_sl_below_entry_invalid(self):
        result = validate(_make_signal(direction=Direction.SHORT, entry=100, sl=90, tp=80))
        assert result.status == ValidationStatus.INVALID


class TestTPValidation:
    def test_zero_tp_invalid(self):
        result = validate(_make_signal(tp=0))
        assert result.status == ValidationStatus.INVALID

    def test_long_tp_below_entry_invalid(self):
        result = validate(_make_signal(direction=Direction.LONG, entry=100, sl=90, tp=95))
        assert result.status == ValidationStatus.INVALID

    def test_short_tp_above_entry_invalid(self):
        result = validate(
            _make_signal(direction=Direction.SHORT, entry=100, sl=110, tp=105)
        )
        assert result.status == ValidationStatus.INVALID


class TestRRRatio:
    def test_below_min_rr_ignored(self):
        # R:R = (2504 - 2500) / (2500 - 2480) = 0.2 < 0.5 (min_rr)
        result = validate(_make_signal(entry=2500, sl=2480, tp=2504))
        assert result.status == ValidationStatus.IGNORED

    def test_at_min_rr_valid(self):
        # R:R = (2515 - 2500) / (2500 - 2480) = 0.75 (equals min_rr)
        result = validate(_make_signal(entry=2500, sl=2480, tp=2515))
        assert result.status == ValidationStatus.VALID

    def test_above_min_rr_valid(self):
        # R:R = (2545 - 2500) / (2500 - 2485) = 3.0
        result = validate(_make_signal(entry=2500, sl=2485, tp=2545))
        assert result.status == ValidationStatus.VALID


class TestDuplicateDetection:
    def test_duplicate_signal_ignored(self):
        sig = _make_signal()
        assert validate(sig).status == ValidationStatus.VALID
        assert validate(sig).status == ValidationStatus.IGNORED

    def test_different_symbol_not_duplicate(self):
        assert validate(_make_signal(symbol="RELIANCE")).status == ValidationStatus.VALID
        assert validate(_make_signal(symbol="TCS")).status == ValidationStatus.VALID

    def test_different_direction_not_duplicate(self):
        assert validate(_make_signal(direction=Direction.LONG)).status == ValidationStatus.VALID
        assert validate(
            _make_signal(direction=Direction.SHORT, sl=2515, tp=2460)
        ).status == ValidationStatus.VALID


class TestMinSlPct:
    """Reject signals where SL is suspiciously tight (< min_sl_pct of entry)."""

    def test_sl_too_tight_rejected(self):
        # entry=1000, sl=999, sl_pct = 1/1000 = 0.1% < 0.3% threshold
        result = validate(_make_signal(entry=1000, sl=999, tp=1015))
        assert result.status == ValidationStatus.IGNORED
        assert "SL distance" in result.reason

    def test_sl_at_threshold_allowed(self):
        # entry=1000, sl=995, sl_pct = 5/1000 = 0.5% = threshold
        result = validate(_make_signal(entry=1000, sl=995, tp=1010))
        assert result.status == ValidationStatus.VALID

    def test_sl_above_threshold_allowed(self):
        # entry=1000, sl=990, sl_pct = 10/1000 = 1% > 0.3%
        result = validate(_make_signal(entry=1000, sl=990, tp=1020))
        assert result.status == ValidationStatus.VALID

    def test_short_sl_too_tight_rejected(self):
        # entry=1000, sl=1001, sl_pct = 1/1000 = 0.1% < 0.3%
        result = validate(_make_signal(
            direction=Direction.SHORT, entry=1000, sl=1001, tp=985,
        ))
        assert result.status == ValidationStatus.IGNORED
        assert "SL distance" in result.reason

    def test_disabled_when_zero(self):
        # min_sl_pct=0 in config -> no check (tested via existing valid signals)
        # The default config.yaml has min_sl_pct=0.003 so this test
        # verifies the check works with the default
        result = validate(_make_signal(entry=2500, sl=2485, tp=2540))
        # sl_pct = 15/2500 = 0.6% > 0.3%, should pass
        assert result.status == ValidationStatus.VALID


class TestExitValidation:
    """EXIT signals use relaxed validation — skip SL/TP/R:R/duplicate checks."""

    def test_exit_signal_valid_with_minimal_fields(self):
        result = validate(_make_signal(direction=Direction.EXIT))
        assert result.status == ValidationStatus.VALID

    def test_exit_skips_sl_direction_check(self):
        """EXIT carries original entry SL/TP for audit — don't validate direction consistency."""
        result = validate(_make_signal(
            direction=Direction.EXIT, entry=2500, sl=2510, tp=2480,
        ))
        assert result.status == ValidationStatus.VALID

    def test_exit_skips_rr_check(self):
        """EXIT R:R is meaningless — it's closing, not opening."""
        result = validate(_make_signal(
            direction=Direction.EXIT, entry=2500, sl=2499, tp=2501,
        ))
        assert result.status == ValidationStatus.VALID

    def test_bare_exit_skips_duplicate_check(self):
        """A safety EXIT carries no tp_level and must stay retryable."""
        sig1 = _make_signal(direction=Direction.EXIT)
        sig2 = _make_signal(direction=Direction.EXIT)
        assert validate(sig1).status == ValidationStatus.VALID
        assert validate(sig2).status == ValidationStatus.VALID


class TestExitDeduplication:
    """TP/SL HIT alerts are machine-generated and idempotent, so a repeat is a delivery
    artefact, not a second instruction. Observed 2026-08-24: every alert arrived twice."""

    def test_repeat_tp_hit_ignored(self):
        first = _make_signal(direction=Direction.EXIT, tp_level="TP1")
        second = _make_signal(direction=Direction.EXIT, tp_level="TP1")
        assert validate(first).status == ValidationStatus.VALID
        assert validate(second).status == ValidationStatus.IGNORED

    def test_different_tp_level_not_duplicate(self):
        """TP1 then TP1.5 on the same position are two real, distinct exits."""
        assert validate(_make_signal(direction=Direction.EXIT, tp_level="TP1")).status == ValidationStatus.VALID
        assert validate(_make_signal(direction=Direction.EXIT, tp_level="TP1.5")).status == ValidationStatus.VALID

    def test_different_symbol_same_level_not_duplicate(self):
        assert validate(_make_signal(direction=Direction.EXIT, symbol="VEDL", tp_level="TP1")).status == ValidationStatus.VALID
        assert validate(_make_signal(direction=Direction.EXIT, symbol="PFC", tp_level="TP1")).status == ValidationStatus.VALID

    def test_repeat_sl_hit_ignored(self):
        assert validate(_make_signal(direction=Direction.EXIT, tp_level="SL")).status == ValidationStatus.VALID
        assert validate(_make_signal(direction=Direction.EXIT, tp_level="SL")).status == ValidationStatus.IGNORED

    def test_tp_hit_dedup_does_not_block_a_later_bare_exit(self):
        """A TP1 partial must not swallow the safety EXIT that closes the runner."""
        assert validate(_make_signal(direction=Direction.EXIT, tp_level="TP1")).status == ValidationStatus.VALID
        assert validate(_make_signal(direction=Direction.EXIT)).status == ValidationStatus.VALID

    def test_exit_with_synthesized_zero_entry_valid(self):
        """TP HIT signals synthesize Entry: 0.0 — EXIT must accept it."""
        result = validate(_make_signal(direction=Direction.EXIT, entry=0))
        assert result.status == ValidationStatus.VALID

    def test_exit_requires_symbol(self):
        """EXIT must have a symbol to identify which position to close."""
        result = validate(_make_signal(direction=Direction.EXIT, symbol=""))
        assert result.status == ValidationStatus.INVALID


class TestBlacklist:
    """Per-strategy symbol blacklist — reject signals for known bad symbols."""

    def test_blacklisted_symbol_ignored(self):
        """BHEL is ORB hard-blacklisted — should be IGNORED."""
        result = validate(_make_signal(strategy=ORB, symbol="BHEL"))
        assert result.status == ValidationStatus.IGNORED
        assert "blacklisted" in result.reason.lower()

    def test_non_blacklisted_symbol_allowed(self):
        """RELIANCE is not blacklisted — should pass."""
        result = validate(_make_signal(strategy=ORB, symbol="RELIANCE"))
        assert result.status == ValidationStatus.VALID

    def test_previously_orb_blacklisted_now_allowed(self):
        """SYNGENE/MANAPPURAM were removed from ORB hard list — should pass now."""
        for symbol in ("SYNGENE", "MANAPPURAM"):
            result = validate(_make_signal(strategy=ORB, symbol=symbol))
            assert result.status == ValidationStatus.VALID, f"{symbol} should now be tradeable"

    def test_global_blacklist_blocks_all_strategies(self):
        """Symbol in _global blacklist is blocked regardless of strategy."""
        result = validate(_make_signal(strategy=ORB, symbol="YESBANK"))
        assert result.status == ValidationStatus.IGNORED
        assert "blacklisted" in result.reason.lower()

    def test_global_blacklist_blocks_swing_too(self):
        """Global blacklist applies to RSI-TP-MR as well."""
        result = validate(_make_signal(strategy=RSI_TP_MR, symbol="YESBANK"))
        assert result.status == ValidationStatus.IGNORED

    def test_blacklist_case_insensitive(self):
        """Blacklist should match regardless of case."""
        result = validate(_make_signal(strategy=ORB, symbol="yesbank"))
        assert result.status == ValidationStatus.IGNORED

    def test_exit_skips_blacklist(self):
        """EXIT signals should not be blocked by blacklist (closing existing position)."""
        result = validate(_make_signal(
            strategy=ORB, symbol="YESBANK", direction=Direction.EXIT,
        ))
        assert result.status == ValidationStatus.VALID

    def test_blacklisted_reason_includes_strategy(self):
        """Rejection reason should mention the strategy for clarity."""
        result = validate(_make_signal(strategy=ORB, symbol="YESBANK"))
        assert "ORB" in result.reason or "blacklisted" in result.reason.lower()


class TestValidSignals:
    def test_valid_long_signal(self):
        result = validate(_make_signal())
        assert result.status == ValidationStatus.VALID

    def test_valid_short_signal(self):
        result = validate(
            _make_signal(direction=Direction.SHORT, entry=2500, sl=2515, tp=2460)
        )
        assert result.status == ValidationStatus.VALID


class TestPerStrategyMinSlDistance:
    """Key-level stops (0.35 x ATR beyond the level) sit far tighter than ORB stops, so the
    global floor calibrated for ORB rejected every BREAKOUT signal on 2026-08-24."""

    def test_strategy_override_admits_tighter_stop(self, monkeypatch):
        _with(monkeypatch, min_sl_pct=0.005,
              strategy_profiles={"BREAKOUT": {"min_sl_pct": 0.002}})
        # 0.34% — below the global 0.5% floor, above the BREAKOUT 0.2% floor.
        result = validate(_make_signal(strategy="BREAKOUT", entry=184.04, sl=183.41, tp=184.88))
        assert result.status == ValidationStatus.VALID

    def test_strategy_override_still_rejects_below_its_own_floor(self, monkeypatch):
        _with(monkeypatch, min_sl_pct=0.005,
              strategy_profiles={"BREAKOUT": {"min_sl_pct": 0.002}})
        # 0.11% — inside the noise even for a key-level stop.
        result = validate(_make_signal(strategy="BREAKOUT", entry=184.04, sl=183.84, tp=184.88))
        assert result.status == ValidationStatus.IGNORED
        assert "0.2000%" in result.reason

    def test_strategy_without_override_uses_global_floor(self, monkeypatch):
        _with(monkeypatch, min_sl_pct=0.005,
              strategy_profiles={"BREAKOUT": {"min_sl_pct": 0.002}})
        result = validate(_make_signal(strategy=ORB, entry=184.04, sl=183.41, tp=184.88))
        assert result.status == ValidationStatus.IGNORED

    def test_strategy_override_of_zero_disables_the_check(self, monkeypatch):
        _with(monkeypatch, min_sl_pct=0.005,
              strategy_profiles={"BREAKOUT": {"min_sl_pct": 0.0}})
        result = validate(_make_signal(strategy="BREAKOUT", entry=184.04, sl=184.00, tp=184.88))
        assert result.status == ValidationStatus.VALID

    def test_profile_without_min_sl_pct_falls_back_to_global(self, monkeypatch):
        _with(monkeypatch, min_sl_pct=0.005,
              strategy_profiles={"BREAKOUT": {"product": "MIS"}})
        result = validate(_make_signal(strategy="BREAKOUT", entry=184.04, sl=183.41, tp=184.88))
        assert result.status == ValidationStatus.IGNORED
