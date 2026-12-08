# Stage checklists

Each row: expected result, evidence source, pass criterion. Day `D` = the audited trading day,
`P` = the previous trading day. All paths are relative to `/home/anand/github/openalgo`; `R` =
`signal_engine/reports`, `L` = `signal_engine/logs`. Every path and command here was checked
against 2026-12-02 (exists / runs read-only); a row tagged (unverified) could not be proven.

Row result: PASS, PASS-AW (only acceptable warnings, see acceptable-warnings.md), or FAIL.
A stage is PASS only when every row is PASS; PASS-WITH-ACCEPTABLE-WARNINGS when the rest are
PASS-AW; FAIL when any row fails. A row you could not check is FAIL (UNKNOWN), never PASS.

Read-only commands only (they do not write the tracker or any report):

```bash
cd /home/anand/github/openalgo
python3 .claude/skills/smi-daily-workflow-audit/references/scan_day.py D          # WARN+ lines vs acceptable list
PYTHONPATH=. uv run python -m signal_engine.bugs list --all --json            # tracker, never writes
PYTHONPATH=. uv run python -m signal_engine.analysis.pages_vs_fills --mode analyze D
PYTHONPATH=. uv run python -m signal_engine.analysis.execution_health --day D --format md
PYTHONPATH=. uv run python -m signal_engine.ops exits --day D
signal_engine/scripts/openalgoctl.sh status
sqlite3 "file:signal_engine/data/risk.db?mode=ro" "select * from risk_counters where trade_date='D'"
```

Do NOT run in an audit: `ops track --day D` (writes bugs.json; `--logs` without `--write` is a dry
run), `ops open-day|liveness|logs|jobs|value-areas` (they overwrite the day's report), the backfill
without `--status`/`--dry-run`, `close_day.sh`. If a report is missing, say so; re-running it is the
owner's or `/smi-close-day`'s call.

## 0. Preflight (before any stage)

| Row | Expected | Evidence | Pass criterion |
|---|---|---|---|
| Trading day | D is a weekday and not an NSE holiday | `sqlite3 "file:db/openalgo.db?mode=ro" "select h.holiday_date from market_holidays h join market_holiday_exchanges e on e.holiday_id=h.id where e.exchange_code='NSE' and h.holiday_date='D'"` | empty. Holiday or weekend: report "not a trading day", stop. |
| Phase lock | no phase running | `pgrep -af "close_day.sh\|run_phase.sh\|run_upkeep.sh"`; and `R/<phase>-D-run.json` `state` | no process and no manifest with `state: running` and a live `pid`. Otherwise read-only mode, say why. |
| Time gate | after 15:36 and close-day finished | clock, `R/close-day-D-run.json` `state` | `completed`/`failed`/`timed_out` (not `running`). Before 16:28 on a trading day the 16:01 retry may still be running: edits wait. |
| Stack up (for API-backed checks) | OpenAlgo running until 16:31 | `signal_engine/scripts/openalgoctl.sh status` | after 16:31 it is down unless the owner restarted it; say so, use files only. |
| Git state | know what is dirty before touching anything | `git --no-optional-locks status --short` and `git --no-optional-locks log --oneline -5` | record the baseline; other sessions own other dirty paths. |

## 1. OPEN stage

| # | Time / step | Expected | Evidence | Pass criterion |
|---|---|---|---|---|
| O1 | 08:30 stack start and broker login | OpenAlgo, engine up; session valid | `R/jobs-D.json` check `task openAlgoAutoStart`; `R/open-day-D.json` checks `services`, `OpenAlgo health`, `broker session (funds API)`; app log `log/openalgo_*.log*` lines `[D 08:3` | task last run 08:30, result `0` or `267009` (still running, normal: the task has a 10 h limit); health `pass`; funds visible. Login failure lines (`Invalid` TOTP, `INVALID_IP`) = FAIL. |
| O2 | 08:36 recover | retries only what P left open; stops by 08:55; prints a line only if work was open | `L/ops_cron.log` block `=== upkeep recover D 08:36:` and `upkeep recover exit 0`; line `P: nothing outstanding.` | exit 0. If work was open, the log says what it did and P's tsv rows later turn exit 0. |
| O3 | Engine startup checks (08:30-08:55, from its own log, never re-run) | all symbols loaded, warm-up fresh, time exit armed | `signal_engine/logs/signal_engine_analyze_D.log` first lines (`startup \| Time exit enabled: 14:45 IST`); open-day check `engine startup` ("40 ok, 0 failed; warnings 0") and `price history for today` (all stocks have P's full session) | 0 failed, warnings 0 or acceptable, price history complete. Stale/incomplete symbols are excluded from warm-up (BUG-025 family) = FAIL. |
| O4 | Mode and risk counters | analyze (sandbox), fresh counters | open-day checks `trading mode`, `risk counters`; `sqlite3 ... risk_counters where trade_date='D'` | mode `analyze` unless the owner said live; counters fresh for D at 09:12 (rows appear as strategies trade; none stale from P). |
| O5 | 09:10 BreakingTrade poller start | poller started | open-day check `BreakingTrade poller` (`09:10:0x poller starting`); `L/breakingtrade_poller.log` lines starting `D 09:1`; task `breakingTradeAutoStart` | start line present, task result 0. |
| O6 | 09:12 open-day | report written, GREEN or explained AMBER | `R/open-day-D-status.tsv` (check and track exit 0), `R/open-day-D-run.json`, `R/open-day-D.json` `verdict` | both rows exit 0; every WARN classified (acceptable list or finding). A WARN with a deadline (for example the NSE calendar lacks next year) is WARNING-ACTIONABLE with the date. |
| O7 | Plumbing | feed, bus, clock, disk | open-day checks `websocket proxy :8765`, `ZeroMQ bus :5555`, `clock (NTP)`, `PC wake time`, `disk`, `trades.db` | all OK. |
| O8 | Previous day closed | P's close-day complete | open-day check `close-day P`; `R/close-day-P-status.tsv` (latest row per step) | every step latest row exit 0. |
| O9 | Errors since the last close | only known-benign | open-day check `errors since the last close` | each line classified; DuckDB lock errors (`historify_db: Failed to connect to DuckDB`) are not on the acceptable list: investigate. |
| O10 | 09:40 dead-man morning | healthy | `L/ops_cron.log` `deadman morning D: healthy, every due checkpoint is complete` and `exit 0` | present. |

## 2. AFTER-OPEN / INTRADAY stage

| # | Time / step | Expected | Evidence | Pass criterion |
|---|---|---|---|---|
| A1 | 09:27 liveness | GREEN, 6 checks | `R/liveness-D.json`, `R/liveness-D-status.tsv` | verdict GREEN or each WARN explained; rows exit 0. |
| A2 | First cycle (09:25) and late bars | every symbol evaluated, none late | liveness check `first runner cycle` ("evaluated 40 ... late 0"); engine log `pipeline cycle` lines | evaluated equals the loaded universe; `late 0`. Later `pipeline cycle #:# stale` warnings: count in the report; execution-health row `Pipeline cycles skipped as late` <= WATCH. |
| A3 | BreakingTrade first scan | 09:20 poll ok | liveness check `BreakingTrade first scan`; `L/breakingtrade_poller.log` `D 09:20` | `poll 09:20 ok`. Later `poll HH:MM` failures: FAIL. |
| A4 | Signals reaching the pipeline | consistent with the scanner | liveness check `signals reaching the pipeline`; `R/eod-D.md` section "BreakingTrade scanner vs engine" and check `Signal - BreakingTrade alert delivery` | delivered N of N. 0 signals is PASS only if the scanner posted none. |
| A5 | Order and stop timeouts | none | execution-health rows `Timeout sending order`, `Slow sandbox place_order`; engine log `grep -c "Timeout sending order"`, `grep -c "SL failed after"` | 0 `SL failed after # attempts` (HIGH if any: position without stop). Other counts within execution-health thresholds (OK or WATCH; REGRESSION = finding). |
| A6 | Retry / 429 storms | none | liveness checks `timeouts / 429`, `retry loops`; execution-health `Limiter refused calls`, `Peak data calls per minute` | OK. Counts of `pacing requests` lines are execution-health's domain (BUG-007 family). |
| A7 | Stale prices | none while held | liveness `stale prices`; engine log `unchanged for`; execution-health `Stale-price warnings` | 0 with a position held; otherwise finding. |
| A8 | EXIT UNCERTAIN / unconfirmed | none unresolved | `R/unconfirmed-exits-D.md`; `ops exits --day D`; engine log `EXIT UNCERTAIN`, `still unconfirmed`; execution-health `EXIT UNCERTAIN` | `none unresolved` and EXIT UNCERTAIN 0. Any CRITICAL line is a finding even if later resolved. |
| A9 | Positionbook failures | none after 3 attempts | engine log `Failed to fetch positionbook after`; execution-health row | 0 (WATCH <= 3). The per-attempt lines carry no reason: say so. |
| A10 | Broker session through the day | one valid session | app log `Session Expired`, `Invalid Session Key`; scan_day.py "everything else" | 0. Any occurrence is HIGH (12-02 first at 11:02 in the app log; the review dated it 14:15 from the truncated errors.jsonl, BUG-055). |
| A11 | 14:45 engine time exit | each strategy's legs closed | engine log `Time exit` lines; ERROR `Time exit: ... still open at the broker`; `Time exit: cancel failed`; trades.db TIME rows | 0 ERROR; no leg left tracked after 14:50. |
| A12 | 14:55 square-off failsafe | runs, nothing to close or closes everything | app log `Squareoff 14:55: failsafe close`, then `Squareoff: close all positions failed`, `close refused ... retry`, CRITICAL `flat position not confirmed`; `R/jobs-D.json` task `openAlgoSquareOff` | no `failed`/`refused`/`not confirmed` lines; task result `0` (baseline 11-26 to 12-01: 0; 12-02: 100 = FAIL). |
| A13 | Flat by close, no untracked fills | all MIS flat, every broker fill sent by the engine | `R/eod-D.md` lines `still open at end of session : 0` and `broker fills the engine never sent  : 0`; pages_vs_fills output | both 0 and no `MISMATCH` rows. Any non-zero is HIGH (safety first). |
| A14 | No position without a stop | none | engine log `TRACKING BLIND`, `no stop`, `no SL protection`, `UNCONFIRMED`, `has no working stop`; `grep -E "TRACKING BLIND\|no stop\|UNCONFIRMED"` | 0 lines, or each position shown to be re-protected within one poll. |
| A15 | Engine log and app log | only acceptable warnings | `python3 .../scan_day.py D` (engine `L/signal_engine_analyze_D.log`, app `log/openalgo_*.log*`); `log/errors.jsonl` (recent days only); `R/logs-D.md` | every non-acceptable signature has a finding or a `seen`. Test-artifact lines (idea037_forward_eval) are subtracted and reported. |
| A16 | Execution health | verdict line | `R/execution-health-D.md` (first lines: `Overall`) | OK; WATCH noted; REGRESSION rows each a finding (same symptom as an open EXECUTION bug = `seen`). |
| A17 | Engine alive all day | no unplanned restart | engine log start lines (`08:3x`), restarts (`startup \| ` lines after 09:15), app log `Werkzeug appears` count | exactly the expected starts. A mid-session restart is a finding (BUG-003/004 paths). |

## 3. CLOSE stage

| # | Time / step | Expected | Evidence | Pass criterion |
|---|---|---|---|---|
| C1 | 15:20-15:35 poller stop | poller stopped | `L/breakingtrade_poller.log` (`auto-stop: 15:20 reached`, `poller stopped`); jobs task `breakingTradeAutoStop` | stopped, task result 0. |
| C2 | 15:36 close-day start | status file exists | `R/close-day-D-status.tsv`, `R/close-day-D-run.json` | file exists; `state` `completed`; `expected_steps` all present. Missing file on a trading day = cron/WSL asleep: FAIL. |
| C3 | Step results (latest row per step is the truth) | `eod`, `execution_health`, `logs`, `backfill`, `value_areas`, `jobs`, `track`, `review`; `weekly` on Fridays | the whole tsv (retry rows are appended) | every step latest exit 0 (`eod` exit 2 = tradebook snapshot failed, exit 124 = deadline). `weekly` row and `R/weekly-<mon>-to-<fri>.md` on Fridays. |
| C4 | eod report | written, regression check read | `R/eod-D.md` section `EOD regression check` | every `[FAIL]` line triaged (it feeds `track`); a FAIL with a tracked cause is `seen`, not new. |
| C5 | logs step | unresolved-exit check first | `R/logs-D.md`, `R/logs-D.json` `verdict`; `R/unconfirmed-exits-D.md` | verdict not RED; NEW/RISING rows classified. Candidate list `R/logscan-candidates-D.txt` read (dry run). |
| C6 | Review | verdict block present | `R/eod-D-claude-review.md` fence `close-day-verdict`; manifest `review.status == "verdict"`; section `Bug tracker updates (applied by eod_claude_review.sh)`; `R/review-attempts/D-latest.txt` | `verdict` present. The verdict (GREEN/AMBER/RED) is evidence, not the audit's verdict: re-check its claims against sources. A usage-limit or sign-in message and no block = the Claude account failed, not the engine. |
| C7 | 16:01 retry | nothing to retry, or rows appended | `L/close_day_cron.log` line `D: every close-day step succeeded - nothing to retry.`; otherwise extra rows in the tsv | one of the two; ends by 16:27. |
| C8 | 16:28 dead-man | healthy | `L/ops_cron.log` `deadman close D: healthy, every due checkpoint is complete`; `(failed): ... verdict is RED` is also a failure (12-01 was RED) | healthy. A RED dead-man names the cause in the line. |
| C9 | 16:31 stop | OpenAlgo and engine stopped | engine log `Shutdown signal received ... Signal Engine stopped`; jobs task `openAlgoAutoStop` | stop line at 16:31 (informational if the owner restarted the stack later). |
| C10 | Data readiness for tomorrow | no symbol behind | `L/backfill_cron.log` last `--- verify ---` block: `verify 1m: expected last session D; symbols behind: 0` and `verify D: ...`; `R/value-areas-D.md` `coverage D: N/N`; `PYTHONPATH=. uv run python -m signal_engine.backtest.backfill --status --interval 1m` (read-only) | behind 0 for both intervals; value areas N/N. `interior gaps` counts (1292 sessions in 214 symbols on 12-02) are tracked history, compare with P, not a failure by themselves. |
| C11 | Tomorrow's calendar and code | next session known; untested code named | the `market_holidays` query (next NSE holiday after D); `git --no-optional-locks status --short -- signal_engine`; `git --no-optional-locks log --since D -- signal_engine/config.yaml` | next session date stated; uncommitted engine files listed (they run untested tomorrow); calendar WARN (for example no 2027 holidays) carries its deadline. |
| C12 | Scheduled jobs | all Windows tasks and cron lines ran | `R/jobs-D.json`; `crontab -l` (7 openalgo lines: 08:36, 09:12, 09:27, 09:40, 15:36, 16:01, 16:28) | every task result 0 (or 267009 while running); no WARN unexplained. |

## 4. Known doc drift (checked 2026-12-02; report, do not fix silently)

- Autofix is not scheduled: `crontab -l` has no autofix line and the `ops/jobs.py` comment agrees.
  `signal_engine/analysis/autofix.sh` is started by hand by the owner, never during market hours;
  `smi-bug-tracker` and `smi-resolve` now say so.
- `smi-close-day` skill lists the poller stop at 15:35; the poller's own schedule stops it at 15:20.
- CLI flag reminder (the `--help` output is the source): `add --seen DATE` but `seen --date DATE`;
  `update --commit SHA --fix "..."`; `note --text "..."`; `--root-cause`, `--verification`, `--note`.
