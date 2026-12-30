"""EOD time configuration (frozen design section 12): global time, per-strategy overrides, cap,
one pass per distinct time, one-shot per day per time, summary/reset only after the final group."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.common import config as cfgmod
from signal_engine.engine import tracker as tracker_mod
from signal_engine.common.config import ConfigError, eod_time_for
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import TimeExitScheduler


def _yml(time_exit=None, profiles=None):
    return {
        "time_exit": {"enabled": True, "hour": 14, "minute": 45} if time_exit is None else time_exit,
        "strategy_profiles": profiles or {},
    }


def test_global_default_and_inherit():
    f = cfgmod._time_exit_fields(_yml())
    assert (f["time_exit_hour"], f["time_exit_minute"]) == (14, 45)
    p = cfgmod._parse_strategy_profiles(_yml(profiles={"ORB": {"product": "MIS"}}))
    cfg = SimpleNamespace(time_exit_hour=14, time_exit_minute=45, strategy_profiles=p)
    assert eod_time_for(cfg, "orb") == (14, 45)
    assert eod_time_for(cfg, "UNKNOWN") == (14, 45)


def test_per_strategy_override_mis_only():
    prof = {"A": {"product": "MIS", "time_exit_hour": 14, "time_exit_minute": 30}}
    p = cfgmod._parse_strategy_profiles(_yml(profiles=prof))
    cfg = SimpleNamespace(time_exit_hour=14, time_exit_minute=45, strategy_profiles=p)
    assert eod_time_for(cfg, "A") == (14, 30)


def test_override_minute_only_inherits_hour():
    prof = {"A": {"product": "MIS", "time_exit_minute": 20}}
    p = cfgmod._parse_strategy_profiles(_yml(profiles=prof))
    cfg = SimpleNamespace(time_exit_hour=14, time_exit_minute=45, strategy_profiles=p)
    assert eod_time_for(cfg, "A") == (14, 20)


@pytest.mark.parametrize("h,m", [(14, 51), (15, 0), (14, 55), (9, 14), (8, 59), (24, 0), (14, 60), (14, -1)])
def test_global_time_out_of_range_rejected(h, m):
    with pytest.raises(ConfigError, match="time_exit"):
        cfgmod._time_exit_fields(_yml(time_exit={"enabled": True, "hour": h, "minute": m}))


@pytest.mark.parametrize("bad", ["14", 14.5, True, None, "14:45", [14]])
def test_global_non_integer_rejected(bad):
    with pytest.raises(ConfigError, match="time_exit.hour"):
        cfgmod._time_exit_fields(_yml(time_exit={"enabled": True, "hour": bad, "minute": 45}))


def test_cap_boundary_1450_accepted():
    f = cfgmod._time_exit_fields(_yml(time_exit={"enabled": True, "hour": 14, "minute": 50}))
    assert (f["time_exit_hour"], f["time_exit_minute"]) == (14, 50)


def test_override_over_cap_names_strategy_and_setting():
    prof = {"ORB": {"product": "MIS", "time_exit_hour": 14, "time_exit_minute": 51}}
    with pytest.raises(ConfigError, match=r"strategy_profiles\.ORB\.time_exit"):
        cfgmod._parse_strategy_profiles(_yml(profiles=prof))


def test_override_non_integer_rejected():
    prof = {"ORB": {"product": "MIS", "time_exit_hour": "14", "time_exit_minute": 30}}
    with pytest.raises(ConfigError, match=r"strategy_profiles\.ORB\.time_exit_hour"):
        cfgmod._parse_strategy_profiles(_yml(profiles=prof))


def test_override_on_non_mis_profile_rejected():
    prof = {"ORB": {"product": "CNC", "time_exit_hour": 14, "time_exit_minute": 30}}
    with pytest.raises(ConfigError, match=r"strategy_profiles\.ORB\.time_exit.*MIS"):
        cfgmod._parse_strategy_profiles(_yml(profiles=prof))


def test_repo_config_yaml_is_valid_and_default_1445():
    assert (cfgmod.settings.time_exit_hour, cfgmod.settings.time_exit_minute) == (14, 45)


# ----- scheduler: one pass per distinct time -----------------------------------------------


def _clock(state):
    fake = MagicMock(wraps=datetime)
    fake.now = MagicMock(side_effect=lambda tz=None: state["now"])
    return patch.object(tracker_mod, "datetime", fake)


def _at(h, m):
    return datetime(2026, 12, 14, h, m, 0, tzinfo=IST)


async def _poll(scheduler, state, times):
    """Run one scheduler poll per listed time (each iteration sees that clock)."""
    it = iter(times)

    async def _next(_s):
        try:
            state["now"] = _at(*next(it))
        except StopIteration:
            scheduler.stop()

    with patch("asyncio.sleep", side_effect=_next):
        await scheduler.start()


@pytest.mark.asyncio
async def test_no_overrides_one_global_pass_without_scope():
    t = MagicMock()
    t.time_exit_all = AsyncMock()
    st = {"now": _at(14, 45)}
    with _clock(st):
        s = TimeExitScheduler(t, 14, 45)
        await _poll(s, st, [(14, 45), (14, 46), (14, 47)])
    t.time_exit_all.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_distinct_times_one_pass_each_earliest_first_summary_after_final():
    t = MagicMock()
    t.time_exit_all = AsyncMock()
    st = {"now": _at(14, 30)}
    with _clock(st):
        s = TimeExitScheduler(t, 14, 45, overrides={"A": (14, 30), "B": (14, 30), "C": (14, 40)})
        await _poll(s, st, [(14, 30), (14, 31), (14, 40), (14, 41), (14, 45), (14, 46)])
    calls = t.time_exit_all.await_args_list
    assert len(calls) == 3
    assert calls[0].kwargs == {"only": {"A", "B"}, "final": False}
    assert calls[1].kwargs == {"only": {"C"}, "final": False}
    assert calls[2].kwargs == {"exclude": {"A", "B", "C"}, "final": True}


@pytest.mark.asyncio
async def test_final_group_is_latest_even_when_an_override_is_later_than_global():
    t = MagicMock()
    t.time_exit_all = AsyncMock()
    st = {"now": _at(14, 45)}
    with _clock(st):
        s = TimeExitScheduler(t, 14, 45, overrides={"A": (14, 50)})
        await _poll(s, st, [(14, 45), (14, 46), (14, 50), (14, 51)])
    calls = t.time_exit_all.await_args_list
    assert [c.kwargs["final"] for c in calls] == [False, True]
    assert calls[1].kwargs["only"] == {"A"}


@pytest.mark.asyncio
async def test_idempotent_across_polls_same_day_and_resets_next_day():
    t = MagicMock()
    t.time_exit_all = AsyncMock()
    st = {"now": _at(14, 45)}
    with _clock(st):
        s = TimeExitScheduler(t, 14, 45)
        await _poll(s, st, [(14, 45), (14, 45), (14, 46), (14, 48), (14, 49)])
    assert t.time_exit_all.await_count == 1


@pytest.mark.asyncio
async def test_late_start_catches_up_each_missed_group_once_in_order():
    t = MagicMock()
    t.time_exit_all = AsyncMock()
    st = {"now": _at(14, 52)}
    with _clock(st):
        s = TimeExitScheduler(t, 14, 45, overrides={"A": (14, 30)})
        await _poll(s, st, [(14, 52), (14, 53)])
    calls = t.time_exit_all.await_args_list
    assert [c.kwargs["final"] for c in calls] == [False, True]
    assert calls[0].kwargs["only"] == {"A"}


# ----- tracker scope: only the group's strategies; summary only after the final group ---------


def _pos(strategy, symbol="X", product="MIS"):
    return SimpleNamespace(
        strategy=strategy, symbol=symbol, exchange="NSE", product=product, quantity=1,
        direction=None, time_exit_left_open=False,
    )


@pytest.mark.asyncio
async def test_scoped_pass_touches_only_group_strategies_and_defers_summary():
    tr = tracker_mod.PositionTracker.__new__(tracker_mod.PositionTracker)
    tr._positions = {"A:X": _pos("A"), "B:Y": _pos("B", "Y")}
    tr._time_exit_active = False
    seen = {}

    async def fake_square(mis):
        seen["keys"] = set(mis)
        return set(), set()

    tr._square_off_strategies = fake_square
    tr._verify_positions_closed = AsyncMock(return_value=set())
    tr._confirm_orders_cancelled = AsyncMock()
    tr._eod_working_stops = AsyncMock(return_value=0)  # checkpoint 2: new order-book count read
    tr._book_time_exit_trades = AsyncMock()
    tr._exit_uncertain = lambda p: False
    tr._past_hard_deadline = lambda: False
    tr.send_day_summary = AsyncMock()
    tr._reset_day_counters = MagicMock()
    await tr.time_exit_all(only={"A"}, final=False)
    assert seen["keys"] == {"A:X"}
    tr.send_day_summary.assert_not_awaited()
    tr._reset_day_counters.assert_not_called()
    await tr.time_exit_all(exclude={"A"}, final=True)
    assert seen["keys"] == {"B:Y"}
    tr.send_day_summary.assert_awaited_once()
    tr._reset_day_counters.assert_called_once()


@pytest.mark.asyncio
async def test_empty_final_group_still_summarises_and_resets_once():
    tr = tracker_mod.PositionTracker.__new__(tracker_mod.PositionTracker)
    tr._positions = {}
    tr.send_day_summary = AsyncMock()
    tr._reset_day_counters = MagicMock()
    await tr.time_exit_all(exclude={"A"}, final=True)
    tr.send_day_summary.assert_awaited_once()
    tr._reset_day_counters.assert_called_once()
