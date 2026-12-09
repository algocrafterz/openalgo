---
name: smi-daily-workflow-audit
description: Use when the owner runs the manual end-of-day workflow audit ("/smi-daily-workflow-audit", aliases "/bug-triage", "/bug-triage-and-resolution") - did the day's workflow work, daily bug sweep, bug triage, fix today's errors. Validates the OPEN, AFTER-OPEN and CLOSE stages, classifies every error and warning, root-causes, fixes and commits locally what is not acceptable, runs an improvement pass and reports. After 15:36 IST, never unattended. Args [YYYY-MM-DD] [dry-run|verify|BUG-nnn ...]. One tracked bug on demand is smi-resolve.
---

# Daily workflow audit

Did the day's workflow run as designed, in all three stages, with no errors and only acceptable,
unavoidable warnings? Every error or non-acceptable warning is root-caused, fixed, verified and
committed locally; the workflows themselves are improved. Run by hand, once per trading day, at
the end of market hours: `/smi-daily-workflow-audit [YYYY-MM-DD] [dry-run|verify|BUG-nnn ...]`
(`/bug-triage` and `/bug-triage-and-resolution` are aliases of this skill; it replaces the
Hermes-only `bug-triage-and-resolution`).

It layers on, and does not copy, these skills; load them first: `smi-bug-tracker` (register,
lifecycle), `smi-resolve` (one-bug workflow), `smi-close-day` and `smi-open-day` (what the stages produce),
`isolated-commit` (every commit), plus `orchestrator-policy` and `openalgo-dev-team` (workers,
routes). If a rule here conflicts with `smi-bug-tracker` or `smi-resolve`, they win, except where this
file says it overrides them (sections Authorisation, Testing, State).

## Scope

Owns: the daily three-stage audit, the error and warning classification, and the owner-granted fix-verify-commit loop for a whole day's findings (Authorisation, steps 0-10).
Does not own: the register and lifecycle rules (smi-bug-tracker), the single-issue workflow, `verify` rule and Tier-1 auto-fix (smi-resolve), producing the day's reports (smi-open-day, smi-close-day), the trading-day P&L review (smi-daily-paper-review).
Reads from: `signal_engine/reports/*-<day>.*`, `references/stage-checklists.md`. Hands off to: `isolated-commit` (every commit), the owner (proposals, "User action required").

## Modes

| Invocation | What runs |
|---|---|
| `/smi-daily-workflow-audit` | Full run: steps 0-10. Day = today (IST). |
| `... YYYY-MM-DD` | Same for that trading day (code edits only if the timing gate passes for today). |
| `... dry-run` | Steps 0-5 and the report only: no edits, no commits, no tracker writes (`add`/`seen` are listed as "would"), `last-run.json` untouched. Report saved as `<day>-dryrun.md`. |
| `... verify` | Step 9 only: promote or reopen `fixed` entries per `smi-resolve verify`. |
| `... BUG-007 BUG-012` | Limit steps 3-9 to the named ids (stage validation still runs). |

## Authorisation (owner-granted for this skill; overrides `smi-resolve` where it differs)

- Investigate, implement, verify and COMMIT fixes locally without asking per fix: running this
  skill is the owner's authorisation for the fixes this run produces, nothing else. Commit rule:
  `smi-resolve` "Working one issue" step 7. An unrelated failing test gets its own commit first.
- Never restart OpenAlgo or the engine. Fixes load only after the owner runs
  `.\openalgoctl.ps1 restart`; every report says so under "User action required".
- Skill/doc-only changes under `.claude/skills` are NOT auto-committed: report the paths.
- Per-action owner approval is still required (propose old and new behaviour, do not implement):
  any change to trading behaviour or execution semantics (entries, exits, stops, sizing, timing,
  filters, order paths, wait/retry semantics, risk limits); strategy config values; frozen-strategy
  logic (bug fixes only); broker code; OpenAlgo core outside `signal_engine/` (needs a line in
  `docs/strategy-pnl-fork-modification.md`); DB schema or migrations; crontab and Windows
  scheduled-task edits (propose the exact line, the owner applies it); any real-data repair (do the
  backup and the dry run per `smi-resolve`, then ask before the UPDATE unless it is the documented
  replay pattern).

## Timing gate (decides read-only vs code-changing)

- Code-changing work only after 15:36 IST and only when no phase lock is held on a trading day,
  or on a non-trading day. Lock = a live `close_day.sh`, `run_phase.sh` or `run_upkeep.sh` process,
  or a manifest `signal_engine/reports/<phase>-<day>-run.json` with `state: running` and a live pid.
- Read `signal_engine/reports/close-day-<day>-status.tsv` and `close-day-<day>-run.json` first. If
  close-day or the 16:01 retry (ends by 16:27) is running or incomplete: stage checks are read-only,
  say so, wait or stop; edit no ops script.
- `signal_engine/ops/*.sh` and `analysis/close_day.sh` may be edited ONLY when no phase runs: write
  a temp file, `bash -n` it, run the script's dry run if it has one, then atomic `mv`. Never edit in
  place. Flag every such edit under "User action required".
- A failure of this audit must never change close-day status, manifests or cron state.

## Step 0: preflight (worker, read-only)

Trading day? Timing gate? State from `~/.hermes/trackers/daily-workflow-audit/state/last-run.json`.
Git baseline (`git --no-optional-locks status --short`, `log --oneline -5`). Tracker baseline
(`PYTHONPATH=. uv run python -m signal_engine.bugs list --all --json`). Commands in
`references/stage-checklists.md` section 0. Python from the repo root: `PYTHONPATH=. uv run python ...`.

## Step 1: stage validation

Work through `references/stage-checklists.md`: OPEN (O1-O10: 08:30 start and login, 08:36 recover,
engine startup checks, mode, risk counters, 09:10 poller, 09:12 open-day, previous close-day),
AFTER-OPEN (A1-A17: 09:27 liveness, first cycle and scan, signals, timeouts, retry/429 storms,
stale prices, EXIT UNCERTAIN, positionbook, session expiry, 14:45 time exit, 14:55 square-off,
flat by close, untracked fills, stops, log scan, execution health, restarts), CLOSE (C1-C12:
poller stop, close-day steps, manifests, review verdict, 16:01 retry, 16:28 dead-man, 16:31 stop,
data readiness, tomorrow's calendar and code, jobs). Each row: expected result, evidence, pass
criterion. A row that cannot be checked is FAIL (UNKNOWN). The latest row per step in a status
file is the truth; read the whole file. Use the day's own reports as evidence, but re-check the
claims that matter against sources (the review is evidence, not the verdict).

Scorecard per stage: PASS | PASS-WITH-ACCEPTABLE-WARNINGS | FAIL, naming the failed rows.

## Step 2: classify every ERROR and WARNING

Every ERROR/WARNING/CRITICAL line (engine `signal_engine/logs/signal_engine_analyze_<day>.log`,
app `log/openalgo_*.log*` lines of the day, `log/errors.jsonl`, `logs-<day>.md`,
`execution-health-<day>.md`) gets one class: ERROR, WARNING-ACTIONABLE, WARNING-ACCEPTABLE.
`python3 .claude/skills/smi-daily-workflow-audit/references/scan_day.py <day>` does the matching and
grouping (read-only). ACCEPTABLE = a row of `references/acceptable-warnings.md` whose count is at
or under its max and whose condition holds. Everything else, or anything above its max, is a
finding. Test-written lines in the production logs are TEST-ARTIFACT: list and subtract, and
suggest isolating the test. Adding an entry follows the rules in that file (evidence, owner
visibility, never to hide a bug). Safety-class signatures (order, stop, position, fill price,
broker session) are never acceptable.

## Step 3: de-duplicate against the tracker, skip the unchanged

`list --all --json`. A finding matching an entry is `seen <ID> --date <day> --evidence ...`;
new and evidenced is `add` (see `smi-bug-tracker`; suspicions stay in the report). Batch findings that
share a root cause. Skip TUNING-IDEA, frozen strategies (bug fixes only) and unchanged bugs:
a bug is unchanged when `state/last-run.json` has it with the same `status`, `last_history_ts` and
`evidence_fingerprint` (sha1 of status|last_seen|occurrences|last_history_ts) and no new finding
or report evidence names it. Entries written by the previous skill carry only status and
`last_history_ts`: compare those two. Closed bugs reopen only through `seen`.

## Step 4: root-cause analysis (research worker per bug group, `standard`)

For every non-acceptable finding, in this order:
1. Reproduce from stored data before reading code: the exact log lines, `trades.db` rows, sandbox
   fills, tradebook, report rows for the day (queries as in `smi-resolve` step 2).
2. Trace the code path the evidence points at.
3. Measure before assuming (timings, counts, the same signature on earlier days).
4. Ask "why" until the answer is a code, config or ops decision, not a symptom.
5. Write the root cause with its evidence (`update --root-cause`, run by a worker).
6. Does the same cause explain related findings? Batch them.
7. Recurrence: `show` the entry, check days seen and fixes that did not hold.
8. Ours vs broker/exchange vs OpenAlgo core: say which, with the proof. Not reproducible: `note`
   what was checked and stop; never fix what the data does not show.

## Step 5: solution selection

List at least two options when more than one exists; compare correctness, blast radius,
trading-safety, testability, reversibility, effort. Choose the smallest reliable fix that
addresses the root cause. Prefer prevention (guard, validation, test) over silencing. Never
downgrade a log level to hide a real problem; only for a demonstrably benign line, and then add
the acceptable-warnings row in the same run. Anything in the "needs approval" list becomes a
proposal with old and new behaviour. Opus (`deep`) analysis is mandatory before finalising the
plan for order lifecycle, risk, concurrency/race, execution or security code.

## Step 6: implement -> verify -> commit (one fix at a time)

1. Prioritise (below), then per fix: a developer worker (never the reviewer). Order-path or
   ops-script work is developed in an isolated copy or worktree and applied after review (see
   `openalgo-dev-team` references/audit-and-phased-fix-campaign.md section C); the worktree needs
   `.env` symlinked and model Read/Edit on it denied; tracker helpers run from the main checkout.
2. Regression test FIRST: it fails on the old code and passes on the new (quote both).
3. Targeted tests: explicit file names, a short time budget, plus neighbouring tests. Full
   `signal_engine`/gthread suite only when the change touches trading, execution, order lifecycle,
   risk or concurrency, or right before a PR/merge, via `signal_engine/scripts/run_full_tests.sh`,
   justified in the report and flagged to the owner first. Never relax a timeout or assertion.
   Classify a failure honestly with baseline evidence (does it fail on a clean checkout?), never
   "flaky". Tests can write to production logs and DBs: check the isolation (`smi-fd-audit` for
   DB/sockets/threads), and list self-inflicted log lines in the report.
4. Independent review by a NEW reviewer worker: `deep` for order lifecycle, risk, concurrency,
   execution, security; `standard` otherwise. At most 2 developer rounds, then escalate to the owner.
5. Re-run the exact check that found the issue and quote before and after.
6. Commit through `isolated-commit` (explicit paths, ruff on changed Python, PRD entry for
   signal_engine fixes, STRATEGY-LOG entry only for strategy logic which needs approval anyway).
7. Tracker, by a worker from `/home/anand/github/openalgo` with `PYTHONPATH=. uv run python -m
   signal_engine.bugs ...`: record per `smi-resolve` step 6 (`add`/`seen`, `update --root-cause`,
   `--status in_progress`, then `update --status fixed --fix '...' --commit SHA`). Never edit `bugs.json` by hand; `show` after every
   write. A fixed bug whose trigger has not occurred stays `fixed` with a `note` naming the event.
   A fix on an unmerged side branch or worktree stays `in_progress` (an uncommitted or
   unmerged fix is not running code).
8. Lifecycle, flags and closed states: `smi-bug-tracker` "Lifecycle" and section 2. Only verified or wontfix
   is closed. Never mark `verified` from the session that wrote the code.

## Step 7: prioritise (decides the order of steps 4-6)

1. HIGH/safety: unprotected positions, untracked fills, engine down, not flat at close, broker
   session loss. 2. Overdue (`overdue` in `list --json`). 3. Data or P&L misstatement. 4. MEDIUM,
   then LOW. Batch bugs sharing a root cause. Ties: days seen, then age. No fixed bug-count cap;
   time budget 3 hours per run (stage validation <= 45 min, 20 min reserved for the report). Say
   the budget in the report and list everything not reached under "Deferred" with the reason.

## Step 8: improvement pass (every run)

From the findings and observed friction (slow steps, flaky ordering, missing checks, missing
alerts-by-file, noisy logs, repeated manual steps, gaps in the acceptable list, checks this skill
lacks, doc drift in `stage-checklists.md` section 4), produce a ranked list, each tagged with the
stage it improves (OPEN, AFTER-OPEN, CLOSE). Implement the low-risk, non-trading ones (ops scripts
under the timing gate, analysis/report code, checks, tests, check docs) through the step 6 loop;
propose the rest with effort and risk. Skill changes: edit the files, report them, do not commit.

## Step 9: verify mode and closing

`smi-resolve verify` logic (rules: `smi-bug-tracker` section 2): a `fixed` entry becomes `verified` only when a LATER session exercised the
fixed path and the evidence is quoted in `--verification`. Recurred: `seen --date`. Not exercised: `note` and
name the event that would prove it. `verified` is never set in the session that wrote the fix.

## Step 10: report and state

Format: `references/report-template.md` (At a glance, stage scorecard, findings, fixes committed,
fixes proposed, improvements, verified/closed, deferred, remaining HIGH, acceptable-warnings
changes, User action required, HUMAN, LLM, plain words with a Rs 1,00,000 example, Bottom Line). Words:
sandbox/analyzer mode, never "paper trading"; no emojis; no secrets (mask values; never source
`signal_engine/.env`, it is CRLF; use `dotenv_values`; workers deny model Read/Edit on `.env`).
A worker saves the report to `~/.hermes/trackers/daily-workflow-audit/reports/<day>.md` and
updates `state/last-run.json` (not in dry-run). Patches for unmerged work go to
`patches/<day>/` there; workers never commit patches or state into the repo.

## Supervision by the orchestrator

- Main session coordinates, workers do every repo read, edit and command (`orchestrator-policy`).
  Brief fields (sections 5 and 6): objective, background, scope, constraints, acceptance criteria,
  verification (test files by name, full suite yes/no with reason, time budget), report format
  (task summary, files changed, implementation details, verification, outstanding issues,
  operational impact, final status). Start the goal with a role tag (`[role:developer]`,
  `[role:reviewer]`, `[role:reviewer-deep]`); set `option` explicitly.
- Routes: research/analysis `standard`; `deep` for the mandatory classes in step 5 (analysis and
  review); developers `standard`. Reviewer is always a new worker. Check the route audit after
  each batch (`openalgo-dev-team` `route_audit.py`).
- A fix is reported done only with: the worker's command output, `git --no-optional-locks log
  --oneline -3` and `git show --stat <SHA>` of the commit, the test output with exact pass/fail
  counts, the before/after quote of the original check, and `show <BUG>` of the tracker state. A
  worker's success claim is not evidence. Never invent a SHA, count or verification.

## State

`~/.hermes/trackers/daily-workflow-audit/`: `state/last-run.json` (`date`, per-bug `status`,
`last_history_ts`, `evidence_fingerprint`, top-level `evidence_fingerprint`), `reports/<day>.md`,
`patches/<day>/`. Nothing is kept inside this skill folder.

## HARD PROHIBITIONS

- No push, merge, rebase, history rewrite. No restart of OpenAlgo or the engine.
- No interference with live trading; no order placement; no strategy config or parameter edits.
- Never close an unverified bug; never invent a SHA, test result or verification.
- Never edit `close_day.sh`, ops scripts or cron state while a phase runs; a triage failure must
  never change close-day status.
- No `git add -A`/`.`/`-u`; no `--no-verify`; no weakening of a test or timeout.
- Unattended automation of this skill is out of scope: manual only.

## Pitfalls

- `signal_engine/bugs/bugs.json` may hold uncommitted changes from other sessions: do not stage or
  revert it unless the tracker write is the fix's own change, then follow `isolated-commit`. A trial
  that writes it must pass a temp `path`.
- `ops track --day D` writes the tracker; `ops open-day|liveness|logs|jobs|value-areas` overwrite
  the day's report. The audit never runs them (see stage-checklists, "Do NOT run").
- The app log is named for the day the process STARTED; read a day as lines starting `[D `
  across `log/openalgo_*.log*`, de-duplicated. `log/errors.jsonl` only holds recent days (BUG-055).
- Reports live in `signal_engine/reports/`; the day's `/logs/workflow` outputs are the evidence.
- Run tracker helpers from the main checkout (`env -C`), not from a worktree, or a stale copy of
  `bugs.json` is written there.
- After 16:31 OpenAlgo is down unless the owner restarted it; API-backed checks then fail for that
  reason, say so.
- Keep reads of `.env` out of model context.
