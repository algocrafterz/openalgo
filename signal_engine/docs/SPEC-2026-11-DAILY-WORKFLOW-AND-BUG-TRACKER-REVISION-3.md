Status: APPROVED implementation specification (Revision 3). It supersedes the earlier design document for implementation.

# Implementation Specification — Daily Workflow & Bug Tracker Improvement
**Revision 3 — Simplified, reliability-focused implementation**

## 1. Objective

Improve the existing Daily Workflow and Bug Tracker so that we can reliably answer:

1. Did the scheduled workflow run when expected?
2. Did its checks actually pass, or did it merely produce output?
3. Were failures and recurring problems detected and reported?
4. Does every important bug have an owner and a clear next action?
5. Was a claimed fix tested against the original problem?
6. Is execution quality improving over time?

The intended lifecycle is:

**Execute → Detect → Track → Fix → Test → Verify → Improve**

This is an incremental improvement to the existing system, not a new monitoring platform.

## 2. Non-negotiable design principles

- Reuse the existing scripts, cron, Windows Task Scheduler, report files, JSON bug tracker, Telegram notifications and React pages.
- Keep the architecture small, modular and easy to maintain.
- Prefer extending existing modules over creating new subsystems.
- Do not introduce a new database, service, framework, agent or monitoring tool unless the existing design demonstrably cannot meet a requirement.
- Automate repetitive detection and reporting. Keep important engineering decisions under human control.
- Make each change independently testable and reversible.
- Do not change trading execution behaviour.

**Strict isolation:** No changes to order placement, entries, exits, stop-loss, position sizing, risk rules, broker execution, strategy logic or live trading services. Do not restart trading services during implementation.

## 3. Phase 0 — Inspect before changing anything

Start with a read-only inspection of the current repository and runtime configuration.

Review at least:

- `signal_engine/ops/`
- `analysis/close_day.sh`
- Existing cron entries and relevant Windows scheduled tasks
- `signal_engine/reports/`
- `signal_engine/bugs/store.py`
- `signal_engine/bugs/bugs.json`
- `signal_engine/ops/autotrack.py`
- `blueprints/ops_workflow.py`
- `blueprints/ops_findings.py`
- `blueprints/bug_tracker.py`
- `frontend/src/pages/monitoring/DailyWorkflow.tsx`
- `frontend/src/pages/monitoring/BugTracker.tsx`
- Existing tests for these modules

Read the relevant project instructions, including `CLAUDE.md`.

Produce a short implementation assessment:

1. What already works and should remain untouched.
2. Which proposed improvements are already implemented.
3. The smallest code changes needed for each improvement.
4. Any conflicts with the current runtime or data model.
5. The safest implementation order.

Do not assume the original design document still describes the current code accurately. Verify before editing.

Do not begin implementation if the inspection reveals a material conflict with trading-service safety or an unresolved data-integrity risk. Report it first.

## 4. Phase 1 — Make workflow execution trustworthy

Improve the existing workflow lifecycle and its interpretation.

### 4.1 Correct workflow status

Distinguish these concepts:

- **Execution status:** Did the script start and finish?
- **Check status:** Did its individual checks pass?
- **Business verdict:** GREEN, AMBER or RED, based on the actual check results.
- **Evidence status:** Is there enough output to establish the result?

A non-zero process exit must not automatically mean the business checks failed.

For example, the 2026-11-13 close-day review produced a complete report and AMBER verdict despite exiting with code 1. The workflow must not label this as a failed review merely because of the exit code.

Conversely, a zero exit code must not make an incomplete or missing report look successful.

Use the existing report and TSV formats wherever practical. Make the smallest necessary extension.

### 4.2 Record incomplete and interrupted runs

The current completion-oriented status files may not reveal a process that starts and then crashes before writing its final result.

Inspect whether the existing mechanism can reliably represent:

- Not started
- Running
- Completed
- Failed
- Interrupted or timed out
- Missed entirely

Use the least complex solution.

If the existing status mechanism cannot represent an active run, add a small per-run manifest or equivalent lightweight mechanism. Do not introduce a separate operational database.

Ensure that an unfinished run cannot be mistaken for a successful run.

### 4.3 Fix readiness sequencing

The 09:12 open-day readiness check must not report a premature RED simply because the 08:50 startup is still progressing.

Implement a bounded readiness wait:

- Wait only for the specific startup dependencies that should be ready.
- Use a short, explicit maximum wait.
- Recheck the relevant conditions.
- Report a genuine failure if the deadline expires.
- Record that the check waited and whether the dependency recovered.

Do not add indefinite polling or broad retry loops.

Confirm the actual schedule and acceptable wait window before changing cron.

### 4.4 Make dead-man checks meaningful

The morning and close-day dead-man checks must inspect the actual workflow result, not just whether a status file exists.

At minimum, check:

- Expected phase was recorded.
- Its run reached a terminal state.
- Required report/status data is present and readable.
- The verdict is not RED.
- Required critical steps were completed.

A missing, incomplete or failed workflow must be distinguishable from a healthy one.

### 4.5 Independent scheduler watchdog

Cron cannot reliably report its own total failure.

Assess and, if practical, add one small Windows-side watchdog that checks the expected WSL workflow heartbeat or completion evidence.

Requirements:

- Read-only.
- Detect missing or stale expected workflow activity.
- Send one useful alert.
- Avoid duplicate alerts.
- Never restart WSL, OpenAlgo, the engine or any trading process.
- Do not create a second monitoring framework.

First verify Windows startup, sleep and WSL behaviour. Do not assume the watchdog can solve a machine that is powered off or disconnected.

### 4.6 Correct review and Telegram reporting

Fix misleading status interpretation, particularly:

- A complete review with a non-zero exit.
- An incomplete review with no usable verdict.
- Usage-limit or authentication failures.
- A genuinely failed review.

The message must describe the actual outcome and the next action.

For Telegram:

- Add a small bounded retry for transient send failures.
- Avoid repeated identical alerts for the same unresolved condition.
- Send a recovery message when an important RED condition clears.
- Do not resend the same RED every time a check runs.
- Keep the existing Telegram integration.

Do not implement a transactional outbox or a separate alert database.

### Phase 1 acceptance criteria

- A complete report with a non-zero exit is classified correctly.
- A zero exit with missing or incomplete evidence is not GREEN.
- A crashed or interrupted run is detectable.
- A missing or failed phase is detected by dead-man.
- The readiness check handles delayed startup without a premature RED.
- Telegram messages reflect the actual verdict.
- Existing reports remain readable.
- No trading execution code or behaviour changes.

## 5. Phase 2 — Make bug tracking actionable

Keep `signal_engine/bugs/bugs.json` and the existing store implementation.

Improve the existing tracker rather than replacing it.

### 5.1 Simplify the lifecycle

Use these primary states:

`OPEN → IN PROGRESS → FIXED (AWAITING VERIFICATION) → VERIFIED`

Keep `WON'T FIX` as an explicit terminal alternative.

A confirmed recurrence after a fix must reopen the bug.

Enforce valid transitions in the existing store layer. Do not allow an arbitrary status update to bypass the lifecycle.

### 5.2 Essential bug information

Ensure each active bug can clearly show:

- ID and title
- Severity: HIGH / MEDIUM / LOW
- Status
- Owner
- First seen and last seen
- Description and impact
- Evidence or source
- Root cause, when known
- Fix description
- Fix commit, when applicable
- Test or verification evidence
- History of meaningful changes

Keep existing fields and data compatible where possible.

Calculate age and overdue status from existing dates. Do not store redundant derived values unless required.

Do not force a commit SHA onto bugs that have not been fixed. For older fixed bugs without a known commit, allow an explicit explanation rather than inventing a link.

### 5.3 Verification must mean something

A bug is not verified merely because someone marked it fixed or a generic test suite passed.

Verification should establish that the original failure condition is resolved.

Use defect-specific evidence, such as:

- Relevant regression tests passed.
- The original workflow check passed.
- The affected component or path was exercised.
- No recurrence was observed over an appropriate number of relevant sessions, where applicable.

Keep the final `FIXED → VERIFIED` decision human-controlled.

A clean session is useful only when the relevant check actually ran and produced valid evidence.

Do not impose one universal clean-session threshold on every bug.

### 5.4 Preserve useful history

When status, severity, owner, fix or verification information changes, retain a concise history entry showing what changed and when.

Avoid building a complex audit subsystem. Extend the existing history mechanism.

### Phase 2 acceptance criteria

- Invalid lifecycle transitions are rejected.
- Existing 23 bug records and their history remain intact.
- Existing CLI, automation and web readers remain compatible.
- Fixed bugs appear in a clear awaiting-verification queue.
- Recurrences reopen the correct bug when identity is sufficiently clear.
- Verification requires meaningful evidence.
- Concurrent writes cannot silently overwrite each other.

## 6. Phase 3 — Automate useful detection and follow-up

Automate only work that is repetitive, deterministic and safe.

### 6.1 Workflow-to-bug integration

Extend the existing `autotrack.py` and bug store integration where appropriate.

- Record meaningful workflow FAIL findings.
- Avoid duplicate active bugs.
- Update the existing bug's occurrence information when a known issue recurs.
- Preserve the source and evidence.
- Do not automatically downgrade severity or close a bug.

### 6.2 Recurring error detection

Assess the existing error logs and readers before adding a detector.

If a lightweight detector is justified:

- Identify repeated, meaningful errors.
- Ignore known benign patterns.
- Match against existing active bugs where possible.
- Create a new bug only when the evidence is sufficiently clear.
- Avoid storing sensitive or unnecessary log content.
- Make processing idempotent so reruns do not create duplicate bugs.

Start conservatively. Do not build an elaborate fingerprinting framework, multi-mode detector or complex cursor infrastructure.

Run in dry-run mode first if the detector is new. Review its output before enabling automatic writes.

### 6.3 Reminders and notifications

Provide useful notifications for:

- New HIGH-severity bugs.
- Reopened HIGH-severity bugs.
- Important unresolved workflow failures.
- Bugs that have remained fixed but unverified for too long.
- Overdue HIGH-severity bugs.

Use restrained notification frequency. Avoid daily spam for unchanged issues.

A concise daily or weekly bug summary is sufficient if it adds value. Do not create a separate reporting service.

### 6.4 Human control boundaries

Automation may:

- Detect issues.
- Attach evidence.
- Update occurrence information.
- Identify likely recurrences.
- Calculate age and overdue status.
- Run approved regression tests and report results.
- Remind the owner about unresolved issues.

Automation must not independently:

- Claim a bug is verified.
- Close a HIGH-severity bug.
- Change trading rules or execution behaviour.
- Merge or deploy an automated fix.
- Hide or downgrade a failure.

### Phase 3 acceptance criteria

- Repeated known errors update the existing bug where identity is clear.
- Repeated processing does not create duplicates.
- New findings retain useful evidence.
- Notifications are deduplicated and actionable.
- Dry-run results are reviewed before enabling new automatic bug creation.

## 7. Phase 4 — Simplify the two existing pages

Keep the existing routes:

- `/logs/workflow`
- `/logs/bugs`

Do not create a new dashboard or navigation structure.

### 7.1 Daily Workflow page

Prioritise:

1. Today's overall status.
2. Expected versus completed runs.
3. Missing, late, interrupted or failed phases.
4. Actual business verdict.
5. Important failed checks and their evidence.
6. Recent history and recurring failures.
7. Last notification and recovery, where useful.

Keep technical details available on demand. Do not make the default page a wall of logs, timestamps and implementation metrics.

### 7.2 Bug Tracker page

Prioritise three actionable groups:

- **Needs attention:** Open and overdue bugs.
- **Being fixed:** In-progress bugs.
- **Awaiting verification:** Fixed but not yet verified.

Show severity, owner, age, last seen and next action.

The bug detail view should make evidence, fix information, test results and history easy to inspect.

Add only the actions that materially reduce friction:

- Assign owner.
- Start work.
- Add note.
- Mark fixed with fix evidence.
- Verify with evidence.
- Reopen with reason.
- Mark won't fix with reason.

All writes must go through the existing store and preserve its locking and validation.

Use existing authentication, CSRF protection, rate limiting and API conventions. Do not bypass them.

### Phase 4 acceptance criteria

- The most important information is visible without opening every detail.
- Fixed-but-unverified bugs are difficult to overlook.
- Actions enforce the same lifecycle rules as the CLI.
- Existing filters and useful history remain available.
- No unnecessary new routes or UI framework.

## 8. Implementation sequence and approval gates

Implement in small, independently reviewable changes.

| Stage | Work | Approval point |
|---|---|---|
| 0 | Inspect current implementation and prepare a concise gap assessment | Review findings before edits |
| 1 | Workflow lifecycle, verdict interpretation, readiness and dead-man | Review code and tests |
| 2 | Bug lifecycle, essential fields and verification evidence | Review migration/data compatibility |
| 3 | Useful detection, deduplication and restrained alerts | Review dry-run output before activation |
| 4 | Workflow and bug-tracker UI improvements | Review screenshots and behaviour |

Do not combine all phases into one large change.

At the end of each phase:

1. Summarise files changed and why.
2. Report tests run and results.
3. Identify any assumptions or unresolved issues.
4. Explain operational impact.
5. Provide rollback instructions.
6. Stop and wait for approval before the next phase.

## 9. Testing and operational safety

Follow the repository's existing test and coding conventions.

For relevant changes:

- Add focused unit and integration tests.
- Test missing, malformed, stale and incomplete workflow evidence.
- Test exit-code/verdict disagreement.
- Test interrupted runs and dead-man behaviour.
- Test valid and invalid bug transitions.
- Test duplicate detection and recurrence.
- Test concurrent bug-store writes.
- Test Telegram retry and deduplication without sending real messages.
- Test existing API compatibility.
- Run relevant frontend tests, type checks, lint and build.

Run the full relevant test suite at appropriate milestones.

Do not run destructive commands, alter production schedules, activate new cron jobs, or change Windows scheduled tasks without explicit approval.

Do not restart trading services. Do not test by placing orders.

Preserve existing user data. Back up `bugs.json` before any schema or migration change. Test migrations on a copy first.

## 10. Explicit non-goals

Do not implement:

- A new SQLite operations ledger.
- A transactional notification outbox.
- A new monitoring or workflow orchestration platform.
- A general-purpose event bus.
- A separate bug-management service.
- Complex fingerprinting or machine-learning classification.
- A large metrics or SLA framework.
- Automatic bug verification or closure.
- Automatic deployment or merging of fixes.
- A broad rewrite of either existing UI.
- Changes to trading execution or strategy logic.

These may be reconsidered only if a demonstrated limitation justifies them.

## 11. Definition of success

The system should make it easy to establish:

- Whether the daily workflow executed correctly.
- Whether important checks actually ran.
- Whether failures were detected and communicated.
- Which bugs remain unresolved and who owns them.
- Which fixes are awaiting verification.
- Which fixes have been verified against the original problem.
- Whether recurring defects and workflow failures are decreasing.

The primary measure is not the number of dashboards, checks or automation scripts.

It is **fewer missed failures, fewer forgotten bugs, shorter time to resolution, and stronger evidence that fixes work.**

Keep the implementation proportionate. Prefer a small reliable system over a sophisticated system that is difficult to operate.