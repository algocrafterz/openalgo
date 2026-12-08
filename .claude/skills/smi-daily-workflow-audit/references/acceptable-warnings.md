# Acceptable warnings

Every ERROR/WARNING/CRITICAL line of the day is classified by the audit: ERROR, WARNING-ACTIONABLE
or WARNING-ACCEPTABLE. A line is ACCEPTABLE only when it matches a row below AND the day's count is
at or under "Max/day" AND the row's condition holds. Anything else is investigated.

Evidence window for the first version: trading days 2026-11-26, 11-27, 11-30, 12-01, 12-02. Every
row below was matched by `scan_day.py` (same folder) against the real logs of those days. "Seen"
lists the per-day counts in the order 11-26, 11-27, 11-30, 12-01, 12-02.

How a day's lines are read (pitfall): the app log file is named for the day the PROCESS started
(`log/openalgo_2026-11-27.log.2026-11-27` runs to 11-30 08:30), so the day D is every line starting
`[D ` across `log/openalgo_*.log*`, de-duplicated (rotated copies overlap; identical lines in the
same millisecond collapse, so counts are a lower bound). The engine log is one file per day,
`signal_engine/logs/signal_engine_analyze_<day>.log`. `log/errors.jsonl` is not used for history
(it is truncated, BUG-055).

## A. External (broker / network / exchange) behaviour

| ID | Signature (regex) | Why acceptable | Evidence source | Seen | First verified | Max/day | Condition (else actionable) | Owner |
|---|---|---|---|---|---|---|---|---|
| AW-01 | `Connection to remote host was lost` (loggers `flattrade_websocket`, `flattrade_adapter`, `websocket`/`_logging` "- goodbye": 4 lines per drop) | Flattrade websocket peer closes the socket; the adapter reconnects | app log `log/openalgo_<day>.log` (the `- goodbye` line), execution-health "Flattrade websocket drops" | 9, 4, 7, 8, 8 drops | 2026-12-02 | 10 drops (40 lines) | Longest drop-to-data-flowing outage <= 300 s (execution-health threshold). 12-02 had 2470 s (session expiry): NOT acceptable that day | Anand |
| AW-02 | `Connection timeout - no market data for \d+s while the session kept answering heartbeats` | Feed stalls while heartbeats continue; broker-side | app log (`flattrade_websocket`); `log/errors.jsonl` is not used for history because it is truncated (BUG-055) | 5, 3, 3, 6, 4 | 2026-12-02 | 10 | Prices resume (no `unchanged for ...s while held` burst > 10, BUG-033 not recurring) | Anand |
| AW-03 | `Flattrade connection dropped on /PiConnectAPI/TPSeries; retrying once` | One HTTP/2 connection reset, the call is retried once at once | `log/openalgo_<day>.log` (`data`) | 11, 15, 22, 15, 10 | 2026-12-02 | 40 | No `history_service` ERROR follows in the same minute | Anand |
| AW-04 | `NSE surveillance list \(ASM/GSM\) could not be read; the built-in fallback list is used` | NSE answers with an empty or HTML body; code comment in `signal_engine/scripts/watchlist_screen.py` calls the fallback intended | app log (`watchlist_screen`); source line 205 | 3, 3, 3, 3, 2 | 2026-12-02 | 1 per app start | Fallback list is in use (no exception trace) | Anand |

## B. Known benign at process start (count against the number of app starts that day)

Starts = count of `Werkzeug appears to be used in a production deployment` in the day's app log
(3, 4, 3, 4, 2 in the window; 12-02 had starts at 08:30 and 19:52).

| ID | Signature | Why acceptable | Evidence source | Seen | First verified | Max/day | Condition | Owner |
|---|---|---|---|---|---|---|---|---|
| AW-05 | `Werkzeug appears to be used in a production deployment` | Dev-server banner printed by the app at every start | app log (`_internal`) | 3, 4, 3, 4, 2 | 2026-12-02 | 1 per start | None | Anand |
| AW-06 | `No valid auth token found for name '<user>'` (`auth_db`) | The app starts before the 08:30 login stores the day's token | app log (`auth_db`); pairs sit within 3 s of the start line | 5, 9, 4, 9, 3 | 2026-12-02 | 3 per start | None of them between 09:15 and 15:30 except right after a restart | Anand |

## C. Designed guards that log at WARNING (config-driven declines; counted for trend, not failures)

| ID | Signature | Why acceptable | Evidence source | Seen | First verified | Max/day | Condition | Owner |
|---|---|---|---|---|---|---|---|---|
| AW-07 | `is on broker MIS reject list \(broker_restrictions\.flattrade\.mis_rejected\) .* skipping to avoid certain rejection` | Broker refuses MIS on that symbol; the engine declines before sending | engine log (`main`), eod report "declined signals" | 2, 1, 2, 0, 4 | 2026-12-02 | 20 | Symbol is in `config.yaml` `broker_restrictions` | Anand |
| AW-08 | `Skipping \w+: entry [\d.]+ below min price [\d.]+` | Price filter in config (`risk:` 300-5000) | engine log (`risk`) | 1, 0, 0, 1, 1 | 2026-12-02 | 10 | Matches the configured min price | Anand |
| AW-09 | `already holds a tracked \w+ position, skipping` | One position per symbol per strategy cap doing its job | engine log (`main`) | 6, 2, 2, 1, 2 | 2026-12-02 | 30 | Not preceded by an engine restart that emptied the cap (BUG-003) | Anand |
| AW-10 | `entry for \w+ declined: same-direction position limit reached` | Per-direction open position cap (CAP4 variant) | engine log (`main`) | 0, 0, 0, 0, 12 | 2026-12-02 | 20 | Strategy has a configured cap | Anand |

## D. Seen in the window and NOT acceptable (do not add; each needs a finding or a tracker `seen`)

| Signature | Why not | Where it goes |
|---|---|---|
| `Run time of job "..." was missed by` (APScheduler: `_run_dead_process_reaper`, `_run_market_hours_enforcer`, `MIS Square-off Backup Check`, `_reap_quietly`) | 340-440 lines per job per day; cause unknown, likely our scheduler misfire settings or a blocked thread; the Square-off Backup Check is a safety job | investigate; improvement candidate (app, ops) |
| `Positionbook fetch attempt n/3:` with an EMPTY reason | 7-139 per day and the log hides the cause, so "external" is not demonstrable | improvement: log the exception text; execution-health already gates the "after 3 attempts" count |
| `Margin inconsistency / discrepancy ... Auto-reconciling` (`fund_manager`, `execution_engine`) | 30-45 pairs per day in the sandbox core; cause not shown to be external | investigate (sandbox margin accounting) |
| `Rate limit exceeded for 127.0.0.1: /api/discretionary-pnl/...` | 118 and 22 on 11-26: our own UI polling hits our own limiter | investigate (frontend polling) |
| `Error processing quote ... pacing requests` | 1,630-47,474 per day; execution-health thresholds apply (REGRESSION > 5) | execution-health / BUG-007 family |
| `Session Expired : Invalid Session Key` (quotes and history) | 12-02 14:15: 17,366 quote and 4,000 history errors, outage 2470 s; the token died mid-session | HIGH finding (BUG-048 family), never acceptable |
| `Time exit catch-up ... market already closed ... Engine was likely suspended (system sleep)` | PC sleep is an ops fault we control | investigate |
| `idea037_forward_eval: --out must not be inside ...`, `--commit-ts ...`, `pin check failed` | Test artifact: `signal_engine/tests/test_idea037_forward_eval.py` exercises CLI error paths and writes them to the PRODUCTION `log/errors.jsonl` (7 lines at 2026-12-02 20:01:41-42, after close). Counted into tomorrow's/next-run error totals | improvement: isolate the test's logging; until then classify as TEST-ARTIFACT and subtract |

## E. Candidates that could not be verified in the window (not accepted)

- `logscan.BENIGN` patterns (`possibly delisted`, `quoteSummary`, `NIFTYFPI`, `failed download`, `ping/pong timed out`, `no market data for`): no hits in the five days. They stay suppressed by code; unverified here.
- `fetcher: session drop confirmed after a successful sign-in (extra sign-in may be used)` (BreakingTrade; 4, 8, 0, 2, 0): plausible site behaviour, but BUG-027 (sign-in lockout) is in this area. Needs a worker to prove the cause first.
- `_updater: Exception happened while polling for updates` (Telegram client, 12 on 11-27 only): probably network; cause text not captured.
- yfinance/network DNS: `DNS 'Temporary failure in name resolution'` is gated by execution-health (0 in the window).

## How to add an entry

1. Evidence first: at least two trading days of real lines (file, count per day), and the
   mechanism shown to be external or by design (code path or vendor message), not "it keeps
   happening". A line you cannot explain is a finding, not an entry.
2. Fill every column: regex, why, evidence source, first verified date, max/day, condition, owner.
   The max is the observed maximum plus headroom, never "unlimited".
3. Owner visibility: the addition goes in the report under "Acceptable-warnings changes" with the
   evidence, and the file edit is a skill change (reported, not auto-committed). The owner confirms
   in the next reply; until then the entry is marked `PROPOSED` in this file.
4. Never add to hide a bug, to make a day PASS, or to silence a signature that touches an order,
   a stop, a position, a fill price or the broker session. Never lower a log level instead of
   adding a row: a log-level change is allowed only for a demonstrably benign line and then the
   row is added in the same run.
5. Re-verify every row each month: grep the signature, compare the counts, update "Seen".
6. A count above Max/day, or a condition that fails, turns the line back into WARNING-ACTIONABLE.
