"""TimeExitScheduler: fires once a day at the configured IST time, and survives a failure.

startup starts the scheduler with asyncio.create_task and never awaits it, so an exception out
of time_exit_all used to end the task silently: no log line from the scheduler, no error, and
no time exit for the rest of the session.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import tracker as tracker_mod
from signal_engine.tests.log_capture import capturing
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import TimeExitScheduler


def _clock(hour: int, minute: int):
    fake = MagicMock(wraps=datetime)
    fake.now = MagicMock(return_value=datetime(2026, 10, 22, hour, minute, 0, tzinfo=IST))
    return patch.object(tracker_mod, "datetime", fake)


async def _run_one_cycle(scheduler: TimeExitScheduler) -> None:
    async def _stop_after_one(_seconds):
        scheduler.stop()

    with patch("asyncio.sleep", side_effect=_stop_after_one):
        await scheduler.start()


@pytest.mark.asyncio
async def test_fires_at_the_configured_time():
    tracker = MagicMock()
    tracker.time_exit_all = AsyncMock()
    with _clock(14, 45):
        scheduler = TimeExitScheduler(tracker, 14, 45)
        await _run_one_cycle(scheduler)
    tracker.time_exit_all.assert_awaited_once()


@pytest.mark.asyncio
async def test_does_not_fire_before_the_configured_time():
    tracker = MagicMock()
    tracker.time_exit_all = AsyncMock()
    with _clock(14, 44):
        scheduler = TimeExitScheduler(tracker, 14, 45)
        await _run_one_cycle(scheduler)
    tracker.time_exit_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_time_exit_is_logged_and_the_loop_survives():
    tracker = MagicMock()
    tracker.time_exit_all = AsyncMock(side_effect=RuntimeError("boom"))
    with _clock(14, 45), capturing() as logs:
        scheduler = TimeExitScheduler(tracker, 14, 45)
        await _run_one_cycle(scheduler)  # must not raise

    tracker.time_exit_all.assert_awaited_once()  # fired once, not retried
    assert logs.has("TIME EXIT ERROR", "ERROR")


# ---- a failed pass still writes the day summary (operational=FAIL), sends nothing -------------

def _failing_tracker(partial: dict):
    from signal_engine.tests.tracker_fixtures import _make_engine
    from signal_engine.engine.tracker import PositionTracker

    tracker = PositionTracker(_make_engine())

    async def boom(**_scope):
        tracker._eod_day = dict(partial)
        raise RuntimeError("secret detail that must not reach the summary")

    tracker.time_exit_all = AsyncMock(side_effect=boom)
    return tracker


@pytest.mark.asyncio
async def test_failed_pass_logs_fail_summary_clears_counters_and_sends_no_order():
    tracker = _failing_tracker({"eligible": 2, "closed": 1, "times": ["14:45"], "strategies": {"ORB"}})
    with patch("signal_engine.engine.main._send_exit_with_retries", AsyncMock()) as send, \
         patch("signal_engine.engine.tracker.cancel_order", AsyncMock()) as cancel, _clock(14, 45), capturing() as logs:
        scheduler = TimeExitScheduler(tracker, 14, 45)
        await _run_one_cycle(scheduler)
    assert logs.has("TIME EXIT ERROR", "ERROR")
    line = next(m for _, _, m in logs if m.startswith("EOD DAY SUMMARY"))
    assert "operational=FAIL" in line and "exit=UNRESOLVED" in line and "failure=RuntimeError" in line
    assert "eligible=2" in line and "closed=1" in line
    assert "secret detail" not in line and "Traceback" not in line
    assert tracker._eod_day == {}
    assert tracker._eod_failed == ""  # final group: the flag is spent with the summary
    assert send.await_count == 0 and cancel.await_count == 0
    tracker.time_exit_all.assert_awaited_once()  # no retry


@pytest.mark.asyncio
async def test_failed_non_final_group_keeps_fail_for_the_later_final_summary():
    tracker = _failing_tracker({"eligible": 1, "closed": 1, "times": ["14:45"], "strategies": {"A"}})
    scheduler = TimeExitScheduler(tracker, 14, 45)
    with capturing() as logs:
        await scheduler._fire(only={"A"}, final=False)
        assert tracker._eod_failed == "RuntimeError" and tracker._eod_day == {}
        tracker._eod_day = {"eligible": 1, "closed": 1}  # a later group finishes cleanly
        tracker._eod_day_summary()
    lines = [m for _, _, m in logs if m.startswith("EOD DAY SUMMARY")]
    assert len(lines) == 2
    assert "operational=FAIL" in lines[0] and "operational=FAIL" in lines[1]
    assert tracker._eod_failed == ""


@pytest.mark.asyncio
async def test_a_summary_writer_that_fails_does_not_escape_fire():
    tracker = MagicMock()
    tracker.time_exit_all = AsyncMock(side_effect=RuntimeError("boom"))
    tracker._eod_day_summary = MagicMock(side_effect=ValueError("x"))
    with capturing() as logs:
        await TimeExitScheduler(tracker, 14, 45)._fire()  # must not raise
    assert logs.has("TIME EXIT ERROR", "ERROR")
