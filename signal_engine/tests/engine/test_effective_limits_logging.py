"""Every limit and sizing decision must be visible in the log as the engine ACTUALLY applies it.

The sizing line used to print the GLOBAL sizing.risk_per_trade even when mode_profiles.live
overrode it, so an audit of the live log could show the wrong risk. And no single startup
line said which limits the current mode enforces. These tests pin both, logging only.
"""

import pytest
from loguru import logger

from signal_engine.engine import main
from signal_engine.common.config import settings
from signal_engine.engine.risk_store import RiskStore
from signal_engine.engine.runtime import (
    _channel_strategy_tag,
    apply_trade_mode,
    build_risk_engine,
    log_effective_limits,
)
from signal_engine.tests.conftest import make_signal as _make_signal


@pytest.fixture
def captured():
    lines = []
    sink_id = logger.add(lines.append, level="INFO", format="{message}")
    yield lines
    logger.remove(sink_id)


@pytest.fixture
def live_engine(tmp_path):
    store = RiskStore(db_path=str(tmp_path / "risk.db"))
    engine = build_risk_engine(store, trade_mode="live")
    apply_trade_mode(engine, "live")
    return engine


class TestSizingLineShowsTheEffectiveRisk:
    def test_the_mode_override_is_printed_not_the_global(self, captured, monkeypatch):
        # settings is frozen; the global sizing.risk_per_trade is 0.01 in config.yaml.
        monkeypatch.setattr(main.risk_engine, "risk_per_trade", 0.004)
        signal = _make_signal(entry=800.0, sl=796.0, tp=810.0)
        main._log_entry_sizing(signal, quantity=90, sizing_capital=100_000)
        text = " ".join(captured)
        assert "risk=0.40%=400" in text
        assert "qty=floor(400/" in text
        assert "risk=1.00%" not in text

    def test_the_line_names_the_mode_and_capital(self, captured, monkeypatch):
        monkeypatch.setattr(main.risk_engine, "risk_per_trade", 0.01)
        monkeypatch.setattr(main.risk_engine, "_trade_mode", "live")
        signal = _make_signal(entry=800.0, sl=792.0, tp=820.0)
        main._log_entry_sizing(signal, quantity=25, sizing_capital=22_000)
        text = " ".join(captured)
        assert "mode=live capital=22,000 risk=1.00%=220" in text
        assert text.isascii()


class TestStartupLogsTheEffectiveLimits:
    def test_every_live_limit_is_in_the_block(self, captured, live_engine):
        lines = log_effective_limits(live_engine, "live", 22_000)
        text = "\n".join(lines)
        assert all(line.startswith("EFFECTIVE LIMITS [LIVE]") for line in lines)
        pct = live_engine.risk_per_trade
        assert f"risk_per_trade={pct:.2%} (Rs {pct * 22_000:,.0f})" in text
        assert f"daily_loss_limit={live_engine.daily_loss_limit:.2%}" in text
        assert f"weekly_loss_limit={live_engine.weekly_loss_limit:.2%}" in text
        assert f"monthly_loss_limit={live_engine.monthly_loss_limit:.2%}" in text
        assert f"mis_margin_pct={settings.mis_margin_pct:.0%}" in text
        assert "max_open_positions=" in text and "max_trades_per_day=" in text
        assert "enabled channels=" in text
        assert text.isascii()

    def test_no_channel_id_is_logged(self, captured, live_engine):
        text = "\n".join(log_effective_limits(live_engine, "live", 22_000))
        for ch in settings.telegram_channels:
            assert str(ch.id).lstrip("-") not in text

    def test_zero_capital_still_logs_percentages(self, captured, live_engine):
        text = "\n".join(log_effective_limits(live_engine, "live", 0))
        assert "Rs n/a" in text

    def test_logging_changes_no_limit(self, live_engine):
        names = ("risk_per_trade", "daily_loss_limit", "weekly_loss_limit",
                 "monthly_loss_limit", "max_open_positions", "max_trades_per_day")
        before = {n: getattr(live_engine, n) for n in names}
        log_effective_limits(live_engine, "live", 22_000)
        assert {n: getattr(live_engine, n) for n in names} == before


class TestChannelTag:
    @pytest.mark.parametrize(
        "name,tag",
        [
            ("intraday-breakingtrade-ri-live", "BREAKINGTRADE-RI"),
            ("intraday-breakingtrade-ri-analyze", "BREAKINGTRADE-RI"),
            ("intraday-breakingtrade-tail-analyze", "BREAKINGTRADE-TAIL"),
            ("intraday-breakingtrade-tail-live", "BREAKINGTRADE-TAIL"),
            ("smidestn", "SMIDESTN"),
        ],
    )
    def test_tag_from_channel_name(self, name, tag):
        assert _channel_strategy_tag(name) == tag


class TestCurrentLiveConfig:
    """The 2026-12-26 owner decision: live risks the same 1% as paper."""

    def test_live_risk_equals_paper_risk(self, live_engine):
        assert live_engine.risk_per_trade == settings.risk_per_trade == 0.01

    def test_live_limits(self, live_engine):
        assert live_engine.max_open_positions == 3
        assert live_engine.max_trades_per_day == 4
        assert live_engine.daily_loss_limit == 0.02
        assert live_engine.weekly_loss_limit == 0.04
        assert live_engine.monthly_loss_limit == 0.08

    def test_ri_band_and_stop_floor(self, live_engine):
        # RI's live channel is off (2026-12-29), so the startup block no longer lists it; the
        # band and floor it would trade with are unchanged.
        from signal_engine.intake.validator import _min_rr_for, _min_sl_pct_for

        assert live_engine._price_band_for("BREAKINGTRADE-RI") == (150, 5000)
        assert _min_sl_pct_for("BREAKINGTRADE-RI") == 0.01
        assert _min_rr_for("BREAKINGTRADE-RI") == 0.75

    def test_only_the_enabled_tail_channel_is_listed(self, captured, live_engine):
        text = "\n".join(log_effective_limits(live_engine, "live", 22_000))
        assert "enabled channels=intraday-breakingtrade-tail-analyze" in text
        assert (
            "strategy BREAKINGTRADE-TAIL price band=250-10000 min_sl_pct=0.25% (0 = no filter) "
            "min_rr=0.5" in text
        )
        assert "BREAKINGTRADE-RI" not in text
