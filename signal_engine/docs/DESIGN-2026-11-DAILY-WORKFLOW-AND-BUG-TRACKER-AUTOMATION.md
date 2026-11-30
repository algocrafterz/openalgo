Status: HISTORICAL REFERENCE. Superseded for implementation by 'Implementation Specification Revision 3' (SPEC-2026-11-DAILY-WORKFLOW-AND-BUG-TRACKER-REVISION-3.md in this folder). Read this document for the evidence and the reasoning only.

# Design: automate and improve the Daily Workflow and the Bug Tracker

Status: PROPOSAL for review. Nothing in this document is built. Nothing in it changes trading behaviour.
Date written: 2026-11-14 (IST). Author: delegated research session. Reviewer: Anand (approves each phase alone).

Scope: the scheduled daily workflow (`signal_engine/ops/`, `analysis/close_day.sh`, cron), its page
`/logs/workflow`, the bug tracker (`signal_engine/bugs/`) and its page `/logs/bugs`.

## 0. How to read this document

Every statement carries one label.

| Label | Meaning |
| --- | --- |
| [V] | Verified by me in this session from a file, a command or a log. The path or symbol is named. |
| [F] | Taken from the research findings files (`dw_findings.md`, `bt_findings.md`) and not re-read. |
| [A] | Assumption. It has not been checked. It needs a decision or a test. |
| [R] | Recommendation. It is a design proposal. The maintainer decides. |
| [Q] | Open question. The answer changes the design. Section 9 lists them. |

Rules used for the wording of this document:
- The platform words are "Sandbox mode" and "analyzer mode". No other term is used for them.
- Trader-facing text (Telegram lines, page labels, button text) never uses the military or machine
  terms that CLAUDE.md bans. Section 4c and 6 give the approved labels.
- Technical prose uses short active sentences. Code, identifiers, log text and quotes stay as written.

---

## 1. Plain-English Summary

What exists today. Every trading day a set of timed jobs checks the system. A readiness check runs at
09:12. A liveness check runs at 09:27. An end-of-day job runs at 15:36. Each job writes small files.
One Telegram line goes out per day, and more go out only when something is RED. A page,
`/logs/workflow`, shows the files. A second page, `/logs/bugs`, shows a list of tracked defects.
This works. It caught real faults on 2026-11-13.

What is weak. Four things matter most.

1. The checks trust the clock, not each other. The 09:12 check does not wait for the 08:50 start. A late
   start gives a RED that is really "not ready yet".
2. The "dead-man" watcher only checks that a file exists. A file full of failed steps passes.
3. A step that exits with code 1 is read as a failed step even when its output is complete. On
   2026-11-13 the review wrote a full report with a verdict, and the Telegram line would still say
   "Steps failed: review". The cause of the exit code is not in the files.
4. The bug tracker has no owner, no due date, no age, and no rule for which status can follow which.
   Nine of 23 bugs sit in "fixed" and nobody checks them. Thirteen of 23 have no commit link.

What this document proposes. Add one small run ledger (a SQLite file) that records every phase run. Make
the watchers read the ledger, not the file list. Add a bounded wait before the 09:12 check. Add a
schedule audit for all cron lines. Add a retry and a delivery record for Telegram. Add an escalation rule
so a repeated AMBER reaches the maintainer. For the bug tracker: add owner, due date, fingerprint,
test link and verification record; enforce a state machine; detect repeated errors from the error log;
reopen bugs that come back; show age and a "fixed but unverified" queue; add safe actions to the page.

What does not change. Entries, exits, stop-loss, sizing, orders, risk rules and the engine are untouched.
Every job in this design is read-only toward trading. The only writes are to report files, a ledger
file, the tracker file and Telegram text.

How it ships. Nine small phases (section 7). Phase 1 only adds a read-only ledger and changes no
behaviour. You approve each phase before the next starts. Section 9 lists the nine decisions only you can make.

---

## 2. Current state (verified)

### 2.1 Daily schedule

All times are IST, weekdays. Source: `crontab -l` run in this session [V] unless noted.

| IST time | Job | Script and command | Output | Alert |
| --- | --- | --- | --- | --- |
| 08:50 | `openAlgoAutoStart` (Windows task: OpenAlgo start, broker login, engine start) | Windows Task Scheduler, `signal_engine/ops/jobs.py` WINDOWS_TASKS [V] | engine log | none from this job |
| 08:56 | Overnight data retry | `ops/run_upkeep.sh retry-failed` -> `automation.py:retry_failed` | state JSON in `logs/ops_actions/`, row in close-day status file | none |
| 09:10 | `breakingTradeAutoStart` (Windows task) | Windows Task Scheduler [V] | poller log | none |
| 09:12 | open-day readiness | `ops/run_phase.sh open-day` -> `ops/readiness.py:open_day` | `reports/open-day-<day>.md`, `.json`, `-status.tsv` | Telegram only when RED |
| 09:27 | liveness | `ops/run_phase.sh liveness` -> `readiness.py:liveness` | `reports/liveness-<day>.md`, `.json`, `-status.tsv` | Telegram only when RED |
| 09:40 | dead-man, morning | `ops/run_upkeep.sh deadman morning` | log line in `logs/ops_cron.log` | Telegram when a status file is missing |
| 09:05-15:25, every 10 min | `openAlgoHeartbeatCheck` (Windows task) | `signal_engine/scripts/heartbeat_check.ps1` [F] | Windows alert | blocking Windows alert when heartbeat is stale 10 min [F] |
| 14:55 | `openAlgoSquareOff` failsafe (Windows task) | WINDOWS_TASKS [V] | n/a | n/a |
| 15:35 | `breakingTradeAutoStop` (Windows task) | WINDOWS_TASKS [V] | n/a | n/a |
| 15:36 | close-day | `analysis/close_day.sh` (deadline 15:58) | `reports/close-day-<day>-status.tsv`, `eod-`, `execution-health-`, `logs-`, `value-areas-`, `jobs-`, `eod-<day>-claude-review.md` | One Telegram line every trading day |
| 16:00 | `openAlgoAutoStop` (Windows task) | close_day.sh comments [F] | n/a | n/a |
| 16:20 | dead-man, close | `ops/run_upkeep.sh deadman close` | log line | Telegram when close-day status file missing |
| 16:30 | auto-fix Tier 1 | `analysis/autofix.sh` | branch `autofix/<BUG>`, never merged | One Telegram line when it acts [F] |
| 18:35, 21:05 | Review catch-up | `analysis/review_catchup.sh` | rerun review only if no `close-day-verdict` block | Corrected Telegram line on success |

Other crontab lines (`smi-assistant`, `gold-monitor`) are not part of this workflow [V].
All OpenAlgo cron output appends to `signal_engine/logs/ops_cron.log`, `close_day_cron.log`,
`review_catchup_cron.log` and `autofix_cron.log` [V, redirects in crontab].
No systemd timer belongs to the workflow [F].

Close-day step order [F, `close_day.sh`; the 2026-11-13 status file [V] confirms the names]:
`eod`, `execution_health`, `logs`, `weekly` (Friday), `backfill` (starts in background at 15:36),
`value_areas`, `jobs`, `track`, `review`, `notify`.

### 2.2 Phase logic and verdict rules

- A check has one status: OK, WARN, FAIL or NOT VERIFIED. Rank: OK 0, WARN and NOT VERIFIED 1, FAIL 2.
  The phase verdict is the worst rank: GREEN, AMBER or RED. The process exit code is 1 only for RED.
  Source: `signal_engine/ops/model.py` (`_RANK`, `VERDICT`, `verdict()`) [V].
- `write_phase()` writes `<phase>-<day>.md` and `<phase>-<day>.json` with keys `phase`, `day`, `verdict`,
  `summary`, `checks[{name,status,evidence,plain}]` [V, model.py].
- open-day check names, read from `readiness.py` [V]: services, OpenAlgo health, broker session (funds API),
  engine startup, BreakingTrade poller, clock (NTP), disk, trades.db, risk counters, errors since the last close,
  Windows tasks, and the previous close-day. Further detail is in [F].
- liveness check names [V, `readiness.py` 308-362]: first runner cycle, BreakingTrade first scan, retry loops,
  signals reaching the pipeline. Timeout and 429 checks are also listed in [F].
- Exit 1 from `logs`, `value_areas` and `jobs` means RED, and the page reads it as "ran" (`actions._succeeded`) [V].
- Close-day verdict. The review writes a fenced block ```` ```close-day-verdict ```` with JSON `{verdict, line}`.
  `verdict.close_day_verdict()` returns AMBER when the report file or the block is missing or unreadable
  [V, `ops/verdict.py` 19-32].
- Telegram text for close-day is built in `verdict.message()` (line 47). It appends "Steps failed: ..." for
  every status row that does not end in `\t0` (`_failed_steps`, line 35) [V]. It has no knowledge of the review verdict
  when it lists a failed step.
- Telegram sending. `verdict.send()` calls `send_to_admin_channel()` in `signal_engine/analysis/eod_review.py`
  (line 483). That function makes one HTTP call with a 15 s timeout (line 504), prints on failure and returns False [V].
  `ops notify` then exits 1 when the send fails. Nothing retries [V, `ops/__main__.py` notify branch].
  The dead-man uses the same single call [V, deadman branch].
- Holiday and weekend rule. `automation.is_trading_day()` returns False for Saturday and Sunday and for a day in
  `market_holidays` joined to `market_holiday_exchanges` with exchange `NSE`. It reads `db/openalgo.db` read-only.
  An unreadable calendar returns True so a check is never silenced [V, `automation.py` 27-44]. `run_phase.sh` repeats the same
  SQL in shell [V]. `close_day.sh` and `eod.sh` are said to exit on holidays [F]. I did not re-read their guards.
- Dead-man. `automation.deadman()` lists missing `<phase>-<day>-status.tsv` files only. It never reads a row [V,
  `automation.py`, `EXPECTED` and `deadman`].
- Overnight retry. `retry_failed()` retries one close-day step only: `backfill`. It requires a trading day,
  a time before `RETRY_BEFORE`, a failed latest exit, no earlier try for the day and no run in progress [V].
- Cron audit. `jobs.py` `CRON_PHASES` has three entries: the two `run_phase.sh` phases and `close_day.sh` (lines 29-33).
  The dead-man, retry, auto-fix and catch-up lines are not audited [V].
- Report retention. `signal_engine/reports/` holds 207 files, 4.7 MB, and 23 status files. Eight of those are
  close-day status files [V, `ls`, `du`]. The folder is gitignored (`.gitignore` 157-158) [F, re-seen]. No code prunes
  it. `actions.prune()` (line 225) prunes only `logs/ops_actions/`, 7 days [V].

### 2.3 Storage

- Daily workflow state is flat files per day in `signal_engine/reports/`: `.md`, `.json`, `-status.tsv`.
  The status file has the columns `step`, `started`, `ended`, `exit` [V, `run_phase.sh`, 2026-11-13 close-day file].
- A re-run from the page appends a row. The latest row per step is the truth [V, close-day skill; `actions.append_step`].
- Time of day is stored without a date (`15:36:04`). A wall-clock jump (sleep) shows only as a long duration [V].
- There is no run database. History needs a parse of TSV files [F].

### 2.4 Bug data model and lifecycle

Source: `signal_engine/bugs/store.py`, `bugs.json`, counted by me this session [V].

- File: `signal_engine/bugs/bugs.json`, top level `{"version": 1, "bugs": [...]}`. Lock file `bugs.json.lock`.
  Temp files `.bugs-*.json` are gitignored [V, `bugs/.gitignore`].
- 23 entries. Every entry has the same 21 keys: `id, title, plain, kind, severity, status, area, strategies,
  first_seen, last_seen, occurrences, impact, evidence, root_cause, fix, fix_commit, verification, sources,
  history, created_at, updated_at` [V].
- Enums (store.py 34-38): kind `BUG|EXECUTION|DATA|TUNING-IDEA`; severity `HIGH|MEDIUM|LOW`;
  status `open|in_progress|fixed|verified|wontfix`; closed = `verified`, `wontfix` [V].
- `area` is free text. Values seen: signal_engine 12, ops 6, openalgo-core 4, strategy 1 [V].
- Counts [V]: status fixed 9, verified 7, open 5, in_progress 2. Severity MEDIUM 9, HIGH 7, LOW 7.
- ID rule: `BUG-` plus 3 digits, max existing plus 1, computed under the lock (`_next_id`, line 190) [V].
- Validation [V, store.py 197-204, 434-478]: title and impact must be non-empty; enum checks; dates `YYYY-MM-DD`.
  `update()` edits only 9 fields (title, plain, severity, area, impact, root_cause, fix, fix_commit, verification).
  Status "fixed" needs `fix` text. Status "verified" needs `verification` text. No transition rule exists:
  `update()` sets any valid status from any status.
- Writers [V]: CLI `python -m signal_engine.bugs` (list, show, add, seen, update, note, apply);
  `store.report()` (line 362) used by `ops/autotrack.py` and the page button "Report as bug";
  `apply_actions()` (line 499) limited to `add`, `seen`, `note` (`UNATTENDED_ACTIONS`, line 496).
- Dedup [V]: `_append_bug` refuses an identical title (case-insensitive) on a non-closed bug (line 206+).
  `report()` matches by `source_key` first, then by one same-title open bug of the same kind and area,
  else raises `AmbiguousMatch`. A recurrence of a closed bug with a reworded title creates a new entry [V by reading, not run].
- Reopen [V, `_record_seen`, line 308]: `seen` on a `fixed` or `verified` bug reopens it only when the day is after the latest
  `fixed` date in history. Nothing runs `seen` unless a writer calls it.
- Locking [V, `_locked`, line 111]: cross-process lock with 10 s timeout; waits with `time.sleep` in 0.02 s steps, which
  eventlet turns into a yield. Writes use a temp file plus `os.replace` [F]. The web server already writes through this lock
  (`blueprints/ops_findings.py` report route) [V].
- Autotrack [V, `ops/autotrack.py`]: every FAIL finding becomes `store.report(...)` with severity `MEDIUM`, kind and area
  from `_KIND_AREA` (all `ops` or `data` or `broker`), once per day. WARN is not recorded.
- Auto-fix Tier 1 [F]: LOW and MEDIUM bugs in areas ops, data and signal_engine; branch `autofix/<BUG>`; ends `in_progress`.

### 2.5 Current UIs

| Page | Route | Component | Backing API | Refresh |
| --- | --- | --- | --- | --- |
| Daily workflow | `/logs/workflow` | `frontend/src/pages/monitoring/DailyWorkflow.tsx` (800 lines [V]) | `GET /api/ops/workflow?day=`, `GET /api/ops/report?name=` (`blueprints/ops_workflow.py`); `GET /api/ops/actions`, `POST /api/ops/run-action` (`ops_actions.py`); `GET /api/ops/finding-links`, `POST /api/ops/report-finding` (`ops_findings.py`) | React Query poll 60 s for today only [F] |
| Bug tracker | `/logs/bugs` | `BugTracker.tsx` (731 lines [V]) with `frontend/src/lib/bugFilters.ts` | `GET /api/bugs` (`blueprints/bug_tracker.py`, 58 lines [V]) | poll 60 s plus a Refresh button [F] |

- All routes use `@check_session_validity` and `@limiter.limit(...)` [V, grep]. CSRF is the app-wide `CSRFProtect`
  (`app.py` 188-192) and these routes are not exempt [V, `ops_actions.py` docstring].
- DailyWorkflow components [V, grep]: `SessionOverview`, `Trend`, `Attention`, `FindingRow`, `Steps`, `PassedChecks`,
  `Checkpoint`. Run-again actions: backfill, eod, execution_health, logs, value_areas, jobs, review, limited to the last 7 days [F].
- BugTracker components [V, grep]: `Detail`, `Lifecycle`, `BugRow`, `FilterSelect`, `Charts`. Filters and sorts live in `bugFilters.ts`.
  The page is read-only. It has no status, note or verify action [F].
- Registrations: App.tsx routes (lines 312-313) and `blueprints/react_app.py` (lines 750, 755) [F]. No new route is needed
  if the new views stay on the same two paths. A new path needs the three registrations in CLAUDE.md.

### 2.6 Evidence from the last eight close-day runs

| Fact | Evidence |
| --- | --- |
| The 2026-11-13 review exited 1 after 21 s, yet its report is complete: it has a `close-day-verdict` block (AMBER) and a `bug-tracker` block, and nine notes were applied. | [V] `close-day-2026-11-13-status.tsv`; `eod-2026-11-13-claude-review.md` 12,375 bytes |
| The first line of that report is a sign-in expiry warning, not a usage-limit message. The cause of exit code 1 is not in the files. | [V] report line 1; `logs/eod_claude_cron.log` shows `(exit 1)` |
| Two earlier exit-1 reviews were usage-limit stops with no verdict block: 2026-11-05 (5 s) and 2026-11-11 (7 s). | [V] first line of each report: "You've hit your 5-hour limit" |
| 2026-11-11: the `backfill` step ran 15:36:03 to 17:56:08 and exited 1, past the 15:58 deadline. This fits a wall-clock jump (PC sleep). | [V] status file and `close_day_cron.log`; the sleep cause is an inference [A] |
| Review exit was non-zero on 3 of 8 close-day days (11-05, 11-11, 11-13). | [V] loop over `close-day-*-status.tsv` |
| `jobs` exited 1 on 5 of 8 days. This is the RED-by-design exit and is not a job failure. | [V] same loop; `actions._succeeded` |
| Cron is enabled under systemd and has run since 2026-11-12 05:12 IST. `/etc/wsl.conf` has `systemd=true`. `.wslconfig` sets `vmIdleTimeout=-1`. | [V] `service cron status`, `systemctl is-enabled`, file reads |
| Whether the WSL VM starts at Windows boot is not known. | [A] not tested |

---

## 3. Problems found (ranked)

Severity scale: HIGH = can hide a trading-day fault from the maintainer. MEDIUM = wastes attention or loses history.
LOW = hygiene. "Trading impact" is always indirect: these jobs do not trade. They decide whether the maintainer learns of a fault in time.

| # | Problem | Evidence | Severity | Trading impact |
| --- | --- | --- | --- | --- |
| P1 | Dead-man checks file existence, not verdict or steps. A status file with failed steps passes. | [V] `automation.deadman`; only `os.path.exists` | HIGH | A broken checkpoint reads as healthy. The maintainer learns late. |
| P2 | No dependency gate. open-day runs at 09:12 on the clock, not on readiness. A late 08:50 start gives RED or FAIL, not a wait. | [F] and `run_phase.sh` runs `check` immediately [V] | HIGH | False RED at the busiest minute, or a real late start reported as a generic RED. |
| P3 | Cron outage is silent. If cron or WSL is down, the phases and the dead-man die together. The only independent watcher (Windows heartbeat) covers the stack, not the ops phases. | [F] [A] not tested; 2026-11-11 shows a wall-clock jump [V] | HIGH | No readiness or end-of-day record that day; no alert. |
| P4 | A non-zero CLI exit marks the review "failed" even when the report and verdict exist. Telegram then says "Steps failed: review". | [V] `verdict._failed_steps`; 2026-11-13 report complete | MEDIUM | False failure line. The maintainer learns to ignore the line. |
| P5 | Routine AMBER is not escalated. open-day and liveness send only on RED. `errors since the last close` is often WARN, so AMBER is common. A real repeat problem has no path to Telegram. | [V] `verdict.message` returns None for non-RED; [F] 2026-11-13 AMBER | MEDIUM | Slow-burn faults (stale risk counters, repeated WARN on broker session) stay on a page nobody opens. |
| P6 | No Telegram retry and no delivery record. One 15 s attempt. A failed send leaves only a log line. | [V] `eod_review.send_to_admin_channel` | MEDIUM | A RED can be lost to one network error. |
| P7 | Review failure has no state. Usage limit (11-05, 11-11), sign-in expiry and CLI exit are not told apart. Catch-up retries blindly at 18:35 and 21:05. | [V] reports and `review_catchup.sh` | MEDIUM | AMBER with no facts on days the review is missing. |
| P8 | No run history store. The page shows 30 days by parsing files. Trends such as "how often the review fails" need ad hoc parsing. Reports never expire. | [V] 207 files; [F] | MEDIUM | None direct. Blocks every analysis in this document. |
| P9 | Error counts come from several readers: open-day `_overnight_errors`, `logscan`, `execution_health`, the review. | [V] `readiness.py` 180-192, `logscan.py`; [F] others | MEDIUM | Two counts for one day; confusion when they disagree. |
| P10 | The cron audit covers 3 of 10 OpenAlgo cron lines. A commented-out dead-man line is not noticed. | [V] `jobs.py` `CRON_PHASES` | MEDIUM | The watchers can stop and nothing says so. |
| P11 | Bug tracker: no owner, no due date, no age, no SLA, no fixed-but-unverified queue. 9 of 23 bugs sit in `fixed`. | [V] `bugs.json` | MEDIUM | HIGH bugs BUG-003 and BUG-004 are `fixed`, never verified. |
| P12 | Bug tracker: no transition rules. `update()` can go from `open` straight to `verified`. | [V] `store.update` lines 434-478 | MEDIUM | A bug can be closed on paper only. |
| P13 | Bug tracker: 13 of 23 entries lack `fix_commit`. Seven of them are `fixed` or `verified` (BUG-002, 003, 004, 009, 010, 011, 012). The other six are not fixed yet. `fix_commit` is never checked against git. | [V] `bugs.json` | MEDIUM | A fix cannot be traced to code. |
| P14 | Bug tracker: auto-recorded bugs are always MEDIUM and only come from workflow FAILs. No detector reads `log/errors.jsonl`. | [V] `autotrack.py`; [F] | MEDIUM | A new repeated exception waits for the AI review to notice it. |
| P15 | Bug tracker: dedup by exact title or source key only. A recurrence of a closed bug under a new title makes a new entry. | [V] `_append_bug`, `report` | LOW | Duplicate entries, split history. |
| P16 | Bug tracker: text edits overwrite the old value. History keeps only "updated". | [V] `update()` appends a generic note | LOW | No audit of who changed `root_cause` or `fix` and when. |
| P17 | Bug tracker: no metrics and no digest. The page has a 14-day occurrence chart only. | [F] | LOW | The maintainer must open the page to see ageing. |
| P18 | `/logs/bugs` is read-only. Status changes need the CLI or an AI session. | [F] | LOW | Friction. It keeps fixed bugs unverified. |
| P19 | Schedule facts are repeated in five places: close-day skill table, three script headers, `jobs.py`. | [V] file reads | LOW | Drift. One edit misses four others. |

---

## 4. Target design: DAILY WORKFLOW

All of section 4 is [R]. None of it changes entries, exits, sizing, orders or risk rules. Every job stays read-only
toward trading. The existing TSV and JSON files stay and keep their format.

### 4a. Logic

#### 4a.1 Run ledger [R]

Purpose: one record per phase run, so watchers, the page and the digest read one store.

Storage decision [R]: a SQLite file `signal_engine/data/ops_ledger.db`, created through
`database.engine_factory.create_db_engine()` (NullPool, WAL pragmas from `database/__init__.py`) [V, engine_factory.py docstring].

Why SQLite and not JSON-per-day:
- The queries are relational: "phase x last 30 days", "review failed in how many of the last 20 days", "alerts for run N".
- Several processes write (cron phases, the page re-run, catch-up). SQLite gives atomic multi-row writes. JSON-per-day needs
  a hand-made lock and a read-modify-write per file.
- One file, no new service, no new dependency. Size is small: about 13 runs a week.

Why the ledger is derived, not the first writer [R]:
- The shell scripts keep writing TSV and JSON exactly as today. A new `ops ledger ingest` reads those files and upserts rows.
- If the ledger is lost or corrupt, rebuild it from files. A bug in the ledger cannot make a phase fail.
- Ingest is idempotent: the key is `(phase, day, seq)`. It can backfill the 23 existing status files at once.

Tables:

```text
ops_runs        id INTEGER PK, phase TEXT, day TEXT, seq INTEGER, trigger TEXT,
                started_at TEXT (ISO, +05:30), ended_at TEXT, status TEXT,
                verdict TEXT NULL, verdict_source TEXT NULL, worst_exit INTEGER,
                waited_s INTEGER DEFAULT 0, summary TEXT,
                UNIQUE (phase, day, seq)
ops_steps       run_id INTEGER FK, step TEXT, started TEXT, ended TEXT, exit_code INTEGER,
                outcome TEXT, PRIMARY KEY (run_id, step, started)
ops_checks      run_id INTEGER FK, name TEXT, status TEXT, evidence TEXT, plain TEXT,
                PRIMARY KEY (run_id, name)
ops_alerts      id INTEGER PK, ts TEXT, phase TEXT, day TEXT, kind TEXT, key TEXT,
                text TEXT, attempts INTEGER, delivered INTEGER, last_error TEXT,
                UNIQUE (day, kind, key)
ops_cron_audit  ts TEXT, expected_id TEXT, status TEXT, detail TEXT
```

Field rules:
- `phase`: `open-day`, `liveness`, `close-day`, `retry-failed`, `deadman-morning`, `deadman-close`, `autofix`, `catchup`, `cron-audit`.
- `trigger`: `cron`, `rerun` (page), `recheck`, `catchup`, `resume`, `manual`.
- `seq`: 1 for the first run of `(phase, day)`, then 2, 3 for each later run.
- `status`: `running`, `done`, `incomplete` (a step row is missing), `missed` (expected, never started).
- `verdict`: GREEN, AMBER, RED, or NULL when the phase has no verdict (retry, dead-man).
- `verdict_source`: `checks` (open-day, liveness), `review` (close-day verdict block), `mechanical` (section 4a.8).
- `outcome` of a step: `ok`, `failed`, `timeout` (exit 124 or 137), `reported_red` (exit 1 from `logs`, `value_areas`, `jobs`, `open-day`, `liveness`
  with a RED report), `output_ok_exit_nonzero` (exit non-zero, but the step's output file is complete; used for `review` only).
- Time values are stored as full ISO timestamps with date and offset. This fixes the missing date in the TSV and makes a clock jump visible.

Verdict of record: for `(phase, day)` it is the verdict of the highest `seq` that has status `done`.

Ledger module [R]: `signal_engine/ops/ledger.py`. Functions: `ingest(day=None)`, `runs(from_day, to_day, phase=None)`,
`run(run_id)`, `grid(days=30)`, `record_alert(...)`, `record_cron_audit(...)`. Reads use `with engine.connect()` blocks only.
No `scoped_session`, so no `app.py` teardown registration is needed (CLAUDE.md FD hygiene) [A until reviewed].

Write path in later phases [R]: after the last step of each script, call `python -m signal_engine.ops ledger ingest --day D`.
Failure of ingest never changes the script's exit code (use `|| true` semantics with a logged line).

#### 4a.2 Dependency gating and bounded wait [R]

Problem P2. Add a gate step before `check` in `run_phase.sh open-day`.

Rule:
1. Gate passes when all hold: OpenAlgo health URL `http://127.0.0.1:5000/health/status` answers pass; the broker funds API answers (no
   session error). These are the same probes `readiness.py` already uses [V, check names "OpenAlgo health", "broker session (funds API)"].
2. If the gate fails at 09:12, wait. Poll every 30 s. Stop at 09:18 (6 min maximum, `OPS_GATE_MAX_WAIT_S=360`).
3. Run `check` when the gate passes or when the wait ends. Record `waited_s` and a step row `gate` with exit 0 (passed) or 3 (timed out).
4. A timed-out gate does not skip the check. The check then reports the real failure. The result is RED with the true cause, never a hang.

Liveness does not wait. Its window (first runner cycle 09:20 to 09:40) is time-based by design [V, `readiness.py` check text]. A late start is reported.

Recheck [R]: one automatic recheck of open-day at 09:20 only if the 09:12 verdict is RED. The recheck re-runs only the FAILed checks, writes `seq 2`
with `trigger=recheck`, and sets the verdict of record. The RED Telegram line is held until 09:21 and sent only if `seq 2` is still RED.
If the recheck turns GREEN or AMBER, send one short "recovered" line. The maximum is one recheck per day.
Cost: a real RED reaches Telegram 9 minutes later. [Q5] decides whether that delay is acceptable.

The 08:56 data retry gets the same gate [R]: when the gate fails, skip with outcome `skipped_not_ready` and do not count it as the one allowed try.
Add a second slot at 09:03. `_already_tried` stays unchanged.

#### 4a.3 Dead-man that checks verdicts [R]

Replace `automation.deadman()` with a ledger-based check. Inputs: the ledger row for `(phase, day)` and the expected-run table (4a.4).

| State read from the ledger | Alert text (plain, no emoji) |
| --- | --- |
| No row, expected time passed by more than the grace (10 min) | `<Phase> <day>: did not run. The scheduler may have stopped. Details: /logs/workflow` |
| Row `running` and older than the step budget | `<Phase> <day>: started and did not finish.` |
| Row `incomplete` | `<Phase> <day>: finished with steps missing: <list>.` |
| Row `done`, a step outcome `failed` or `timeout` | `<Phase> <day>: <step> failed.` Sent only when the failed step is not the review (handled in 4a.9). |
| Row `done`, verdict RED, and no delivered `red` alert in `ops_alerts` | `<Phase> <day>: RED and the alert was not delivered. <failed checks>.` |
| Row `done`, verdict GREEN or AMBER | no alert |

Rules: one alert per `(day, kind, key)` (the `ops_alerts` unique key). The dead-man falls back to file existence when the ledger file cannot be opened,
so it never gets weaker than today. Weekends and holidays use the single trading-day function (4b.3).

#### 4a.4 Cron self-audit for all crons [R]

Problem P10. Define the expected schedule once in `signal_engine/ops/schedule.py` (a tuple of dataclass rows: `id`, `cron_fields`, `command`, `log_file`,
`window` for the dead-man grace, `kind` = cron or windows). Everything else reads it: the audit, the dead-man, the page schedule panel, the generated skill tables.

`ops cron-audit` checks, for every `kind=cron` row:
1. A matching, uncommented line exists in `crontab -l` exactly once. Time fields and day-of-week match.
2. The script path exists and is executable.
3. The line redirects to the named log file in `signal_engine/logs/`.
4. The cron service is active (`systemctl is-active cron`, fallback `pgrep -x cron`).
5. The last wrapper output in that log file is newer than the last expected fire time, for a job that fired at least once.

Windows tasks (`kind=windows`) keep the existing `schtasks.exe` read in `jobs.py` and move their table into `schedule.py` [V: `jobs.WINDOWS_TASKS`].
Result goes to `ops_cron_audit` and to the `jobs` check. Run it at 08:40 on trading days (4b). A mismatch sends Telegram once per day per id.

Independent watcher [R, needs [Q2]]: cron cannot report its own death. Add one Windows scheduled task at 09:45 and 16:25 that runs
`wsl.exe -e /home/anand/.local/bin/uv run python -m signal_engine.ops ledger last --json` and alerts on Windows if the call fails or the expected row is absent.
This follows the existing pattern of the Windows heartbeat check. It needs a Windows-side change, so it is a separate approval.

#### 4a.5 AMBER escalation rule [R]

Problem P5. Define exactly:

Rule A (repeat). Send Telegram when the same check name has status WARN or NOT VERIFIED in the same phase on 2 consecutive trading days, counting today.
Key: `amber-repeat:<phase>:<check name>`. Sent once per streak; the next send happens when the streak reaches 5 days, then every 5 days while it lasts.

Rule B (critical check). Send Telegram on the first AMBER if any of these checks is WARN or NOT VERIFIED (not only FAIL):
`broker session (funds API)`, `engine startup`, `first runner cycle`, `BreakingTrade first scan`, `trades.db`.
Key: `amber-critical:<phase>:<check name>`. Sent once per day per check.

Rule C (suppression). `errors since the last close` WARN alone never triggers Rule B. It can trigger Rule A only after 3 consecutive days, to avoid noise.
The threshold is a constant in `schedule.py`. [Q4] asks the maintainer to confirm the list and numbers.

Text format (plain, one line):
```text
Open-day 2026-11-17: AMBER, repeat 2 days. Check: <plain name>. <plain sentence from ops/plain.py>. Details: /logs/workflow
Liveness 2026-11-17: AMBER on a critical check. Check: first runner cycle. <plain sentence>. Details: /logs/workflow
```
The RED rule is unchanged: RED always sends. Close-day already sends every day; it needs no AMBER rule.

#### 4a.6 Telegram send retry and delivery record [R]

New function `deliver(phase, day, kind, key, text)` in `signal_engine/ops/telegram.py`:
1. Look up `(day, kind, key)` in `ops_alerts`. If `delivered=1`, return without sending (idempotent; stops double sends from catch-up).
2. Call the existing `send_to_admin_channel(text, phase)` up to 3 times. Wait 5 s, then 20 s between tries. Each call keeps its 15 s timeout. Worst case about 70 s.
3. Write one `ops_alerts` row with `attempts`, `delivered`, `last_error` (internal text only; never shown on a page).
4. On final failure, the next phase run that finds `delivered=0` rows from the last 24 h resends them with the prefix `Delayed:`.
`send_to_admin_channel` is not changed in the first version, so there is no edit to `eod_review.py` [A: it returns only True or False, so the stored error is generic].
The `ops notify` exit code becomes 0 when the line was delivered on any try, and 1 only after all tries failed (today it is 1 on one failure [V]).

#### 4a.7 Single shared error-count source [R]

Problem P9. The signature and reader code already exists in `ops/logs.py` (`signature`, `engine_errors`, `app_errors`) [V]. Make `logscan` the owner:
1. `logscan.run(day)` writes `logs-<day>.json` with `{signature, count, class (NEW|RISING|recurring), first_time, flags[]}` per signature, and a total.
2. A new `logs.counts(day)` reads that JSON if present, else calls the same code. `open-day` "errors since the last close" reads `counts(previous trading day)` for the
   overnight window instead of its own reader. `execution_health` and the review prompt read the same JSON.
3. The bug detector (5a.5) uses `logs.signature` for its fingerprint. One normalisation, one count.
Impact on trading: none. The change is to report text only. A unit test pins that the open-day count equals the logscan count for a fixture day.

#### 4a.8 Close-day verdict with a mechanical fallback [R]

Today, if the review has no block, the verdict is AMBER with a generic line [V, `close_day_verdict`]. Add a mechanical verdict computed only from step results and phase JSON:
- RED when `eod` exit is 2 (snapshot failed), or `logs` / `jobs` / `value-areas` JSON is RED with a FAIL on a flagged signature, or `backfill` failed and `value_areas` failed.
- AMBER when any other step failed, or any phase JSON is AMBER.
- GREEN otherwise.
The ledger keeps both `verdict_review` (when present) and `verdict_mechanical`. The verdict of record is the worse of the two. Telegram text when the review is absent:
`Close-day <day>: <MECH>. Review not available (<reason>). Steps failed: <list>. Details: /logs/workflow`. The reason comes from 4a.9. Wording change needs approval at phase 2.

#### 4a.9 Handling a failed review step [R]

Classify the review outcome from the report file, not from the exit code. Order of tests:
1. A `close-day-verdict` block parses -> `verdict_present`. Step outcome `output_ok_exit_nonzero` when exit != 0. Not listed under "Steps failed". (Fixes P4. Evidence: 2026-11-13.)
2. First 400 bytes contain `hit your 5-hour limit` -> `usage_limit`. Parse the reset clock ("resets 4:20pm (Asia/Kolkata)") [V text seen in the 2026-11-05 report].
3. First 400 bytes contain `this sign-in ends` and no block -> `signin_expiring`; text `login expired` or `Please run` -> `signin_expired` [A: the expired text is not seen yet].
4. File missing or empty -> `no_report`. A `.partial` file -> `deadline`.
5. Anything else -> `cli_error`.

Catch-up rule [R]: `review_catchup.sh` reads the class. For `usage_limit` it skips until reset plus 5 min, so the 18:35 and 21:05 tries no longer burn a call. Add a 16:45 slot.
The ledger counts attempts per day (maximum 3). After the third failure, send one line: `Close-day <day>: review not completed (<class>). Run /close-day when you can.`
For `signin_expiring` send one line on the first sight: `The unattended review sign-in ends on <date>. Run claude setup-token.` (The text exists in the report today but nobody reads the report [V].)
Keep the review report-only. Nothing in this section lets the review write code, orders or config.

#### 4a.10 Report retention and pruning [R]

| Item | Keep | Rule |
| --- | --- | --- |
| `reports/*.md`, `.json`, `-status.tsv` | 90 calendar days | `ops prune` deletes files whose day is older. Default is `--dry-run`. |
| `reports/` file cited in an open or `fixed` bug `sources[]` | until the bug is `verified` or `wontfix` plus 30 days | Prune skips it. |
| `logs/ops_actions/` | 7 days (unchanged) | `actions.prune` [V]. |
| `logs/*_cron.log` | 90 days, size cap 5 MB each | `logrotate` user config with `copytruncate` [A: logrotate not checked]. |
| Ledger rows | forever | A year is under 5,000 rows. |
| Telegram text in `ops_alerts` | 180 days | Pruned by the same command. |

Prune runs on Fridays at 17:00 and prints what it removed. CLAUDE.md forbids deleting files without authorization, so prune is off until phase 8 is approved ([Q8]).
A regex whitelist (`^(open-day|liveness|logs|jobs|value-areas|eod|execution-health|close-day|weekly)-...`) limits what can be deleted. It never touches `signal_engine/data/`.

#### 4a.11 Consolidating the overlapping skills [R]

| Skill | Today [F unless marked] | Target |
| --- | --- | --- |
| `open-day` (32 lines [V]) | Reads or reruns 09:12 and 09:27 JSON, root-causes FAILs | Stays. Add the ledger as the first read. Keep the steps; it is already thin. |
| `close-day` (146 lines [V]) | Orchestrator with 11 report sections and an unattended mode | Stays the one owner of the report. The schedule table is replaced by a link to the generated schedule on `/logs/workflow`. |
| `eod` (195 lines [V read]) | Triage of `eod.sh` FAILs: reconcile, ledger, errors | Stays, because the triage steps are unique. Remove the duplicate "daily at 15:36" prose and point to `close-day`. |
| `execution-health` [F, not re-read] | Runs the module, reads the verdict | Becomes a short wrapper: "read `execution-health-<day>.md`; a REGRESSION is a tracker entry". |
| `data-check` [F, not re-read] | Historify freshness and broker comparison | Stays (read-only, unique). Remove its backfill-verify text; link to the `value-areas` report and ledger. |
| `paper-review` [F, not re-read] | Per-strategy daily and weekly review, writes `docs/paper-monitoring/` | Stays. The skill name is an existing identifier. Its weekly roll-up links to `weekly.sh`. |
| `status-report` [F, not re-read] | Project status | Out of scope. No change. |

The rule for a thin wrapper: three lines of purpose, one command, one link to the owner. No second copy of a schedule or a threshold.
Skill edits are a separate phase (8) because skills are instructions that agents follow.

### 4b. Schedule

#### 4b.1 Proposed IST timetable (weekdays that are trading days)

Cron lines marked NEW need a crontab change. Each crontab change is one approval step in section 7.

| IST | Before | After [R] | Change |
| --- | --- | --- | --- |
| 08:40 | none | `ops cron-audit` | NEW. Audits all cron lines and the cron service. Runs before the day's first job. |
| 08:50 | Windows autostart | same | none |
| 08:56 | retry-failed | retry-failed, with the readiness gate | gate added |
| 09:03 | none | retry-failed second slot | NEW. Same code. Skips when no failed backfill. |
| 09:10 | Windows BreakingTrade start | same | none |
| 09:12 | open-day | open-day, gate wait to 09:18 | gate added |
| 09:20 | none | open-day recheck (only after RED) | NEW. Maximum once. |
| 09:27 | liveness | same | none |
| 09:40 | dead-man morning | dead-man morning, ledger based | logic changed |
| 09:45 | none | Windows `opsWatch` (optional [Q2]) | NEW, Windows side |
| 10:05, 11:05, 12:05, 13:05, 14:05, 15:05 | none | `bugs detect` (errors.jsonl detector, 5a.5) | NEW |
| 15:36 | close-day | same | none |
| 16:10 | none | `bugs ageing` and `bugs reopen-check` | NEW |
| 16:20 | dead-man close | dead-man close, ledger based | logic changed |
| 16:25 | none | Windows `opsWatch` (optional [Q2]) | NEW, Windows side |
| 16:30 | autofix | autofix | none |
| 16:40 | none | `bugs digest` (Telegram only when it has items; Fridays always) | NEW |
| 16:45 | none | review catch-up, reset-aware | NEW slot |
| 17:00 Fri | none | `ops prune` | NEW, after approval |
| 18:35, 21:05 | catch-up | catch-up, reset-aware | logic changed |
| `@reboot` | none | `ops resume` (4b.4), after a 90 s sleep | NEW |

Order check: the detector at 15:05 finishes before close-day at 15:36. The ageing job at 16:10 runs after the `track` step has written the day's findings (about 15:45).
`autofix` at 16:30 then sees the 16:10 severity and SLA state. Jobs that touch `bugs.json` all use the store lock [V], so overlaps are safe; the digest at 16:40 is read-only.

#### 4b.2 Weekday and holiday handling [R]

- One function owns the answer: `automation.is_trading_day()` [V]. Expose it as `python -m signal_engine.ops is-trading-day <day>` with exit 0 for a trading day and exit 10 for a non-trading day.
- Replace the SQL copies in shell (`run_phase.sh` [V]; `close_day.sh`, `eod.sh`, `review_catchup.sh` [F, not re-read]) with that call. The cron `1-5` day field stays as the first filter.
- The failure mode stays safe-biased: an unreadable calendar means "trading day", so a check is never silenced [V].
- The calendar year-end check already exists (`NSE calendar coverage`, WARN in December) [F]. Keep it.
- Not modelled today [A]: a special Saturday session. `is_trading_day` returns False for every Saturday. Decide in [Q9] whether to model it. The default is to leave it as is.

#### 4b.3 WSL and cron outage handling [R]

Verified facts: cron is enabled under systemd and has run since 2026-11-12 05:12 IST; `systemd=true`; `vmIdleTimeout=-1` keeps the VM from idling out [V].
Not verified: that WSL starts at Windows boot, and what happens on Windows sleep [A]. The 2026-11-11 close-day shows a 2 h 20 min step on a 22-minute budget [V], which fits a sleep.

Design:
1. `ops resume` runs from `@reboot` after 90 s (and by hand). For today it lists expected runs whose time passed with no ledger row. It runs a missed run only inside its latest allowed time:

| Phase | Latest start | Why |
| --- | --- | --- |
| open-day | 10:30 | A late readiness check is still useful. The row gets `trigger=resume` and the page shows "Late". |
| liveness | 09:45 | Its window is 09:20 to 09:40. A later run reads a window that no longer applies. |
| close-day | 15:57 | The 15:58 deadline and the 16:00 OpenAlgo stop make a later run meaningless. |
| retry-failed | 09:09 | Existing rule `RETRY_BEFORE` [V]. |
2. A run that is past its latest start is written to the ledger as `missed` with one Telegram line: `<Phase> <day>: missed. The PC or WSL was off or asleep from <time> to <time>.`
3. Wall-clock jump detection: each phase records `date +%s` at step start and end. A step whose elapsed time exceeds twice its timeout is marked `clock_jump` in `summary`.
4. The independent Windows watcher (4a.4) covers the case where cron itself is down and `@reboot` never fires.

### 4c. UI: redesign of /logs/workflow

Principles [R]: keep the current page working. Add the new views as tabs or sections behind the same route, so no route registration is needed. Read data from the ledger. Keep all current panels until the new ones pass their tests.

#### 4c.1 Desktop layout (wide screen, about 1280 px)

```text
+--------------------------------------------------------------------------------------------+
| Daily workflow                          Day: [ 2026-11-14 v ]   [Refresh]   Updated 10:47  |
+--------------------------------------------------------------------------------------------+
| TODAY  AMBER - needs a look    Next: close-day 15:36   Alerts sent today: 1   Late runs: 0  |
+--------------------------------------------------------------------------------------------+
| TIMELINE                                                                                    |
|  08:56      09:12       09:27      09:40       15:36        16:20       16:30    18:35       |
|  [Retry]    [Open]      [After     [Dead-man]  [Close]      [Dead-man]  [Fix]    [Catch-up]  |
|  GREEN      AMBER       open]      GREEN       AMBER        waiting     --       --          |
|  0 s wait   gate 40 s   GREEN                  review ok                                    |
+---------------------------------------+----------------------------------------------------+
| HISTORY (last 30 days)                | DETAIL: Open 09:12  AMBER  (run 1 of 1)            |
|          1 2 3 ...                30  |  Waited for start: 40 s    Trigger: scheduled      |
| Retry    . . g . g g            g     |  Steps: gate 0 | check 0 | track 0 | notify 0       |
| Open     g a g g r a            a     |  Checks that need a look:                          |
| After    g g g a g g            g     |   - Errors since the last close      WARN          |
| Close    g g a g g a            a     |       12 errors since 15:36 yesterday. Same as 3d. |
| Dead-man . . g . g g            g     |  [Run again]  [Open report]  [Report as bug]       |
|  g green  a amber  r red  . n/a  x    |  Passed: 14 checks  (show)                         |
|  missed  (click a cell to open)       |                                                    |
+---------------------------------------+----------------------------------------------------+
| ALERTS (last 7 days)                                                                        |
|  2026-11-14 09:12  Open-day: AMBER, repeat 2 days ...           Delivered (1 try)           |
|  2026-11-13 15:46  Close-day: AMBER ...                          Delivered (1 try)           |
|  2026-11-11 17:57  Close-day: review not completed ...           Not delivered (3 tries)     |
+--------------------------------------------------------------------------------------------+
| SCHEDULE AUDIT   All 10 scheduled jobs found. Cron service running.   Checked 08:40         |
+--------------------------------------------------------------------------------------------+
```

Narrow screen: the history grid and detail stack below the timeline. The grid scrolls sideways; the phase labels stay fixed.

#### 4c.2 Elements

- Day timeline. One chip per expected run for the selected day, in time order, from `schedule.py`. A chip shows the time, name, verdict chip and one fact
  (waited seconds, review state). Chip states: `GREEN`, `AMBER`, `RED`, `Waiting` (time not reached), `Running`, `Late`, `Missed`, `Not scheduled today` (weekend or holiday).
  Chips use the existing verdict colors from `lib/workflowCharts` [F]. Each chip is a button and has an accessible name such as "Open-day, AMBER".
- History grid. Rows are phases. Columns are the last 30 calendar days. A cell shows the verdict of record with a color and a letter, so color is not the only cue. A click selects day and phase and fills the detail panel.
- Drill-down panel. Shows the run (`seq` selector when more than one), the step table (name, start, end, duration, outcome), the checks that need a look with the plain sentence first and the technical
  evidence under a "Show detail" toggle, the passed checks collapsed, the report viewer link (existing `/api/ops/report`), and the alert rows linked to the run.
- Alert log panel. The last 7 days of `ops_alerts`: time, kind, one-line text, delivery result (`Delivered`, `Delivered after N tries`, `Not delivered`). A "Not delivered" row is highlighted.
- Schedule audit strip. Shows the last `cron-audit` result. A mismatch lists the job and what differs in plain words.

#### 4c.3 Retry and run-again rules [R]

| Rule | Value |
| --- | --- |
| Which runs | The existing action list (backfill, eod, execution_health, logs, value_areas, jobs, review) plus `open-day` and `liveness` read-only re-runs for today [F]. |
| Window | Last 7 days (existing `MAX_AGE_DAYS` [V]). |
| Concurrency | One run at a time (existing `actions.running` [V]). The button is disabled while a run is in progress, with the text "Another run is in progress". |
| Close-day steps after 16:00 | Allowed only if the step does not need the broker session. `backfill` and `eod` need OpenAlgo running; the existing `actions.refusal` decides [V that it exists; rules not re-read]. The reason is shown in plain words. |
| Review re-run | Needs a confirm dialog: "This uses your Claude account quota." [Q7] |
| Result | Each run adds a ledger row with `trigger=rerun`. The verdict of record updates. |
| Delete or edit | None. History is never edited from the page. |

#### 4c.4 Empty, loading and error states

| State | Text shown to a trader | Behaviour |
| --- | --- | --- |
| Loading | "Loading the day..." with a skeleton of the timeline | Keeps the previous data while refetching. |
| No data for a day | "No checks were recorded for this day. This is normal on weekends and market holidays." If it was a trading day: "The checks did not run on this day. See the alert log." | Shows the dead-man alert for the day if one exists. |
| Weekend or holiday | "Market closed (<holiday name>)." Chips read `Not scheduled today`. | No alert. |
| Ledger unavailable | "Run history is not available right now. Showing the latest saved reports instead." | Falls back to the file based `/api/ops/workflow` response. |
| Server error | "The page could not load. Try Refresh. If it keeps failing, the log has the details." | The endpoint returns plain text for the user and logs with `logger.exception()` [V pattern in `bug_tracker.py`: 500 returns plain trader text]. |
| Not authorised | The existing login redirect | `check_session_validity`. |

#### 4c.5 API endpoints [R]

All new routes: session auth (`@check_session_validity`), `limiter.limit(...)` with an env key, JSON `{"status": "success"|"error", ...}`, same pattern as `blueprints/ops_workflow.py` [V].
New blueprint file: `blueprints/ops_ledger.py`. Existing endpoints stay unchanged for backward compatibility.

| Method and path | Request | Response (success) | Limit |
| --- | --- | --- | --- |
| `GET /api/ops/ledger/day?day=YYYY-MM-DD` | `day` optional, default today (IST) | `{"status":"success","data":{"day","trading_day":true,"holiday":null,"runs":[...],"alerts":[...]}}` | `OPS_LEDGER_READ_LIMIT`, default `60 per minute` |
| `GET /api/ops/ledger/grid?days=30` | `days` 1 to 90 | `{"status":"success","data":{"phases":["retry-failed","open-day",...],"days":["2026-10-16",...],"cells":{"open-day":{"2026-11-13":{"verdict":"AMBER","runs":1,"late":false}}}}}` | same |
| `GET /api/ops/ledger/run/<run_id>` | path int | `{"status":"success","data":{"run":{...},"steps":[...],"checks":[...],"alerts":[...]}}` | same |
| `GET /api/ops/ledger/alerts?days=7` | `days` 1 to 90 | `{"status":"success","data":[{"ts","phase","kind","text","attempts","delivered"}]}` | same |
| `GET /api/ops/schedule` | none | `{"status":"success","data":{"expected":[{"id","time","name","kind"}],"audit":{"checked_at","ok":true,"items":[...]}}}` | same |
| `POST /api/ops/run-action` (existing) | `{"action","day"}` | unchanged [F]; new actions `open-day`, `liveness` | existing `OPS_ACTION_WRITE_LIMIT` [V] |

Example, `GET /api/ops/ledger/day?day=2026-11-13` (shape only; values from the real day [V], except the fields marked new):

```json
{
  "status": "success",
  "data": {
    "day": "2026-11-13",
    "trading_day": true,
    "holiday": null,
    "runs": [
      {"id": 412, "phase": "close-day", "seq": 1, "trigger": "cron",
       "started_at": "2026-11-13T15:36:04+05:30", "ended_at": "2026-11-13T15:45:59+05:30",
       "status": "done", "verdict": "AMBER", "verdict_source": "review", "worst_exit": 1,
       "steps": [
         {"step": "eod", "started": "15:36:04", "ended": "15:36:22", "exit": 0, "outcome": "ok"},
         {"step": "review", "started": "15:45:36", "ended": "15:45:57", "exit": 1,
          "outcome": "output_ok_exit_nonzero"}
       ]}
    ],
    "alerts": [{"kind": "close-day", "delivered": true, "attempts": 1}]
  }
}
```
The `outcome` and `attempts` fields are new [R]. The step rows and times are from the real status file [V].

Error body: `{"status":"error","message":"<plain sentence for a trader>"}` with HTTP 400 for a bad `day`, 500 for a failure. The text never includes a path or exception class.

#### 4c.6 Auth, CSRF, refresh [R]

- Auth: session only, as today. There is no API-key route for these pages. Single-user model [V, CLAUDE.md].
- CSRF: GET routes need none. The one POST (`run-action`) stays under the global `CSRFProtect` [V]. New write routes, if any, are not exempt.
- Report name safety: keep the existing whitelist regex on `/api/ops/report` [F]. New routes take only a day string matched by `^\d{4}-\d{2}-\d{2}$` (same pattern as `actions.DAY` [V]) or an integer id.
- Refresh model: poll. React Query `refetchInterval` 60 s for today, none for past days, plus the Refresh button (same as today [F]).
- Why not SocketIO: the phases run in cron processes outside gunicorn. `emit_from_any_thread` works only inside the app process [V, `extensions.py` line 96, and CLAUDE.md "SocketIO state is in-process"].
  A cron process would need an HTTP call back to the app for each event. That adds a failure path to a job that must not fail. Polling at 60 s is enough for jobs that run a few times a day.
  Revisit if [Q6] shows a need.
- ETag: `GET /api/ops/ledger/day` returns `ETag` from `max(ended_at)` so an unchanged poll costs one small response [A until tested].

#### 4c.7 Trader-facing wording [R]

Use: "Checked", "Needs a look", "Action needed", "All good", "Run again", "Late", "Missed", "Waiting for start", "Not delivered". Say "Sandbox" or "Live" for a mode.
Do not show: status codes, exit codes in the main view, exception names, endpoints, file paths. The detail toggle may show the step exit code because the maintainer reads it.
The existing `ops/plain.py` supplies the one-sentence text per check [V]. New checks need an entry there.

---

## 5. Target design: BUG TRACKER

All of section 5 is [R]. The tracker stores defect records. It never changes trading code or trading data.

### 5a. Logic

#### 5a.1 Schema v2

`bugs.json` becomes `{"version": 2, "bugs": [...]}`. Existing 21 fields stay with the same meaning. New fields are additive; a v1 reader still works. Full field table is in Appendix A.

New fields:

| Field | Type | Rule |
| --- | --- | --- |
| `owner` | string | Empty or a short name. Default empty. Single-user system, so the value is normally the maintainer or `autofix`. |
| `fingerprint` | string | 16 hex chars from 5a.4. Empty for manual entries. |
| `fix_commit` | string | Existing field. v2 rule: one or more 7 to 40 hex SHAs separated by commas; each must exist in this repo (`git cat-file -e <sha>^{commit}`). |
| `fix_commit_waiver` | string | Reason when no commit exists (hot edit, config only, data fix). Empty otherwise. |
| `test_ref` | list of strings | Each `path/to/test_file.py` or `path/to/test_file.py::test_name`. The file must exist in the working tree at transition time. |
| `test_waiver` | string | Reason when no test can exist. Required for transition to `fixed` without `test_ref` and for severity HIGH, a second approver note is not needed (single user). |
| `first_seen`, `last_seen`, `occurrences` | existing | Already present and derived from `occurrences` [V `_record_seen`]. v2 adds a rule: they cannot be edited directly. |
| `sla_due` | date or empty | From 5a.7. Recomputed on open, reopen and severity change. |
| `verified_by` | string | `owner:<name>`, `session:<id>` or `automatic-evidence`. Never `automatic-evidence` alone for the `verified` status (5a.9). |
| `verification_run` | object | `{kind: "tests"|"sessions"|"manual", ref, at, sessions_clean, result}`. |
| `reopen_count` | int | Number of `fixed|verified -> open` transitions. |
| `schema_version` | int | Per entry, 2 after migration. |
| `history[]` entries | object | v2 entry: `{at, actor, from_status, status, note, changes}`. `changes` maps a text field name to `[old, new]`, each clipped to 2,000 characters. Old v1 entries keep `{at, status, note}`. |

`actor` values: `cli:<user>`, `web`, `autotrack`, `review:<origin>`, `autofix`, `detector`, `reopen-check`.

#### 5a.2 Explicit state machine

Statuses stay as they are. No new status is added in v2. The full table is in Appendix B. Summary:

| From | To | Allowed actors | Required fields | Automatic? |
| --- | --- | --- | --- | --- |
| (new) | `open` | any | title, impact, kind, severity, area, first seen date | yes |
| `open` | `in_progress` | owner, autofix | `owner` | autofix only |
| `open` | `fixed` | owner | `fix`, `fix_commit` or waiver, `test_ref` or waiver | no |
| `open` | `wontfix` | owner | `note` (reason) | no |
| `in_progress` | `open` | owner | `note` | no |
| `in_progress` | `fixed` | owner | `fix`, `fix_commit` or waiver, `test_ref` or waiver | no |
| `in_progress` | `wontfix` | owner | `note` | no |
| `fixed` | `verified` | owner | `verification`, `verification_run`, `verified_by` | no |
| `fixed` | `open` | owner, reopen-check, detector | `note` | yes (recurrence) |
| `verified` | `open` | owner, reopen-check, detector | `note` | yes (recurrence) |
| `wontfix` | `open` | owner | `note` | no |

Not allowed: `open -> verified`, `in_progress -> verified`, `verified -> fixed`, `verified -> wontfix`, `fixed -> in_progress` (go through `open`), `wontfix -> fixed|verified`.
The state machine lives in `store.py` as a table `TRANSITIONS` and a function `check_transition(bug, to, fields, actor)`. `update()` calls it. A transition refused by the table raises `TrackerError` with a plain sentence.
The CLI keeps its current options; the table adds checks behind them. A one-time `--force` flag does not exist: the maintainer repairs data with the migration or a signed-off script, not with a bypass.

Existing data check [V]: the 9 `fixed` bugs and 7 `verified` bugs would need to satisfy the table only when they next change. The migration (5a.11) does not re-validate old entries.

#### 5a.3 fix_commit validation [R]

At transition to `fixed`:
1. Each SHA matches `^[0-9a-f]{7,40}$`.
2. `git cat-file -e <sha>^{commit}` succeeds in the repo root (a `subprocess.run` with an explicit timeout of 10 s; stdout and stderr to `DEVNULL`; no pipes left open) [FD hygiene, CLAUDE.md].
3. The commit is reachable from `HEAD` or from `refs/heads/autofix/<BUG>`. A commit on a side branch is accepted for `in_progress` only.
4. Warning, not an error: the commit touches none of the `sources` or `area` paths.
When git cannot run (no repository, timeout), the transition is refused with: "The commit could not be checked. Try again." The waiver field is the only bypass and it is logged in `history[].changes`.

#### 5a.4 Fingerprint and de-duplication [R]

Fingerprint = first 16 hex characters of SHA-1 over `"{kind}|{area}|{signature}"`, where `signature` is the existing `ops/logs.signature(logger, message, symbol)` output [V: masks numbers, hex ids and the symbol; cuts to 140 chars].
For errors with a traceback, append `|{file}:{function}` taken from the record (no line number, so a refactor does not split the group). For a workflow-finding bug the fingerprint is the SHA-1 of the existing `workflow-finding:<group>:<phase>:<name>` key [V format in `sources`].

Matching order in `report()` and in the detector:
1. Same `fingerprint` on any bug, any status. A closed bug is matched too. This fixes P15.
2. Same `source_key` (existing rule [V]).
3. Same title and same kind and area on one open bug (existing rule [V]).
4. Otherwise create a new entry.
When rule 1 matches a closed bug, the writer calls `seen`, so `_record_seen` decides on reopen with the existing fixed-date rule [V]. The tracker never creates a second entry for a known fingerprint.
Migration sets `fingerprint` for existing entries only when it can be derived from a `workflow-finding:` source key (4 entries [F]). Others stay empty until a human or a detector match fills it.

#### 5a.5 errors.jsonl detector [R]

Purpose: turn a repeated exception into a tracker entry without waiting for the AI review (P14).

Inputs [V formats from `ops/logs.py`]:
- `log/errors.jsonl`: keys `ts` (`YYYY-MM-DD HH:MM:SS`, IST), `level`, `logger`, `module`, `file`, `message`, `exception`. Truncated to the last 1,000 entries at startup (CLAUDE.md). It now holds 1,000 lines from 2026-10-29 15:07 to 2026-11-14 10:46 [V].
- `signal_engine/logs/errors_<day>.jsonl`: keys `time`, `level`, `logger`, `module`, `message`, `symbol`.

Cursor: `signal_engine/data/detector_state.json` holds `{last_ts, last_line_hash}` per source. The detector processes only lines after the cursor. A truncated file (first line newer than the cursor) resets the cursor to the first line.

Grouping key: the fingerprint of 5a.4. Counts are per IST day.

Thresholds (constants in `ops/detector.py`, [Q4]):

| Rule | Condition | Action |
| --- | --- | --- |
| New repeat | A fingerprint seen 3 or more times in one day, and absent in the previous 5 trading days | Record a new bug, severity by 5a.6 |
| Rising | 5 or more times today and more than twice the 5-day daily average (same rule as `logscan.classify` [V]) | `seen` on the matching bug, or a new bug if none |
| Critical class | Any flagged class: `fd exhaustion`, `greenlet/lock`, `db locked`, `unconfirmed exit` (names from `logscan.FLAGS` [V]) | Record on first occurrence, severity HIGH |
| Single occurrence of other errors | 1 or 2 times | Counted in the digest only. No bug. |

Noise filters:
1. Drop records written during a pytest run. Rule: `module` or `file` under `test/` or a logger name that starts with `test`, and the two known benign patterns in the `eod` skill [V]: `No auth token to verify` near midnight, and exact-N-times synthetic credential errors.
2. Drop `level` below ERROR.
3. Drop a signature listed in `signal_engine/bugs/detector_ignore.txt` (one signature per line, maintained by the owner, each with a reason comment).
4. Ignore records outside 00:00 to 23:59 of the IST day being processed.
The detector uses `store.report()` with `origin=detector`. Evidence is a clipped first line and a count. It never copies a traceback into the tracker (the file `log/errors.jsonl` holds it).

#### 5a.6 Severity rules for auto-recorded bugs [R]

Today every auto bug is MEDIUM [V]. New default, applied only at creation, never lowered automatically:

| Condition | Severity |
| --- | --- |
| Check FAIL in `open-day` or `liveness` named `broker session`, `engine startup`, `first runner cycle`, `trades.db` | HIGH |
| Critical error class (5a.5) | HIGH |
| Close-day `eod` exit 2, or reconcile or "broker fills the engine never sent" FAIL | HIGH |
| Other FAIL from `autotrack` | MEDIUM |
| New repeat from the detector without a critical class | MEDIUM |
| `value-areas` or `jobs` FAIL for a non-trading-critical item | LOW |
Severity can be raised by a recurrence rule (5a.7) and lowered only by the owner. `impact` text for an auto bug keeps the line "The risk level is a default and has not been reviewed" [V text in autotrack].

#### 5a.7 Ageing, SLA and the fixed-but-unverified queue [R]

All durations count trading days (via `is_trading_day`), not calendar days.

| Severity | `sla_due` for reaching `fixed` | Fixed-but-unverified limit | Escalation |
| --- | --- | --- | --- |
| HIGH | first seen + 3 trading days | 5 sessions | Telegram on breach, once per bug per day |
| MEDIUM | first seen + 10 trading days | 10 sessions | Digest line |
| LOW | first seen + 30 trading days | 20 sessions | Digest line on breach |

- `sla_due` is set on creation and reset on reopen (from the reopen date) and on a severity increase.
- "Session" = a trading day on which the close-day verdict exists. For `EXECUTION` bugs the existing text rule needs 5 clean sessions with the trigger present [F]; the queue shows the count from `verification_run.sessions_clean`.
- Queue contents: status `fixed`, sorted by days since the fix (from `history`), then severity. Today it holds 9 bugs [V]: BUG-001, 003, 004, 013, 014, 015, 016, 017, 018.
- Ageing metrics: days open, days since last seen, days since fixed, reopen count, mean time to fixed by severity, open count by severity and area.
- The first run after migration sets `sla_due` for old open bugs from `first_seen`; many will be overdue at once. The first digest lists them in one grouped line, not as 8 alerts ([Q3] asks for a grace rule).

#### 5a.8 Auto-reopen job [R]

`bugs reopen-check` runs daily at 16:10 and also after each detector pass. It does not write unless it finds a match.
1. For each `fixed` or `verified` bug with a `fingerprint`, find the detector counts for days after the latest `fixed` date [V `_fixed_on`].
2. If a day has the fingerprint at or above the "New repeat" threshold, call `seen(bug, day)`. The existing rule reopens it [V].
3. Increase `reopen_count`. Recompute `sla_due` from the reopen day. Send one Telegram line when severity is HIGH.
4. Never reopen from a day on or before the fix date [V, same rule as today].
Bugs with no fingerprint (manual entries) rely on the existing `seen` from the review. The reopen job does not guess.

#### 5a.9 Verification automation boundaries [R]

| Step | Automatic? | Detail |
| --- | --- | --- |
| Counting clean sessions since the fix | Yes | From the ledger and the detector: sessions with no fingerprint hit and the engine up. |
| Running the `test_ref` tests | Yes, report only | `PYTHONPATH=. uv run pytest <files> -q -p no:cacheprovider` with a 300 s timeout. The result is a history note and `verification_run.result`. It never changes status. |
| Adding a note "path exercised" | Yes | Existing review notes [V]. |
| Setting a "Ready to verify" flag in the queue | Yes | All conditions true: `test_ref` passes, clean sessions at or above the limit, no recurrence. |
| `fixed -> verified` | No (manual) | The owner confirms in the page or the CLI. Reason: it records that the original check now passes. A trading fault must not be closed by a script. |
| `* -> wontfix` | No | Owner decision. |
| Severity change down | No | Owner decision. |
| Any transition for a HIGH bug | No | Owner only. |
| `fixed -> verified` for LOW non-EXECUTION bugs | No in v2 | Possible later by owner approval ([Q3]). |
The automatic parts are read-only toward trading and write only to `bugs.json` through the store lock.

#### 5a.10 History audit for text-field edits [R]

`update()` computes `changes = {field: [old, new]}` for every text field whose value changes and writes it into the new history entry. It records the actor.
A no-change update writes no history entry. A `note` call is unchanged. The history list is append-only: no function removes or rewrites an entry [V today by reading].
Old v1 entries are not rewritten; their text edits are not recoverable except from git history of `bugs.json` (committed by hand [F]).

#### 5a.11 Migration v1 to v2 [R]

Script: `signal_engine/bugs/migrate_v2.py`. Run: `uv run python -m signal_engine.bugs.migrate_v2 [--status] [--apply] [--path FILE]`.
Placement note: this is a fork-local file under `signal_engine/`, not a platform database. The CLAUDE.md migration rule says user installs upgrade through `upgrade/migrate_all.py`.
The platform's `upgrade/` folder is for platform schemas [V, `ls upgrade`]. [A] The script lives with the tracker and is not registered in `upgrade/migrate_all.py`. [Q1] asks to confirm.

Behaviour:
1. `--status` (default): read the file, report `version`, the number of entries at v1, the changes that `--apply` would make, and exit 0. It writes nothing.
2. `--apply`: take the store lock. Copy `bugs.json` to `bugs.json.v1-<timestamp>.bak` in the same folder (mode 0600). Load, add the new fields with defaults, set `version: 2`, `schema_version: 2`, write through `_save` (temp file, fsync, `os.replace`) [V `_save`].
3. Idempotent: an entry that already has `schema_version: 2` is skipped. A file at `version: 2` exits "nothing to do" with code 0.
4. Defaults come from the data, not a flat default: `first_seen`/`last_seen` re-derived from `occurrences`; `fingerprint` from a `workflow-finding:` key when present; `owner` empty; `reopen_count` = number of history entries whose note contains `reopened`; `sla_due` computed by 5a.7 from `first_seen` for non-closed bugs and empty for closed ones.
5. Never clobbers a value a person set. Existing `fix_commit`, `verification`, `root_cause` are kept as they are.
6. Test on a copy: unit test copies a fixture of the real file (the 23-entry file is the fixture), forces it to v1, runs `--status`, `--apply`, `--apply` again, and asserts the second run changes nothing and that every v1 field is byte-equal.
7. Rollback: restore the `.bak` file under the lock. The code in phase 5 keeps reading v1 for one release so a restore works.

#### 5a.12 Backfill for entries lacking `fix_commit` [R]

Count check [V]: 13 entries lack `fix_commit`, not 12. The list: BUG-002, 003, 004, 008, 009, 010, 011, 012, 019, 020, 021, 022, 023.
- Seven are `fixed` or `verified` and need a commit or a waiver: BUG-002, 003, 004, 009, 010, 011, 012. BUG-003 and BUG-004 are HIGH and `fixed`.
- Six are `open` or `in_progress`: BUG-008, 019, 020, 021, 022, 023. An empty `fix_commit` is correct for them.
- A search `git log --all --grep "BUG-00[2-4]\|BUG-009\|BUG-01[0-2]"` found 3 commits that mention an ID in the message, none clearly the fix [V]. Treat them as candidates only.

Procedure:
1. A read-only script `bugs/backfill_report.py` lists each of the seven with candidate commits from `git log --all -S` on the file paths named in `fix` and `sources`, and from the dates in `history`.
2. The owner picks a SHA or writes a waiver for each. The script applies only the owner's answers, through `update()`, with `actor=backfill` and a history `changes` entry.
3. An entry with no SHA and no waiver stays as it is and is shown in the page with the label "No commit linked".
The backfill is a data edit to a tracker file, not a code change. It does not touch the fix itself.

### 5b. Schedule (bug jobs)

| IST | Job | Reads | Writes | Telegram |
| --- | --- | --- | --- | --- |
| 10:05, 11:05, 12:05, 13:05, 14:05, 15:05 | `bugs detect` | `log/errors.jsonl`, `signal_engine/logs/errors_<day>.jsonl` | `bugs.json` through the lock; `detector_state.json` | HIGH new bug only |
| 15:45 (existing) | `track` step in close-day | phase JSON | `bugs.json` | none |
| 16:10 | `bugs ageing` | `bugs.json`, ledger | `sla_due`, a note on breach | none |
| 16:10 (after ageing) | `bugs reopen-check` | detector counts, `bugs.json` | reopen via `seen` | HIGH reopen only |
| 16:40 | `bugs digest` | `bugs.json`, ledger | `ops_alerts` row | Weekdays only when it has items; Fridays always |
| 16:30 (existing) | autofix | `bugs.json` | side branch | existing line |
The detector runs through market hours so a truncation of `errors.jsonl` cannot lose a day's errors. The 15:05 pass finishes before the 15:36 close-day.
Weekends and holidays: all jobs call `is-trading-day` first and exit 0 with one log line.

Digest format (plain text, no emoji, one message):
```text
Bug digest 2026-11-14. Open 7 (HIGH 2, MEDIUM 4, LOW 1). Past due: BUG-019 (HIGH, 2 days). Fixed, not verified: 9 (oldest BUG-001, 14 sessions). Reopened today: none. Details: /logs/bugs
```

### 5c. UI: redesign of /logs/bugs

Principles [R]: keep the current list and filters. Add actions and widgets. Keep the URL query state of `bugFilters.ts` [V]. Page stays on the same route.

#### 5c.1 Layout (desktop)

```text
+-------------------------------------------------------------------------------------------+
| Bug tracker                                         [Refresh]   Updated 16:41   [Export]  |
+-------------------------------------------------------------------------------------------+
| KPIs:  Open 7 | Past due 1 | Fixed, not verified 9 | Reopened (30 d) 0 | Mean days to fix 6 |
+----------------------------------------+--------------------------------------------------+
| AGEING                                 | VERIFICATION QUEUE (fixed, not verified)         |
|  Open by age:  0-3d ###  4-10d ##      |  BUG-003 HIGH  fixed 14 sessions ago  [Ready]    |
|                11-30d #  30d+ -        |  BUG-004 HIGH  fixed 14 sessions ago  [Ready]    |
|  Open by severity: H 2  M 4  L 1       |  BUG-013 MED   fixed 6 sessions ago   3 of 5     |
|  SLA: 1 past due, 2 due in 3 days      |  ...                                  [Verify...]|
+----------------------------------------+--------------------------------------------------+
| Filters: [search...]  Status [All v]  Severity [All v]  Owner [All v]  Area [All v]  Age [v] |
|  Tabs:  Open (7)  Fixed (9)  Closed (7)                                  Sort: Severity v   |
+-------------------------------------------------------------------------------------------+
| ID       Sev   Status       Owner   Title                          Age   Due     Seen       |
| BUG-019  HIGH  open         -       Engine skipped cycle ...        3d   +0d     x2        |
| BUG-022  HIGH  in_progress  you     ...                             8d   late    x4        |
| ...                                                                                         |
+-------------------------------------------------------------------------------------------+
```

Detail drawer (opens on the right, 480 px, Escape closes it, focus returns to the row):

```text
+----------------------------------------------------------+
| BUG-019   HIGH   open        Owner: [ you v ]       [x]  |
| Engine skipped cycle after restart                       |
| Plain: <what is wrong and what it means for a trader>    |
| First seen 2026-11-12   Last seen 2026-11-13   x2 days   |
| Due 2026-11-17 (3 trading days)      Reopened: 0         |
| Fingerprint 3f9a...   Source: workflow-finding:...       |
|----------------------------------------------------------|
| LINKS   Commit: [none]  [Link commit]   Tests: [Link]    |
|----------------------------------------------------------|
| ACTIONS  [Start work] [Mark fixed...] [Won't fix...]     |
|          [Add note]                                      |
|----------------------------------------------------------|
| HISTORY                                                  |
|  2026-11-13 15:45  review:eod-cron  note   not exercised |
|  2026-11-13 09:12  autotrack        seen   2026-11-13    |
|  2026-11-12 09:27  autotrack        open   recorded      |
|  2026-11-14 10:02  you  fix: "old" -> "new"  (text edit) |
+----------------------------------------------------------+
```

The history timeline shows actor, time, status change, note and, for a text edit, the old and new value in a collapsed row. The existing `Lifecycle` component is reused for the status line [V it exists].

#### 5c.2 Actions and confirmation rules

| Action | Fields entered | Confirmation | Server check |
| --- | --- | --- | --- |
| Assign owner | owner name | none | none |
| Start work (`open -> in_progress`) | none (owner set) | none | state machine |
| Link commit | SHA(s) | none | `git cat-file` validation (5a.3) |
| Link test | path or `path::name` | none | file exists |
| Mark fixed | fix text, commit or waiver, test or waiver | Dialog: "Record this bug as fixed? It then joins the verification queue." | state machine |
| Verify | verification text, run kind, session count | Dialog: "Confirm that the original check now passes." Button disabled until text is filled. | state machine, needs `fixed` |
| Won't fix | reason | Dialog with the reason box. | state machine |
| Reopen | reason | Dialog. | state machine |
| Change severity | new severity, reason | Dialog when lowering. Raising needs none. | recompute `sla_due` |
| Add note | text | none | non-empty |
Every write sends `expected_updated_at`. If it differs, the server answers 409 and the page says "This bug changed while you were looking. The latest version is shown."

#### 5c.3 API endpoints [R]

All routes are on `blueprints/bug_tracker.py` (extended) with `@check_session_validity`. `GET /api/bugs` stays as is for compatibility [V]. Responses use `{"status": ..., "data": ...}`.

| Method and path | Request | Response | Limit |
| --- | --- | --- | --- |
| `GET /api/bugs` (existing) | none | `{"status":"success","data":[bug,...]}` [V] | `BUG_TRACKER_READ_LIMIT`, 30 per minute [V] |
| `GET /api/bugs/metrics` | none | `{"status":"success","data":{"open":7,"past_due":1,"fixed_unverified":9,"reopened_30d":0,"mttf_days":{"HIGH":3.0,"MEDIUM":6.5,"LOW":null},"by_age":{"0-3":3,"4-10":2,"11-30":1,"30+":0}}}` | same read limit |
| `GET /api/bugs/<id>` | path | `{"status":"success","data":{bug}}`; 404 text "That bug was not found." | same |
| `POST /api/bugs/<id>/transition` | `{"to":"fixed","fix":"...","fix_commit":"abc1234","test_ref":["signal_engine/tests/test_x.py"],"note":"","expected_updated_at":"2026-11-13T15:45:59+05:30"}` | `{"status":"success","data":{bug}}`; 409 on stale; 400 with a plain sentence on a refused transition | `BUG_TRACKER_WRITE_LIMIT`, 20 per minute |
| `POST /api/bugs/<id>/assign` | `{"owner":"anand","expected_updated_at":"..."}` | `{"status":"success","data":{bug}}` | write limit |
| `POST /api/bugs/<id>/link` | `{"fix_commit":"abc1234"}` or `{"test_ref":["..."]}` | `{"status":"success","data":{bug}}` | write limit |
| `POST /api/bugs/<id>/note` | `{"text":"..."}` | `{"status":"success","data":{bug}}` | write limit |
| `GET /api/bugs/queue/verification` | none | `{"status":"success","data":[{"id":"BUG-003","severity":"HIGH","fixed_on":"2026-11-02","sessions_since":14,"sessions_clean":14,"ready":true}]}` | read limit |
Example error: `{"status":"error","message":"A fixed bug needs a commit or a reason why there is none."}` (HTTP 400).

Pagination: `GET /api/bugs` returns all entries today [V]. Keep that for v2 up to 500 entries. Add `?status=&severity=&owner=&q=&limit=&offset=` in the same phase as the list view; the default remains "all" so the existing page keeps working.

#### 5c.4 Auth, CSRF, rate limits, refresh, wording

- Auth: `@check_session_validity`. Single user [V CLAUDE.md]. Not an API-key route.
- CSRF: the global `CSRFProtect` applies to every POST above. None is exempt. The page sends the token the same way `Report as bug` does [A: confirm in phase 7].
- Rate limits: read 30 per minute (existing), write 20 per minute (new env key). Both through `limiter.limit(...)` [V pattern].
- Locking under eventlet and gthread: the writes call `store.*`, which holds a cross-process file lock and waits with `time.sleep` in 0.02 s steps [V `_locked`]. No new thread, executor or `asyncio` is added to a request path.
  `git cat-file` runs as a short subprocess with a timeout. Under eventlet a blocking `subprocess.run` blocks the worker for its duration, so use `eventlet.green.subprocess` through the project's existing helper if one exists, else
  run it on `utils.real_threading.submit_to_hub`-safe path [A: confirm in phase 5 against `utils/real_threading.py`; see section 6.3].
- Refresh: poll 60 s (as today [F]). After any write the page refetches that bug and the metrics. Detector events are cron driven, so there is no SocketIO push (same reasoning as 4c.6).
- Wording: statuses shown as "Open", "In progress", "Fixed", "Verified", "Won't fix". "Past due" for an SLA breach. "Fixed, not verified" for the queue. No fingerprint hash and no file path in the main row; the drawer shows them under "Technical detail".

---

## 6. Cross-cutting

### 6.1 Security [R]

- No new secret. The Telegram bot token is read as today by `send_to_admin_channel` (`BREAKINGTRADE_BOT_TOKEN`) [V]. No token or chat id is written to the ledger, a log line or a page.
- The ledger and tracker files are local files with owner-only write. The `.bak` files from migration use mode 0600.
- New endpoints validate input with fixed patterns (day, id, SHA, test path). The test path must resolve inside the repo after `os.path.realpath`; a path outside is refused. This stops traversal.
- The page never shows a stack trace, an exception class or a path in an error. Details go to `log/errors.jsonl` through `logger.exception()` (CLAUDE.md).
- The `run-action` command list stays fixed (no user-supplied command text) [V `actions.command`].
- Telegram text is plain text. The existing wrapper sends it in a Markdown code block [V `send_to_admin_channel`]. Text from the tracker (titles) is clipped to 120 characters and stripped of backticks before it enters a message.
- The detector reads logs that can hold user data (symbols, order ids). It stores only a clipped first line and a count in the tracker.

### 6.2 FD hygiene [R]

Triggers from the `fd-audit` skill that these changes hit [V, skill scope list]: SQLAlchemy engines and sessions; subprocesses; files; threads and executors.
- The ledger engine comes only from `create_db_engine()`. Reads and writes use `with engine.connect()` / `with engine.begin()`. No `scoped_session`, so no teardown entry is needed. [A: confirm no module-level session is created.]
- One module-level engine per process, created lazily, not per call.
- Subprocesses (`git cat-file`, `crontab -l`, `systemctl`, `pytest`) use `subprocess.run(..., timeout=N, stdout=PIPE or a log file, stdin=DEVNULL)`; the call waits and reaps. Output goes to a log file where long.
- Files: open with `with`. The detector keeps a cursor file, not an open handle.
- No new thread, executor or long-lived socket in the Flask process. The new jobs are short cron processes that exit.
- Run the `fd-audit` skill after phases 1, 3, 4, 5, 6 and 7.

### 6.3 eventlet and gthread safety [R]

- The cron jobs are separate processes with no eventlet patching [A: they are started by cron, not by gunicorn; `uv run python -m signal_engine.ops` imports no eventlet]. Their locks are ordinary.
- Code inside the Flask process (the new blueprints and the store calls from them) must hold to CLAUDE.md "Nothing may block or be blocked across the eventlet boundary".
  - No `threading.Lock` shared with a real thread. The store lock is a file lock polled with `time.sleep`, which yields under eventlet [V].
  - If a request needs a lock shared with a real thread, use `utils.real_threading` (`Lock`, `Event`, `wait_for`, `join`) [V exports].
  - A critical section holds only in-memory bookkeeping. File and git work happens after release.
  - No `asyncio` in request code.
  - A blocking subprocess in a request blocks the single eventlet worker for its duration. Keep it under 2 s: use a 5 s timeout, and prefer reading `git` objects through `git cat-file --batch-check` once per request.
- Under gthread every primitive is real, so a check-then-act is not atomic. The store already does read-modify-write under one hold [V]. The new `check_transition` runs inside that hold.
- Tests: add a barrier-synchronised test that two concurrent `transition` calls on one bug apply once and the second gets 409. Put it in `test/` with the gthread suite pattern (`test_gthread_ops_findings_workers.py` is the existing example [V file exists]).
- The WebSocket proxy, ZMQ bus and the broker session are not touched.

### 6.4 Telegram message formats [R]

Plain text, one message, no emoji, no markup other than the existing code-block wrap. Maximum 300 characters in the sentence part (the existing clip [V `verdict.py`]). Pattern: `<Subject> <day>: <STATE>. <one plain sentence>. <next action>. Details: <path>`.

| Message | Example |
| --- | --- |
| RED | `Open-day 2026-11-17: RED. Failed: broker session (funds API). Details: /logs/workflow` (existing form [V]) |
| Recovered | `Open-day 2026-11-17: recovered at 09:20. The broker session check passed on the recheck.` |
| AMBER repeat | `Open-day 2026-11-17: AMBER, repeat 2 days. Check: risk counters. Details: /logs/workflow` |
| Dead-man | `Liveness 2026-11-17: did not run. The scheduler may have stopped. Details: /logs/workflow` |
| Review state | `Close-day 2026-11-17: review not completed (usage limit). Run /close-day when you can.` |
| Cron audit | `Scheduled job missing: the 09:40 morning dead-man is not in the crontab. Details: /logs/workflow` |
| Bug digest | see 5b |

### 6.5 Observability [R]

- The ledger is the observability store. Each cron wrapper prints one line `ledger run <id> <phase> <day> <verdict>` to its log file.
- `ops ledger last --json` returns the last run per phase. The Windows watcher (optional) and the page use it.
- Metrics from SQL: review failure rate over 30 days, mean close-day duration, count of late runs, alert delivery rate, count of `missed` runs. Shown in the page header, not in a new service.
- Errors in the new code go through `logger.exception()` [V convention]. They land in `log/errors.jsonl`. The detector must ignore its own logger name to avoid a loop.
- Test hooks: `OPS_LEDGER_PATH` env var points a test at a temporary file.

---

## 7. Phased rollout

Rules for every phase [V from CLAUDE.md]: state old and new behaviour; stage explicit paths only; one commit per verified unit; no `--no-verify`; do not modify tests to fit code;
do not touch trading behaviour. A documentation-only change runs no application suite. Risk-based test choice for code phases:
- Targeted tests for changed modules: `PYTHONPATH=. uv run pytest <files> -q -p no:cacheprovider`.
- Any change under `signal_engine/` runs `signal_engine/scripts/run_full_tests.sh` (never `pytest signal_engine/tests` directly), one run per machine, `--wait` to queue.
- gthread suite when a change touches locks, shared state or a module covered by `test/test_gthread_*.py` (`grep -l "<module>" test/test_gthread_*.py`).
- Frontend: vitest for changed modules, Biome, `tsc`, `npm run build`, plus a browser check.
- None of these phases is "high risk" in CLAUDE.md's sense (no order path, no risk rule, no concurrency in trading code), so an Opus review is optional. Phase 5 and 7 add a lock-sharing write path in the web process; recommend an independent review there.
- Each phase ends with an approval gate. The maintainer approves in writing before the next phase starts. A required suite that is skipped needs his approval and a written residual risk.

| Phase | Name | Risk |
| --- | --- | --- |
| 0 | Decisions and baseline | none (no code) |
| 1 | Run ledger, read-only | low, additive |
| 2 | Correct the signals (review state, retry, delivery record, error source) | low to medium, changes message text |
| 3 | Gating, dead-man, cron audit, resume | medium, edits crontab and shell |
| 4 | Workflow UI v2 | low, UI plus read APIs |
| 5 | Tracker schema v2, state machine, migration | medium, changes the tracker write path |
| 6 | Tracker automation (detector, reopen, ageing, digest) | medium |
| 7 | Tracker UI v2 with actions | medium, adds write APIs |
| 8 | Skills, retention and cleanup | low to medium (deletes files after approval) |

### Phase 0: Decisions and baseline

- Scope: you answer the questions in section 9. Capture a baseline: copy `crontab -l` to `signal_engine/logs/crontab-backup-<date>.txt` (pattern exists [V]); copy `bugs.json` to the scratch folder; record `ls signal_engine/reports | wc -l`.
- Files: none in the repo.
- Acceptance: written answers to Q1 to Q9; baseline copies exist.
- Tests: none.
- Rollback: nothing to roll back.
- Approval gate: you approve the design and the phase order.

### Phase 1: Run ledger, read-only and additive

- Scope: `ops/ledger.py` with `ingest`, `runs`, `grid`; CLI `ops ledger ingest|show|last`. No cron change. No change to any script or to any message.
- Files to add: `signal_engine/ops/ledger.py`, `signal_engine/ops/schedule.py` (table only, no consumers yet), `signal_engine/tests/test_ops_ledger.py`.
  Files to change: `signal_engine/ops/__main__.py` (add the `ledger` command), `.gitignore` if the ledger file is not already covered by an ignored data folder [A: confirm `signal_engine/data/` is ignored].
- Acceptance: `ops ledger ingest --all` builds rows for every existing status file (8 close-day, 8 open-day or liveness pairs and others, 23 files at last count [V]); a second run changes nothing; a deleted ledger rebuilds to the same rows;
  the 2026-11-13 review row has outcome `output_ok_exit_nonzero`; the 2026-11-05 and 2026-11-11 reviews have `usage_limit`; the run table agrees with `ls signal_engine/reports/*-status.tsv`.
- Tests: new test file, plus `signal_engine/tests/test_ops_phases.py` and `test_workflow_end_to_end.py` unchanged and green; full signal_engine suite via the wrapper (the change is under `signal_engine/`).
- FD audit: yes (new engine).
- Rollback: delete `ops/ledger.py`, the test and the CLI branch. Delete `signal_engine/data/ops_ledger.db`. Nothing else depended on it.
- Approval gate: you read the diff and the ingest output for the 2026-11-13 day.

### Phase 2: Correct the signals

- Scope: (a) review outcome classes and the "Steps failed" fix in `verdict.py`; (b) `deliver()` with retry and `ops_alerts`; (c) one error-count source; (d) mechanical close-day verdict. Message text changes only. No schedule change.
- Files to change: `signal_engine/ops/verdict.py`, `signal_engine/ops/readiness.py` (error check source), `signal_engine/ops/logscan.py` (JSON output), `signal_engine/ops/__main__.py`. Files to add: `signal_engine/ops/telegram.py`, `signal_engine/ops/review_state.py`, tests.
- Acceptance: the 2026-11-13 message no longer lists `review` under "Steps failed"; a fixture with a usage-limit report yields class `usage_limit`; three failed sends produce one row with `attempts=3, delivered=0`; the same `(day, kind, key)` is never sent twice; open-day and logscan counts match on a fixture.
- Tests: targeted tests for each changed module; `test_ops_phases.py`, `test_ops_automation.py`, `test_workflow_end_to_end.py`; full suite via wrapper; the deliver test mocks only the HTTP call, not the retry logic.
- FD audit: yes (HTTP client, files).
- Rollback: revert the commit. The ledger from phase 1 stays valid.
- Approval gate: you approve the new Telegram wording (section 6.4) and the mechanical verdict rule (4a.8).

### Phase 3: Gating, dead-man, cron audit, resume

- Scope: gate step and bounded wait in `run_phase.sh`; the recheck; ledger-based dead-man; `cron-audit`; `resume`; AMBER escalation; a single `is-trading-day` command; new crontab lines (08:40, 09:03, 09:20 recheck, `@reboot`).
- Files to change: `signal_engine/ops/run_phase.sh`, `ops/run_upkeep.sh`, `ops/automation.py`, `ops/jobs.py`, `analysis/review_catchup.sh`. Files to add: `signal_engine/ops/escalation.py`, tests. The crontab edit is a production-state change: you run it, or approve the exact lines first.
- Acceptance: with the app stopped at 09:12 the gate waits to 09:18 then the check reports RED with the real cause; with the app up the gate passes in under 5 s; a status file with a failed step now triggers the dead-man text; a commented-out dead-man line is reported by the audit; `resume` after a simulated 09:50 start marks liveness `missed` and runs open-day as `Late`.
- Tests: targeted ops tests plus new ones using a fake clock and a fake crontab file; full suite via wrapper; a dry run of the shell on a past day with `--dry-run` for Telegram (the existing flag [V]); `bash -n` on every changed shell file.
- FD audit: yes (subprocesses).
- Rollback: restore the saved crontab; revert the shell and Python commits. The old dead-man code stays in a fallback path until the maintainer removes it.
- Approval gate: you approve the exact crontab lines and the recheck delay (Q5).

### Phase 4: Workflow UI v2

- Scope: `blueprints/ops_ledger.py` read APIs (4c.5); `DailyWorkflow.tsx` gets the timeline, history grid, drill-down, alert log and schedule strip as new components; the old panels stay.
- Files to add: `blueprints/ops_ledger.py`, `test/test_ops_ledger_blueprint.py`, frontend components under `frontend/src/pages/monitoring/workflow/`. Files to change: `app.py` (register the blueprint, one line), `frontend/src/pages/monitoring/DailyWorkflow.tsx`. No new route, so the three registrations are not needed. [V CLAUDE.md]
- Acceptance: the page shows the 2026-11-13 day with the AMBER close-day chip and the review step labelled as complete; with the ledger file removed the page shows the fallback text and the old data; keyboard navigation works on the grid; no raw exit code in the main view.
- Tests: blueprint tests (auth, rate limit, bad day, error text); vitest for the grid and chip logic; Biome; `tsc`; `npm run build`; browser check. gthread suite if `app.py` registration touches a covered module (`grep -l "ops_workflow" test/test_gthread_*.py`). Do not stage `frontend/dist/` (CLAUDE.md).
- FD audit: yes.
- Rollback: revert the commit; the old page code path still exists.
- Approval gate: you review screenshots against section 4c.

### Phase 5: Tracker schema v2, state machine, migration

- Scope: `TRANSITIONS` and `check_transition` in `store.py`; v2 fields; `fix_commit` validation; history `changes`; `migrate_v2.py`; the fingerprint field (empty) and matching in `report()`; `owner` CLI option.
- Files to change: `signal_engine/bugs/store.py`, `bugs/__main__.py`, `bugs/autofix.py` (only if it sets a status through a refused path). Files to add: `bugs/migrate_v2.py`, `bugs/backfill_report.py`, tests extending `signal_engine/tests/test_bug_tracker.py`, `test_bug_store_locking.py`, `test_bug_autofix_policy.py`.
- Acceptance: migration `--status` reports 23 entries to migrate; `--apply` twice leaves the file identical after the first run; every refused transition in Appendix B raises a plain sentence; a `fixed` transition with a made-up SHA is refused; the 23 old entries load and render on the unchanged page.
- Tests: the three tracker test files plus `test_ops_autotrack.py`; `test/test_bug_tracker_blueprint.py` and `test/test_ops_findings*.py` (they write through the store); gthread suite for the barrier test; full suite via wrapper; migration tested on a copy of the real file forced to v1 (CLAUDE.md migration rule).
- FD audit: yes (git subprocess).
- Rollback: restore the `.bak` file under the lock; revert the commit (v2 code reads v1).
- Approval gate: you review the migration `--status` output on the real file and the transition table.

### Phase 6: Tracker automation

- Scope: detector, ageing, reopen-check, digest; crontab lines for them; severity rules; the detector ignore file.
- Files to add: `signal_engine/bugs/detector.py`, `bugs/ageing.py`, `bugs/digest.py`, `bugs/detector_ignore.txt`, wrapper `signal_engine/bugs/run_bugs.sh`, tests. Files to change: `bugs/__main__.py`, `ops/autotrack.py` (severity rule only).
- Acceptance: a fixture `errors.jsonl` with the known benign patterns produces no bug; a fixture with a 3-times-repeated new signature produces one bug with a fingerprint; a rerun produces none (cursor); a recurrence on a day after a `fixed` date reopens; a recurrence on or before it does not [V rule]; ageing sets `sla_due` in trading days over a holiday.
- Tests: new unit tests; `test_ops_autotrack.py`; full suite via wrapper. Dry-run the detector with `--dry-run` for a week and compare against the review's findings before enabling writes (shadow run).
- FD audit: yes.
- Rollback: remove the crontab lines; revert the commit. Entries the detector wrote stay and are labelled by `actor=detector`.
- Approval gate: you read one week of shadow output, and approve thresholds (Q4).

### Phase 7: Tracker UI v2 with actions

- Scope: list columns (owner, age, due), KPIs, ageing widget, verification queue, detail drawer with history, actions (5c.2), write endpoints (5c.3).
- Files to change: `blueprints/bug_tracker.py`, `frontend/src/pages/monitoring/BugTracker.tsx`, `frontend/src/lib/bugFilters.ts`. Files to add: components, `test/test_bug_tracker_blueprint.py` cases, vitest cases.
- Acceptance: each action works against a copy of `bugs.json`; a stale `expected_updated_at` gives the 409 message; CSRF missing gives a refusal; two concurrent writes apply once; `Verify` stays disabled without text.
- Tests: blueprint tests; vitest; Biome; `tsc`; `npm run build`; browser check of each action; gthread suite (new write path in the web process); full suite via wrapper; independent review recommended.
- FD audit: yes.
- Rollback: revert the commit; the page returns to read-only and the CLI keeps working.
- Approval gate: you walk through the actions in the browser.

### Phase 8: Skills, retention and cleanup

- Scope: thin skill wrappers (4a.11); generated schedule tables; `ops prune` (dry run first); logrotate config; removal of the old dead-man fallback after two clean weeks.
- Files to change: `.claude/skills/{open-day,close-day,eod,execution-health,data-check}/SKILL.md`, `CLAUDE.md` skill list text only if a name changes (it will not). Files to add: `ops/prune.py`, tests.
- Acceptance: `ops prune --dry-run` lists only whitelisted old files and skips files cited by open bugs; no skill states a time that disagrees with `schedule.py`.
- Tests: targeted tests; `bash -n`; a link check on changed skills. Skill text changes run no application suite. Prune code runs the full suite via the wrapper.
- Rollback: revert; deleted report files cannot be restored, so the first real prune needs your explicit approval and a backup copy of `reports/` older than 90 days.
- Approval gate: you approve the first real prune.

---

## 8. Risks and what must not change

Must not change (all phases):
- Entries, exits, stop-loss, take-profit, sizing, fills, costs, P&L, order types, timing, filters and risk controls. No file under `services/risk/` or the engine's order path is in scope.
- The 14:45 time exit, the 14:55 failsafe square-off and the Windows tasks' times [V in `jobs.py`].
- The close-day order of steps and the 15:58 deadline. New jobs run at times that do not overlap the 15:36 to 15:58 window with heavy work, except the existing `track` step.
- The review stays report-only (read-only prompt and `--disallowedTools Edit,Write,NotebookEdit` [V in `eod_claude_review.sh`]).
- Single-worker rule (`-w 1`), eventlet default, and the "SQLite uses NullPool" rule [V CLAUDE.md].
- `signal_engine/reports/` stays gitignored. Skills and docs keep the platform words (Sandbox mode, analyzer mode).
- Auto-fix never merges. The tracker never gets an automatic `verified` or `wontfix`.

Risks:

| Risk | Likelihood | Effect | Mitigation |
| --- | --- | --- | --- |
| The gate wait hides a true late start | Low | A late start reported 6 min later | The wait is bounded; the report records `waited_s`; the RED text states the cause. |
| A recheck delays a real RED by 9 minutes | Medium | Slower page to the maintainer | One recheck only; [Q5] lets him remove it. |
| New Telegram lines add noise | Medium | Messages ignored | Rules A to C are narrow; one send per key; digest only with items. |
| Detector writes duplicate or false bugs | Medium | Tracker noise | Shadow run for a week; fingerprint match first; ignore list; thresholds in one place. |
| Detector or ledger bug breaks a cron phase | Low | A phase fails | Ingest and detector run after the phase and never change its exit code; dead-man keeps the file fallback. |
| Migration corrupts `bugs.json` | Low | Lost tracker history | Backup first, atomic replace, idempotent, tested on a copy, restore path. |
| State machine blocks a legitimate fix path | Medium | Friction | Waiver fields exist; table is data, reviewed in phase 5. |
| Web write path blocks the eventlet worker | Low | Page stalls | Short lock waits (10 s cap exists [V]); subprocess timeout 5 s; barrier test; gthread suite. |
| `git cat-file` check fails on a shallow or missing repo | Low | Refused transition | Plain message and a waiver path. |
| Prune deletes a needed report | Low | Lost evidence | Dry run default; whitelist; skip files cited by open bugs; approval for first real run. |
| Windows watcher breaks a Windows task | Low | A Windows alert | Optional; separate approval; read-only command. |
| Review quota burned by retries | Medium | AMBER with no review | Reset-aware catch-up with a three-try cap. |

---

## 9. Open questions for the maintainer

Only the questions that change the design.

| # | Question | Options | Default if you do not answer |
| --- | --- | --- | --- |
| Q1 | Where does the tracker migration script live and does it register in `upgrade/migrate_all.py`? | (a) fork-local under `signal_engine/bugs/`; (b) also in `upgrade/` | (a) |
| Q2 | Add an independent Windows task that checks the ledger at 09:45 and 16:25, to detect a dead cron or WSL? | yes, no | no (cron-only audit; P3 stays open) |
| Q3 | SLA numbers and the grace for old bugs: accept 3/10/30 trading days (HIGH/MEDIUM/LOW) and 5/10/20 sessions for fixed-but-unverified? Should old overdue bugs get a one-time grace (due = migration day + SLA)? Should LOW non-EXECUTION bugs ever auto-verify? | numbers as written or your own; grace yes or no; auto-verify yes or no | numbers as written; grace yes; auto-verify no |
| Q4 | AMBER escalation and detector thresholds: critical check list (5 names), repeat length 2 days, detector 3 hits per day for a new signature. Confirm or change. | as written or edit | as written |
| Q5 | Is a 9-minute delay on a RED (one recheck at 09:20) acceptable, or should RED send at once and the recheck only send "recovered"? | delay RED; send at once | send at once, then "recovered" |
| Q6 | Poll only, or also a push channel for the pages? | poll 60 s; SocketIO | poll |
| Q7 | Review re-run from the page: allow it (uses Claude quota) with a confirm dialog, or CLI only? | allow; CLI only | allow with confirm |
| Q8 | Retention: 90 days for reports and logs, and permission to delete older files on Fridays? | days; yes or no | 90 days; no deletion until phase 8 approval |
| Q9 | Special Saturday sessions: model them in `is_trading_day`, or leave weekends as non-trading? | model; leave | leave |

---

## 10. Appendix

### Appendix A: Bug schema v2, field by field

| Field | Type | v1 | v2 change | Writer | Rule |
| --- | --- | --- | --- | --- | --- |
| `id` | string `BUG-NNN` | yes | none | store | `_next_id`, under lock [V] |
| `title` | string | yes | none | creator, owner | non-empty; edit logged in `changes` |
| `plain` | string | yes | none | creator, owner | one or two sentences for a trader |
| `kind` | enum BUG, EXECUTION, DATA, TUNING-IDEA | yes | none | creator | enum [V] |
| `severity` | enum HIGH, MEDIUM, LOW | yes | rules 5a.6 for auto bugs | creator, owner | auto never lowers |
| `status` | enum | yes | transition table | store only | `check_transition` |
| `area` | string | yes | validated against a list (`signal_engine, openalgo-core, sandbox, broker, data, strategy, ops`) with a warning, not an error | creator | list in `store.py` [A: `strategy` is used today [V], the skill list lacks it] |
| `strategies` | list | yes | none | creator | sorted set |
| `first_seen` | date | yes | not directly editable | derived | `min(occurrences)` [V] |
| `last_seen` | date | yes | not directly editable | derived | `max(occurrences)` [V] |
| `occurrences` | list of dates | yes | none | `seen` | sorted, unique [V] |
| `impact` | string | yes | none | creator | non-empty |
| `evidence` | list of strings | yes | none | creator, `seen` | clipped lines, no tracebacks |
| `root_cause` | string | yes | edit logged | owner | |
| `fix` | string | yes | required for `fixed` | owner | [V today] |
| `fix_commit` | string | yes | SHA list, validated | owner | 5a.3 |
| `fix_commit_waiver` | string | no | new | owner | reason when no SHA |
| `test_ref` | list | no | new | owner | file must exist |
| `test_waiver` | string | no | new | owner | reason when no test |
| `verification` | string | yes | required for `verified` | owner | [V today] |
| `verification_run` | object | no | new | owner, job (evidence only) | `{kind, ref, at, sessions_clean, result}` |
| `verified_by` | string | no | new | owner | `owner:<name>` or `session:<id>` |
| `owner` | string | no | new | owner, autofix | empty allowed |
| `fingerprint` | string (16 hex) | no | new | detector, autotrack, migration | 5a.4 |
| `sources` | list | yes | none | writers | dedup by value [V] |
| `sla_due` | date | no | new | ageing job, store | 5a.7 |
| `reopen_count` | int | no | new | store | increment on reopen |
| `history` | list | yes | v2 entry has `actor`, `from_status`, `changes` | store | append-only |
| `created_at`, `updated_at` | ISO time | yes | none | store | `updated_at` is the concurrency token |
| `schema_version` | int | no | new | migration, store | 2 |

### Appendix B: State machine (full)

Columns: from, to, required fields, actors, automatic. A cell with "-" means none. Any transition not listed is refused.

| # | From | To | Required fields | Actors | Auto |
| --- | --- | --- | --- | --- | --- |
| T1 | - | `open` | title, impact, kind, severity, area, seen date | any writer | yes |
| T2 | `open` | `in_progress` | `owner` | owner, autofix | autofix |
| T3 | `in_progress` | `open` | note | owner | no |
| T4 | `open` | `fixed` | `fix`; `fix_commit` or `fix_commit_waiver`; `test_ref` or `test_waiver` | owner | no |
| T5 | `in_progress` | `fixed` | same as T4 | owner | no |
| T6 | `fixed` | `verified` | `verification`, `verification_run`, `verified_by` | owner | no |
| T7 | `fixed` | `open` | note (reason or recurrence day) | owner, reopen-check, detector | yes |
| T8 | `verified` | `open` | note (reason or recurrence day) | owner, reopen-check, detector | yes |
| T9 | `open` | `wontfix` | note (reason) | owner | no |
| T10 | `in_progress` | `wontfix` | note (reason) | owner | no |
| T11 | `wontfix` | `open` | note | owner | no |

Automatic transitions: T1, T7, T8 and autofix's T2 only. Reopen (T7, T8) keeps the existing rule that a day on or before the fix date does not reopen [V].
Existing enum values and the `CLOSED_STATUSES = (verified, wontfix)` constant stay [V].

### Appendix C: API summary

| # | Method and path | Purpose | Auth | CSRF | Limit | New |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `GET /api/ops/workflow` | day data, files | session | n/a | `OPS_WORKFLOW_READ_LIMIT` | existing [V] |
| 2 | `GET /api/ops/report` | one report text | session | n/a | same | existing [V] |
| 3 | `GET /api/ops/actions` | run state | session | n/a | `OPS_ACTION_READ_LIMIT` | existing [V] |
| 4 | `POST /api/ops/run-action` | run again | session | yes | `OPS_ACTION_WRITE_LIMIT` | existing [V], two new actions |
| 5 | `GET /api/ops/finding-links` | finding to bug links | session | n/a | `OPS_FINDING_READ_LIMIT` | existing [V] |
| 6 | `POST /api/ops/report-finding` | report as bug | session | yes | `OPS_FINDING_WRITE_LIMIT` | existing [V] |
| 7 | `GET /api/ops/ledger/day` | runs and alerts of a day | session | n/a | `OPS_LEDGER_READ_LIMIT` | new |
| 8 | `GET /api/ops/ledger/grid` | 30-day grid | session | n/a | same | new |
| 9 | `GET /api/ops/ledger/run/<id>` | one run | session | n/a | same | new |
| 10 | `GET /api/ops/ledger/alerts` | alert log | session | n/a | same | new |
| 11 | `GET /api/ops/schedule` | expected jobs and audit | session | n/a | same | new |
| 12 | `GET /api/bugs` | all bugs | session | n/a | `BUG_TRACKER_READ_LIMIT` | existing [V] |
| 13 | `GET /api/bugs/metrics` | KPIs | session | n/a | same | new |
| 14 | `GET /api/bugs/<id>` | one bug | session | n/a | same | new |
| 15 | `GET /api/bugs/queue/verification` | fixed, not verified | session | n/a | same | new |
| 16 | `POST /api/bugs/<id>/transition` | status change | session | yes | `BUG_TRACKER_WRITE_LIMIT` | new |
| 17 | `POST /api/bugs/<id>/assign` | owner | session | yes | same | new |
| 18 | `POST /api/bugs/<id>/link` | commit or test | session | yes | same | new |
| 19 | `POST /api/bugs/<id>/note` | history note | session | yes | same | new |

### Appendix D: Cron table (target)

Time is IST, day-of-week 1-5. Lines marked "existing" are in `crontab -l` today [V]. New lines are proposals. Command prefix for every line:
`/home/anand/github/openalgo/signal_engine/` and redirect `>> .../signal_engine/logs/<log> 2>&1`.

| Cron | Command (after the prefix) | Log | State |
| --- | --- | --- | --- |
| `40 8 * * 1-5` | `ops/run_upkeep.sh cron-audit` | `ops_cron.log` | new |
| `56 8 * * 1-5` | `ops/run_upkeep.sh retry-failed` | `ops_cron.log` | existing, gate added |
| `3 9 * * 1-5` | `ops/run_upkeep.sh retry-failed` | `ops_cron.log` | new |
| `12 9 * * 1-5` | `ops/run_phase.sh open-day` | `ops_cron.log` | existing, gate added |
| `20 9 * * 1-5` | `ops/run_phase.sh open-day --recheck` | `ops_cron.log` | new |
| `27 9 * * 1-5` | `ops/run_phase.sh liveness` | `ops_cron.log` | existing |
| `40 9 * * 1-5` | `ops/run_upkeep.sh deadman morning` | `ops_cron.log` | existing, logic changed |
| `5 10-15 * * 1-5` | `bugs/run_bugs.sh detect` | `bugs_cron.log` | new |
| `36 15 * * 1-5` | `analysis/close_day.sh` | `close_day_cron.log` | existing |
| `10 16 * * 1-5` | `bugs/run_bugs.sh ageing` | `bugs_cron.log` | new |
| `20 16 * * 1-5` | `ops/run_upkeep.sh deadman close` | `ops_cron.log` | existing, logic changed |
| `30 16 * * 1-5` | `analysis/autofix.sh` | `autofix_cron.log` | existing |
| `40 16 * * 1-5` | `bugs/run_bugs.sh digest` | `bugs_cron.log` | new |
| `45 16 * * 1-5` | `analysis/review_catchup.sh` | `review_catchup_cron.log` | new slot |
| `0 17 * * 5` | `ops/run_upkeep.sh prune` | `ops_cron.log` | new, after approval |
| `35 18 * * 1-5` | `analysis/review_catchup.sh` | `review_catchup_cron.log` | existing |
| `5 21 * * 1-5` | `analysis/review_catchup.sh` | `review_catchup_cron.log` | existing |
| `@reboot` | `sleep 90 && ops/run_upkeep.sh resume` | `ops_cron.log` | new |

Notes: `5 10-15` fires at 10:05, 11:05, 12:05, 13:05, 14:05, 15:05. The `bugs/run_bugs.sh` wrapper follows the pattern of `run_upkeep.sh` (PATH fallback for `uv`, `timeout --kill-after`, `set -uo pipefail`) [V pattern].
The `ageing` job also runs `reopen-check`. A holiday check runs inside each job, so the cron day field is a first filter only.

### Appendix E: Evidence index (re-checked in this session)

| Claim | Where |
| --- | --- |
| Verdict rank and phase JSON shape | `signal_engine/ops/model.py` (`_RANK`, `verdict`, `write_phase`) |
| Close-day verdict and "Steps failed" text | `signal_engine/ops/verdict.py` lines 19, 35, 47 |
| One-try Telegram send, 15 s timeout | `signal_engine/analysis/eod_review.py` lines 483-512 |
| `ops notify` and dead-man exit codes | `signal_engine/ops/__main__.py` (notify and deadman branches) |
| Trading-day rule | `signal_engine/ops/automation.py` lines 27-44 |
| Dead-man checks only file existence | `signal_engine/ops/automation.py` (`EXPECTED`, `deadman`) |
| Cron audit covers 3 lines | `signal_engine/ops/jobs.py` lines 29-33 |
| Review script exit and `mv` | `signal_engine/analysis/eod_claude_review.sh` (`status=$?`, `exit "$status"`) |
| Catch-up reads only the verdict block | `signal_engine/analysis/review_catchup.sh` |
| Store functions and lock | `signal_engine/bugs/store.py` lines 111, 183-260, 308-352, 362, 434-545 |
| Bug counts and missing commits | `signal_engine/bugs/bugs.json` read with a script |
| Error log formats | `signal_engine/ops/logs.py`; `log/errors.jsonl` head and tail |
| 2026-11-13 and earlier review outcomes | `reports/close-day-*-status.tsv`, `reports/eod-*-claude-review.md`, `logs/eod_claude_cron.log` |
| Cron service, WSL settings | `service cron status`, `/etc/wsl.conf`, `/mnt/c/Users/Anand/.wslconfig` |
| Existing routes, limits and auth | `blueprints/ops_workflow.py`, `ops_actions.py`, `ops_findings.py`, `bug_tracker.py` |
| CSRF | `app.py` lines 188-192 |
| Doc location rule | `signal_engine/README.md`: "Design notes, reviews, one-off analyses: `docs/`" |
