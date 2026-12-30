"""runner.strategies.<TAG>.analyze_enabled: false keeps the strategy out of ANALYZE mode only."""

from dataclasses import replace

import pytest

from signal_engine.common import config as se_config
from signal_engine.pipeline.service import _without_analyze_disabled, _without_live_paper_only


def _body(**extra):
    body = {
        "signal_source": "python", "exit_plan": "trailing_stop", "exit_owner": "strategy",
        "paper_only": True, "max_entries_per_direction_per_day": None,
        "paper_limits": "mode", "supersedes_pine_tag": None,
    }
    body.update(extra)
    return body


def test_absent_means_enabled_and_a_non_bool_is_refused():
    assert se_config._runner_strategies({"A": _body()})["A"].analyze_enabled is True
    assert se_config._runner_strategies({"A": _body(analyze_enabled=False)})["A"].analyze_enabled is False
    for bad in ("false", 0, None):
        with pytest.raises(se_config.ConfigError, match="analyze_enabled"):
            se_config._runner_strategies({"A": _body(analyze_enabled=bad)})


def test_shipped_config_runs_no_python_strategy_in_analyze_but_keeps_every_profile():
    strategies = se_config.settings.runner.strategies
    assert strategies and all(not s.analyze_enabled for s in strategies.values())
    for tag in strategies:
        assert tag in se_config.settings.strategy_profiles
    cfg = se_config.settings.runner
    assert _without_analyze_disabled(cfg, "analyze").strategies == {}
    # live mode: the flag changes nothing (paper-only strategies are dropped there as before)
    assert _without_analyze_disabled(cfg, "live").strategies == cfg.strategies
    assert _without_live_paper_only(cfg, "live").strategies == {}


def test_only_the_disabled_strategy_is_dropped():
    parsed = se_config._runner_strategies({"A": _body(), "B": _body(analyze_enabled=False)})
    cfg = replace(se_config.settings.runner, strategies=parsed)
    assert list(_without_analyze_disabled(cfg, "analyze").strategies) == ["A"]
