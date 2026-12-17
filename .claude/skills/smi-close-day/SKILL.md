---
name: smi-close-day
description: Use when asked to "close the day", "how did today go", "end of day review", "EOD", or "are we ready for tomorrow" - "/smi-close-day [YYYY-MM-DD]", the single end-of-day entry point, also the unattended 15:36 review. Checks that today's after-market jobs ran (close_day.sh), then reports how the system worked (flat at close, unprotected positions, execution health), how every sandbox strategy did today (gross, charges, net, week to date), risk-limit usage, bugs found or proven fixed, data readiness for tomorrow, and what the owner must decide. Fridays add the weekly report. Orchestrates smi-eod, smi-execution-health, smi-data-check and smi-bug-tracker; does not replace their detail.
---

# Close the day

One prompt, one report, finished by 16:25 IST. The building blocks keep their own detail:
`smi-eod` (regression triage), `smi-daily-paper-review` (per strategy, weekly), `smi-execution-health`,
`smi-bug-tracker`, `smi-data-check`. This skill decides the order and what goes in the report.
`smi-daily-workflow-audit` consumes close-day outputs and fixes what they flag.

## Scope

Owns: the one end-of-day report (sections 1-11), the schedule and the unattended 15:36 review (section "Unattended run"); it reads each step's output and never redoes the step.
Does not own: eod FAIL root-causing and fixes (smi-eod), incident detail (smi-execution-health), a deep per-strategy or per-day review (smi-daily-paper-review), trend analysis (smi-strategy-performance-analyst), the register (smi-bug-tracker), fixing (smi-resolve, smi-daily-workflow-audit), data repair or deep data checks (smi-data-check).
Reads from: `signal_engine/reports/*-<day>.md`, `close-day-<day>-status.tsv`. Hands off to: smi-bug-tracker "Unattended runs" (tracker block), smi-daily-workflow-audit (fixes).

## The schedule this sits on (weekdays, IST)

| Time | What | Where |
| --- | --- | --- |
| 08:30 | OpenAlgo start, broker login, engine start (the task has a 10 h limit) | Windows task `openAlgoAutoStart` |
| 08:36 | **recover**: retries only the open steps of the previous trading day; stops by 08:55; sends nothing on a clean day | cron, `ops/run_upkeep.sh recover` |
| 09:10 | BreakingTrade poller start | Windows task `breakingTradeAutoStart` |
| 09:12 | **open-day**: readiness checks; the result is on `/logs/workflow` (`/smi-open-day`) | cron, `signal_engine/ops/run_phase.sh` |
| 09:27 | **liveness**: first cycle, first scan, storms; the result is on `/logs/workflow` | cron, `run_phase.sh` |
| 14:45 | Engine time exit, each strategy's own legs | signal_engine |
| 14:55 | Square-off failsafe | Windows task `openAlgoSquareOff` |
| 15:35 | BreakingTrade poller stopped | Windows task `breakingTradeAutoStop` |
| 15:36 | **close-day**: backfill (bg), eod, execution_health, logs, weekly (Fri), value_areas, jobs, track, review | cron, `close_day.sh` |
| ~15:50 | Report and tracker updates | `eod-<day>-claude-review.md` |
| 16:01 | **close-day retry**: retries only the failed or incomplete steps and keeps the earlier attempts; soft deadline 16:25, hard end 16:27 | cron, `close_day.sh --retry` |
| 09:40, 16:28 | **dead-man**: prints a line and exits 1 (nothing is sent to Telegram) when the 09:12/09:27 (09:40 run) or 15:36 and 16:01 (16:28 run) checkpoint left no status file or an incomplete or failed one; the 16:28 run judges the day; skips weekends and NSE holidays | cron, `ops/run_upkeep.sh deadman` |
| 16:31 | OpenAlgo stopped; the engine stops with it | Windows task `openAlgoAutoStop` |

Every phase writes `signal_engine/reports/<phase>-<day>-status.tsv` and a manifest `signal_engine/reports/<phase>-<day>-run.json`; review attempts are under `signal_engine/reports/review-attempts/`. All of it is on `/logs/workflow`. There are no evening catch-up jobs, no retry-failed job and no auto-fix job. The review outcome is judged by its `close-day-verdict` block, not by its exit code.

After 16:31 OpenAlgo is down: a missed tradebook snapshot or backfill cannot be redone until the
next start. Say so; do not pretend the numbers are fill-backed.

Known limits: the deployed `createTaskOpenAlgoScheduler.ps1` still hardcodes the old times (08:50, 16:00, 8 h), so running it again undoes the new times. The deployed `openalgoctl.ps1` has no trading-day gate, so the stack starts on holidays. The watchdog window ends at 16:00, so the 16:01 retry and the 16:28 dead-man run without watchdog cover.

## Interactive run (/smi-close-day)

1. **Did the day close?** Read `signal_engine/reports/close-day-<day>-status.tsv`. Every step
   should show exit 0 (`eod` exit 2 = tradebook snapshot failed). Missing file = the cron did not
   run. If it is before 16:25 and OpenAlgo is up, run `./signal_engine/analysis/close_day.sh
   --no-review` for the missing deterministic steps; after 16:31, report what is missing.
2. **Read, do not redo.** If the unattended review exists (`eod-<day>-claude-review.md`), start
   from it: check its claims that matter (P&L, any HIGH item) against the sources, then extend it.
   If it is missing or cut off by the deadline, do the review below yourself.
3. **Fix with the owner.** Interactive runs may fix confirmed bugs (`smi-eod` section 3 for engine bugs, `smi-resolve` for tracked ones; the `smi-bug-tracker` rules apply)
   (state old and new behaviour for trading logic; regression test first; targeted tests).
4. **Reply** with the report below, in chat. Do not write a second report file.

## The report (both modes, in this order)

Start with **At a glance**: at most five short lines a trader reads in 30 seconds (the verdict,
net P&L after charges, anything open or unprotected, the one thing to do before the next open,
or "nothing needs attention"). No ids, file names or jargon there. Then the sections below, each
opening with one plain sentence before its technical detail. Every number names its source. Words: the
simulated account is **sandbox** (or analyzer mode), never "paper trading"; no emojis.

1. **Verdict, three lines.** Did the system run clean (yes / with issues / no)? Today's P&L, gross
   and after charges, from the `pages_vs_fills` "Performance page figure" section (the same trades
   and charges as the Strategy Performance page; never the "Strategy book with estimated charges"
   section). If that section withholds the net, say so. Is anything open or unprotected now?
2. **Safety at the close.** Every MIS position flat (eod report "still open", `pages_vs_fills`
   whole-account rebuild), no working orders left, no untracked broker fills (ledger "broker
   fills the engine never sent"), no position that ran without a stop (log: `TRACKING BLIND`,
   `no stop`, `UNCONFIRMED`). Any of these is HIGH and goes first.
3. **Sandbox strategies, today.** One table: strategy, entries, gross (pages_vs_fills **fills**
   column), charges and net (both from the "Performance page figure" section), win/loss, best and
   worst trade, declines by reason (grouped). Use fills,
   never the engine's `context.pnl` (it double counts partial exits). Note any strategy that did
   not trade and why (config change, filter, retired), from evidence. The deep per-strategy review
   (funnel, recompute, defects) is `smi-daily-paper-review`; trends are `smi-strategy-performance-analyst`.
4. **Week to date and since start**, per strategy: net so far this week; sessions observed versus
   the 20-session decision threshold; frozen strategies are observed, never tuned (memory).
5. **Execution health.** The verdict line of `execution-health-<day>.md`, and only the incidents
   that touched a trade (timeouts at entry or exit, EXIT UNCERTAIN, stale prices while held).
6. **Risk.** `signal_engine/data/risk.db` table `risk_counters` for the day: daily loss and net
   P&L per strategy against the configured limits in `signal_engine/config.yaml` (`risk:`); a
   limit hit or within 20% of it is called out.
7. **Bugs.** Per the `smi-bug-tracker` skill: new entries, recurrences, and for each `fixed` entry
   whether today exercised its path and held. Name ids; do not re-describe tracked bugs.
8. **Data for tomorrow.** The backfill's `verify` lines for the day (symbols behind must be 0 for
   both intervals) and the value-area coverage (`value-areas-<day>.md`: every symbol with 1-minute
   bars has the day's VAH/POC/VAL). In an interactive run, if anything is behind, use the
   `smi-data-check` skill.
9. **Tomorrow.** Next session date from `db/openalgo.db` `market_holidays` (NSE) - a holiday
   tomorrow means no warm-up concerns. Code the engine will run: `git status --short --
   signal_engine` and the branch; uncommitted engine changes mean tomorrow runs untested code, so
   say which files. Config changes today (`git log --since <day> -- signal_engine/config.yaml`).
   Open decisions for the owner, one line each.
10. **Fridays: the week, a full section, not a pointer to section 4.** Per strategy: days traded,
    entries, gross, charges, net (gross and charges summed from each day's `pages_vs_fills` run;
    `weekly.sh`'s `signal_engine/reports/weekly-*.md` has gross only), win rate, and one note;
    then the account total after charges, the clean-session count, config changes in the week,
    and the `smi-bug-tracker` "Weekly sweep" (open, fixed-but-unproven, verified this week). The
    `smi-daily-paper-review` skill's `references/weekly-report.md` has the method.
11. **In plain words**, 4-8 sentences for a trader: what the system did, what it made or lost after
    charges in rupees (the Performance page figure, never scaled to an assumed account size), what
    (if anything) needs attention before the open.

## Unattended run (from close_day.sh)

Same report and order, with these limits:

- Report-only: no file writes, no commits, no database changes, no fixes. Describe fixes.
- Read the step outputs; never re-run them, and never redo their duty:

  | Step | Output it owns | Report section |
  | --- | --- | --- |
  | `eod` | `eod-<day>.md` (snapshot, ledger, pages vs fills, regression check) | 2, 3 |
  | `execution_health` | `execution-health-<day>.md` | 5 |
  | `logs` | `logs-<day>.md` (error signatures, NEW/RISING vs 5 sessions; first check is unresolved unconfirmed BreakingTrade orders (entries and exits), FAIL = RED, detail in `unconfirmed-exits-<day>.md`: lead the report with it, section 2) | 2, 5 |
  | `weekly` (Fri) | `weekly-<mon>-to-<fri>.md` | 10 |
  | `backfill` | `signal_engine/logs/backfill_cron.log`, the day's `verify` lines | 8 |
  | `value_areas` | `value-areas-<day>.md` (the day's VAH/POC/VAL rows in `signal_engine/data/value_areas.db`, coverage) | 8 |
  | `jobs` | `jobs-<day>.md` (Windows tasks, crontab, phase status files) | 9 |
  | open-day, liveness | `open-day-<day>.md`, `liveness-<day>.md` (morning) | 1, 2 |

- Time is bounded: if short, finish sections 1-3, the verdict block and the bug-tracker block first.
- End with two blocks: `close-day-verdict` (JSON: verdict GREEN/AMBER/RED and one plain line)
  and then the `bug-tracker` block. Nothing is sent to Telegram.

## When the review fails (check this first when auditing the automation)

- Audit order: cron service up, then each phase's `*-status.tsv` (a missing file for a trading day
  means cron never fired, usually the PC or WSL was asleep or off), then `eod_claude_cron.log`,
  then the review report. A report that starts with a usage-limit or sign-in message and has no
  `close-day-verdict` block means the Claude account, not the engine, failed.
- The review shares the Claude quota with interactive sessions, and the CLI sign-in expires
  (the CLI prints the date in the report); an unattended job needs a `claude setup-token` token.
- Failed checks do not depend on the review: the `track` step (`python -m signal_engine.ops track`)
  records every FAIL in the tracker in plain code, once per finding and day. Keep it that way;
  do not move tracker writes back behind the AI review.
- A step re-run from `/logs/workflow` (or the 16:01 retry or the 08:36 recover job) appends a row to the day's status
  file; the latest row per step is the truth, and a successful re-run also redoes the dependent
  value-areas and scheduled-jobs checks. Read the whole file, not just the last line, when auditing.
- A sleeping PC makes `timeout`-bounded steps fire late (wall clock jumps) and the broker session
  is gone by the time the backfill resumes; look for a gap in `backfill_cron.log` timestamps.

## Telegram

The engine sends no outgoing Telegram message (removed November 2026): no close-day line, no
open-day or liveness alert, no dead-man line, no day summary. Silence tells you nothing; read
`/logs/workflow` and the status files. Strategy channels (`telegram.channels`) carry inbound trade
signals only, and the scanner still posts its entry and TP-exit signals into them as signal
transport. Outcomes are on the Strategy P&L and Performance pages and in these reports. The
day-done marker records that the summary step ran, not that every close-day step succeeded.

## Holidays and partial days

`close_day.sh` exits on weekends and on NSE holidays in OpenAlgo's calendar. If there were no
signals and no trades (engine down all day), say that in the verdict and check why from the
watchdog and engine logs before anything else; an engine that never started is HIGH.
