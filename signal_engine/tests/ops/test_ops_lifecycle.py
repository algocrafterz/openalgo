"""Lifecycle reconciler: classification table, real event vectors, markers, journal, CLI safety.

The real vectors are copied from this machine's System and Task Scheduler logs (EventData names
as Windows reports them). Nothing here reads Windows: every Windows answer comes from a stub runner.
"""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime, timedelta, timezone

import pytest

from signal_engine.ops import lifecycle as lc

IST = timezone(timedelta(hours=5, minutes=30))


def ist(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=IST).astimezone(UTC)


def ev(provider: str, event_id: int, at: str, **data) -> lc.WinEvent:
    return lc.WinEvent(ist(at), provider, event_id, {k: str(v) for k, v in data.items()})


def evidence(**kw) -> lc.Evidence:
    base = {
        "session_id": "s-prev",
        "gap_start": ist("2026-12-01 10:00:00"),
        "gap_end": ist("2026-12-01 10:30:00"),
        "last_healthy": ist("2026-12-01 10:00:00"),
        "win_boot_now": ist("2026-11-25 16:27:40"),
        "wsl_boot_prev": "boot-a",
        "wsl_boot_now": "boot-a",
        "win_events": (),
        "supervisor_alive": False,
    }
    base.update(kw)
    return lc.Evidence(**base)


def k41(at: str, bugcheck: int = 0, button: int = 0) -> lc.WinEvent:
    return ev(
        lc.KERNEL_POWER,
        41,
        at,
        BugcheckCode=bugcheck,
        PowerButtonTimestamp=button,
        SleepInProgress=0,
    )


BOOTED = {"win_boot_now": ist("2026-12-01 10:20:00")}


# ------------------------------------------------------------------- the nine classes (synthetic)


def test_planned_app_stop_from_clean_stop_marker():
    inc = lc.classify(
        evidence(
            clean_stop={"session_id": "s-prev", "reason": "scheduled", "stop_requested": "yes"}
        )
    )
    assert (inc.cls, inc.confidence, inc.initiator, inc.incident) == (
        lc.PLANNED_APP_STOP,
        lc.CONFIRMED,
        "unknown",
        True,
    )


def test_planned_windows_shutdown_from_6006_only():
    inc = lc.classify(
        evidence(**BOOTED, win_events=(ev(lc.EVENTLOG, 6006, "2026-12-01 10:10:00"),))
    )
    assert (inc.cls, inc.confidence) == (lc.PLANNED_WINDOWS_SHUTDOWN, lc.CONFIRMED)


def test_power_button_is_manual_power_off_probable_and_never_names_a_person():
    inc = lc.classify(
        evidence(**BOOTED, win_events=(k41("2026-12-01 10:19:00", button=133000000000),))
    )
    assert (inc.cls, inc.confidence, inc.initiator) == (
        lc.MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN,
        lc.PROBABLE,
        "unknown",
    )


@pytest.mark.parametrize(
    "events",
    [
        (k41("2026-12-01 10:19:00"),),
        (ev(lc.EVENTLOG, 6008, "2026-12-01 10:19:30"),),
        (k41("2026-12-01 10:19:00"), ev(lc.EVENTLOG, 6008, "2026-12-01 10:19:30")),
    ],
)
def test_generic_41_or_6008_is_unexpected_power_loss_not_bugcheck(events):
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.confidence) == (lc.UNEXPECTED_POWER_LOSS, lc.PROBABLE)
    assert inc.cls != lc.WINDOWS_BUGCHECK


def test_bugcheck_only_with_a_nonzero_code():
    inc = lc.classify(
        evidence(**BOOTED, win_events=(k41("2026-12-01 10:19:00", bugcheck=0x9F, button=1),))
    )
    assert (inc.cls, inc.confidence) == (lc.WINDOWS_BUGCHECK, lc.CONFIRMED)
    assert inc.details["bugcheck_codes"] == ["0x9f"]


def test_bugcheck_from_event_1001():
    event = ev(
        "Microsoft-Windows-WER-SystemErrorReporting",
        1001,
        "2026-12-01 10:21:00",
        param1="0x0000009f",
    )
    inc = lc.classify(evidence(**BOOTED, win_events=(event,)))
    assert inc.cls == lc.WINDOWS_BUGCHECK


def test_application_log_1001_from_another_provider_is_not_a_bugcheck():
    event = ev("Windows Error Reporting", 1001, "2026-12-01 10:21:00")
    inc = lc.classify(evidence(**BOOTED, win_events=(event,)))
    assert inc.cls == lc.UNKNOWN_CLASS


def test_sleep_in_a_live_session_is_not_an_incident():
    sleep = ev(
        lc.POWER_TROUBLESHOOTER,
        1,
        "2026-12-01 10:30:05",
        SleepTime="2026-12-01T04:30:30Z",
        WakeTime="2026-12-01T05:00:00Z",
    )
    inc = lc.classify(evidence(live=True, win_events=(sleep,)))
    assert (inc.cls, inc.incident) == (lc.SLEEP_HIBERNATION, False)


def test_wsl_termination_when_only_the_vm_restarted():
    inc = lc.classify(evidence(wsl_boot_now="boot-b"))
    assert (inc.cls, inc.confidence) == (lc.WSL_TERMINATION, lc.PROBABLE)


def test_wsl_termination_confirmed_when_shutdown_was_recorded():
    record = {"event": "wsl_shutdown", "ts": "2026-12-01T10:05:00+05:30", "initiator": "anand"}
    inc = lc.classify(evidence(wsl_boot_now="boot-b", journal=(record,)))
    assert (inc.cls, inc.confidence, inc.initiator) == (lc.WSL_TERMINATION, lc.CONFIRMED, "anand")


@pytest.mark.parametrize("reason", sorted(lc.CRASH_REASONS))
def test_supervisor_recorded_crash_is_app_crash_confirmed(reason):
    clean = {"session_id": "s-prev", "reason": reason, "stop_requested": "no"}
    inc = lc.classify(evidence(clean_stop=clean))
    assert (inc.cls, inc.confidence) == (lc.APP_CRASH, lc.CONFIRMED)


def test_supervisor_gone_without_any_record_is_app_crash_probable():
    inc = lc.classify(evidence(supervisor_alive=False))
    assert (inc.cls, inc.confidence) == (lc.APP_CRASH, lc.PROBABLE)


def test_anything_else_is_unknown():
    inc = lc.classify(evidence(supervisor_alive=None))
    assert (inc.cls, inc.confidence) == (lc.UNKNOWN_CLASS, lc.UNKNOWN)


# ------------------------------------------------------------------------ real vectors


def end(invocation: str, at: str, code=0) -> dict:
    return {"event": "end", "ts": at, "invocation_id": invocation, "exit_code": code}


def test_real_2026_12_03_restart_then_stop_is_planned_app_stop_initiator_unknown():
    # Both completed ("Command 'restart' completed" 04:25:22, "Command 'stop' completed" 04:26:48
    # in the deployed openalgoctl.log), so each has an end record with exit_code 0. No task
    # launched either (Task Scheduler 129) and no log names the parent: reason unknown.
    journal = (
        {
            "event": "invoke",
            "command": "restart",
            "ts": "2026-12-03T04:24:49+05:30",
            "source": "unknown",
            "initiator": "unknown",
            "reason": "unknown",
            "pid": 1111,
            "invocation_id": "a",
        },
        {
            "event": "invoke",
            "command": "stop",
            "ts": "2026-12-03T04:26:40+05:30",
            "source": "unknown",
            "initiator": "unknown",
            "reason": "unknown",
            "pid": 2222,
            "invocation_id": "b",
        },
        end("a", "2026-12-03T04:25:22+05:30"),
        end("b", "2026-12-03T04:26:48+05:30"),
    )
    e = evidence(
        gap_start=ist("2026-12-03 04:24:10"),
        last_healthy=ist("2026-12-03 04:24:10"),
        gap_end=ist("2026-12-03 08:31:00"),
        journal=journal,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.initiator) == (
        lc.PLANNED_APP_STOP,
        lc.CONFIRMED,
        "unknown",
    )


REAL_SLEEP = (
    ev(lc.KERNEL_POWER, 187, "2026-12-03 05:27:47.186"),
    ev(lc.KERNEL_POWER, 42, "2026-12-03 05:27:55.426", TargetState=5, EffectiveState=5, Reason=4),
    ev(lc.KERNEL_POWER, 107, "2026-12-03 05:28:00.297"),
    ev(
        lc.POWER_TROUBLESHOOTER,
        1,
        "2026-12-03 07:59:51.659",
        SleepTime="2026-12-02T23:57:47.1864365Z",
        WakeTime="2026-12-03T02:29:51.0608793Z",
        WakeSourceText="Windows will execute 'NT TASK\\openAlgoKeepAwake' scheduled task that requested waking the computer.",
    ),
    ev(lc.KERNEL_POWER, 506, "2026-12-03 07:59:50.139"),
)


def test_real_2026_12_03_sleep_is_sleep_hibernation_not_incident():
    e = evidence(
        live=True,
        gap_start=ist("2026-12-03 05:27:12"),
        last_healthy=ist("2026-12-03 05:27:12"),
        gap_end=ist("2026-12-03 08:00:55"),
        win_boot_now=ist("2026-11-25 16:27:40"),
        win_events=REAL_SLEEP,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.incident) == (lc.SLEEP_HIBERNATION, lc.CONFIRMED, False)
    assert "openAlgoKeepAwake" in inc.sleep[0]["wake_source"]


AUTOSTOP = {
    "event": "invoke",
    "command": "stop",
    "ts": "2026-12-02T16:31:01+05:30",
    "source": "unknown",
    "initiator": "unknown",
    "reason": "scheduled",
    "pid": 62240,
    "parent_name": "svchost.exe",
    "invocation_id": "autostop-1",
}
# "Command 'stop' completed" at 16:31:05 in the deployed openalgoctl.log.
AUTOSTOP_END = end("autostop-1", "2026-12-02T16:31:05+05:30")


@pytest.mark.parametrize(
    ("tasks", "expected"),
    [
        ({62240: "openAlgoAutoStop"}, "openAlgoAutoStop"),
        ({99999: "openAlgoAutoStop"}, "unknown"),
        ({}, "unknown"),
    ],
)
def test_real_2026_12_02_autostop_initiator_from_event_129_pid(tasks, expected):
    e = evidence(
        gap_start=ist("2026-12-02 16:30:20"),
        last_healthy=ist("2026-12-02 16:30:20"),
        gap_end=ist("2026-12-03 08:31:00"),
        journal=(AUTOSTOP, AUTOSTOP_END),
        task_by_pid=tasks,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.initiator) == (lc.PLANNED_APP_STOP, lc.CONFIRMED, expected)


def test_real_2026_11_12_update_restart_is_planned_windows_shutdown():
    events = (
        ev(
            lc.USER32,
            1074,
            "2026-11-12 05:03:04",
            param1="C:\\Windows\\uus\\packages\\preview\\AMD64\\MoUsoCoreWorker.exe (GENIE)",
            param2="GENIE",
            param3="Operating System: Service pack (Planned)",
            param4="0x80020010",
            param5="restart",
            param6="",
            param7="NT AUTHORITY\\SYSTEM",
        ),
        ev(lc.EVENTLOG, 6006, "2026-11-12 05:11:03"),
        ev(lc.KERNEL_GENERAL, 13, "2026-11-12 05:11:09"),
        ev(lc.KERNEL_GENERAL, 12, "2026-11-12 05:11:22"),
    )
    e = evidence(
        gap_start=ist("2026-11-12 05:02:30"),
        last_healthy=ist("2026-11-12 05:02:30"),
        gap_end=ist("2026-11-12 08:31:00"),
        win_boot_now=ist("2026-11-12 05:11:21"),
        wsl_boot_now="boot-b",
        win_events=events,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.initiator) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        lc.CONFIRMED,
        "NT AUTHORITY\\SYSTEM",
    )
    assert "MoUsoCoreWorker.exe" in inc.details["process"]
    assert inc.details["reason"] == "Operating System: Service pack (Planned)"


def test_real_2026_11_25_user_restart_is_planned_windows_shutdown():
    events = (
        ev(
            lc.USER32,
            1074,
            "2026-11-25 16:15:13",
            param1="C:\\Windows\\System32\\RuntimeBroker.exe (GENIE)",
            param2="GENIE",
            param3="Other (Unplanned)",
            param4="0x0",
            param5="restart",
            param6="",
            param7="GENIE\\Anand",
        ),
        ev(lc.EVENTLOG, 6006, "2026-11-25 16:22:20"),
    )
    e = evidence(
        gap_start=ist("2026-11-25 16:14:50"),
        last_healthy=ist("2026-11-25 16:14:50"),
        gap_end=ist("2026-11-25 16:35:00"),
        win_boot_now=ist("2026-11-25 16:27:40"),
        win_events=events,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.initiator, inc.details["type"]) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        "GENIE\\Anand",
        "restart",
    )


def test_real_wsl_uptime_artefact_with_same_boot_id_is_not_wsl_termination():
    # 2026-11-30: `uptime -s` said 01:13 while `who -b` said 2026-11-25 18:13; boot_id unchanged.
    e = evidence(wsl_boot_prev="3968a488", wsl_boot_now="3968a488", supervisor_alive=None)
    assert lc.classify(e).cls != lc.WSL_TERMINATION


def test_missing_heartbeat_alone_is_unknown_never_power_loss():
    e = evidence(last_healthy=None, supervisor_alive=None)
    inc = lc.classify(e)
    assert inc.cls == lc.UNKNOWN_CLASS
    assert inc.cls != lc.UNEXPECTED_POWER_LOSS


def test_boot_changed_but_events_rotated_out_is_unknown():
    inc = lc.classify(evidence(**BOOTED, win_events=()))
    assert (inc.cls, inc.rule) == (lc.UNKNOWN_CLASS, "5")


def test_boot_changed_and_events_unreadable_is_unknown_with_reason():
    inc = lc.classify(evidence(**BOOTED, win_events=None, win_note="denied"))
    assert inc.cls == lc.UNKNOWN_CLASS
    assert any("unavailable (denied)" in line for line in inc.evidence)


# ------------------------------------------------------------------- reconcile, markers, journal


def _markers(tmp_path, clean=None):
    lc_dir, win_dir = tmp_path / "lc", tmp_path / "win"
    (lc_dir / "prev").mkdir(parents=True)
    prev = {
        "session_id": "s-prev",
        "boot_id": "boot-a",
        "supervisor_pid": "999999999",
        "started_at": "2026-12-02T08:31:00+05:30",
    }
    (lc_dir / "prev" / "session.json").write_text(json.dumps(prev))
    (lc_dir / "prev" / "last_healthy.json").write_text(
        json.dumps({"session_id": "s-prev", "ts": "2026-12-02T16:30:20+05:30"})
    )
    if clean:
        (lc_dir / "prev" / "clean_stop.json").write_text(json.dumps(clean))
    (lc_dir / "session.json").write_text(
        json.dumps(
            {"session_id": "s-new", "boot_id": "boot-a", "started_at": "2026-12-03T08:31:00+05:30"}
        )
    )
    win_dir.mkdir()
    (win_dir / "ctl-journal.jsonl").write_text(
        json.dumps(AUTOSTOP) + "\n" + json.dumps(AUTOSTOP_END) + "\n"
    )
    return str(lc_dir), str(win_dir)


def _runner(
    boot="2026-11-25T10:57:40.5Z",
    events=(),
    tasks=({"task": "\\openAlgoAutoStop", "pid": "62240"},),
):
    def run(script, timeout):
        assert "Get-WinEvent" in script and 0 < timeout <= lc.POWERSHELL_SECONDS
        return "noise\nLCJSON:" + json.dumps(
            {"boot": boot, "events": list(events), "tasks": list(tasks), "errors": []}
        )

    return run


NOW = ist("2026-12-03 08:32:00")


def test_reconcile_twice_records_exactly_one_incident(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    first = lc.reconcile(lc_dir, win_dir, NOW, _runner(), wsl_boot_now="boot-a")
    second = lc.reconcile(lc_dir, win_dir, NOW, _runner(), wsl_boot_now="boot-a")
    assert first["class"] == lc.PLANNED_APP_STOP and first["initiator"] == "openAlgoAutoStop"
    assert second is None
    rows = lc.read_jsonl([os.path.join(win_dir, "ctl-journal.jsonl")])
    assert sum(1 for r in rows if r.get("event") == "INCIDENT") == 1
    assert len(lc.recent_incidents(lc_dir, 10)) == 1
    assert "PLANNED_APP_STOP" in open(os.path.join(win_dir, "INCIDENTS.txt")).read()


def test_reconcile_id_is_sha256_of_session_and_last_healthy(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    record = lc.reconcile(lc_dir, win_dir, NOW, _runner(), wsl_boot_now="boot-a")
    key = lc._iso(lc.parse_ts("2026-12-02T16:30:20+05:30"))
    assert record["incident_id"] == lc.incident_id("s-prev", key)
    assert len(record["incident_id"]) == 16


def test_reconcile_live_sleep_gap_is_recorded_once_as_not_incident(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    rows = [{"t": e.ts.isoformat(), "p": e.provider, "id": e.id, "d": e.data} for e in REAL_SLEEP]
    start = ist("2026-12-03 05:27:12")
    now = ist("2026-12-03 08:00:55")
    one = lc.reconcile(
        lc_dir, win_dir, now, _runner(events=rows), live_gap_from=start, wsl_boot_now="boot-a"
    )
    two = lc.reconcile(
        lc_dir, win_dir, now, _runner(events=rows), live_gap_from=start, wsl_boot_now="boot-a"
    )
    assert one["class"] == lc.SLEEP_HIBERNATION and one["incident"] is False
    assert two is None


def test_reconcile_event_fetch_timeout_degrades_to_unknown(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    (tmp_path / "win" / "ctl-journal.jsonl").write_text("")
    record = lc.reconcile(lc_dir, win_dir, NOW, lambda s, t: None, wsl_boot_now="boot-a")
    assert record["class"] == lc.UNKNOWN_CLASS
    assert any("windows events unavailable" in line for line in record["evidence"])


def test_reconcile_runner_that_raises_is_swallowed(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)

    def boom(script, timeout):
        raise PermissionError("access denied")

    record = lc.reconcile(lc_dir, win_dir, NOW, boom, wsl_boot_now="boot-a")
    assert record is not None  # the journal stop record still decides


def test_reconcile_without_previous_session_records_nothing(tmp_path):
    assert lc.reconcile(str(tmp_path / "none"), str(tmp_path / "w"), NOW, _runner()) is None


def test_atomic_write_failure_between_temp_and_replace_leaves_no_partial(tmp_path, monkeypatch):
    target = tmp_path / "last_healthy.json"
    target.write_text('{"old": true}\n')

    def fail(src, dst):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr(lc.os, "replace", fail)
    assert lc.atomic_write_json(str(target), {"new": True}) is False
    assert json.loads(target.read_text()) == {"old": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["last_healthy.json"]


def test_journal_rotation_at_1mb_keeps_exactly_five_generations(tmp_path):
    path = str(tmp_path / "ctl-journal.jsonl")
    blob = {"event": "x", "pad": "y" * 300_000}
    for _ in range(40):
        assert lc.append_jsonl(path, blob)
    names = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("ctl-journal"))
    assert names == ["ctl-journal.jsonl"] + [f"ctl-journal.jsonl.{i}" for i in range(1, 6)]
    assert all(os.path.getsize(tmp_path / n) <= lc.JOURNAL_MAX_BYTES + 400_000 for n in names)


def test_append_to_dev_full_returns_false_and_never_raises():
    assert lc.append_jsonl("/dev/full", {"event": "x"}, rotate=False) is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_reconcile_cli_with_unwritable_dirs_exits_zero(tmp_path, monkeypatch):
    lc_dir, win_dir = _markers(tmp_path)
    for d in (lc_dir, win_dir):
        os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)
    try:
        monkeypatch.setattr(lc, "LC_DIR", lc_dir)
        monkeypatch.setattr(lc, "WIN_DIR", win_dir)
        monkeypatch.setattr(lc, "default_runner", lambda s, t: None)
        assert lc.main(["reconcile"]) == 0
    finally:
        for d in (lc_dir, win_dir):
            os.chmod(d, stat.S_IRWXU)


def test_cli_swallows_unexpected_errors(monkeypatch):
    def boom(**kw):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(lc, "reconcile", boom)
    assert lc.main(["reconcile"]) == 0


def test_cli_incidents_prints_lifecycle_lines(tmp_path, monkeypatch, capsys):
    lc_dir, win_dir = _markers(tmp_path)
    lc.reconcile(lc_dir, win_dir, NOW, _runner(), wsl_boot_now="boot-a")
    monkeypatch.setattr(lc, "LC_DIR", lc_dir)
    assert lc.main(["incidents", "3"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Lifecycle: ") and "PLANNED_APP_STOP" in out and "STATUS:" not in out


def test_parse_windows_output_marks_missing_events_unavailable():
    facts = lc.parse_windows_output(
        'LCJSON:{"boot":null,"events":null,"tasks":[],"errors":["System: UnauthorizedAccessException"]}'
    )
    assert facts.events is None and "Unauthorized" in facts.note


def test_build_script_restricts_ids_window_and_count():
    queries = ((62240, ist("2026-12-02 16:26:01"), ist("2026-12-02 16:32:01")),)
    script = lc.build_script(ist("2026-12-03 04:00:00"), ist("2026-12-03 08:00:00"), queries)
    for token in (
        "-MaxEvents $n",
        "StartTime=$s;EndTime=$e;Id=@(12,13,20,27,41,1001,1074,6005,6006,6008)} 200",
        "ProviderName='Microsoft-Windows-Power-Troubleshooter';StartTime=$s;EndTime=$e;Id=@(1)} 100",
        # The 129 read is one narrow query per recorded stop: its PID and a 6-minute window.
        "@{p='62240';a='2026-12-02T10:56:01.000Z';b='2026-12-02T11:02:01.000Z'}",
        "Data[@Name='ProcessID']",
        "-FilterXPath $xp -MaxEvents 5",
    ):
        assert token in script
    assert "Security" not in script
    for unused in ("42", "107", "187", "506", "507"):
        assert f",{unused}," not in script and f"({unused}," not in script


def test_build_script_avoids_powershell_reserved_words_as_function_names():
    # `Data` is a PowerShell keyword (data sections): a function named Data made the whole script
    # a parse error, so every fetch returned nothing. Found against the real Windows host.
    script = lc.build_script(ist("2026-12-03 04:00:00"), ist("2026-12-03 08:00:00"))
    assert "function Data(" not in script and "function EvData(" in script


# ------------------------------------------------------------------- review fixes (H2, L2, L7)


def fast_startup_events(at_hour: str = "2026-12-01") -> tuple:
    """A Fast Startup (hybrid) Shut down and the hybrid boot after it. LastBootUpTime is unchanged
    by a hybrid shutdown, so only the events show that Windows went down."""
    return (
        ev(
            lc.USER32,
            1074,
            f"{at_hour} 10:05:00",
            param1="C:\\Windows\\System32\\RuntimeBroker.exe (GENIE)",
            param2="GENIE",
            param3="Other (Unplanned)",
            param4="0x0",
            param5="power off",
            param6="",
            param7="GENIE\\Anand",
        ),
        ev(lc.EVENTLOG, 6006, f"{at_hour} 10:05:30"),
        ev(lc.KERNEL_GENERAL, 12, f"{at_hour} 10:20:00"),
        ev(lc.KERNEL_BOOT, 27, f"{at_hour} 10:20:00", BootType=1),
        ev(lc.EVENTLOG, 6005, f"{at_hour} 10:20:15"),
    )


def test_fast_startup_shutdown_with_unchanged_boot_time_is_planned_windows_shutdown():
    e = evidence(win_events=fast_startup_events(), wsl_boot_now="boot-b")
    assert e.win_boot_now < e.gap_start  # LastBootUpTime unchanged (2026-11-25)
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.rule, inc.initiator) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        lc.CONFIRMED,
        "2",
        "GENIE\\Anand",
    )
    assert inc.details["type"] == "power off"
    assert any("Fast Startup" in line for line in inc.evidence)


def test_shutdown_event_alone_in_the_gap_means_windows_went_down():
    e = evidence(win_events=fast_startup_events()[:2], wsl_boot_now="boot-b")
    assert lc.classify(e).cls == lc.PLANNED_WINDOWS_SHUTDOWN


def test_start_event_alone_with_unchanged_boot_is_unknown_not_wsl_termination():
    e = evidence(win_events=fast_startup_events()[2:], wsl_boot_now="boot-b")
    inc = lc.classify(e)
    assert (inc.cls, inc.rule) == (lc.UNKNOWN_CLASS, "5")


def test_resume_from_hibernation_boot_type_2_is_not_a_windows_start():
    e = evidence(
        win_events=(ev(lc.KERNEL_BOOT, 27, "2026-12-01 10:20:00", BootType=2),),
        wsl_boot_now="boot-b",
    )
    assert lc.classify(e).cls == lc.WSL_TERMINATION


def test_wininit_12_and_13_are_not_windows_start_or_shutdown():
    e = evidence(
        win_events=(
            ev("Microsoft-Windows-Wininit", 12, "2026-12-01 10:20:00"),
            ev("Microsoft-Windows-Wininit", 13, "2026-12-01 10:20:00"),
        ),
        wsl_boot_now="boot-b",
    )
    assert lc.classify(e).cls == lc.WSL_TERMINATION


def test_fast_startup_followed_by_unclean_boot_is_not_planned():
    events = fast_startup_events()[:1] + (
        ev(lc.KERNEL_GENERAL, 12, "2026-12-01 10:20:00"),
        k41("2026-12-01 10:20:02"),
    )
    inc = lc.classify(evidence(win_events=events, wsl_boot_now="boot-b"))
    assert (inc.cls, inc.rule) == (lc.UNEXPECTED_POWER_LOSS, "4")
    assert any("did not complete" in line for line in inc.evidence)


def test_bugcheck_at_the_first_boot_still_wins_over_a_1074():
    events = fast_startup_events()[:1] + (
        ev(lc.KERNEL_GENERAL, 12, "2026-12-01 10:20:00"),
        k41("2026-12-01 10:20:02", bugcheck=0x9F),
    )
    assert lc.classify(evidence(win_events=events)).cls == lc.WINDOWS_BUGCHECK


def test_a_later_unclean_boot_does_not_override_a_completed_planned_restart():
    # Real 2026-11-12 update restart, then (synthetic) a power loss on the NEXT boot an hour later:
    # the first shutdown in the gap was planned and decides.
    events = (
        ev(lc.USER32, 1074, "2026-11-12 05:03:04", param5="restart", param7="NT AUTHORITY\\SYSTEM"),
        ev(lc.EVENTLOG, 6006, "2026-11-12 05:11:03"),
        ev(lc.KERNEL_GENERAL, 13, "2026-11-12 05:11:09"),
        ev(lc.KERNEL_GENERAL, 12, "2026-11-12 05:11:22"),
        ev(lc.KERNEL_GENERAL, 12, "2026-11-12 06:30:00"),
        k41("2026-11-12 06:30:02"),
    )
    e = evidence(
        gap_start=ist("2026-11-12 05:02:30"),
        gap_end=ist("2026-11-12 08:31:00"),
        win_boot_now=ist("2026-11-12 06:29:59"),
        win_events=events,
    )
    assert lc.classify(e).cls == lc.PLANNED_WINDOWS_SHUTDOWN


# The real 2026-10-02 forced power-off, as Get-WinEvent returned it on this machine (System log,
# 2026-10-02..03; re-read 2026-12-03, every row the decisive query returns for 22:30-22:55,
# millisecond times as logged; Wininit 12/13, Kernel-General 20 and WindowsUpdateClient 20 share
# ids and must be ignored by provider). The data differs from the review's description in one point: a user 1074
# restart request (22:34:11) precedes it. That restart never completed: there is no 6006 or
# Kernel-General 13 before the next boot, Kernel-Boot 20 says LastShutdownGood=false, and the
# boot logs Kernel-Power 41 with a power-button timestamp and LongPowerButtonPressDetected=true,
# then 6008. Two planned restarts (TrustedInstaller, powershell) follow after that boot.
REAL_2026_10_02 = (
    ev(
        lc.USER32,
        1074,
        "2026-10-02 22:34:11.870",
        param1="C:\\Windows\\System32\\RuntimeBroker.exe (GENIE)",
        param2="GENIE",
        param3="Other (Unplanned)",
        param4="0x0",
        param5="restart",
        param6="",
        param7="GENIE\\Anand",
    ),
    ev(
        lc.KERNEL_GENERAL,
        12,
        "2026-10-02 22:38:52.004",
        MajorVersion=10,
        MinorVersion=0,
        BuildVersion=22621,
        QfeVersion=6199,
        ServiceVersion=0,
        BootMode=0,
        StartTime="2026-10-02T17:08:51.5000000Z",
    ),
    ev(
        lc.KERNEL_BOOT,
        20,
        "2026-10-02 22:38:52.004",
        LastShutdownGood="false",
        LastBootGood="true",
        LastBootId=223,
        BootStatusPolicy=2,
    ),
    ev(lc.KERNEL_BOOT, 27, "2026-10-02 22:38:52.004", BootType=0),
    ev(
        lc.KERNEL_POWER,
        41,
        "2026-10-02 22:38:54.509",
        BugcheckCode=0,
        BugcheckParameter1="0x0",
        BugcheckParameter2="0x0",
        BugcheckParameter3="0x0",
        BugcheckParameter4="0x0",
        SleepInProgress=0,
        PowerButtonTimestamp=134354345093878410,
        BootAppStatus=0,
        Checkpoint=16,
        ConnectedStandbyInProgress="false",
        SystemSleepTransitionsToOn=6,
        CsEntryScenarioInstanceId=34,
        BugcheckInfoFromEFI="false",
        CheckpointStatus=1,
        CsEntryScenarioInstanceIdV2=34,
        LongPowerButtonPressDetected="true",
        LidReliability="false",
        InputSuppressionState=0,
        PowerButtonSuppressionState=0,
        LidState=1,
    ),
    ev("Microsoft-Windows-Wininit", 13, "2026-10-02 22:39:04.382"),
    ev("Microsoft-Windows-Wininit", 12, "2026-10-02 22:39:04.383", Level=4),
    ev(lc.EVENTLOG, 6008, "2026-10-02 22:39:07.195"),
    ev(lc.EVENTLOG, 6005, "2026-10-02 22:39:07.196"),
    ev(
        lc.USER32,
        1074,
        "2026-10-02 22:39:16.210",
        param1="C:\\Windows\\servicing\\TrustedInstaller.exe (GENIE)",
        param2="GENIE",
        param3="Operating System: Upgrade (Planned)",
        param4="0x80020003",
        param5="restart",
        param6="",
        param7="NT AUTHORITY\\SYSTEM",
    ),
    ev(lc.EVENTLOG, 6006, "2026-10-02 22:39:19.536"),
    ev(lc.KERNEL_GENERAL, 13, "2026-10-02 22:39:25.808"),
    ev(lc.KERNEL_GENERAL, 12, "2026-10-02 22:39:47.997"),
    ev(lc.KERNEL_BOOT, 20, "2026-10-02 22:39:47.998", LastShutdownGood="true", LastBootGood="true"),
    ev(lc.KERNEL_BOOT, 27, "2026-10-02 22:39:47.998", BootType=0),
    ev(lc.KERNEL_GENERAL, 20, "2026-10-02 22:39:48.028", UpdateReason=0),
    ev("Microsoft-Windows-Wininit", 13, "2026-10-02 22:40:00.167"),
    ev("Microsoft-Windows-Wininit", 12, "2026-10-02 22:40:00.168", Level=4),
    ev(lc.EVENTLOG, 6005, "2026-10-02 22:40:01.963"),
    ev(
        "Microsoft-Windows-WindowsUpdateClient",
        20,
        "2026-10-02 22:40:46.273",
        errorCode="0x80242016",
    ),
    ev(
        lc.USER32,
        1074,
        "2026-10-02 22:52:24.754",
        param1="C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe (GENIE)",
        param2="GENIE",
        param3="Operating System: Upgrade (Planned)",
        param4="0x80020003",
        param5="restart",
        param6="",
        param7="GENIE\\Admin",
    ),
    ev(lc.EVENTLOG, 6006, "2026-10-02 22:52:29.638"),
    ev(lc.KERNEL_GENERAL, 13, "2026-10-02 22:52:36.274"),
    ev(lc.KERNEL_GENERAL, 12, "2026-10-02 22:52:49.949"),
    ev(lc.KERNEL_BOOT, 20, "2026-10-02 22:52:49.949", LastShutdownGood="true", LastBootGood="true"),
    ev(lc.KERNEL_BOOT, 27, "2026-10-02 22:52:49.949", BootType=0),
    ev(lc.EVENTLOG, 6005, "2026-10-02 22:53:04.152"),
)
REAL_2026_10_02_BOOT = ist("2026-10-02 22:52:49.5")


@pytest.mark.parametrize("gap_start", ["2026-10-02 22:30:00", "2026-10-02 22:35:00"])
def test_real_2026_10_02_long_power_button_press_is_manual_power_off(gap_start):
    # 22:30: the user's hung 1074 restart request is inside the gap; 22:35: it is not (the review's
    # description). Both are the forced power-off.
    e = evidence(
        gap_start=ist(gap_start),
        last_healthy=ist(gap_start),
        gap_end=ist("2026-10-03 08:31:00"),
        win_boot_now=REAL_2026_10_02_BOOT,
        wsl_boot_now="boot-b",
        win_events=REAL_2026_10_02,
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.rule, inc.initiator) == (
        lc.MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN,
        lc.PROBABLE,
        "3",
        "unknown",
    )
    assert any("long power-button press" in line for line in inc.evidence)


def test_1074_logged_just_before_the_last_healthy_probe_still_names_the_shutdown():
    events = (
        ev(lc.USER32, 1074, "2026-12-01 09:55:00", param5="power off", param7="GENIE\\Anand"),
        ev(lc.EVENTLOG, 6006, "2026-12-01 10:04:00"),
        ev(lc.KERNEL_GENERAL, 12, "2026-12-01 10:20:00"),
    )
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.initiator, inc.details["type"]) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        "GENIE\\Anand",
        "power off",
    )


def test_1074_beyond_the_slack_is_not_attributed():
    events = (
        ev(lc.USER32, 1074, "2026-12-01 09:45:00", param5="power off", param7="GENIE\\Anand"),
        ev(lc.EVENTLOG, 6006, "2026-12-01 10:04:00"),
    )
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.initiator, inc.details) == (lc.PLANNED_WINDOWS_SHUTDOWN, "unknown", {})


def test_slack_1074_alone_does_not_make_a_boot():
    events = (ev(lc.USER32, 1074, "2026-12-01 09:55:00", param5="power off"),)
    assert lc.classify(evidence(win_events=events)).cls == lc.APP_CRASH


# ------------------------------------------------------------------------- review fixes (M1)


def test_crash_then_later_autostop_stays_app_crash():
    clean = {
        "session_id": "s-prev",
        "reason": "app_crash",
        "stop_requested": "no",
        "ts": "2026-12-01T10:10:00+05:30",
    }
    stop = dict(AUTOSTOP, ts="2026-12-01T10:20:00+05:30")
    stop_end = end("autostop-1", "2026-12-01T10:20:05+05:30")
    sh_stop = {"event": "stop", "ts": "2026-12-01T10:20:01+05:30", "invocation_id": "autostop-1"}
    inc = lc.classify(evidence(clean_stop=clean, journal=(stop, sh_stop, stop_end)))
    assert (inc.cls, inc.confidence) == (lc.APP_CRASH, lc.CONFIRMED)


def test_stop_before_the_recorded_exit_still_counts_even_without_stop_requested():
    clean = {
        "session_id": "s-prev",
        "reason": "x",
        "stop_requested": "no",
        "ts": "2026-12-01T10:10:00+05:30",
    }
    sh_stop = {"event": "stop", "ts": "2026-12-01T10:09:58+05:30", "invocation_id": "i"}
    assert lc.classify(evidence(clean_stop=clean, journal=(sh_stop,))).cls == lc.PLANNED_APP_STOP


@pytest.mark.parametrize("code", [4, 1, 100, "unknown"])
def test_ps1_stop_that_did_not_succeed_is_not_a_planned_stop(code):
    stop = dict(AUTOSTOP, ts="2026-12-01T10:20:00+05:30")
    inc = lc.classify(
        evidence(journal=(stop, end("autostop-1", "2026-12-01T10:20:01+05:30", code)))
    )
    assert inc.cls == lc.APP_CRASH


def test_ps1_stop_without_an_end_record_is_not_a_planned_stop():
    stop = dict(AUTOSTOP, ts="2026-12-01T10:20:00+05:30")
    assert lc.classify(evidence(journal=(stop,))).cls == lc.APP_CRASH


def test_ps1_stop_that_completed_is_a_planned_stop():
    stop = dict(AUTOSTOP, ts="2026-12-01T10:20:00+05:30")
    inc = lc.classify(evidence(journal=(stop, end("autostop-1", "2026-12-01T10:20:05+05:30"))))
    assert (inc.cls, inc.confidence) == (lc.PLANNED_APP_STOP, lc.CONFIRMED)


def test_ps1_stop_named_by_stop_skipped_is_not_a_planned_stop():
    stop = dict(AUTOSTOP, ts="2026-12-01T10:20:00+05:30")
    skipped = {
        "event": "stop_skipped",
        "ts": "2026-12-01T10:20:01+05:30",
        "invocation_id": "autostop-1",
    }
    journal = (stop, skipped, end("autostop-1", "2026-12-01T10:20:02+05:30"))
    assert lc.classify(evidence(journal=journal)).cls == lc.APP_CRASH


def test_gather_pairs_a_restart_with_its_end_after_the_gap(tmp_path):
    # A restart's end record is written after the new session started, so after the gap end.
    lc_dir, win_dir = _markers(tmp_path)
    restart = dict(AUTOSTOP, command="restart", invocation_id="r1", ts="2026-12-03T08:30:10+05:30")
    rows = [restart, end("r1", "2026-12-03T08:31:30+05:30")]
    (tmp_path / "win" / "ctl-journal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    ev_ = lc.gather(lc_dir, win_dir, NOW, _runner(tasks=()), wsl_boot_now="boot-a")
    assert [r["event"] for r in ev_.journal] == ["invoke", "end"]
    assert lc.classify(ev_).cls == lc.PLANNED_APP_STOP


# -------------------------------------------------------------------- review fixes (M2, M3)


def _live_markers(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    (tmp_path / "lc" / "last_healthy.json").write_text(
        json.dumps({"session_id": "s-new", "ts": "2026-12-03T05:25:12+05:30"})
    )
    return lc_dir, win_dir


def _rows(events):
    return [{"t": e.ts.isoformat(), "p": e.provider, "id": e.id, "d": e.data} for e in events]


class _Clock:
    def __init__(self, step=0.0):
        self.now, self.step, self.slept = 0.0, step, []

    def __call__(self):
        self.now += self.step
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_live_gap_runs_from_the_last_attempt_and_reports_last_healthy_separately(tmp_path):
    lc_dir, win_dir = _live_markers(tmp_path)
    clock = _Clock()
    record = lc.reconcile(
        lc_dir,
        win_dir,
        ist("2026-12-03 08:00:55"),
        _runner(events=_rows(REAL_SLEEP)),
        live_gap_from=ist("2026-12-03 05:27:12"),
        wsl_boot_now="boot-a",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert record["class"] == lc.SLEEP_HIBERNATION and record["incident"] is False
    assert record["gap_start"] == lc._iso(ist("2026-12-03 05:27:12"))
    assert record["last_healthy"] == lc._iso(ist("2026-12-03 05:25:12"))
    assert record["incident_id"] == lc.incident_id("s-new", lc._iso(ist("2026-12-03 05:27:12")))
    assert clock.slept == []  # explained at once: no re-check


def test_live_gap_sleep_record_not_yet_logged_is_rechecked_once(tmp_path):
    lc_dir, win_dir = _live_markers(tmp_path)
    calls = []

    def runner(script, timeout):
        calls.append(timeout)
        events = _rows(REAL_SLEEP) if len(calls) > 1 else _rows(REAL_SLEEP[:3])
        return "LCJSON:" + json.dumps({"boot": None, "events": events, "tasks": [], "errors": []})

    clock = _Clock()
    record = lc.reconcile(
        lc_dir,
        win_dir,
        ist("2026-12-03 08:00:55"),
        runner,
        live_gap_from=ist("2026-12-03 05:27:12"),
        wsl_boot_now="boot-a",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert clock.slept == [lc.LIVE_RECHECK_DELAY]
    assert len(calls) == 2 and calls[0] == lc.POWERSHELL_SECONDS and calls[1] <= 25
    assert (record["class"], record["incident"]) == (lc.SLEEP_HIBERNATION, False)
    assert any("re-checked once" in line for line in record["evidence"])


def test_live_gap_still_unexplained_after_recheck_is_unknown_incident(tmp_path):
    lc_dir, win_dir = _live_markers(tmp_path)
    clock = _Clock()
    record = lc.reconcile(
        lc_dir,
        win_dir,
        ist("2026-12-03 08:00:55"),
        _runner(events=()),
        live_gap_from=ist("2026-12-03 05:27:12"),
        wsl_boot_now="boot-a",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert clock.slept == [lc.LIVE_RECHECK_DELAY]
    assert (record["class"], record["incident"]) == (lc.UNKNOWN_CLASS, True)


def test_live_gap_recheck_is_skipped_when_the_budget_is_spent(tmp_path):
    lc_dir, win_dir = _live_markers(tmp_path)
    clock = _Clock(step=25.0)  # 25 s pass per clock read: no room left for a re-check
    record = lc.reconcile(
        lc_dir,
        win_dir,
        ist("2026-12-03 08:00:55"),
        _runner(events=()),
        live_gap_from=ist("2026-12-03 05:27:12"),
        wsl_boot_now="boot-a",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert clock.slept == [] and record["class"] == lc.UNKNOWN_CLASS


def test_live_gap_with_unreadable_events_is_not_rechecked(tmp_path):
    lc_dir, win_dir = _live_markers(tmp_path)
    clock = _Clock()
    lc.reconcile(
        lc_dir,
        win_dir,
        ist("2026-12-03 08:00:55"),
        lambda s, t: None,
        live_gap_from=ist("2026-12-03 05:27:12"),
        wsl_boot_now="boot-a",
        sleeper=clock.sleep,
        clock=clock,
    )
    assert clock.slept == []


def _get_winevent(store, start, end, queries, cap_override=None):
    """Get-WinEvent semantics for the System queries: filter, newest first, -MaxEvents cap."""
    out = []
    for _label, provider, ids, cap in queries:
        hits = [
            e
            for e in store
            if e.id in ids and (provider is None or e.provider == provider) and start <= e.ts <= end
        ]
        out += sorted(hits, key=lambda e: e.ts, reverse=True)[: cap_override or cap]
    return out


def test_flood_of_unused_events_cannot_push_out_the_decisive_1074():
    # 12 days of what this machine logs (measured: 139 unused events in 7 days) at 4x the rate:
    # Kernel-General 1 clock changes, Kernel-Power 42/107/187/506/507.
    start, gap_end = ist("2026-11-20 16:30:20"), ist("2026-12-02 08:31:00")
    store = [
        ev(lc.USER32, 1074, "2026-11-20 16:40:00", param5="power off", param7="GENIE\\Anand"),
        ev(lc.EVENTLOG, 6006, "2026-11-20 16:40:30"),
        ev(lc.KERNEL_GENERAL, 12, "2026-11-21 08:00:00"),
    ]
    noisy = [(lc.KERNEL_GENERAL, 1), (lc.KERNEL_POWER, 42), (lc.KERNEL_POWER, 107)]
    noisy += [(lc.KERNEL_POWER, 187), (lc.KERNEL_POWER, 506), (lc.KERNEL_POWER, 507)]
    for i in range(960):
        provider, event_id = noisy[i % len(noisy)]
        store.append(lc.WinEvent(start + timedelta(minutes=17 * i + 30), provider, event_id, {}))
    old_single_query = (
        ("all", None, (1, 12, 13, 41, 42, 107, 187, 506, 507, 1001, 1074, 6005, 6006, 6008), 200),
    )
    for queries, expected in ((old_single_query, False), (lc.SYSTEM_QUERIES, True)):
        got = _get_winevent(store, start - lc.SHUTDOWN_SLACK, gap_end, queries)
        assert any(e.id == 1074 for e in got) is expected
    got = tuple(
        sorted(
            _get_winevent(store, start - lc.SHUTDOWN_SLACK, gap_end, lc.SYSTEM_QUERIES),
            key=lambda e: e.ts,
        )
    )
    inc = lc.classify(
        evidence(gap_start=start, gap_end=gap_end, win_events=got, wsl_boot_now="boot-b")
    )
    assert (inc.cls, inc.initiator) == (lc.PLANNED_WINDOWS_SHUTDOWN, "GENIE\\Anand")


def test_incidents_txt_is_crlf_throughout():
    text = lc.render_incidents_txt([{"class": "X", "incident": True}, {"class": "Y"}])
    assert text.count("\n") == text.count("\r\n") and text.endswith("\r\n")


def test_timeout_during_the_task_read_keeps_the_events_already_printed(tmp_path, monkeypatch):
    # A stand-in for powershell.exe: prints the early LCJSON line, then hangs in the "task read".
    fake = tmp_path / "powershell.exe"
    early = {
        "boot": "2026-11-25T10:57:40.5Z",
        "events": [],
        "tasks": [],
        "errors": [lc.TASKS_NOT_READ],
    }
    fake.write_text(f"#!/bin/bash\necho 'LCJSON:{json.dumps(early)}'\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(lc, "_powershell", lambda: str(fake))
    facts = lc.parse_windows_output(lc.default_runner("ignored", 2))
    assert facts.boot is not None and facts.events == () and "not read in time" in facts.note


def test_build_script_prints_events_before_the_task_read():
    queries = ((62240, ist("2026-12-02 16:26:01"), ist("2026-12-02 16:32:01")),)
    script = lc.build_script(ist("2026-12-03 04:00:00"), ist("2026-12-03 08:00:00"), queries)
    # Printed after the decisive query, after the sleep query and after the task read.
    assert script.index("Emit;") < script.index("-LogName 'Microsoft-Windows-TaskScheduler")
    assert script.count("Emit;") == 2 and script.endswith("Emit")


# ----------------------------------------------- owner conditions: observed vs inferred (L7)


def _oct2(gap_start: str = "2026-10-02 22:30:00") -> lc.Evidence:
    return evidence(
        gap_start=ist(gap_start),
        last_healthy=ist(gap_start),
        gap_end=ist("2026-10-03 08:31:00"),
        win_boot_now=REAL_2026_10_02_BOOT,
        wsl_boot_now="boot-b",
        win_events=REAL_2026_10_02,
    )


def _items(record: dict) -> dict:
    return {item["ref"]: item for item in record["observed"]["items"]}


def test_real_2026_10_02_record_separates_observed_events_from_inferred_cause():
    e = _oct2()
    record = lc.incident_record(e, lc.classify(e), NOW)
    items = _items(record)
    request = items["User32 1074 at 2026-10-02T17:04:11.870000+00:00"]
    assert request["fields"]["param7"] == "GENIE\\Anand"
    assert request["fields"]["param5"] == "restart"
    press = items["Microsoft-Windows-Kernel-Power 41 at 2026-10-02T17:08:54.509000+00:00"]
    assert press["fields"]["PowerButtonTimestamp"] == "134354345093878410"
    assert press["fields"]["LongPowerButtonPressDetected"] == "true"
    report = items["Microsoft-Windows-Kernel-Boot 20 at 2026-10-02T17:08:52.004000+00:00"]
    assert report["fields"]["LastShutdownGood"] == "false"
    assert "EventLog 6008 at 2026-10-02T17:09:07.195000+00:00" in items
    assert items["LastBootUpTime"]["ts"] == lc._iso(REAL_2026_10_02_BOOT)
    assert items["WSL boot_id"]["fields"] == {"previous": "boot-a", "now": "boot-b"}

    inferred = record["inferred"]
    assert inferred["class"]["value"] == lc.MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN
    assert inferred["class"]["kind"] == lc.INFERRED
    # The power-button press never names a person; the 1074 requester is kept as a fact only.
    who = inferred["initiator"]
    assert (who["value"], who["kind"]) == ("unknown", lc.UNKNOWN_KIND)
    assert any("not who pressed it" in line for line in who["basis"])
    assert any("param7=GENIE\\Anand" in line and "not the cause" in line for line in who["basis"])
    why = inferred["reason"]
    assert why["kind"] == lc.INFERRED and "power button held" in why["value"]
    assert "Anand" not in why["value"]
    assert any("PowerButtonTimestamp=134354345093878410" in line for line in why["basis"])
    # Every basis line names an observed item.
    refs = set(items) | {"LastBootUpTime"}
    for line in why["basis"]:
        assert any(line.startswith(ref) for ref in refs), line
    # The two planned restarts after that boot are kept, not classified, and not lost.
    later = [(a["provider"], a["id"], a["ts"][11:19]) for a in record["additional_events"]]
    assert (lc.USER32, 1074, "17:09:16") in later and (lc.USER32, 1074, "17:22:24") in later
    assert any("NOT classified here" in line for line in record["evidence"])
    assert record["evidence_complete"] is True and record["incomplete_sources"] == []


def test_planned_record_marks_1074_initiator_and_reason_as_observed_fields():
    events = fast_startup_events()
    inc = lc.classify(evidence(win_events=events, wsl_boot_now="boot-b"))
    assert inc.inferred["initiator"]["kind"] == lc.OBSERVED_FIELD
    assert inc.inferred["initiator"]["value"] == "GENIE\\Anand"
    assert inc.inferred["reason"] == {
        "value": "Other (Unplanned)",
        "kind": lc.OBSERVED_FIELD,
        "basis": [
            "User32 1074 at 2026-12-01T04:35:00+00:00: param3=Other (Unplanned), param4=0x0, "
            "param5=power off"
        ],
    }


def _restart_request(at: str) -> lc.WinEvent:
    return ev(
        lc.USER32,
        1074,
        at,
        param1="C:\\Windows\\System32\\RuntimeBroker.exe (GENIE)",
        param3="Other (Unplanned)",
        param5="restart",
        param7="GENIE\\Anand",
    )


def _boot(at: str, good: str) -> tuple:
    return (
        ev(lc.KERNEL_GENERAL, 12, at),
        ev(lc.KERNEL_BOOT, 20, at, LastShutdownGood=good, LastBootGood="true"),
        ev(lc.KERNEL_BOOT, 27, at, BootType=0),
    )


def test_case_a_restart_request_that_completed_and_booted_clean_is_planned_confirmed():
    # Synthetic: the same 1074 as 2026-10-02, but the restart completed (6006, 13) and the boot
    # after it reports a good shutdown and logs no 41/6008/1001. The override must not fire.
    events = (
        _restart_request("2026-12-01 10:04:11"),
        ev(lc.EVENTLOG, 6006, "2026-12-01 10:05:00"),
        ev(lc.KERNEL_GENERAL, 13, "2026-12-01 10:05:05"),
        *_boot("2026-12-01 10:06:00", "true"),
    )
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.confidence, inc.rule, inc.initiator) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        lc.CONFIRMED,
        "2",
        "GENIE\\Anand",
    )
    basis = inc.inferred["class"]["basis"]
    assert any("Kernel-Boot 20" in line and "LastShutdownGood=true" in line for line in basis)
    assert any(line.startswith("no Kernel-Power 41, EventLog 6008") for line in basis)
    assert inc.additional_events == ()


def test_case_a_same_request_with_an_unclean_first_boot_is_the_forced_shutdown():
    events = (
        _restart_request("2026-12-01 10:04:11"),
        *_boot("2026-12-01 10:06:00", "false"),
        k41("2026-12-01 10:06:02", button=134354345093878410),
        ev(lc.EVENTLOG, 6008, "2026-12-01 10:06:15"),
    )
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.confidence, inc.rule) == (
        lc.MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN,
        lc.PROBABLE,
        "3",
    )


def _completed_then_later_unclean(next_boot: str) -> tuple:
    return (
        _restart_request("2026-12-01 10:04:11"),
        ev(lc.EVENTLOG, 6006, "2026-12-01 10:05:00"),
        ev(lc.KERNEL_GENERAL, 13, "2026-12-01 10:05:05"),
        *_boot("2026-12-01 10:06:00", "true"),
        # A separate, later unclean shutdown (the app was never restarted in between).
        *_boot(next_boot, "false"),
        k41(next_boot[:-2] + "05", button=134354345093878410),
        ev(lc.EVENTLOG, 6008, next_boot[:-2] + "20"),
    )


@pytest.mark.parametrize("next_boot", ["2026-12-01 19:30:00", "2026-12-01 10:07:00"])
def test_case_b_completed_planned_shutdown_is_not_overridden_by_a_later_unclean_boot(next_boot):
    # 10:07:00 is a second boot one minute after the first: before NEXT_BOOT_MIN the 41 of that
    # boot was attributed to the first boot (2-minute grouping) and overrode the planned restart.
    e = evidence(
        gap_start=ist("2026-12-01 10:00:00"),
        gap_end=ist("2026-12-02 08:31:00"),
        win_boot_now=ist(next_boot),
        win_events=_completed_then_later_unclean(next_boot),
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.rule) == (
        lc.PLANNED_WINDOWS_SHUTDOWN,
        lc.CONFIRMED,
        "2",
    )
    later = {(a["provider"], a["id"]) for a in inc.additional_events}
    assert later == {(lc.KERNEL_POWER, 41), (lc.EVENTLOG, 6008)}
    unclassified = [line for line in inc.evidence if "later separate unclean shutdown" in line]
    assert len(unclassified) == 2 and all("NOT classified here" in x for x in unclassified)


def test_case_b_reconcile_twice_keeps_one_record_with_the_later_events(tmp_path):
    lc_dir, win_dir = _markers(tmp_path)
    (tmp_path / "win" / "ctl-journal.jsonl").write_text("")
    rows = _rows(_completed_then_later_unclean("2026-12-01 19:30:00"))
    for e in rows:  # move the synthetic day into this gap (2026-12-02 16:30:20 .. 12-03 08:31)
        e["t"] = (lc.parse_ts(e["t"]) + timedelta(days=1, hours=7)).isoformat()
    one = lc.reconcile(lc_dir, win_dir, NOW, _runner(events=rows, tasks=()), wsl_boot_now="boot-a")
    two = lc.reconcile(lc_dir, win_dir, NOW, _runner(events=rows, tasks=()), wsl_boot_now="boot-a")
    assert (one["class"], one["confidence"]) == (lc.PLANNED_WINDOWS_SHUTDOWN, lc.CONFIRMED)
    assert len(one["additional_events"]) == 2 and two is None
    assert len(lc.recent_incidents(lc_dir, 10)) == 1
    text = open(os.path.join(win_dir, "INCIDENTS.txt")).read()
    assert "2 later shutdown event(s) in the same gap NOT classified here" in text


def test_boot_report_of_a_bad_shutdown_without_unclean_events_caps_planned_at_probable():
    events = (
        _restart_request("2026-12-01 10:04:11"),
        ev(lc.EVENTLOG, 6006, "2026-12-01 10:05:00"),
        *_boot("2026-12-01 10:06:00", "false"),
    )
    inc = lc.classify(evidence(**BOOTED, win_events=events))
    assert (inc.cls, inc.confidence) == (lc.PLANNED_WINDOWS_SHUTDOWN, lc.PROBABLE)


def test_sleep_record_is_never_an_incident_and_carries_its_observed_window():
    e = evidence(
        live=True,
        gap_start=ist("2026-12-03 05:27:12"),
        last_healthy=ist("2026-12-03 05:27:12"),
        gap_end=ist("2026-12-03 08:00:55"),
        win_events=REAL_SLEEP,
    )
    record = lc.incident_record(e, lc.classify(e), NOW)
    assert (record["class"], record["incident"]) == (lc.SLEEP_HIBERNATION, False)
    assert record["additional_events"] == [] and record["evidence_complete"] is True
    window = _items(record)[
        "Microsoft-Windows-Power-Troubleshooter 1 at 2026-12-03T02:29:51.659000+00:00"
    ]
    assert window["fields"]["SleepTime"] == "2026-12-02T23:57:47.1864365Z"
    assert record["inferred"]["reason"]["kind"] == lc.INFERRED


# --------------------------------------- owner conditions: incomplete evidence (Task Scheduler)


def _payload(events=(), tasks=(), pending=(), incomplete=(), boot="2026-11-25T10:57:40.5Z"):
    return "LCJSON:" + json.dumps(
        {
            "boot": boot,
            "events": None if events is None else list(events),
            "tasks": list(tasks),
            "errors": [f"{s}: {r}" for s, r in incomplete],
            "pending": list(pending),
            "incomplete": [{"source": s, "reason": r} for s, r in incomplete],
        }
    )


ALL_SOURCES = lc.requested_sources(((1, NOW, NOW),))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Timeout before the first print: nothing read.
        (
            "\n" + lc.TIMEOUT_MARK + "\n",
            dict.fromkeys(ALL_SOURCES, "no answer within 25 s (timeout)"),
        ),
        # Timeout after the decisive query: sleep and task history not read.
        (
            _payload(pending=[lc.SRC_SLEEP, lc.SRC_TASKS]) + "\n" + lc.TIMEOUT_MARK,
            {
                lc.SRC_SLEEP: "not read within the 25 s limit (timeout)",
                lc.SRC_TASKS: "not read within the 25 s limit (timeout)",
            },
        ),
        # Timeout during the task read only.
        (
            _payload(pending=[lc.SRC_TASKS]) + "\n" + lc.TIMEOUT_MARK,
            {lc.SRC_TASKS: "not read within the 25 s limit (timeout)"},
        ),
        # Access denied on the decisive query: the events are unavailable.
        (
            _payload(
                events=None,
                incomplete=[(lc.SRC_DECISIVE, "read failed: UnauthorizedAccessException")],
            ),
            {lc.SRC_DECISIVE: "read failed: UnauthorizedAccessException"},
        ),
        # The decisive query hit its cap: older events may be missing.
        (
            _payload(incomplete=[(lc.SRC_DECISIVE, "capped at 200 events")]),
            {lc.SRC_DECISIVE: "capped at 200 events"},
        ),
        (
            'LCJSON:{"boot": ',
            dict.fromkeys(ALL_SOURCES, "PowerShell output unreadable (parse error)"),
        ),
        (_payload(), {}),
    ],
)
def test_partial_output_marks_each_unread_source_incomplete(text, expected):
    facts = lc.parse_windows_output(text, ALL_SOURCES, 25)
    assert facts.incomplete == expected


def test_powershell_stopped_during_the_task_read_keeps_events_and_marks_tasks(
    tmp_path, monkeypatch
):
    fake = tmp_path / "powershell.exe"
    early = tmp_path / "early.txt"
    early.write_text(_payload(events=_rows(REAL_SLEEP), pending=[lc.SRC_TASKS]) + "\n")
    fake.write_text(f"#!/bin/bash\ncat '{early}'\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(lc, "_powershell", lambda: str(fake))
    facts = lc.parse_windows_output(lc.default_runner("ignored", 2), ALL_SOURCES, 2)
    assert len(facts.events) == len(REAL_SLEEP)
    assert facts.incomplete == {lc.SRC_TASKS: "not read within the 2 s limit (timeout)"}


def test_task_read_is_requested_only_for_stops_with_no_known_initiator():
    journal = (
        AUTOSTOP,
        dict(AUTOSTOP, pid=1, source="openAlgoAutoStop", invocation_id="x"),
        dict(AUTOSTOP, pid=2, initiator="anand", invocation_id="y"),
        dict(AUTOSTOP, pid=3, source="manual", invocation_id="z"),
        dict(AUTOSTOP, pid=4, command="status", invocation_id="w"),
        AUTOSTOP_END,
    )
    queries = lc.task_queries(journal)
    assert [q[0] for q in queries] == [62240]
    at = lc.parse_ts(AUTOSTOP["ts"])
    assert queries[0][1:] == (at - lc.TASK_BEFORE, at + lc.TASK_AFTER)
    assert lc.task_queries(()) == ()
    assert "TaskScheduler" not in lc.build_script(NOW, NOW)
    assert lc.SRC_TASKS not in lc.requested_sources(())


def test_task_read_has_its_own_budget_after_the_system_queries():
    script = lc.build_script(NOW, NOW, ((62240, NOW, NOW),))
    assert f"$sw.Elapsed.TotalSeconds -ge {lc.TASK_SECONDS}" in script
    assert script.index("System:sleep") < script.index("$sw=")


def test_empty_query_result_is_an_empty_list_not_unavailable():
    # Found against the real host: a PowerShell function that emits @() emits nothing, so a gap
    # with no decisive event (the 2026-12-03 sleep) came back as "events unavailable".
    script = lc.build_script(NOW, NOW)
    assert "$script:R[$l]=@()" in script and "$sys=Rows" not in script
    facts = lc.parse_windows_output(_payload(events=[]))
    assert facts.events == () and facts.incomplete == {}


def _autostop_evidence(**kw) -> lc.Evidence:
    base = {
        "gap_start": ist("2026-12-02 16:30:20"),
        "last_healthy": ist("2026-12-02 16:30:20"),
        "gap_end": ist("2026-12-03 08:31:00"),
        "journal": (AUTOSTOP, AUTOSTOP_END),
    }
    base.update(kw)
    return evidence(**base)


def test_autostop_with_task_history_unread_is_not_attributed_to_a_task_or_to_manual():
    e = _autostop_evidence(incomplete={lc.SRC_TASKS: "not read within the 25 s limit (timeout)"})
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.initiator) == (
        lc.PLANNED_APP_STOP,
        lc.CONFIRMED,
        "unknown",
    )
    who = inc.inferred["initiator"]
    assert who["kind"] == lc.UNKNOWN_KIND
    assert who["basis"] == ["task history not read (not read within the 25 s limit (timeout))"]
    # The scheduled/manual reason still comes from the ps1's parent process.
    why = inc.inferred["reason"]
    assert (why["value"], why["kind"]) == ("scheduled", lc.INFERRED)
    assert any("parent_name=svchost.exe" in line for line in why["basis"])
    assert any("task history not read" in line for line in inc.evidence)


def test_manual_reason_from_a_wslhost_parent_survives_unread_task_history():
    record = dict(AUTOSTOP, reason="manual", parent_name="wslhost.exe")
    e = _autostop_evidence(
        journal=(record, AUTOSTOP_END), incomplete={lc.SRC_TASKS: "read failed: X"}
    )
    inc = lc.classify(e)
    assert inc.initiator == "unknown"
    assert (inc.inferred["reason"]["value"], inc.inferred["reason"]["kind"]) == (
        "manual",
        lc.INFERRED,
    )


@pytest.mark.parametrize(
    ("tasks", "expected", "kind"),
    [
        ({62240: "openAlgoAutoStop"}, "openAlgoAutoStop", lc.OBSERVED_FIELD),
        ({99999: "openAlgoAutoStop"}, "unknown", lc.UNKNOWN_KIND),
        ({}, "unknown", lc.UNKNOWN_KIND),
    ],
)
def test_autostop_task_initiator_only_when_event_129_matched_the_pid(tasks, expected, kind):
    inc = lc.classify(_autostop_evidence(task_by_pid=tasks))
    assert (inc.initiator, inc.inferred["initiator"]["kind"]) == (expected, kind)
    if expected != "unknown":
        assert (
            "TaskScheduler/Operational 129: TaskName=openAlgoAutoStop, ProcessID=62240"
            in (inc.inferred["initiator"]["basis"])
        )


def test_explicit_reason_without_a_known_parent_is_an_observed_field():
    record = dict(AUTOSTOP, reason="manual", parent_name="unknown")
    inc = lc.classify(_autostop_evidence(journal=(record, AUTOSTOP_END)))
    assert inc.inferred["reason"]["kind"] == lc.OBSERVED_FIELD


def test_incomplete_decisive_query_is_never_confirmed():
    capped = {lc.SRC_DECISIVE: "capped at 200 events; older events may be missing"}
    planned = lc.classify(
        evidence(win_events=fast_startup_events(), wsl_boot_now="boot-b", incomplete=capped)
    )
    assert (planned.cls, planned.confidence) == (lc.PLANNED_WINDOWS_SHUTDOWN, lc.PROBABLE)
    assert any("confidence capped at PROBABLE" in line for line in planned.evidence)
    bugcheck = lc.classify(
        evidence(
            **BOOTED, win_events=(k41("2026-12-01 10:19:00", bugcheck=0x9F),), incomplete=capped
        )
    )
    assert (bugcheck.cls, bugcheck.confidence) == (lc.WINDOWS_BUGCHECK, lc.PROBABLE)
    unread = {lc.SRC_DECISIVE: "read failed: UnauthorizedAccessException"}
    wsl = lc.classify(evidence(wsl_boot_now="boot-b", win_events=None, incomplete=unread))
    assert (wsl.cls, wsl.confidence) == (lc.WSL_TERMINATION, lc.UNKNOWN)
    assert any("Fast Startup shutdown is not ruled out" in line for line in wsl.evidence)


def test_journal_rules_keep_their_confidence_with_windows_unread():
    unread = dict.fromkeys(ALL_SOURCES, "no answer within 25 s (timeout)")
    stop = lc.classify(_autostop_evidence(win_events=None, incomplete=unread))
    assert (stop.cls, stop.confidence) == (lc.PLANNED_APP_STOP, lc.CONFIRMED)
    clean = {"session_id": "s-prev", "reason": "app_crash", "stop_requested": "no"}
    crash = lc.classify(evidence(clean_stop=clean, win_events=None, incomplete=unread))
    assert (crash.cls, crash.confidence) == (lc.APP_CRASH, lc.CONFIRMED)


def test_live_gap_with_sleep_records_unread_is_unknown_not_sleep():
    e = evidence(
        live=True,
        win_events=(),
        incomplete={lc.SRC_SLEEP: "not read within the 25 s limit (timeout)"},
    )
    inc = lc.classify(e)
    assert (inc.cls, inc.confidence, inc.incident) == (lc.UNKNOWN_CLASS, lc.UNKNOWN, True)
    assert any("sleep records not read" in line for line in inc.evidence)


def _task_timeout_runner(calls=None):
    def run(script, timeout):
        if calls is not None:
            calls.append(script)
        return _payload(pending=[lc.SRC_TASKS]) + "\n" + lc.TIMEOUT_MARK + "\n"

    return run


def test_partial_record_is_flagged_and_a_later_complete_run_leaves_it(
    tmp_path, monkeypatch, capsys
):
    lc_dir, win_dir = _markers(tmp_path)
    calls = []
    first = lc.reconcile(lc_dir, win_dir, NOW, _task_timeout_runner(calls), wsl_boot_now="boot-a")
    assert "ProcessID" in calls[0]  # the AutoStop's PID was asked for
    assert (first["class"], first["confidence"], first["initiator"]) == (
        lc.PLANNED_APP_STOP,
        lc.CONFIRMED,
        "unknown",
    )
    assert first["evidence_complete"] is False
    assert first["incomplete_sources"] == [lc.SRC_TASKS]
    assert first["observed"]["evidence_complete"] is False
    assert first["observed"]["incomplete"][0]["source"] == lc.SRC_TASKS
    # Decision: records are append-only. A later run with complete evidence finds the id and
    # records nothing; the partial record stays as written (no overwrite, no second record).
    second = lc.reconcile(lc_dir, win_dir, NOW, _runner(), wsl_boot_now="boot-a")
    assert second is None
    rows = lc.recent_incidents(lc_dir, 10)
    assert len(rows) == 1 and rows[0]["evidence_complete"] is False
    text = open(os.path.join(win_dir, "INCIDENTS.txt")).read()
    assert "evidence incomplete: task history not read" in text
    monkeypatch.setattr(lc, "LC_DIR", lc_dir)
    assert lc.main(["incidents", "3"]) == 0
    assert "evidence incomplete: task history not read" in capsys.readouterr().out


def test_complete_record_and_old_records_show_no_incomplete_marker():
    assert lc.incomplete_text({"evidence_complete": True}) == ""
    assert lc.incomplete_text({"class": "X"}) == ""  # written before the field existed
    text = lc.render_incidents_txt([{"class": "X", "evidence_complete": True}])
    assert "incomplete" not in text
