"""recover_main with the history check: a previous completed session missing from the store.

Everything runs on tmp_path with the simulated command runner of test_ops_recovery (no process,
no broker, no OpenAlgo call) and either a fake `history_check` or the real history_gap.check on
a temp DuckDB through the real NSE calendar. The real db/historify.duckdb is never opened.
"""

from __future__ import annotations

import datetime as dt
import functools
import os
from pathlib import Path

import pytest

from signal_engine.ops import __main__ as ops_main
from signal_engine.ops import automation, history_gap, recovery
from signal_engine.tests.ops.test_ops_history_gap import FULL, make_store
from signal_engine.tests.ops.test_ops_recovery import Clock, Sim, World, _calendar, at, steps_run

pytestmark = pytest.mark.filterwarnings("ignore")

TODAY, PREV = "2026-12-08", "2026-12-07"  # Tuesday morning, the Monday that was never backfilled
START = at(TODAY, "08:36")
STOCKS = ["AAA", "BBB", "CCC"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "DB", _calendar(tmp_path, []))
    monkeypatch.delenv(recovery.NOW_ENV, raising=False)
    return World(tmp_path)


class Store:
    """A fake `history_check`: what the store holds is `behind` / `needs_repair`; a successful
    download (HistSim) heals `behind`."""

    def __init__(self, behind=(), needs_repair=(), session=PREV, fail=None):
        self.session = dt.date.fromisoformat(session)
        self.behind = dict.fromkeys(behind, "last bar 2026-12-04")
        self.needs_repair = dict.fromkeys(
            needs_repair, "106 bars on the session, session partly stored"
        )
        self.fail = fail
        self.calls = []

    def check(self, now):
        self.calls.append(now)
        if self.fail:
            raise self.fail
        return history_gap.Gap(
            self.session, len(STOCKS), dict(self.behind), dict(self.needs_repair)
        )

    def heal(self):
        self.behind = {}


class HistSim(Sim):
    """Sim whose successful backfill runs `on_success` (the store receives the bars)."""

    def __init__(self, world, clock, day=PREV, on_success=None):
        super().__init__(world, clock)
        self.current_day = day
        self.on_success = on_success

    def __call__(self, argv, env, out_path, budget, cutoff, stdout_path=None):
        rc, cut = super().__call__(argv, env, out_path, budget, cutoff, stdout_path=stdout_path)
        if self.step_of(argv) == "backfill" and rc == 0 and not cut and self.on_success:
            self.on_success()
        return rc, cut


def go(world, store_check, *, now=START, today=TODAY, sim=None, login=None, day=PREV):
    clock = Clock(now)
    sim = sim or HistSim(world, clock, day)
    sim.clock = clock
    lines = []
    rc = recovery.recover_main(
        today,
        clock=clock,
        sleep=clock.sleep,
        run_command=sim,
        login_ready=login or (lambda: True),
        folder=world.folder,
        logs_dir=world.logs,
        snapshot_dir=str(world.snaps),
        say=lines.append,
        history_check=store_check,
    )
    return rc, sim, clock, lines


def status_file(world, day=PREV):
    return Path(world.folder, f"close-day-{day}-status.tsv")


def manifest_path(world, phase, day=PREV):
    return Path(world.folder, f"{phase}-{day}-run.json")


def text(lines):
    return "\n".join(lines)


# ---- the incident: Monday never backfilled, Tuesday 08:36 ---------------------------------


def test_a_missing_previous_session_with_no_record_runs_backfill_and_value_areas(world):
    store = Store(behind=STOCKS)
    store_heal = HistSim(world, Clock(START), on_success=store.heal)
    rc, sim, _, lines = go(world, store.check, sim=store_heal)
    assert steps_run(sim) == ["backfill", "value_areas"]
    assert rc == 0
    out = text(lines)
    assert f"history check {TODAY}: 3 of 3 stocks the engine trades miss {PREV}" in out
    assert "AAA, BBB, CCC" in out and "running the market data download" in out
    assert f"history check {TODAY}: complete after recovery ({PREV} present for 3 of 3)" in out
    assert "no usable close-day record" not in out


def test_the_no_record_day_writes_only_the_recover_manifest(world):
    store = Store(behind=STOCKS)
    go(world, store.check, sim=HistSim(world, Clock(START), on_success=store.heal))
    assert not status_file(world).exists()  # no synthetic close-day status
    assert not manifest_path(world, "close-day").exists()  # nor a close-day manifest
    steps = {r["step"]: r["result"] for r in world.manifest("close-day-recover", PREV)["steps"]}
    assert steps == {"backfill": recovery.RECOVERED, "value_areas": recovery.RECOVERED}
    assert not manifest_path(world, "close-day-recover", TODAY).exists()  # never today's day


def test_the_download_uses_the_existing_backfill_command_and_the_recover_budget(world):
    store = Store(behind=STOCKS)
    _, sim, _, _ = go(world, store.check, sim=HistSim(world, Clock(START), on_success=store.heal))
    (step, argv), _ = sim.calls
    assert step == "backfill" and argv[0] == "bash" and argv[-1].endswith("backfill_cron.sh")
    assert recovery.STEPS["backfill"].login  # the run waits for the broker login first
    assert recovery.RECOVER_HARD_STOP == "08:55"


# ---- nothing missing ----------------------------------------------------------------------


def test_complete_history_and_no_record_is_the_unchanged_nothing_to_recover(world):
    store = Store()
    rc, sim, _, lines = go(world, store.check)
    assert rc == 0 and sim.calls == []
    assert lines == [f"{PREV}: no usable close-day record (no_record) - nothing to recover."]
    assert not manifest_path(world, "close-day-recover").exists()  # no run was started


def test_complete_history_and_nothing_outstanding_is_unchanged(world):
    world.seed(day=PREV)
    rc, sim, _, lines = go(world, Store().check)
    assert rc == 0 and sim.calls == [] and lines == [f"{PREV}: nothing outstanding."]


def test_no_check_wired_is_the_old_behaviour(world):
    rc, sim, _, lines = go(world, None)
    assert rc == 0 and sim.calls == []
    assert lines == [f"{PREV}: no usable close-day record (no_record) - nothing to recover."]


def test_a_check_that_cannot_be_made_is_said_and_changes_nothing(world):
    store = Store(fail=history_gap.HistoryCheckUnavailable("the price history file is locked"))
    rc, sim, _, lines = go(world, store.check)
    assert rc == 0 and sim.calls == []
    assert lines[0].startswith(f"history check {TODAY}: skipped, the price history could not")
    assert "locked" in lines[0] and "09:12 open-day" in lines[0]
    assert lines[1] == f"{PREV}: no usable close-day record (no_record) - nothing to recover."


@pytest.mark.parametrize("error", [type_("x") for type_ in recovery.HISTORY_CHECK_ERRORS])
def test_every_listed_check_failure_degrades_to_the_old_behaviour(world, error):
    rc, sim, _, lines = go(world, Store(fail=error).check)
    assert rc == 0 and sim.calls == []
    assert lines[0].startswith(f"history check {TODAY}: skipped, the price history could not")
    assert lines[1] == f"{PREV}: no usable close-day record (no_record) - nothing to recover."


def test_an_unlisted_check_failure_is_a_bug_and_is_not_swallowed(world):
    with pytest.raises(RuntimeError, match="bug"):
        go(world, Store(fail=RuntimeError("bug")).check)


def test_a_close_day_that_is_still_running_is_not_checked(world):
    from signal_engine.ops import model

    model.manifest_start("close-day", PREV, pid=os.getpid(), folder=world.folder)
    store = Store(behind=STOCKS)
    rc, sim, _, lines = go(world, store.check)
    assert store.calls == [] and sim.calls == [] and rc == 0
    assert "no usable close-day record (running)" in lines[0]


# ---- a day that is not a trading day, and the day the check looks at ----------------------


@pytest.mark.parametrize("today", ["2026-12-05", "2026-12-06"])  # Saturday, Sunday
def test_a_weekend_never_runs_the_check(world, today):
    store = Store(behind=STOCKS)
    rc, sim, _, lines = go(world, store.check, now=at(today, "08:36"), today=today)
    assert rc == 0 and store.calls == [] and sim.calls == []
    assert "not a trading day" in lines[0]


def test_the_check_is_given_the_morning_clock_and_never_names_today(world):
    store = Store()
    go(world, store.check)
    assert store.calls == [START]
    assert history_gap.last_completed_session(store.calls[0]) == dt.date(2026, 12, 7)


def test_an_nse_holiday_today_never_runs_the_check(world, tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "DB", _calendar(tmp_path, ["2026-12-08"], name="h.db"))
    store = Store(behind=STOCKS)
    rc, sim, _, lines = go(world, store.check)
    assert store.calls == [] and sim.calls == [] and "not a trading day" in lines[0]


# ---- the real check, the real calendar and a temp store, end to end -----------------------


def real_check(store_path, stocks):
    return functools.partial(history_gap.check, symbols=stocks, path=store_path)


def inserting(path, day, stocks):
    def insert():
        make_into(path, {s: [(day, *FULL)] for s in stocks})

    return insert


def make_into(path, spec):
    import duckdb

    from signal_engine.tests.ops.test_ops_history_gap import epoch

    con = duckdb.connect(path)
    for symbol, spans in spec.items():
        for day, first, last in spans:
            con.execute(
                "INSERT INTO market_data SELECT ?, 'NSE', '1m', t, 100.0 FROM range(?, ?, 60) r(t)",
                [symbol, epoch(day, first), epoch(day, last) + 60],
            )
    con.close()


def test_end_to_end_incident_then_idempotent_rerun(world, tmp_path):
    path = make_store(tmp_path / "h.duckdb", {s: [("2026-12-04", *FULL)] for s in STOCKS})
    check = real_check(path, STOCKS)
    sim = HistSim(world, Clock(START), on_success=inserting(path, PREV, STOCKS))
    rc, sim, clock, lines = go(world, check, sim=sim)
    assert rc == 0 and steps_run(sim) == ["backfill", "value_areas"]
    assert f"complete after recovery ({PREV} present for 3 of 3)" in text(lines)
    # a second run (the cron fires again, or the owner runs it) sees the data and does nothing
    sim2 = HistSim(world, Clock(START))
    rc2, sim2, _, lines2 = go(world, check, sim=sim2)
    assert rc2 == 0 and sim2.calls == []
    assert lines2 == [f"{PREV}: no usable close-day record (no_record) - nothing to recover."]


def test_end_to_end_todays_partial_bars_do_not_hide_a_missing_session(world, tmp_path):
    # 09:25 is outside the real run window, but today's bars must never mark the session complete
    path = make_store(
        tmp_path / "h.duckdb",
        {s: [("2026-12-04", *FULL), ("2026-12-08", "09:15", "09:24")] for s in STOCKS},
    )
    gap = history_gap.check(at(TODAY, "09:25"), symbols=STOCKS, path=path)
    assert gap.session == dt.date(2026, 12, 7) and not gap.complete
    # the daily download skips a stock whose newest bar is today: reported, not started
    rc, sim, _, lines = go(world, real_check(path, STOCKS))
    assert rc == 1 and sim.calls == [] and "WARNING 3 of 3 stocks" in lines[0]


def test_end_to_end_monday_morning_checks_friday(world, tmp_path):
    path = make_store(tmp_path / "h.duckdb", {s: [("2026-12-03", *FULL)] for s in STOCKS})
    friday = "2026-12-04"
    sim = HistSim(world, Clock(at("2026-12-07", "08:36")), friday, inserting(path, friday, STOCKS))
    rc, sim, _, lines = go(
        world, real_check(path, STOCKS), now=at("2026-12-07", "08:36"), today="2026-12-07", sim=sim
    )
    assert rc == 0 and steps_run(sim) == ["backfill", "value_areas"]
    assert f"miss {friday}" in text(lines)
    assert manifest_path(world, "close-day-recover", friday).exists()
    assert not manifest_path(world, "close-day-recover", "2026-12-05").exists()  # no weekend day


def test_end_to_end_the_day_after_a_holiday_checks_the_session_before_it(
    world, tmp_path, monkeypatch
):
    monkeypatch.setattr(automation, "DB", _calendar(tmp_path, ["2026-11-24"], name="h.db"))
    path = make_store(tmp_path / "h.duckdb", {s: [("2026-11-20", *FULL)] for s in STOCKS})
    mon = "2026-11-23"
    now = at("2026-11-25", "08:36")
    sim = HistSim(world, Clock(now), mon, inserting(path, mon, STOCKS))
    rc, sim, _, lines = go(world, real_check(path, STOCKS), now=now, today="2026-11-25", sim=sim)
    assert rc == 0 and f"miss {mon}" in text(lines)  # 11-24 is skipped by both calendars


# ---- partly stored sessions ---------------------------------------------------------------


def test_only_partly_stored_stocks_start_nothing_and_say_why_and_exit_1(world):
    store = Store(needs_repair=["AAA", "BBB"])
    rc, sim, _, lines = go(world, store.check)
    assert rc == 1 and sim.calls == []
    assert (
        f"history check {TODAY}: WARNING 2 of 3 stocks have {PREV} only partly stored" in lines[0]
    )
    assert "compares dates only and cannot repair them" in lines[0]
    assert "--interval 1m --start 2026-12-07 --end 2026-12-07" in lines[0]
    assert not manifest_path(world, "close-day-recover").exists()


def test_partly_stored_with_a_clean_record_exits_1_and_runs_nothing(world):
    world.seed(day=PREV)
    rc, sim, _, lines = go(world, Store(needs_repair=["AAA"]).check)
    assert rc == 1 and sim.calls == [] and "nothing outstanding" in lines[-1]


def test_missing_and_partly_stored_together_download_then_report_the_rest(world):
    store = Store(behind=["AAA"], needs_repair=["BBB"])
    sim = HistSim(world, Clock(START), on_success=store.heal)
    rc, sim, _, lines = go(world, store.check, sim=sim)
    out = text(lines)
    assert steps_run(sim) == ["backfill", "value_areas"] and rc == 1
    assert "1 more have it only partly (BBB)" in out
    assert f"STILL MISSING {PREV} for 1 stocks (BBB)" in out


# ---- failure, retry, login ----------------------------------------------------------------


def test_a_failed_download_is_explicit_logged_and_recorded_then_a_rerun_recovers(world):
    store = Store(behind=STOCKS)
    clock = Clock(START)
    failing = HistSim(world, clock, on_success=store.heal)
    failing.mode["backfill"] = "fail"
    rc, sim, _, lines = go(world, store.check, sim=failing)
    out = text(lines)
    assert rc == 1 and steps_run(sim) == ["backfill"]  # value_areas is blocked, not run
    assert f"history check {TODAY}: STILL MISSING {PREV} for 3 stocks (AAA, BBB, CCC)" in out
    assert "the market data download: the market data download stopped with an error" in out
    assert "the runners for them will not start" in out and "Next:" in out
    assert f"--start {PREV} --end {PREV}" in out and "never during market hours" in out
    assert "backfill_cron.sh" not in out
    steps = {r["step"]: r["result"] for r in world.manifest("close-day-recover", PREV)["steps"]}
    assert steps["backfill"] == recovery.FAILED and steps["value_areas"] == recovery.BLOCKED
    assert not status_file(world).exists()
    # the next run (a second cron firing or the owner) goes through the same path and succeeds
    ok = HistSim(world, Clock(START), on_success=store.heal)
    rc2, sim2, _, lines2 = go(world, store.check, sim=ok)
    assert rc2 == 0 and steps_run(sim2) == ["backfill", "value_areas"]
    assert "complete after recovery" in text(lines2)
    runs = world.manifest("close-day-recover", PREV)
    assert runs["steps"][-1]["result"] == recovery.RECOVERED  # attempts are appended, not lost
    # and a third run has nothing to do
    rc3, sim3, _, lines3 = go(world, store.check, sim=HistSim(world, Clock(START)))
    assert rc3 == 0 and sim3.calls == [] and "nothing to recover" in lines3[0]


def test_a_download_without_its_final_check_is_not_a_recovered_step(world):
    store = Store(behind=STOCKS)
    sim = HistSim(world, Clock(START), on_success=store.heal)
    sim.mode["backfill"] = "no_verify"
    rc, sim, _, lines = go(world, store.check, sim=sim)
    out = text(lines)
    assert rc == 1 and "stopped before its final check" in out
    assert "recovery unresolved" in out  # the step is not claimed as recovered
    # the bars are in the store (the data decides the history line), so the line says so
    assert f"complete after recovery ({PREV} present for 3 of 3)" in out


def test_the_login_wait_is_the_existing_one_and_the_download_follows(world):
    store = Store(behind=STOCKS)
    polls = {"n": 0}

    def login():
        polls["n"] += 1
        return polls["n"] > 4  # not logged in for four polls (about 1 minute), then ready

    clock = Clock(START)
    sim = HistSim(world, clock, on_success=store.heal)
    rc, sim, clock, lines = go(world, store.check, sim=sim, login=login)
    assert rc == 0 and polls["n"] == 5 and steps_run(sim) == ["backfill", "value_areas"]
    assert clock() >= START + dt.timedelta(seconds=4 * recovery.LOGIN_POLL_SECONDS)


def test_no_login_in_time_leaves_it_open_explicitly_and_starts_nothing(world):
    store = Store(behind=STOCKS)
    rc, sim, clock, lines = go(world, store.check, login=lambda: False)
    out = text(lines)
    assert rc == 1 and sim.calls == []
    assert "the broker login of today was not found in time" in out
    assert f"STILL MISSING {PREV} for 3 stocks" in out
    # the wait stops 450 s before the 08:54 step cutoff (08:46:30), one 15 s poll at most late
    assert clock() <= at(TODAY, "08:46") + dt.timedelta(seconds=45)
    steps = {r["step"]: r["result"] for r in world.manifest("close-day-recover", PREV)["steps"]}
    assert steps["backfill"] == recovery.INCOMPLETE and steps["value_areas"] == recovery.BLOCKED
    assert not status_file(world).exists()


def test_a_download_that_runs_out_of_time_is_timed_out_not_recovered(world):
    store = Store(behind=STOCKS)
    sim = HistSim(world, Clock(START), on_success=store.heal)
    sim.mode["backfill"] = "cut"
    rc, sim, _, lines = go(world, store.check, sim=sim)
    assert rc == 1 and "STILL MISSING" in text(lines) and "ran out of time" in text(lines)


def test_the_recheck_failing_after_a_good_download_does_not_claim_a_gap_or_a_fix(world):
    class OnceThenBroken(Store):
        def check(self, now):
            if self.calls:
                self.calls.append(now)
                raise history_gap.HistoryCheckUnavailable("locked")
            return super().check(now)

    store = OnceThenBroken(behind=STOCKS)
    sim = HistSim(world, Clock(START), on_success=store.heal)
    rc, sim, _, lines = go(world, store.check, sim=sim)
    out = text(lines)
    assert rc == 0 and "skipped, the price history could not be checked (locked)" in out
    assert "complete after recovery" not in out and "STILL MISSING" not in out


# ---- a close-day record exists ------------------------------------------------------------


def test_a_record_with_backfill_outstanding_does_not_run_it_twice(world):
    world.seed({"backfill": 1}, day=PREV)
    store = Store(behind=STOCKS)
    sim = HistSim(world, Clock(START), on_success=store.heal)
    rc, sim, _, lines = go(world, store.check, sim=sim)
    assert steps_run(sim) == ["backfill", "value_areas"] and rc == 0
    # with a record the rows go to the close-day status file as before (the existing behaviour)
    assert "backfill\t" in status_file(world).read_text()


def test_a_record_with_gap_and_other_outstanding_steps_runs_them_in_order(world):
    world.seed({"track": 1}, day=PREV)
    store = Store(behind=STOCKS)
    sim = HistSim(world, Clock(START), on_success=store.heal)
    rc, sim, _, _ = go(world, store.check, sim=sim)
    assert steps_run(sim) == ["backfill", "value_areas", "track"] and rc == 0


# ---- wiring -------------------------------------------------------------------------------


def test_the_recover_command_passes_the_real_history_check(monkeypatch):
    seen = {}
    monkeypatch.setattr(recovery, "recover_main", lambda **kw: seen.update(kw) or 0)
    assert ops_main.main(["recover"]) == 0
    assert seen == {"history_check": history_gap.check}


def test_no_other_caller_checks_the_history_by_default():
    import inspect

    sig = inspect.signature(recovery.recover_main)
    assert sig.parameters["history_check"].default is None  # tests and the 16:01 retry: off
    assert "history_check" not in inspect.signature(recovery.retry_main).parameters
