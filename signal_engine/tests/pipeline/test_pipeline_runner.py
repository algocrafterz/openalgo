"""Runner lifecycle over a simulated day: one path, exactly-once, restart-safe."""

import asyncio
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import pytest

from signal_engine.pipeline.bars import ReplaySource
from signal_engine.pipeline.clock import SimClock
from signal_engine.pipeline.context import RollingContext
from signal_engine.pipeline.runner import Runner
from signal_engine.pipeline.single_source import SingleSourceError
from signal_engine.pipeline.sink import RecordingSink
from signal_engine.pipeline.state import RunnerStateStore

from signal_engine.tests.pipeline.test_pipeline_cycle import DAY, Loader, ScriptedStrategy, bars, cfg, fire, t

DAY_TIMES = [f"{h:02d}:{m:02d}" for h in range(9, 13) for m in range(0, 60, 5) if (h, m) >= (9, 15)]


def make_runner(
    tmp_path, script, start="09:00", sink=None, state=None, source_kind="python", symbols=("AAA",)
):
    strat = ScriptedStrategy(script)
    frames = {s: bars(DAY_TIMES) for s in symbols}
    st = state or RunnerStateStore(str(tmp_path / "s.db"), trades_lookup=lambda s: False)
    c = cfg()
    if source_kind != "python":
        from signal_engine.common.config import RunnerStrategy

        c = type(c)(
            **{**c.__dict__, "strategies": {"BREAKOUT": RunnerStrategy(source_kind, "tp1_only")}}
        )
    runner = Runner(
        clock=SimClock(t(start)),
        source=ReplaySource(frames),
        sink=sink or RecordingSink(),
        strategy=strat,
        context=RollingContext(strat, Loader()),
        state=st,
        cfg=c,
        symbols=list(symbols),
        mode="analyze",
        product="MIS",
        stale_limit_s=60.0,
        halted=lambda: False,
        price_band=(50.0, 1500.0),
        executor=ThreadPoolExecutor(2),
    )
    return runner, st


class TestRun:
    def test_fires_once_each_across_the_day(self, tmp_path):
        script = {"AAA": [fire(at="09:55"), fire(at="10:20", price=101.0)]}
        runner, st = make_runner(tmp_path, script)
        asyncio.run(runner.run(DAY))
        st.close()
        assert [s.sig_id for s in runner.sink.signals] == ["AAA-20260930-0955", "AAA-20260930-1020"]

    def test_stops_after_the_entry_window_cutoff(self, tmp_path):
        script = {"AAA": [fire(at="11:50")]}
        runner, st = make_runner(tmp_path, script)
        asyncio.run(runner.run(DAY))
        st.close()
        assert runner.sink.signals == []
        assert runner.clock.now() <= t("11:50:00")

    def test_no_cycle_runs_before_the_window_opens(self, tmp_path):
        runner, st = make_runner(tmp_path, {})
        asyncio.run(runner.run(DAY))
        st.close()
        assert min(r.bar_close for r in runner.reports) >= t("09:50")

    def test_mid_day_restart_neither_refires_nor_skips(self, tmp_path):
        script = {"AAA": [fire(at="09:55"), fire(at="10:20", price=101.0)]}
        first, st = make_runner(tmp_path, script, start="09:00")
        first.stop_after = t("10:10")
        asyncio.run(first.run(DAY))
        second, _ = make_runner(tmp_path, script, start="10:11", state=st)
        asyncio.run(second.run(DAY))
        st.close()
        got = [s.sig_id for s in first.sink.signals + second.sink.signals]
        assert got == ["AAA-20260930-0955", "AAA-20260930-1020"]

    def test_fires_are_collected_before_gates_for_parity(self, tmp_path):
        script = {"AAA": [fire(at="09:55", price=2000.0)]}  # ineligible, still a Fire
        runner, st = make_runner(tmp_path, script)
        asyncio.run(runner.run(DAY))
        st.close()
        assert runner.sink.signals == []
        assert [f.bar_time for f in runner.fires] == [t("09:55")]

    def test_warmup_summary_is_logged(self, tmp_path):
        from loguru import logger

        lines = []
        hid = logger.add(lambda m: lines.append(str(m)))
        runner, st = make_runner(tmp_path, {})
        asyncio.run(runner.run(DAY))
        st.close()
        logger.remove(hid)
        assert any("warm-up finished" in ln for ln in lines)


class TestSingleSourceGuard:
    class DispatchingSink(RecordingSink):
        dispatches = True

    def test_pine_strategy_refuses_a_dispatching_sink(self, tmp_path):
        runner, st = make_runner(tmp_path, {}, sink=self.DispatchingSink(), source_kind="pine")
        with pytest.raises(SingleSourceError):
            asyncio.run(runner.run(DAY))
        st.close()

    def test_pine_strategy_may_run_in_shadow(self, tmp_path):
        runner, st = make_runner(tmp_path, {}, source_kind="pine")
        asyncio.run(runner.run(DAY))
        st.close()

    def test_python_strategy_may_dispatch(self, tmp_path):
        runner, st = make_runner(tmp_path, {}, sink=self.DispatchingSink())
        asyncio.run(runner.run(DAY))
        st.close()


class FlakyLoader(Loader):
    """History store that fails its first load (a DuckDB lock, say), then recovers."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def load(self, symbols, day, s5, s1):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("historify locked")
        return super().load(symbols, day, s5, s1)


class TestOneFailureDoesNotEndTheDay:
    """One unexpected error used to end Runner.run; run_days then slept until tomorrow, leaving
    entries and the Ladder stopped for the day with only a log line to show for it."""

    def test_a_failed_first_warm_up_is_retried_by_the_next_cycle(self, tmp_path):
        script = {"AAA": [fire(at="09:55")]}
        runner, st = make_runner(tmp_path, script)
        runner._deps.context = RollingContext(runner.strategy, FlakyLoader())
        alerts = []

        async def alert(text):
            alerts.append(text)

        runner._failure_alert = alert
        asyncio.run(runner.run(DAY))
        st.close()
        assert [s.sig_id for s in runner.sink.signals] == ["AAA-20260930-0955"]
        assert len(alerts) == 1 and "warm-up" in alerts[0]

    def test_a_failed_cycle_is_skipped_and_the_day_goes_on(self, tmp_path):
        script = {"AAA": [fire(at="10:20", price=101.0)]}
        runner, st = make_runner(tmp_path, script)

        calls = []

        async def boom_once(bar_close, deps):
            calls.append(bar_close)
            if len(calls) == 2:
                raise RuntimeError("server disconnected")
            return await real_run_cycle(bar_close, deps)

        from signal_engine.pipeline import runner as runner_mod

        real_run_cycle = runner_mod.run_cycle
        alerts = []

        async def alert(text):
            alerts.append(text)

        runner._failure_alert = alert
        runner_mod.run_cycle = boom_once
        try:
            asyncio.run(runner.run(DAY))
        finally:
            runner_mod.run_cycle = real_run_cycle
            st.close()
        assert [s.sig_id for s in runner.sink.signals] == ["AAA-20260930-1020"]
        assert len(alerts) == 1 and "cycle" in alerts[0]

    def test_only_the_first_failure_of_the_day_is_alerted(self, tmp_path):
        runner, st = make_runner(tmp_path, {})

        async def always_boom(bar_close, deps):
            raise RuntimeError("server disconnected")

        from signal_engine.pipeline import runner as runner_mod

        real_run_cycle = runner_mod.run_cycle
        alerts = []

        async def alert(text):
            alerts.append(text)

        runner._failure_alert = alert
        runner_mod.run_cycle = always_boom
        try:
            asyncio.run(runner.run(DAY))
        finally:
            runner_mod.run_cycle = real_run_cycle
            st.close()
        assert len(alerts) == 1


class TestOverrun:
    """S-03: a cycle that runs past the next bar boundary says which bars it skipped."""

    def test_skipped_bars_are_logged(self, tmp_path):
        from unittest.mock import patch

        from loguru import logger

        from signal_engine.pipeline.cycle import CycleReport

        runner, st = make_runner(tmp_path, {"AAA": []})
        runner.stop_after = t("10:00")
        calls = []

        async def slow_cycle(bar_close, deps):
            calls.append(bar_close)
            if len(calls) == 1:
                await runner.clock.sleep_until(bar_close + pd.Timedelta(minutes=12))
            return CycleReport(bar_close=bar_close)

        lines = []
        sink_id = logger.add(lambda m: lines.append(str(m)), level="WARNING")
        try:
            with patch("signal_engine.pipeline.runner.run_cycle", slow_cycle):
                asyncio.run(runner.run(DAY))
        finally:
            logger.remove(sink_id)
            st.close()
        assert any("skipped by overrun" in ln for ln in lines)
