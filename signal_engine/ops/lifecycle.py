"""Lifecycle reconciler: why did the previous OpenAlgo session end?

A session is one ``openalgoctl.sh run`` supervisor. While it runs, the supervisor keeps marker files
in ``signal_engine/logs/lifecycle/`` (``session.json``, ``last_healthy.json``, ``last_probe.json``
and, on a clean exit, ``clean_stop.json``). When the next session has started, the supervisor moves
them into ``prev/`` and runs ``reconcile`` in the background. Inside a session, a wall-clock jump of
more than 180 s between two health-probe attempts runs ``reconcile --live-gap-from`` instead. The
reconciler reads those markers, the Windows-side control journal (``ctl-journal.jsonl``, written by
``openalgoctl.ps1`` and by the supervisor) and a bounded set of Windows System events, and records
one classified incident.

    uv run python -m signal_engine.ops.lifecycle reconcile [--live-gap-from EPOCH]
    uv run python -m signal_engine.ops.lifecycle incidents [N]

``classify()`` is a pure function: every input arrives in an ``Evidence`` object. The first matching
rule wins; see ``RULES`` for the table. A missing heartbeat never implies a power loss by itself, and
a sleep annotates a gap but is never an incident. Every record keeps what was OBSERVED (``observed``:
events, journal rows and markers as read) apart from what is INFERRED (``inferred``: class,
initiator and reason, each with its kind and basis), and names every source that was not fully read
(``evidence_complete``, ``incomplete_sources``).

``reconcile`` always exits 0. It runs after a start and must never make a start fail, so every
exception is logged and swallowed, the Windows query has a 25 s timeout, and nothing waits on it.
Nothing here is elevated: only the System log and the Task Scheduler Operational log are read. When
they cannot be read the class degrades to UNKNOWN and the evidence says so.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from utils.logging import get_logger

logger = get_logger(__name__)

SCHEMA = 1

# Confidence of a record or a classification.
CONFIRMED = "CONFIRMED"
PROBABLE = "PROBABLE"
UNKNOWN = "UNKNOWN"

# Classes.
PLANNED_APP_STOP = "PLANNED_APP_STOP"
PLANNED_WINDOWS_SHUTDOWN = "PLANNED_WINDOWS_SHUTDOWN"
MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN = "MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN"
UNEXPECTED_POWER_LOSS = "UNEXPECTED_POWER_LOSS"
WINDOWS_BUGCHECK = "WINDOWS_BUGCHECK"
SLEEP_HIBERNATION = "SLEEP_HIBERNATION"
WSL_TERMINATION = "WSL_TERMINATION"
APP_CRASH = "APP_CRASH"
UNKNOWN_CLASS = "UNKNOWN"

#: The decision table, in evaluation order. The first matching rule wins.
RULES = (
    ("L", "live-session gap covered by a Power-Troubleshooter 1 sleep window", SLEEP_HIBERNATION),
    (
        "1",
        "clean_stop.json with a stop request, or a stop/restart record in the gap",
        PLANNED_APP_STOP,
    ),
    # "Windows booted" = LastBootUpTime changed, OR a start event (Kernel-General 12, EventLog
    # 6005, Kernel-Boot 27 with BootType 0/1) or a shutdown event (1074, 6006, Kernel-General 13,
    # Kernel-Power 41, 6008, BugCheck 1001) is in the gap. With Fast Startup a normal Shut down is
    # a hybrid shutdown and LastBootUpTime does not change, so the events decide.
    # Rules 2-4 look at the FIRST shutdown in the gap only (events up to the first start event,
    # plus the unclean-shutdown events that boot logs). An unclean-shutdown event at that boot
    # (41, 6008, 1001) proves the shutdown did not complete, so a 1074 before it does not decide.
    # Rule 2 needs a COMPLETED planned shutdown (defined in _first_shutdown). Shutdown events
    # after that first boot are listed in additional_events and never change the class.
    (
        "3b",
        "Windows booted; Kernel-Power 41 with BugcheckCode != 0, or BugCheck 1001",
        WINDOWS_BUGCHECK,
    ),
    (
        "3",
        "Windows booted; Kernel-Power 41 with PowerButtonTimestamp != 0",
        MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN,
    ),
    ("4", "Windows booted; Kernel-Power 41 (codes 0) and/or 6008", UNEXPECTED_POWER_LOSS),
    (
        "2",
        "Windows booted; 1074, 6006 or Kernel-General 13 and no unclean-shutdown event",
        PLANNED_WINDOWS_SHUTDOWN,
    ),
    ("5", "Windows booted; the deciding events are missing or unreadable", UNKNOWN_CLASS),
    ("6", "Windows boot unchanged, WSL boot_id changed", WSL_TERMINATION),
    ("7", "same boots; supervisor recorded app_crash / crash loop / unresponsive", APP_CRASH),
    ("8u", "Windows boot or events unreadable (and rules 1-7 did not match)", UNKNOWN_CLASS),
    ("8", "same boots; supervisor gone, no clean stop, no stop record", APP_CRASH),
    ("9", "anything else", UNKNOWN_CLASS),
)

#: Supervisor stop reasons (``_STOP_REASON`` in openalgoctl.sh) that mean the stack failed.
CRASH_REASONS = frozenset({"app_crash", "signal_engine_crash_loop", "app_unresponsive"})
#: ps1 commands that stop the running stack (dailystart counts only through the sh 'stop' record,
#: because it also runs when nothing was running).
_PS1_STOP_COMMANDS = frozenset({"stop", "restart"})

KERNEL_POWER = "Microsoft-Windows-Kernel-Power"
KERNEL_GENERAL = "Microsoft-Windows-Kernel-General"
KERNEL_BOOT = "Microsoft-Windows-Kernel-Boot"
POWER_TROUBLESHOOTER = "Microsoft-Windows-Power-Troubleshooter"
EVENTLOG = "EventLog"
USER32 = "User32"
BUGCHECK_PROVIDERS = frozenset({"Microsoft-Windows-WER-SystemErrorReporting", "BugCheck"})

#: The System log queries for a gap. Each has its own cap, so frequent events cannot push a
#: decisive one out of the newest-first window: the decisive ids are the start, shutdown, power
#: and bugcheck events; the sleep query is Power-Troubleshooter 1 only (Kernel-General 1, a clock
#: change, shares id 1 and is logged dozens of times a week). The provider is still checked on
#: every rule, because 12, 13, 20 and 1001 are shared with other providers (Wininit 12/13).
#: Kernel-Boot 20 (LastShutdownGood) is read as corroboration only; it never decides a class.
DECISIVE_IDS = (12, 13, 20, 27, 41, 1001, 1074, 6005, 6006, 6008)
MAX_DECISIVE_EVENTS = 200
SLEEP_IDS = (1,)
MAX_SLEEP_EVENTS = 100
#: (label, provider filter or None, ids, cap), in the order build_script queries them.
SYSTEM_QUERIES = (
    ("decisive", None, DECISIVE_IDS, MAX_DECISIVE_EVENTS),
    ("sleep", "Microsoft-Windows-Power-Troubleshooter", SLEEP_IDS, MAX_SLEEP_EVENTS),
)
#: The previous fetch script printed this error while its task read was still running;
#: parse_windows_output still reads it as "task history not read".
TASKS_NOT_READ = "tasks: Task Scheduler launches not read in time"
POWERSHELL_SECONDS = 25
#: The Task Scheduler 129 read runs last and has its own budget inside the 25 s: it only names
#: the task that launched a recorded stop, so it may never starve the System queries.
TASK_SECONDS = 10
#: The 129 read is one narrow query per recorded stop: that record's PID, from TASK_BEFORE
#: before the record to TASK_AFTER after it (the task starts the ps1 a moment before it logs).
TASK_BEFORE = timedelta(minutes=5)
TASK_AFTER = timedelta(minutes=1)
MAX_TASK_QUERIES = 5
WINDOWS_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
#: Printed after the partial output when PowerShell is stopped at its time limit.
TIMEOUT_MARK = "LCTIMEOUT"

#: Evidence sources. A source that was needed but not (fully) read is listed in the record's
#: ``incomplete_sources`` with a plain reason; see ``classify`` for what each one may decide.
SRC_BOOT = "Win32_OperatingSystem"
SRC_DECISIVE = "System:decisive"
SRC_SLEEP = "System:sleep"
SRC_TASKS = "TaskScheduler/Operational"
#: The words a reader sees for each incomplete source (INCIDENTS.txt and `incidents`).
INCOMPLETE_WORDS = {
    SRC_BOOT: "Windows boot time not read",
    SRC_DECISIVE: "Windows shutdown and boot events not read",
    SRC_SLEEP: "Windows sleep records not read",
    SRC_TASKS: "task history not read",
}
#: kind of an inferred value: read verbatim from one event or journal record, derived, or unknown.
OBSERVED_FIELD = "observed-field"
INFERRED = "inferred"
UNKNOWN_KIND = "unknown"
#: The rules whose decision rests on the System decisive query. When that query is incomplete
#: (not read, failed, or hit its cap) none of them may say CONFIRMED.
_DECISIVE_RULES = frozenset({"2", "3", "3b", "4", "5", "6", "8"})
_CONF_RANK = {UNKNOWN: 0, PROBABLE: 1, CONFIRMED: 2}
#: How many observed events and journal records a record keeps (the gap can be weeks long).
MAX_OBSERVED_EVENTS = 40
MAX_OBSERVED_RECORDS = 20

JOURNAL_MAX_BYTES = 1024 * 1024
JOURNAL_GENERATIONS = 5
#: A sleep window "covers" a gap when it starts and ends within this of the gap's ends (the
#: supervisor probes every 60 s, so the last healthy mark is up to a minute before the sleep).
SLEEP_TOLERANCE = timedelta(minutes=5)
#: A live-session gap shorter than this is ordinary scheduling jitter, not worth a record.
LIVE_GAP_MIN_SECONDS = 180
#: Power-Troubleshooter 1 is logged at wake, so a live gap noticed right after the wake can be
#: classified before the record exists. Such a gap is re-checked once after this delay, and only
#: when the whole reconcile still fits in LIVE_RECHECK_BUDGET (the sh bounds it at 60 s).
LIVE_RECHECK_DELAY = 20
LIVE_RECHECK_BUDGET = 50
LIVE_RECHECK_MIN_FETCH = 8
#: A 1074 logged up to this long before the gap start still names the shutdown (a slow shutdown
#: logs 1074 at the request, and the last healthy probe can come after it).
SHUTDOWN_SLACK = timedelta(minutes=10)
#: Unclean-shutdown events (41, 6008, 1001) are logged by the boot that follows the shutdown;
#: they belong to the first boot in the gap when they come within this of its start event.
BOOT_SETTLE = timedelta(minutes=10)
#: A Kernel-General 12 more than this after the first start event is the NEXT boot (a planned
#: restart can boot again within a minute: 2026-10-02 22:38:52 and 22:39:47).
NEXT_BOOT_MIN = timedelta(seconds=5)

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LC_DIR = os.environ.get(
    "OPENALGO_LIFECYCLE_DIR", os.path.join(REPO, "signal_engine", "logs", "lifecycle")
)
WIN_DIR = os.environ.get("OPENALGO_LIFECYCLE_WIN_DIR", "/mnt/c/Users/Anand/Scripts/lifecycle")


# --------------------------------------------------------------------------------------- model


@dataclass(frozen=True)
class WinEvent:
    """One Windows event: UTC-aware time, provider, id and its named EventData values."""

    ts: datetime
    provider: str
    id: int
    data: dict = field(default_factory=dict)

    def num(self, name: str) -> int:
        """An EventData value as an int (hex or decimal); 0 when absent or unreadable."""
        raw = str(self.data.get(name, "") or "").strip()
        try:
            return int(raw, 16) if raw.lower().startswith("0x") else int(raw or "0")
        except ValueError:
            return 0


@dataclass(frozen=True)
class Evidence:
    """Everything classify() may use. ``win_events`` None means the events could not be read."""

    session_id: str
    gap_start: datetime
    gap_end: datetime
    last_healthy: datetime | None = None
    live: bool = False
    win_boot_now: datetime | None = None
    wsl_boot_prev: str | None = None
    wsl_boot_now: str | None = None
    clean_stop: dict | None = None
    journal: tuple = ()
    supervisor_alive: bool | None = None
    win_events: tuple | None = None
    win_note: str = ""
    task_by_pid: dict = field(default_factory=dict)
    #: source (SRC_*) -> plain reason, for every needed source that was not fully read.
    incomplete: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Incident:
    """One classification. ``observed`` holds the raw facts as read; ``inferred`` the class,
    initiator and reason, each with its ``kind`` and the observed items (``basis``) it rests on."""

    cls: str
    confidence: str
    incident: bool
    initiator: str
    rule: str
    evidence: tuple
    sleep: tuple = ()
    details: dict = field(default_factory=dict)
    observed: dict = field(default_factory=dict)
    inferred: dict = field(default_factory=dict)
    additional_events: tuple = ()
    incomplete: dict = field(default_factory=dict)


# ------------------------------------------------------------------------------------ parsing


def parse_ts(value) -> datetime | None:
    """An ISO 8601 string (offset or Z) or epoch number as a UTC-aware datetime; None if unreadable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    head, dot, rest = text.partition(".")
    if dot:
        digits = "".join(ch for ch in rest if ch.isdigit())
        text = head + "." + digits[:6] + rest[len(digits) :]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def events_from_json(items: Iterable[dict]) -> tuple:
    """Convert the PowerShell JSON rows ({t, p, id, d}) to WinEvent, skipping unreadable rows."""
    out = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        ts = parse_ts(item.get("t"))
        if ts is None:
            continue
        try:
            event_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        data = item.get("d") or {}
        out.append(
            WinEvent(ts, str(item.get("p") or ""), event_id, data if isinstance(data, dict) else {})
        )
    return tuple(sorted(out, key=lambda e: e.ts))


def sleep_windows(events: Iterable[WinEvent]) -> list[dict]:
    """Sleep/wake windows from Power-Troubleshooter 1 (SleepTime, WakeTime in UTC)."""
    windows = []
    for event in events or ():
        if event.provider != POWER_TROUBLESHOOTER or event.id != 1:
            continue
        start = parse_ts(event.data.get("SleepTime"))
        end = parse_ts(event.data.get("WakeTime"))
        if start and end and end > start:
            windows.append(
                {
                    "ref": f"{event.provider} {event.id} at {_iso(event.ts)}",
                    "sleep": _iso(start),
                    "wake": _iso(end),
                    "wake_source": str(event.data.get("WakeSourceText", "") or "")[:200],
                }
            )
    return windows


# --------------------------------------------------------------------------- event predicates


def _in_gap(ts: datetime | None, ev: Evidence) -> bool:
    return ts is not None and ev.gap_start <= ts <= ev.gap_end


def _task_name(raw: str) -> str:
    return (raw or "").strip().lstrip("\\")


def _known_id(value) -> bool:
    return value not in (None, "", "unknown")


def _stop_records(ev: Evidence, not_after: datetime | None = None) -> list[dict]:
    """The journal records that prove a requested stop.

    A sh ``stop`` record always counts. A ps1 ``invoke`` of stop/restart counts only when the
    ``end`` record with the same invocation_id has exit_code 0 (exit 4 'WSL not ready' never
    reached the stack) and no ``stop_skipped`` names it. Records after ``not_after`` are ignored:
    a stop issued after the supervisor had already recorded a crash did not end the session.
    """
    skipped = {
        r.get("invocation_id")
        for r in ev.journal
        if r.get("event") == "stop_skipped" and _known_id(r.get("invocation_id"))
    }
    exit_codes = {
        r.get("invocation_id"): str(r.get("exit_code"))
        for r in ev.journal
        if r.get("event") == "end" and _known_id(r.get("invocation_id"))
    }
    found = []
    for record in ev.journal:
        ts = parse_ts(record.get("ts"))
        if not_after is not None and (ts is None or ts > not_after):
            continue
        event = record.get("event")
        invocation = record.get("invocation_id")
        if event == "stop":
            found.append(record)
        elif (
            event == "invoke"
            and record.get("command") in _PS1_STOP_COMMANDS
            and _known_id(invocation)
            and invocation not in skipped
            and exit_codes.get(invocation) == "0"
        ):
            found.append(record)
    return sorted(found, key=lambda r: str(r.get("ts")))


def _gap_events(ev: Evidence) -> list[WinEvent]:
    return [e for e in (ev.win_events or ()) if _in_gap(e.ts, ev)]


def _is_start(e: WinEvent) -> bool:
    """A Windows start: Kernel-General 12, EventLog 6005, or Kernel-Boot 27 with BootType 0
    (cold boot) or 1 (hybrid boot, Fast Startup). BootType 2 is a resume from hibernation."""
    return (
        (e.provider == KERNEL_GENERAL and e.id == 12)
        or (e.provider == EVENTLOG and e.id == 6005)
        or (e.provider == KERNEL_BOOT and e.id == 27 and e.num("BootType") in (0, 1))
    )


def _is_planned(e: WinEvent) -> bool:
    return (
        (e.provider == USER32 and e.id == 1074)
        or (e.provider == EVENTLOG and e.id == 6006)
        or (e.provider == KERNEL_GENERAL and e.id == 13)
    )


def _is_bugcheck(e: WinEvent) -> bool:
    return e.id == 1001 and e.provider in BUGCHECK_PROVIDERS


def _is_unclean(e: WinEvent) -> bool:
    return (
        (e.provider == KERNEL_POWER and e.id == 41)
        or (e.provider == EVENTLOG and e.id == 6008)
        or _is_bugcheck(e)
    )


def _is_boot_report(e: WinEvent) -> bool:
    """Kernel-Boot 20: the boot reports whether the previous shutdown was good."""
    return e.provider == KERNEL_BOOT and e.id == 20


@dataclass(frozen=True)
class _FirstShutdown:
    planned: list
    unclean: list
    starts: list
    boot_reports: list
    later: list


def _first_shutdown(ev: Evidence, gap: list[WinEvent]) -> _FirstShutdown:
    """The FIRST shutdown in the gap, and the shutdown events after it.

    A planned shutdown COMPLETED (the only case rule 2 may decide) when both hold:
      (a) a planned event (User32 1074, EventLog 6006 or Kernel-General 13) is logged before the
          first Windows start event in the gap (a 1074 up to SHUTDOWN_SLACK before the gap start
          counts: a slow shutdown logs it at the request), and
      (b) the first boot after it logs no unclean-shutdown event: no Kernel-Power 41, no EventLog
          6008, no BugCheck 1001. "The first boot" runs from the first start event until the next
          Kernel-General 12 more than NEXT_BOOT_MIN later (or, in logs without a 12, a start
          event more than 2 minutes later), and never beyond BOOT_SETTLE.
    Any of the three unclean events at that boot means the shutdown did not complete: it
    overrides the planned events before it (rules 3b, 3, 4). A Kernel-Boot 20 with
    LastShutdownGood=false at that boot without one of them keeps rule 2 but caps it at PROBABLE.
    Shutdown events after that boot (a later restart, a later unclean boot) are a separate
    shutdown: they never change the class. They come back in ``later`` and the record lists them
    as ``additional_events``, explicitly NOT classified.

    Without a start event in the gap every gap event is used and nothing is ``later``.
    """
    starts = [e for e in gap if _is_start(e)]
    early = [
        e
        for e in (ev.win_events or ())
        if e.provider == USER32
        and e.id == 1074
        and ev.gap_start - SHUTDOWN_SLACK <= e.ts < ev.gap_start
    ]
    if not starts:
        return _FirstShutdown(
            early + [e for e in gap if _is_planned(e)],
            [e for e in gap if _is_unclean(e)],
            [],
            [e for e in gap if _is_boot_report(e)],
            [],
        )
    first = starts[0].ts
    next_boot = [
        e.ts
        for e in starts
        if e.provider == KERNEL_GENERAL and e.id == 12 and e.ts > first + NEXT_BOOT_MIN
    ]
    fallback = [e.ts for e in starts if e.ts > first + timedelta(minutes=2)]
    until = min([first + BOOT_SETTLE] + next_boot[:1] + fallback[:1])
    planned = early + [e for e in gap if _is_planned(e) and e.ts <= first]
    unclean = [e for e in gap if _is_unclean(e) and e.ts < until]
    reports = [e for e in gap if _is_boot_report(e) and first - NEXT_BOOT_MIN <= e.ts < until]
    later = [
        e for e in gap if e.ts > first and (_is_planned(e) or _is_unclean(e)) and e not in unclean
    ]
    return _FirstShutdown(planned, unclean, starts, reports, later)


# ------------------------------------------------------------------ observed and inferred facts


def _cap(confidence: str, ceiling: str) -> str:
    return ceiling if _CONF_RANK.get(confidence, 0) > _CONF_RANK[ceiling] else confidence


def _ref(e: WinEvent) -> str:
    """The name of one observed event; every ``basis`` line starts with such a name."""
    return f"{e.provider} {e.id} at {_iso(e.ts)}"


#: The EventData values a record keeps per event (names exactly as Windows logs them).
_EVENT_FIELDS = {
    (USER32, 1074): ("param1", "param3", "param4", "param5", "param6", "param7"),
    (KERNEL_POWER, 41): (
        "BugcheckCode",
        "PowerButtonTimestamp",
        "LongPowerButtonPressDetected",
        "SleepInProgress",
    ),
    (KERNEL_BOOT, 20): ("LastShutdownGood", "LastBootGood"),
    (KERNEL_BOOT, 27): ("BootType",),
    (POWER_TROUBLESHOOTER, 1): ("SleepTime", "WakeTime", "WakeSourceText"),
}
_JOURNAL_FIELDS = (
    "command",
    "source",
    "initiator",
    "reason",
    "pid",
    "parent_name",
    "invocation_id",
    "exit_code",
    "stop_reason",
    "origin",
)


def _values(e: WinEvent, *names: str) -> str:
    return ", ".join(f"{n}={e.data.get(n)}" for n in names if n in e.data)


def _observe_event(e: WinEvent) -> dict:
    names = _EVENT_FIELDS.get((e.provider, e.id))
    if names is None and _is_bugcheck(e):
        names = tuple(sorted(e.data))[:6]
    return {
        "ref": _ref(e),
        "source": "System",
        "provider": e.provider,
        "id": e.id,
        "ts": _iso(e.ts),
        "fields": {k: str(e.data.get(k))[:200] for k in (names or ()) if k in e.data},
    }


def _journal_ref(record: dict) -> str:
    words = ["journal", str(record.get("event") or "?")]
    if record.get("command"):
        words.append(str(record["command"]))
    return " ".join(words) + f" at {record.get('ts')}"


def _observe_record(record: dict) -> dict:
    return {
        "ref": _journal_ref(record),
        "source": "ctl-journal",
        "event": record.get("event"),
        "ts": record.get("ts"),
        "fields": {k: record[k] for k in _JOURNAL_FIELDS if k in record},
    }


def _fact(value, kind: str, basis: Iterable[str]) -> dict:
    """One inferred value: ``kind`` observed-field (read verbatim from one event or journal
    record), inferred (derived from the basis) or unknown."""
    return {"value": value, "kind": kind, "basis": list(basis)}


def _unknown(*basis: str) -> dict:
    return _fact("unknown", UNKNOWN_KIND, basis)


def _record_pid(record: dict) -> int | None:
    try:
        return int(record.get("pid"))
    except (TypeError, ValueError):
        return None


def _initiator_fact(record: dict, task_by_pid: dict, incomplete: dict) -> dict:
    """Who asked for a recorded stop. A task name counts only when Task Scheduler event 129
    really named this PID (read by openalgoctl.ps1 itself, or by this reconciler); a manual or
    unknown source never becomes an initiator."""
    ref = _journal_ref(record)
    explicit = str(record.get("initiator") or "unknown")
    if explicit != "unknown":
        return _fact(explicit, OBSERVED_FIELD, [f"{ref}: initiator={explicit}"])
    source = str(record.get("source") or "unknown")
    if source not in ("unknown", "manual", ""):
        return _fact(
            _task_name(source),
            OBSERVED_FIELD,
            [f"{ref}: source={source} (the task Task Scheduler event 129 named for this PID)"],
        )
    pid = _record_pid(record)
    task = task_by_pid.get(pid) if pid is not None else None
    if task:
        return _fact(
            _task_name(task),
            OBSERVED_FIELD,
            [f"{ref}: pid={pid}", f"{SRC_TASKS} 129: TaskName={task}, ProcessID={pid}"],
        )
    if SRC_TASKS in incomplete:
        return _unknown(f"task history not read ({incomplete[SRC_TASKS]})")
    return _unknown(f"{ref}: no initiator, no task name, and no Task Scheduler 129 for its PID")


def _record_initiator(record: dict, task_by_pid: dict) -> str:
    """The explicit initiator of a journal record, else its task (by name or event 129 PID)."""
    return str(_initiator_fact(record, task_by_pid, {})["value"])


def _reason_fact(record: dict) -> dict:
    """Why a recorded stop was asked for. openalgoctl.ps1 writes ``reason`` from -Reason, or
    derives it from its parent process (svchost.exe, the Task Scheduler host: scheduled; any
    other known parent: manual). A reason equal to that derivation is reported as inferred."""
    ref = _journal_ref(record)
    reason = str(record.get("reason") or "unknown")
    if reason == "unknown":
        return _unknown(f"{ref}: reason not recorded")
    parent = str(record.get("parent_name") or "unknown")
    if parent != "unknown":
        derived = "scheduled" if parent.lower() == "svchost.exe" else "manual"
        if reason == derived:
            return _fact(
                reason,
                INFERRED,
                [
                    f"{ref}: reason={reason}",
                    f"{ref}: parent_name={parent} (openalgoctl.ps1 derives the reason from it)",
                ],
            )
    return _fact(reason, OBSERVED_FIELD, [f"{ref}: reason={reason}"])


def _relevant(e: WinEvent) -> bool:
    return (
        _is_start(e)
        or _is_planned(e)
        or _is_unclean(e)
        or _is_boot_report(e)
        or (e.provider == POWER_TROUBLESHOOTER and e.id == 1)
    )


def _observed(ev: Evidence) -> dict:
    """The raw facts the classification could use, as read (no conclusion is stored here)."""
    items: list[dict] = []
    if ev.last_healthy:
        items.append({"ref": "last_healthy.json", "source": "marker", "ts": _iso(ev.last_healthy)})
    if ev.clean_stop:
        items.append(
            {
                "ref": "clean_stop.json",
                "source": "marker",
                "fields": {k: ev.clean_stop[k] for k in sorted(ev.clean_stop)},
            }
        )
    if ev.supervisor_alive is not None:
        items.append(
            {
                "ref": "supervisor process",
                "source": "/proc",
                "fields": {"alive": ev.supervisor_alive},
            }
        )
    if ev.win_boot_now:
        items.append({"ref": "LastBootUpTime", "source": SRC_BOOT, "ts": _iso(ev.win_boot_now)})
    if ev.wsl_boot_prev or ev.wsl_boot_now:
        items.append(
            {
                "ref": "WSL boot_id",
                "source": "/proc/sys/kernel/random/boot_id",
                "fields": {"previous": ev.wsl_boot_prev, "now": ev.wsl_boot_now},
            }
        )
    events = []
    for e in ev.win_events or ():
        if not _relevant(e):
            continue
        if _in_gap(e.ts, ev) or (
            e.provider == USER32 and e.id == 1074 and e.ts >= ev.gap_start - SHUTDOWN_SLACK
        ):
            events.append(e)
        elif e.provider == POWER_TROUBLESHOOTER:
            start = parse_ts(e.data.get("SleepTime"))
            if start is not None and start <= ev.gap_end and e.ts >= ev.gap_start:
                events.append(e)
    items += [_observe_event(e) for e in events[:MAX_OBSERVED_EVENTS]]
    items += [_observe_record(r) for r in ev.journal[:MAX_OBSERVED_RECORDS]]
    pids = sorted({p for p in (_record_pid(r) for r in ev.journal) if p in ev.task_by_pid})
    items += [
        {
            "ref": f"{SRC_TASKS} 129 for pid {p}",
            "source": SRC_TASKS,
            "id": 129,
            "fields": {"TaskName": ev.task_by_pid[p], "ProcessID": p},
        }
        for p in pids
    ]
    omitted = max(0, len(events) - MAX_OBSERVED_EVENTS)
    omitted += max(0, len(ev.journal) - MAX_OBSERVED_RECORDS)
    return {
        "items": items,
        "omitted": omitted,
        "evidence_complete": not ev.incomplete,
        "incomplete": [{"source": s, "reason": r} for s, r in sorted(ev.incomplete.items())],
    }


# ----------------------------------------------------------------------------------- classify


def classify(ev: Evidence) -> Incident:
    """Classify one gap. Pure: no I/O, no clock. First matching rule wins (see RULES).

    Incomplete evidence (``ev.incomplete``): rules 1 and 7 rest on the journal and the markers,
    so they keep their confidence; a Task Scheduler read that did not finish only leaves the
    initiator unknown. Every rule in _DECISIVE_RULES rests on the System decisive query: when that
    query is incomplete it is never CONFIRMED (rule 6 without a recorded cause drops to UNKNOWN,
    because a Fast Startup shutdown cannot be ruled out). A live gap is a sleep only on a sleep
    record actually read; with the sleep query incomplete it stays UNKNOWN.
    """
    notes: list[str] = [
        f"gap {_iso(ev.gap_start)} .. {_iso(ev.gap_end)}",
        f"last healthy: {_iso(ev.last_healthy) or 'none recorded'}",
    ]
    if ev.win_events is None:
        notes.append(f"windows events unavailable ({ev.win_note or 'not read'})")
    for source, why in sorted(ev.incomplete.items()):
        notes.append(f"evidence incomplete: {INCOMPLETE_WORDS.get(source, source)} ({why})")
    sleeps = []
    for window in sleep_windows(ev.win_events or ()):
        start, end = parse_ts(window["sleep"]), parse_ts(window["wake"])
        if start <= ev.gap_end and end >= ev.gap_start:
            sleeps.append(window)
    sleeps_t = tuple(sleeps)
    observed = _observed(ev)
    decisive_incomplete = SRC_DECISIVE in ev.incomplete

    def done(
        cls,
        confidence,
        rule,
        initiator=None,
        reason=None,
        basis=(),
        incident=True,
        details=None,
        extra=(),
        later=(),
    ):
        initiator = initiator or _unknown("no source names an initiator")
        reason = reason or _unknown("not determined")
        lines = notes + list(extra)
        if rule in _DECISIVE_RULES and decisive_incomplete:
            capped = _cap(confidence, PROBABLE)
            if capped != confidence:
                lines.append(
                    f"confidence capped at {capped}: {INCOMPLETE_WORDS[SRC_DECISIVE]} completely"
                )
            confidence = capped
        inferred = {
            "class": {
                "value": cls,
                "confidence": confidence,
                "rule": rule,
                "kind": INFERRED,
                "basis": list(basis),
            },
            "initiator": initiator,
            "reason": reason,
        }
        return Incident(
            cls,
            confidence,
            incident,
            str(initiator["value"]),
            rule,
            tuple(lines),
            sleeps_t,
            details or {},
            observed,
            inferred,
            tuple(_observe_event(e) for e in later),
            dict(ev.incomplete),
        )

    # L: a gap inside a live session that a recorded sleep covers is a sleep, not an incident.
    if ev.live:
        for window in sleeps:
            start, end = parse_ts(window["sleep"]), parse_ts(window["wake"])
            if start <= ev.gap_start + SLEEP_TOLERANCE and end >= ev.gap_end - SLEEP_TOLERANCE:
                line = f"Power-Troubleshooter 1: slept {window['sleep']} woke {window['wake']}"
                basis = [
                    f"{window.get('ref', 'Power-Troubleshooter 1')}: SleepTime={window['sleep']}, "
                    f"WakeTime={window['wake']}"
                ]
                return done(
                    SLEEP_HIBERNATION,
                    CONFIRMED,
                    "L",
                    reason=_fact(
                        "sleep or hibernation covering the gap",
                        INFERRED,
                        basis + [f"wake source: {window['wake_source'] or 'not logged'}"],
                    ),
                    basis=basis,
                    incident=False,
                    extra=[line],
                )
        if ev.win_events is None:
            return done(
                UNKNOWN_CLASS, UNKNOWN, "9", extra=["live-session gap; no sleep evidence readable"]
            )
        if SRC_SLEEP in ev.incomplete:
            return done(
                UNKNOWN_CLASS,
                UNKNOWN,
                "9",
                reason=_unknown(f"{INCOMPLETE_WORDS[SRC_SLEEP]} ({ev.incomplete[SRC_SLEEP]})"),
                extra=[
                    "live-session gap; Windows sleep records not read, a sleep is not ruled out"
                ],
            )
        return done(UNKNOWN_CLASS, UNKNOWN, "9", extra=["live-session gap with no recorded sleep"])

    # 1: an explicit stop. When the supervisor recorded its own exit without a stop request, only
    # a stop recorded before that exit can have ended the session.
    clean = ev.clean_stop or {}
    stop_requested = str(clean.get("stop_requested", "")).lower() in ("yes", "true", "1")
    clean_ts = parse_ts(clean.get("ts")) if clean and not stop_requested else None
    stops = _stop_records(ev, not_after=clean_ts)
    if stops or (clean and stop_requested):
        basis: list[str] = []
        if stops:
            first = stops[0]
            initiator = _initiator_fact(first, ev.task_by_pid, ev.incomplete)
            reason = _reason_fact(first)
            ends = {
                r.get("invocation_id"): r
                for r in ev.journal
                if r.get("event") == "end" and _known_id(r.get("invocation_id"))
            }
            for r in stops[:5]:
                basis.append(_journal_ref(r))
                closing = ends.get(r.get("invocation_id")) if r.get("event") == "invoke" else None
                if closing:
                    basis.append(f"{_journal_ref(closing)}: exit_code={closing.get('exit_code')}")
            extra = [
                f"journal {r.get('event')} {r.get('command') or r.get('stop_reason') or ''} at {r.get('ts')} "
                f"(source {r.get('source', 'unknown')}, reason {r.get('reason', 'unknown')})".replace(
                    "  ", " "
                )
                for r in stops[:5]
            ]
        else:
            named = str(clean.get("initiator") or "unknown")
            initiator = (
                _fact(named, OBSERVED_FIELD, [f"clean_stop.json: initiator={named}"])
                if named != "unknown"
                else _unknown("clean_stop.json names no initiator")
            )
            why = str(clean.get("reason") or "unknown")
            reason = (
                _fact(why, OBSERVED_FIELD, [f"clean_stop.json: reason={why}"])
                if why != "unknown"
                else _unknown("clean_stop.json: reason not recorded")
            )
            extra = []
        if clean:
            basis.append(
                f"clean_stop.json: stop_requested={clean.get('stop_requested', 'unknown')}, "
                f"reason={clean.get('reason', 'unknown')}"
            )
            extra.append(
                f"clean_stop.json: reason {clean.get('reason', 'unknown')}, stop requested "
                f"{clean.get('stop_requested', 'unknown')}, at {clean.get('ts', 'unknown')}"
            )
        return done(
            PLANNED_APP_STOP,
            CONFIRMED,
            "1",
            initiator=initiator,
            reason=reason,
            basis=basis,
            extra=extra,
        )

    gap = _gap_events(ev)
    boot_changed = ev.win_boot_now is not None and ev.win_boot_now > ev.gap_start
    fs = _first_shutdown(ev, gap)
    planned, unclean, starts = fs.planned, fs.unclean, fs.starts
    in_gap_shutdown = [e for e in gap if _is_planned(e) or _is_unclean(e)]
    win_booted = boot_changed or bool(starts) or bool(in_gap_shutdown)
    if win_booted:
        boot_basis = []
        if boot_changed:
            notes.append(f"Windows booted at {_iso(ev.win_boot_now)} (after the gap start)")
            boot_basis.append(f"LastBootUpTime: {_iso(ev.win_boot_now)} (after the gap start)")
        else:
            notes.append(
                "Windows boot time unchanged, but a Windows start or shutdown event is in the gap "
                "(Fast Startup: a hybrid shutdown keeps LastBootUpTime)"
            )
        if starts:
            notes.append(
                f"first Windows start in the gap: {starts[0].provider} {starts[0].id} "
                f"at {_iso(starts[0].ts)}"
            )
            boot_basis.append(_ref(starts[0]))
        if ev.win_events is None:
            return done(
                UNKNOWN_CLASS,
                UNKNOWN,
                "5",
                basis=boot_basis,
                extra=["boot changed; shutdown events not readable"],
            )
        later = fs.later
        later_lines = [
            f"a later separate unclean shutdown at {_iso(e.ts)} ({e.provider} {e.id}) is NOT "
            "classified here"
            for e in later
            if _is_unclean(e)
        ]
        planned_later = sum(1 for e in later if _is_planned(e))
        if planned_later:
            later_lines.append(
                f"{planned_later} later Windows shutdown or restart event(s) in the same gap are "
                "listed in additional_events and NOT classified here"
            )
        report_basis = [f"{_ref(e)}: {_values(e, 'LastShutdownGood')}" for e in fs.boot_reports]
        bad_reports = [
            e for e in fs.boot_reports if str(e.data.get("LastShutdownGood", "")).lower() == "false"
        ]
        requests = [
            f"{_ref(e)}: {_values(e, 'param5', 'param7', 'param1')} (this request did not "
            "complete; it is not the cause)"
            for e in planned
            if e.provider == USER32 and e.id == 1074
        ]
        if unclean:
            not_completed = [
                f"{e.provider} {e.id} at {_iso(e.ts)} did not complete: the boot after it "
                "reported an unclean shutdown"
                for e in planned
            ]
            power41 = [e for e in unclean if e.provider == KERNEL_POWER and e.id == 41]
            bugchecks = [e for e in unclean if _is_bugcheck(e)]
            coded = [e for e in power41 if e.num("BugcheckCode") != 0]
            if coded or bugchecks:
                codes = [hex(e.num("BugcheckCode")) for e in coded]
                extra = [f"Kernel-Power 41 BugcheckCode {c}" for c in codes]
                extra += [f"{e.provider} 1001 at {_iso(e.ts)}" for e in bugchecks]
                details = {"bugcheck_codes": codes} if codes else {}
                if bugchecks and not codes:
                    details = {"bugcheck_event": str(bugchecks[0].data)[:300]}
                basis = [f"{_ref(e)}: {_values(e, 'BugcheckCode')}" for e in coded]
                basis += [_ref(e) for e in bugchecks] + report_basis + boot_basis
                return done(
                    WINDOWS_BUGCHECK,
                    CONFIRMED,
                    "3b",
                    initiator=_unknown("a bugcheck names no initiator", *requests),
                    reason=_fact(
                        f"Windows stop error (bugcheck {', '.join(codes) or 'in event 1001'})",
                        INFERRED,
                        basis,
                    ),
                    basis=basis + requests,
                    details=details,
                    extra=extra + not_completed + later_lines,
                    later=later,
                )
            pressed = [e for e in power41 if e.num("PowerButtonTimestamp") != 0]
            others = [_ref(e) for e in unclean if e not in pressed]
            if pressed:
                extra = [
                    f"Kernel-Power 41 with PowerButtonTimestamp at {_iso(e.ts)}"
                    + (
                        " (long power-button press detected)"
                        if str(e.data.get("LongPowerButtonPressDetected", "")).lower() == "true"
                        else ""
                    )
                    for e in pressed
                ]
                long_press = any(
                    str(e.data.get("LongPowerButtonPressDetected", "")).lower() == "true"
                    for e in pressed
                )
                basis = [
                    f"{_ref(e)}: "
                    f"{_values(e, 'PowerButtonTimestamp', 'LongPowerButtonPressDetected', 'BugcheckCode')}"
                    for e in pressed
                ]
                basis += others + report_basis + boot_basis
                return done(
                    MANUAL_POWER_OFF_OR_FORCED_SHUTDOWN,
                    PROBABLE,
                    "3",
                    initiator=_unknown(
                        "Kernel-Power 41 records that the power button was pressed, not who "
                        "pressed it",
                        *requests,
                    ),
                    reason=_fact(
                        "forced power-off: power button "
                        + ("held (long press)" if long_press else "pressed")
                        + "; Windows did not shut down cleanly",
                        INFERRED,
                        basis,
                    ),
                    basis=basis + requests,
                    extra=extra + not_completed + later_lines,
                    later=later,
                )
            basis = [
                f"{_ref(e)}: {_values(e, 'BugcheckCode', 'PowerButtonTimestamp')}".rstrip(": ")
                for e in unclean
            ]
            basis += report_basis + boot_basis
            return done(
                UNEXPECTED_POWER_LOSS,
                PROBABLE,
                "4",
                initiator=_unknown("an unclean shutdown names no initiator", *requests),
                reason=_fact(
                    "unclean shutdown with no power-button press and no bugcheck recorded "
                    "(power loss probable)",
                    INFERRED,
                    basis,
                ),
                basis=basis + requests,
                extra=[f"{e.provider} {e.id} at {_iso(e.ts)}" for e in unclean]
                + not_completed
                + later_lines,
                later=later,
            )
        if planned:
            details = {}
            extra = [f"{e.provider} {e.id} at {_iso(e.ts)}" for e in planned]
            basis = [_ref(e) for e in planned] + boot_basis + report_basis
            if starts:
                basis.append(
                    f"no Kernel-Power 41, EventLog 6008 or BugCheck 1001 at the boot from "
                    f"{_iso(starts[0].ts)}"
                )
            initiator = _unknown("no User32 1074 for this shutdown: 6006 and 13 name no one")
            reason = _fact(
                "Windows shut down cleanly; the request is not recorded",
                INFERRED,
                [_ref(e) for e in planned],
            )
            shutdown = [e for e in planned if e.id == 1074]
            if shutdown:
                d = shutdown[0].data
                details = {
                    "process": d.get("param1", ""),
                    "reason": d.get("param3", ""),
                    "reason_code": d.get("param4", ""),
                    "type": d.get("param5", ""),
                    "comment": d.get("param6", ""),
                    "user": d.get("param7", ""),
                }
                ref = _ref(shutdown[0])
                if d.get("param7"):
                    initiator = _fact(
                        d["param7"],
                        OBSERVED_FIELD,
                        [f"{ref}: {_values(shutdown[0], 'param7', 'param1')}"],
                    )
                else:
                    initiator = _unknown(f"{ref}: param7 (user) not logged")
                if d.get("param3"):
                    reason = _fact(
                        d["param3"],
                        OBSERVED_FIELD,
                        [f"{ref}: {_values(shutdown[0], 'param3', 'param4', 'param5')}"],
                    )
                extra.append(
                    f"1074: {details['process']} as {details['user']}: {details['type']} "
                    f"'{details['reason']}'"
                )
            confidence = CONFIRMED
            if bad_reports:
                confidence = PROBABLE
                extra.append(
                    "Kernel-Boot 20 at the first boot says LastShutdownGood=false although no "
                    "unclean-shutdown event was read: confidence PROBABLE"
                )
            return done(
                PLANNED_WINDOWS_SHUTDOWN,
                confidence,
                "2",
                initiator=initiator,
                reason=reason,
                basis=basis,
                details=details,
                extra=extra + later_lines,
                later=later,
            )
        return done(
            UNKNOWN_CLASS,
            UNKNOWN,
            "5",
            basis=boot_basis,
            extra=[
                "Windows booted but no shutdown, power or bugcheck event in the gap (log may have rotated)"
            ]
            + later_lines,
            later=later,
        )

    if ev.win_boot_now is None:
        notes.append("Windows boot time unavailable")
    wsl_changed = bool(ev.wsl_boot_prev and ev.wsl_boot_now and ev.wsl_boot_prev != ev.wsl_boot_now)
    if wsl_changed and ev.win_boot_now is not None:
        recorded = [r for r in ev.journal if r.get("event") == "wsl_shutdown"]
        extra = [f"WSL boot_id {ev.wsl_boot_prev} -> {ev.wsl_boot_now} (the VM restarted)"]
        basis = [
            f"WSL boot_id: previous={ev.wsl_boot_prev}, now={ev.wsl_boot_now}",
            f"LastBootUpTime: {_iso(ev.win_boot_now)} (before the gap start)",
        ]
        if recorded:
            extra.append(f"wsl --shutdown recorded at {recorded[0].get('ts')}")
            return done(
                WSL_TERMINATION,
                CONFIRMED,
                "6",
                initiator=_initiator_fact(recorded[0], ev.task_by_pid, ev.incomplete),
                reason=_fact("wsl --shutdown", OBSERVED_FIELD, [_journal_ref(recorded[0])]),
                basis=basis + [_journal_ref(recorded[0])],
                extra=extra,
            )
        extra.append("cause not recorded")
        confidence = PROBABLE
        if decisive_incomplete:
            confidence = UNKNOWN
            extra.append("Windows events not read: a Fast Startup shutdown is not ruled out")
        return done(
            WSL_TERMINATION,
            confidence,
            "6",
            reason=_fact("the WSL VM restarted; the cause is not recorded", INFERRED, basis),
            basis=basis,
            extra=extra,
        )
    if wsl_changed:
        return done(
            UNKNOWN_CLASS,
            UNKNOWN,
            "9",
            extra=["WSL boot_id changed but the Windows boot is unknown"],
        )

    crash_records = [
        r
        for r in ev.journal
        if r.get("event") == "supervisor_exit" and r.get("stop_reason") in CRASH_REASONS
    ]
    if clean.get("reason") in CRASH_REASONS or crash_records:
        if clean.get("reason") in CRASH_REASONS:
            reason = clean.get("reason")
            source = f"clean_stop.json: reason={reason}"
        else:
            reason = crash_records[0].get("stop_reason")
            source = f"{_journal_ref(crash_records[0])}: stop_reason={reason}"
        return done(
            APP_CRASH,
            CONFIRMED,
            "7",
            initiator=_unknown("the supervisor recorded its own failure; no initiator applies"),
            reason=_fact(reason, OBSERVED_FIELD, [source]),
            basis=[source],
            details={"reason": reason},
            extra=[f"supervisor recorded {reason}"],
        )
    if ev.win_boot_now is None or ev.win_events is None:
        # Without the Windows side a reboot or power loss cannot be ruled out: never guess a crash.
        return done(
            UNKNOWN_CLASS,
            UNKNOWN,
            "8u",
            extra=["Windows evidence unavailable; cause not determined"],
        )
    if not clean and ev.supervisor_alive is False:
        basis = [
            "supervisor process: alive=False",
            "no clean_stop.json for the session",
            "no completed stop record in the journal",
            f"LastBootUpTime: {_iso(ev.win_boot_now)} (before the gap start)",
            "no Windows start or shutdown event in the gap",
        ]
        return done(
            APP_CRASH,
            PROBABLE,
            "8",
            reason=_fact("the supervisor ended without a clean stop", INFERRED, basis),
            basis=basis,
            extra=["supervisor process gone with no clean_stop.json and no stop record"],
        )
    if clean:
        notes.append(
            f"clean_stop.json without a stop request: reason {clean.get('reason', 'unknown')}, "
            f"trigger {clean.get('trigger', 'unknown')}"
        )
    return done(UNKNOWN_CLASS, UNKNOWN, "9")


def incident_id(prev_session_id: str, last_healthy_ts: str) -> str:
    return hashlib.sha256(f"{prev_session_id}{last_healthy_ts}".encode()).hexdigest()[:16]


def incident_record(
    ev: Evidence, inc: Incident, detected: datetime, recovery: dict | None = None
) -> dict:
    """The journal line for one classified gap (event 'INCIDENT'; incident false for a sleep).

    Schema 1, extended without breaking a reader: ``observed`` (raw facts), ``inferred`` (class,
    initiator, reason with kind and basis), ``additional_events`` (later shutdown events in the
    same gap, NOT classified), ``evidence_complete`` and ``incomplete_sources``."""
    # A live gap is keyed on its start (the last probe attempt), as reconcile() pre-checks it.
    key_ts = (_iso(ev.gap_start) if ev.live else _iso(ev.last_healthy) or _iso(ev.gap_start)) or ""
    return {
        "schema": SCHEMA,
        "ts": _iso(detected),
        "event": "INCIDENT",
        "incident_id": incident_id(ev.session_id, key_ts),
        "class": inc.cls,
        "confidence": inc.confidence,
        "rule": inc.rule,
        "session_id": ev.session_id,
        "last_healthy": _iso(ev.last_healthy),
        "gap_start": _iso(ev.gap_start),
        "gap_end": _iso(ev.gap_end),
        "detected": _iso(detected),
        "recovery": recovery or {},
        "initiator": inc.initiator,
        "evidence": list(inc.evidence),
        "sleep_annotation": list(inc.sleep),
        "details": inc.details,
        "win_boot": _iso(ev.win_boot_now),
        "wsl_boot_id": ev.wsl_boot_now,
        "incident": inc.incident,
        "observed": inc.observed,
        "inferred": inc.inferred,
        "additional_events": list(inc.additional_events),
        "evidence_complete": not inc.incomplete,
        "incomplete_sources": sorted(inc.incomplete),
        "incomplete_reasons": dict(sorted(inc.incomplete.items())),
    }


# ---------------------------------------------------------------------------------- file I/O


def atomic_write_text(path: str, text: str) -> bool:
    """Write via a temp file in the same directory and os.replace. Never leaves a partial file."""
    directory = os.path.dirname(path) or "."
    tmp = os.path.join(directory, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="ascii", errors="replace") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        return True
    except OSError:
        logger.exception("lifecycle: could not write %s", path)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def atomic_write_json(path: str, obj: dict) -> bool:
    return atomic_write_text(path, json.dumps(obj, ensure_ascii=True, sort_keys=True) + "\n")


def read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def rotate_if_needed(
    path: str, max_bytes: int = JOURNAL_MAX_BYTES, generations: int = JOURNAL_GENERATIONS
) -> None:
    """Rename path -> .1 -> ... -> .N once path reaches max_bytes; the oldest generation drops."""
    try:
        if os.path.getsize(path) < max_bytes:
            return
    except OSError:
        return
    try:
        oldest = f"{path}.{generations}"
        if os.path.exists(oldest):
            os.unlink(oldest)
        for index in range(generations - 1, 0, -1):
            src = f"{path}.{index}"
            if os.path.exists(src):
                os.replace(src, f"{path}.{index + 1}")
        os.replace(path, f"{path}.1")
    except OSError:
        logger.exception("lifecycle: journal rotation failed for %s", path)


def journal_files(path: str, generations: int = JOURNAL_GENERATIONS) -> list[str]:
    return [f"{path}.{i}" for i in range(generations, 0, -1)] + [path]


def read_jsonl(paths: Iterable[str]) -> list[dict]:
    rows = []
    for path in paths:
        try:
            with open(path, encoding="utf-8-sig", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        value = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        rows.append(value)
        except OSError:
            continue
    return rows


def append_jsonl(
    path: str, record: dict, lock_path: str | None = None, rotate: bool = True
) -> bool:
    """Append one JSON line with a single O_APPEND write. Never raises; False when not written.

    WSL writers serialise on an flock (2 s, then write anyway). The Windows writer uses its own
    named mutex: no lock spans both sides, so the record is written as one write() call, which a
    concurrent appender cannot split for lines this short.
    """
    line = (json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii")
    lock_fd = None
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if lock_path:
            try:
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
                deadline = time.monotonic() + 2
                while True:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
            except OSError:
                lock_fd = None
        if rotate:
            rotate_if_needed(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            written = os.write(fd, line)
        finally:
            os.close(fd)
        return written == len(line)
    except OSError:
        logger.exception("lifecycle: could not append to %s", path)
        return False
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass


# ------------------------------------------------------------------------------ Windows fetch


def _ps_quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _system_query(provider: str | None, ids: tuple, cap: int, label: str) -> str:
    who = f"ProviderName={_ps_quote(provider)};" if provider else ""
    return (
        f"Rows @{{LogName='System';{who}StartTime=$s;EndTime=$e;"
        f"Id=@({','.join(str(i) for i in ids)})}} {cap} {_ps_quote(label)}"
    )


def _xpath_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def requested_sources(task_queries: tuple = ()) -> tuple:
    return (SRC_BOOT, SRC_DECISIVE, SRC_SLEEP) + ((SRC_TASKS,) if task_queries else ())


def build_script(start: datetime, end: datetime, task_queries: tuple = ()) -> str:
    """PowerShell that prints 'LCJSON:' lines: boot time, gap events, task 129 launches, errors,
    and per source what is still ``pending`` or ``incomplete`` (with a plain reason).

    It prints after each System query and once more at the end; the reader keeps the last line,
    so a timeout leaves everything read so far and the pending list says what was not read. A
    query with no match is an empty list, never "not read". The decisive query failing makes the
    events unavailable (null); the sleep query failing only marks that source incomplete.
    ``task_queries`` are (pid, from, to): one narrow Task Scheduler 129 query per recorded stop,
    run last, inside a TASK_SECONDS budget.
    """
    (_, _, decisive_ids, decisive_cap), (_, sleep_provider, sleep_ids, sleep_cap) = SYSTEM_QUERIES
    pending = ",".join(_ps_quote(s) for s in requested_sources(task_queries))
    script = (
        "$ErrorActionPreference='Stop';"
        f"$s=[datetime]::Parse({_ps_quote(_iso(start))}).ToLocalTime();"
        f"$e=[datetime]::Parse({_ps_quote(_iso(end))}).ToLocalTime();"
        f"$o=@{{boot=$null;events=$null;tasks=@();errors=@();pending=@({pending});incomplete=@()}};"
        "$R=@{};"
        "function Emit{'LCJSON:'+($script:o|ConvertTo-Json -Compress -Depth 6)};"
        "function Done($l){$script:o.pending=@($script:o.pending|Where-Object{$_ -ne $l})};"
        "function Inc($l,$r){$script:o.incomplete+=@(@{source=$l;reason=$r});"
        "$script:o.errors+=($l+': '+$r)};"
        "function EvData($ev){$h=@{};$i=0;try{$x=[xml]$ev.ToXml();"
        "foreach($n in $x.Event.EventData.Data){$k=if($n.Name){$n.Name}else{'p'+$i};"
        "$h[$k]=[string]$n.'#text';$i++}}catch{};$h};"
        "function Row($ev){@{t=$ev.TimeCreated.ToUniversalTime().ToString('o');p=$ev.ProviderName;"
        "id=$ev.Id;d=(EvData $ev)}};"
        # A function that emits @() emits nothing, so the caller would see $null: the rows go
        # into $R instead, and only a failed query leaves its label out of $R.
        "function Rows($f,$n,$l){try{$r=@(Get-WinEvent -FilterHashtable $f -MaxEvents $n);"
        "if($r.Count -ge $n){Inc $l ('capped at '+$n+' events; older events may be missing')};"
        "$script:R[$l]=$r}catch{if($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*')"
        "{$script:R[$l]=@()}else{Inc $l ('read failed: '+$_.Exception.GetType().Name)}};Done $l};"
        "try{$o.boot=(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime()"
        f".ToString('o')}}catch{{Inc {_ps_quote(SRC_BOOT)} ('read failed: '+$_.Exception.GetType().Name)}};"
        f"Done {_ps_quote(SRC_BOOT)};"
        f"{_system_query(None, decisive_ids, decisive_cap, SRC_DECISIVE)};"
        f"if($R.ContainsKey({_ps_quote(SRC_DECISIVE)})){{"
        f"$o.events=@($R[{_ps_quote(SRC_DECISIVE)}]|ForEach-Object{{Row $_}})}};Emit;"
        f"{_system_query(sleep_provider, sleep_ids, sleep_cap, SRC_SLEEP)};"
        f"if($null -ne $o.events -and $R.ContainsKey({_ps_quote(SRC_SLEEP)})){{"
        f"$o.events=@($o.events)+@($R[{_ps_quote(SRC_SLEEP)}]|ForEach-Object{{Row $_}})}};Emit"
    )
    if not task_queries:
        return script
    items = ",".join(
        f"@{{p='{int(pid)}';a='{_xpath_time(t0)}';b='{_xpath_time(t1)}'}}"
        for pid, t0, t1 in task_queries
    )
    tl = _ps_quote(SRC_TASKS)
    return script + (
        f";$sw=[Diagnostics.Stopwatch]::StartNew();foreach($q in @({items})){{"
        f"if($sw.Elapsed.TotalSeconds -ge {TASK_SECONDS}){{"
        f"Inc {tl} ('the {TASK_SECONDS} s budget for task history was spent');break}};"
        '$xp="*[System[(EventID=129) and TimeCreated[@SystemTime>=\'"+$q.a+"\' and '
        "@SystemTime<='\"+$q.b+\"']]] and *[EventData[Data[@Name='ProcessID']='\"+$q.p+\"']]\";"
        "try{foreach($x in @(Get-WinEvent -LogName 'Microsoft-Windows-TaskScheduler/Operational' "
        "-FilterXPath $xp -MaxEvents 5)){$d=EvData $x;"
        "$o.tasks+=@(@{task=$d['TaskName'];pid=$d['ProcessID'];"
        "t=$x.TimeCreated.ToUniversalTime().ToString('o')})}}"
        "catch{if($_.FullyQualifiedErrorId -notlike 'NoMatchingEventsFound*'){"
        f"Inc {tl} ('read failed: '+$_.Exception.GetType().Name);break}}}}}};"
        f"Done {tl};Emit"
    )


def _powershell() -> str | None:
    found = shutil.which("powershell.exe")
    if found:
        return found
    return WINDOWS_POWERSHELL if os.path.exists(WINDOWS_POWERSHELL) else None


def default_runner(script: str, timeout: int) -> str | None:
    """Run the script with Windows PowerShell; None when it could not run. On a timeout, whatever
    it printed so far followed by a TIMEOUT_MARK line (the script prints after each query)."""
    exe = _powershell()
    if not exe:
        return None
    try:
        return subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd="/mnt/c" if os.path.isdir("/mnt/c") else None,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout
        if isinstance(partial, bytes):
            partial = partial.decode("ascii", errors="replace")
        return (partial or "") + "\n" + TIMEOUT_MARK + "\n"
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass(frozen=True)
class WindowsFacts:
    boot: datetime | None
    events: tuple | None
    task_by_pid: dict
    note: str
    #: source -> plain reason, for every requested source that was not fully read.
    incomplete: dict = field(default_factory=dict)


def _as_list(value) -> list:
    if value is None:
        return []
    return [value] if isinstance(value, (dict, str)) else list(value)


def parse_windows_output(
    text: str | None,
    requested: tuple = (SRC_BOOT, SRC_DECISIVE, SRC_SLEEP),
    timeout: int = POWERSHELL_SECONDS,
) -> WindowsFacts:
    """The last LCJSON line, with every requested source that was not fully read named in
    ``incomplete`` (timeout, failed read, parse error, cap reached)."""
    if text is None:
        reason = "PowerShell did not run (not available or failed to start)"
        return WindowsFacts(
            None,
            None,
            {},
            "PowerShell did not answer (timeout or not available)",
            dict.fromkeys(requested, reason),
        )
    timed_out = any(ln.strip() == TIMEOUT_MARK for ln in text.splitlines())
    line = next((ln for ln in reversed(text.splitlines()) if ln.startswith("LCJSON:")), "")
    data = None
    if line:
        try:
            data = json.loads(line[len("LCJSON:") :])
        except ValueError:
            data = None
    if not isinstance(data, dict):
        if timed_out and not line:
            reason = f"no answer within {timeout} s (timeout)"
            note = "PowerShell did not answer (timeout or not available)"
        else:
            reason = "PowerShell output unreadable (parse error)"
            note = "PowerShell output unreadable"
        return WindowsFacts(None, None, {}, note, dict.fromkeys(requested, reason))
    raw_events = data.get("events")
    if isinstance(raw_events, dict):
        raw_events = [raw_events]
    events = None if raw_events is None else events_from_json(raw_events)
    task_by_pid = {}
    for row in _as_list(data.get("tasks")):
        try:
            task_by_pid[int(row.get("pid"))] = _task_name(str(row.get("task") or ""))
        except (TypeError, ValueError, AttributeError):
            continue
    errors = [str(e) for e in _as_list(data.get("errors"))]
    incomplete: dict = {}
    for item in _as_list(data.get("incomplete")):
        if isinstance(item, dict) and item.get("source"):
            incomplete.setdefault(str(item["source"]), str(item.get("reason") or "not read"))
    for source in _as_list(data.get("pending")):
        if source in requested:
            incomplete.setdefault(
                source,
                f"not read within the {timeout} s limit (timeout)"
                if timed_out
                else "not read (the script stopped early)",
            )
    if TASKS_NOT_READ in errors:
        incomplete.setdefault(SRC_TASKS, "not read in time")
    if events is None and SRC_DECISIVE in requested:
        incomplete.setdefault(SRC_DECISIVE, "; ".join(errors) or "not read")
    boot = parse_ts(data.get("boot"))
    if boot is None and SRC_BOOT in requested:
        incomplete.setdefault(SRC_BOOT, "not read")
    return WindowsFacts(boot, events, task_by_pid, "; ".join(errors), incomplete)


def task_queries(journal: Iterable[dict]) -> tuple:
    """(pid, from, to) for each recorded ps1 stop/restart whose initiator is not yet known:
    the only records whose task name the classification can use."""
    out, seen = [], set()
    for record in journal:
        if record.get("event") != "invoke" or record.get("command") not in _PS1_STOP_COMMANDS:
            continue
        if str(record.get("initiator") or "unknown") != "unknown":
            continue
        if str(record.get("source") or "unknown") != "unknown":
            continue
        pid, ts = _record_pid(record), parse_ts(record.get("ts"))
        if pid is None or ts is None or pid in seen:
            continue
        seen.add(pid)
        out.append((pid, ts - TASK_BEFORE, ts + TASK_AFTER))
    return tuple(out[:MAX_TASK_QUERIES])


def fetch_windows(
    start: datetime,
    end: datetime,
    runner: Callable[[str, int], str | None] | None = None,
    timeout: int = POWERSHELL_SECONDS,
    tasks: tuple = (),
) -> WindowsFacts:
    """Boot time, gap events and task launches. Never raises."""
    try:
        out = (runner or default_runner)(build_script(start, end, tasks), timeout)
    except Exception:  # noqa: BLE001 - an injected runner must not break reconcile
        logger.exception("lifecycle: Windows event fetch failed")
        out = None
    return parse_windows_output(out, requested_sources(tasks), timeout)


# ---------------------------------------------------------------------------------- reconcile


def _wsl_boot_id() -> str | None:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _supervisor_alive(pid) -> bool | None:
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return None
    try:
        with open(f"/proc/{number}/cmdline", "rb") as handle:
            return b"openalgoctl.sh" in handle.read()
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _known_ids(lc_dir: str, win_journal: str) -> set[str]:
    rows = read_jsonl([os.path.join(lc_dir, "incidents.jsonl")] + journal_files(win_journal))
    return {str(r.get("incident_id")) for r in rows if r.get("event") == "INCIDENT"}


def _journal_in_gap(win_journal: str, start: datetime, end: datetime) -> tuple:
    """Journal records in the gap, plus the ps1 ``end`` record of any invocation that started in
    it (a restart's end comes after the new session has started, so after the gap)."""
    all_rows = [r for r in read_jsonl(journal_files(win_journal)) if r.get("event") != "INCIDENT"]
    rows = []
    for row in all_rows:
        ts = parse_ts(row.get("ts"))
        if ts is not None and start <= ts <= end:
            rows.append(row)
    started = {r.get("invocation_id") for r in rows if _known_id(r.get("invocation_id"))}
    rows += [
        r
        for r in all_rows
        if r.get("event") == "end" and r.get("invocation_id") in started and r not in rows
    ]
    return tuple(sorted(rows, key=lambda r: str(r.get("ts"))))


def incomplete_text(row: dict) -> str:
    """'evidence incomplete: task history not read (reason)' for a record whose evidence was
    incomplete; '' otherwise (also for records written before the field existed)."""
    if row.get("evidence_complete") is not False:
        return ""
    reasons = row.get("incomplete_reasons") or {}
    parts = [
        f"{INCOMPLETE_WORDS.get(s, s)}" + (f" ({reasons[s]})" if reasons.get(s) else "")
        for s in row.get("incomplete_sources") or sorted(reasons)
    ]
    return "evidence incomplete: " + ("; ".join(parts) or "a source was not read")


def later_text(row: dict) -> str:
    """A note for later shutdown events in the same gap that the record does not classify."""
    later = row.get("additional_events") or []
    if not later:
        return ""
    return (
        f"{len(later)} later shutdown event(s) in the same gap NOT classified here "
        f"(first at {later[0].get('ts')})"
    )


def render_incidents_txt(rows: list[dict], limit: int = 10) -> str:
    lines = ["OpenAlgo lifecycle incidents (newest first)", ""]
    for row in list(reversed(rows))[:limit]:
        lines.append(
            f"{row.get('detected', '?')}  {row.get('class', '?')} ({row.get('confidence', '?')})"
            f"  incident={'yes' if row.get('incident') else 'no'}  initiator={row.get('initiator', 'unknown')}"
        )
        lines.append(
            f"    gap {row.get('gap_start', '?')} .. {row.get('gap_end', '?')}  id {row.get('incident_id', '?')}"
        )
        for note in (incomplete_text(row), later_text(row)):
            if note:
                lines.append(f"    {note}")
    if len(lines) == 2:
        lines.append("none recorded")
    return "\r\n".join(lines) + "\r\n"  # read on Windows: CRLF throughout


def _record(lc_dir: str, win_dir: str, record: dict) -> None:
    local = os.path.join(lc_dir, "incidents.jsonl")
    append_jsonl(local, record, lock_path=os.path.join(lc_dir, ".journal.lock"))
    append_jsonl(
        os.path.join(win_dir, "ctl-journal.jsonl"),
        record,
        lock_path=os.path.join(lc_dir, ".journal.lock"),
    )
    rows = [r for r in read_jsonl(journal_files(local)) if r.get("event") == "INCIDENT"]
    atomic_write_text(os.path.join(win_dir, "INCIDENTS.txt"), render_incidents_txt(rows))


def gather(
    lc_dir: str,
    win_dir: str,
    now: datetime,
    runner: Callable[[str, int], str | None] | None = None,
    live_gap_from: datetime | None = None,
    wsl_boot_now: str | None = None,
    timeout: int = POWERSHELL_SECONDS,
) -> Evidence | None:
    """Collect the evidence for the previous session's end (or a live-session gap); None when
    there is nothing to reconcile. A live gap runs from the last probe ATTEMPT (success or
    failure); the last healthy probe is reported separately."""
    win_journal = os.path.join(win_dir, "ctl-journal.jsonl")
    current = read_json(os.path.join(lc_dir, "session.json")) or {}
    if live_gap_from is not None:
        session_id = str(current.get("session_id") or "unknown")
        healthy = read_json(os.path.join(lc_dir, "last_healthy.json")) or {}
        last_healthy = (
            parse_ts(healthy.get("ts")) if healthy.get("session_id") == session_id else None
        )
        start, end, clean, prev = live_gap_from, now, None, current
    else:
        prev = read_json(os.path.join(lc_dir, "prev", "session.json"))
        if not prev or not prev.get("session_id"):
            logger.info("lifecycle: no previous session markers, nothing to reconcile")
            return None
        session_id = str(prev["session_id"])
        healthy = read_json(os.path.join(lc_dir, "prev", "last_healthy.json")) or {}
        last_healthy = (
            parse_ts(healthy.get("ts")) if healthy.get("session_id") == session_id else None
        )
        clean = read_json(os.path.join(lc_dir, "prev", "clean_stop.json"))
        if clean and clean.get("session_id") != session_id:
            clean = None
        start = last_healthy or parse_ts(prev.get("started_at"))
        end = parse_ts(current.get("started_at")) or now
        if start is None:
            logger.info("lifecycle: previous session has no usable timestamps")
            return None
    journal = _journal_in_gap(win_journal, start, end)
    facts = fetch_windows(
        start - SHUTDOWN_SLACK,
        end + timedelta(minutes=1),
        runner,
        timeout,
        task_queries(journal),
    )
    wsl_now = wsl_boot_now if wsl_boot_now is not None else _wsl_boot_id()
    same_wsl = prev.get("boot_id") and prev.get("boot_id") == wsl_now
    return Evidence(
        session_id=session_id,
        gap_start=start,
        gap_end=end,
        last_healthy=last_healthy,
        live=live_gap_from is not None,
        win_boot_now=facts.boot,
        wsl_boot_prev=prev.get("boot_id"),
        wsl_boot_now=wsl_now,
        clean_stop=clean,
        journal=journal,
        supervisor_alive=_supervisor_alive(prev.get("supervisor_pid")) if same_wsl else None,
        win_events=facts.events,
        win_note=facts.note,
        task_by_pid=facts.task_by_pid,
        incomplete=facts.incomplete,
    )


def reconcile(
    lc_dir: str | None = None,
    win_dir: str | None = None,
    now: datetime | None = None,
    runner: Callable[[str, int], str | None] | None = None,
    live_gap_from: datetime | None = None,
    wsl_boot_now: str | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict | None:
    """Classify and record the previous session's end. Returns the record, or None when nothing
    was recorded (nothing to reconcile, already recorded, or an error). Never raises.

    A live gap with readable events but no sleep record is re-checked once after
    LIVE_RECHECK_DELAY, inside LIVE_RECHECK_BUDGET: the wake record may not be logged yet."""
    began = clock()
    try:
        lc_dir = lc_dir or LC_DIR
        win_dir = win_dir or WIN_DIR
        now = now or datetime.now(UTC)
        if (
            live_gap_from is not None
            and (now - live_gap_from).total_seconds() < LIVE_GAP_MIN_SECONDS
        ):
            return None
        current = read_json(os.path.join(lc_dir, "session.json")) or {}
        if live_gap_from is None:
            prev = read_json(os.path.join(lc_dir, "prev", "session.json")) or {}
            healthy = read_json(os.path.join(lc_dir, "prev", "last_healthy.json")) or {}
            pre_id = None
            if prev.get("session_id"):
                key = healthy.get("ts") if healthy.get("session_id") == prev["session_id"] else None
                key_ts = _iso(parse_ts(key)) or _iso(parse_ts(prev.get("started_at"))) or ""
                pre_id = incident_id(str(prev["session_id"]), key_ts)
        else:
            pre_id = incident_id(str(current.get("session_id") or "unknown"), _iso(live_gap_from))
        win_journal = os.path.join(win_dir, "ctl-journal.jsonl")
        if pre_id and pre_id in _known_ids(lc_dir, win_journal):
            logger.info("lifecycle: incident %s already recorded", pre_id)
            return None
        ev = gather(lc_dir, win_dir, now, runner, live_gap_from, wsl_boot_now)
        if ev is None:
            return None
        inc = classify(ev)
        if _sleep_record_pending(ev, inc):
            left = LIVE_RECHECK_BUDGET - (clock() - began) - LIVE_RECHECK_DELAY
            if left >= LIVE_RECHECK_MIN_FETCH:
                sleeper(LIVE_RECHECK_DELAY)
                again = gather(
                    lc_dir,
                    win_dir,
                    now,
                    runner,
                    live_gap_from,
                    wsl_boot_now,
                    timeout=int(min(POWERSHELL_SECONDS, left)),
                )
                if again is not None:
                    ev, inc = again, classify(again)
                note = f"re-checked once after {LIVE_RECHECK_DELAY} s for the Windows sleep record"
                inc = replace(inc, evidence=inc.evidence + (note,))
        recovery = {
            "session_id": current.get("session_id"),
            "started_at": current.get("started_at"),
        }
        record = incident_record(ev, inc, now, recovery)
        _record(lc_dir, win_dir, record)
        logger.info(
            "lifecycle: %s %s (%s) incident=%s id=%s",
            record["class"],
            record["confidence"],
            record["rule"],
            record["incident"],
            record["incident_id"],
        )
        return record
    except Exception:  # noqa: BLE001 - reconcile must never fail a start
        logger.exception("lifecycle: reconcile failed")
        return None


def _sleep_record_pending(ev: Evidence, inc: Incident) -> bool:
    """A live gap that readable events could not explain and no sleep window touches."""
    return ev.live and ev.win_events is not None and inc.cls == UNKNOWN_CLASS and not inc.sleep


def recent_incidents(lc_dir: str | None = None, count: int = 3) -> list[dict]:
    local = os.path.join(lc_dir or LC_DIR, "incidents.jsonl")
    rows = [r for r in read_jsonl(journal_files(local)) if r.get("event") == "INCIDENT"]
    return rows[-count:] if count > 0 else []


def _out(text: str) -> None:
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else ""
    try:
        if command == "reconcile":
            live = None
            if "--live-gap-from" in args:
                index = args.index("--live-gap-from")
                live = parse_ts(args[index + 1]) if index + 1 < len(args) else None
                if live is None:
                    return 0
            reconcile(live_gap_from=live)
            return 0
        if command == "incidents":
            count = int(args[1]) if len(args) > 1 and args[1].isdigit() else 3
            rows = recent_incidents(count=count)
            if not rows:
                _out("Lifecycle: no incidents recorded")
            for row in reversed(rows):
                notes = "".join(f"; {n}" for n in (incomplete_text(row), later_text(row)) if n)
                _out(
                    f"Lifecycle: {row.get('detected')} {row.get('class')} ({row.get('confidence')}) "
                    f"incident={'yes' if row.get('incident') else 'no'} initiator={row.get('initiator')}"
                    + notes
                )
            return 0
        _out(
            "usage: python -m signal_engine.ops.lifecycle {reconcile [--live-gap-from EPOCH]|incidents [N]}"
        )
        return 2
    except Exception:  # noqa: BLE001 - a status helper must not fail its caller
        try:
            logger.exception("lifecycle: %s failed", command or "command")
        except Exception:  # noqa: BLE001, S110 - logging itself may be what failed
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
