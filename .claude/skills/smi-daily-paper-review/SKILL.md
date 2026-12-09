---
name: smi-daily-paper-review
description: Use when asked for a "daily paper review", "how did the strategies do today", "review today's paper trades", "strategy X today", "P&L does not match" or "report the session results" - "/smi-daily-paper-review [STRATEGY|all] [YYYY-MM-DD]". Read-only, comprehensive review of every sandbox strategy (or one) for ONE IST trading day after the close - P&L recomputed from raw fills, signal funnel, execution quality, risk usage, defects, ranked recommendations. Multi-day trends are smi-strategy-performance-analyst; the system-wide close report is smi-close-day.
---

# Daily paper review

One run: `/smi-daily-paper-review [STRATEGY|all] [YYYY-MM-DD]`. Defaults: `all`, today (IST). Run it after 15:36 IST, when the close-day outputs exist.

## Scope

Replaces the old `paper-review` skill. Owns: the one-day, per-strategy review and its recompute from raw fills (`dpr.py`), the per-strategy file in `signal_engine/docs/paper-monitoring/`, and the Friday weekly method (`references/weekly-report.md`, which smi-close-day section 10 uses).
Does not own: multi-window trends, sample-size rules, evidence labels and frozen rules (smi-strategy-performance-analyst, whose rules apply here), experiment-vs-control (smi-paper-strategy-evaluator), the system and close report (smi-close-day), incident detail (smi-execution-health), the register (smi-bug-tracker), fixing (smi-daily-workflow-audit, smi-resolve).
Reads from: close-day outputs under `signal_engine/reports/`, `trades.db`, `sandbox.db`. Hands off to: smi-bug-tracker (defects), smi-daily-workflow-audit or smi-resolve (fixes).

The simulated account is **sandbox** (analyzer mode). The owner says "paper", so the name stays; in report text never write "paper trading". No emojis. No unicode in log lines.

## 0. Scope and read-only rules

- Read-only for trading: no code or config edits, no restarts, no orders, no Telegram, no commits (the owner decides; see `isolated-commit`).
- The only file written is `signal_engine/docs/paper-monitoring/<DAY>-<STRATEGY>.md`, one per strategy (existing convention; layout in `references/report-template.md`). Nothing else.
- Fixes are proposals to the owner. A confirmed defect is recorded through `smi-bug-tracker` (`uv run python -m signal_engine.bugs list --all` first; `seen` for a tracked one, `add` for a new one). Hand fixing to `smi-daily-workflow-audit` or `smi-resolve`.
- Every SQLite file opens as `file:<path>?mode=ro`. Run Python from the repo root: `PYTHONPATH=. uv run python ...`. Use `git --no-optional-locks`. Never source `signal_engine/.env`, never print its values, no test suites.
- Day check: weekend or NSE holiday (`market_holidays`, type `TRADING_HOLIDAY`, in `db/openalgo.db`): say so and stop. Before 15:30 IST: state the data cut-off time in the first line.
- Strategy names: `strategy_profiles` in `signal_engine/config.yaml`. `all` = every profile that traded or signalled that day (check `trades.db` and the log, not the config alone).
- Every claim names its source. Recompute numbers; log text is not proof. Convert timestamps to IST. A missing source is `n/a`, never 0.

## 1. Collect (read, do not redo)

```bash
DAY=YYYY-MM-DD; export TMPDIR=${TMPDIR:-/tmp}
ls signal_engine/reports/ | grep "$DAY"     # eod-$DAY.md, eod-$DAY-claude-review.md, execution-health-$DAY.md, logs-$DAY.md, close-day-$DAY-status.tsv
PYTHONPATH=. uv run python -m signal_engine.analysis.pages_vs_fills --mode analyze $DAY
PYTHONPATH=. uv run python -m signal_engine.analysis --since $DAY --declined
PYTHONPATH=. uv run python -m signal_engine.analysis.evwap_early_report --day $DAY            # EVWAP-EARLY-PY only
PYTHONPATH=. uv run python -m signal_engine.analysis.breakingtrade.shadow --since $DAY         # BREAKINGTRADE(-RI) only
PYTHONPATH=. uv run python -m signal_engine.analysis.execution_health --day $DAY --format md  # when the cron file is missing
PYTHONPATH=. uv run python $TMPDIR/dpr.py $DAY --trades     # recompute and metrics; script in references/query-recipes.md
```

Read the existing outputs first: `eod-<DAY>*.md`, `execution-health-<DAY>.md`, `logs-<DAY>.md`, and `signal_engine/data/risk.db` table `risk_counters`. Check their claims that matter against the sources.

What the outputs mean (verified 2026-12-02):

- `pages_vs_fills`: the **fills** column is each strategy's gross P&L. Never use the engine's `context.pnl` (it double counts partial exits; the "engine books" info lines and `risk_counters.daily_net_pnl` are engine records, not P&L). Mismatches print `<-- MISMATCH`, `FAIL:` lines list phantom legs. Its "Estimated charges" block is the charges source (the recipe uses the same estimator).
- `signal_engine.analysis --declined`: entries with a confirmed broker fill, "broker fills the engine never sent" (above 0 = investigate), a per-strategy table. Its exit-slippage block mixes order types: not proof.
- Sources the recipe reads for you: `db/sandbox.db` `sandbox_trades` and `sandbox_orders` (status, `rejection_reason`); `signal_engine/data/trades.db` `trades`; `signal_engine/data/runner_state.db` `shadow_events` (`bar_epoch + 19800` = IST; kinds `signal`, `skip`); `db/openalgo.db` `strategy_closed_trades` (the pages' ledger, `mode='analyze'`).
- Engine log `signal_engine/logs/signal_engine_analyze_$DAY.log`: `grep -c` for `declined`, `skip`, `timeout`, `halted`, `ENTRY_HOLD`, `TRACKING BLIND`, `no stop`, `UNCONFIRMED`, `EXIT UNCERTAIN`, `unchanged for` (stale price). Read the lines behind any non-zero count.
- Spec: `signal_engine/strategy_library/`, `strategy_core/`, `validator.py`, `pipeline/`.

### Independent recompute (mandatory)

`dpr.py` rebuilds each strategy's gross P&L from raw `sandbox_trades` fills with its own average-cost netting (it does not call `pages_vs_fills.realised_from_fills`) and compares with the `pages_vs_fills` fills column and with the pages ledger. Tolerance: Rs 1.00 per strategy (the dust tolerance `pages_vs_fills` uses). A recompute-vs-`pages_vs_fills` difference above Rs 1 prints `RECOMPUTE MISMATCH` and is a BUG or EXECUTION item with both exact numbers. A page-vs-fills difference (the `pages_vs_fills` FAIL) is an item too: check the tracker first (BUG-054, phantom open legs when the untagged late square-off never closes strategy legs, matched 2026-12-02: `seen`, not a new entry).

## 2. Report (reply in chat; the per-strategy file keeps the paper-review layout, extended)

Sections in this order. Each opens with one plain sentence. File template: `references/report-template.md`.

1. **At a glance**: max 5 lines for a trader: verdict, net after charges, anything open or unprotected, the one decision, or "nothing needs attention". No ids or jargon.
2. **Account summary**: gross, charges, net; versus week-to-date and the average of the last 5 sessions (run `dpr.py` for each earlier session day, read its `ACCOUNT` line; no fills = `n/a`).
3. **All-strategies table**: entries, wins/losses, gross (fills), charges, net, best, worst, declines by reason (grouped), status `trading` or `not trading` plus the evidence-based reason (config change, filter, retired, halted, engine down).
4. **Per-strategy deep dive**: trade list (entry and exit time IST, side, fill, slippage in bps and R, exit reason); what worked, what did not; today versus the strategy's recent-5 and all-time baseline (`smi-strategy-performance-analyst` `sepa.py --strategy NAME`; else `n/a`); sample-size labels and the 20-own-session rule per `smi-strategy-performance-analyst` section 5 (state the strategy's own session count; under 20 = no tuning recommendation); exit-type mix; time-of-day and symbol concentration; best-and-worst-trade driver check (did one trade carry the day: remove it, state the sign). Label each statement `EVIDENCE` (with source) or `HYPOTHESIS`; never both in one sentence.
5. **Signal funnel**: signals -> dispatched -> declined (by reason) -> skipped by gate (shadow_events reason) -> filled. Counts must reconcile; say where they do not.
6. **Execution quality that touched P&L**: order or SL timeouts, rejected orders, late bars, stale prices while held, EXIT UNCERTAIN, duplicate or orphan stops, a symbol shared by two strategies, feed outages. Use `execution-health-<DAY>.md`, only incidents tied to a trade.
7. **Risk usage versus `config.yaml` `risk:`** (`daily_loss_limit`, `weekly_loss_limit`, `monthly_loss_limit`, `max_open_positions`, `max_trades_per_day`; a `strategy_profiles` override wins): `risk_counters` daily loss as a percent of limit x capital. Call out a limit hit or use of 80% or more. Daily is gross losses only; weekly and monthly are net (see config comments).
8. **Spec conformance**: rules the day exercised and held; rules the day did not exercise = "not checked".
9. **Cross-strategy view**: same-symbol overlaps (sibling variants on one symbol, for example ORB and ORB-PY), correlation of the day (the same symbols winning or losing across strategies is one bet, not several), concentration in one strategy or symbol (share of account gross).
10. **Market context**: only if a named source exists (cite it); else write `market regime: not available`.
11. **Clean-evidence eligibility** per strategy: not clean after a partial session, restart, operator hold, stale or missing data, or a feed outage that stopped exits. State which.
12. **Defects**: BUG / EXECUTION (HIGH / MEDIUM / LOW) and TUNING-IDEA, with tracker ids. BUG = code does not do what spec or config says (prove it with data). EXECUTION = broker, sandbox, timing, operations ("working as designed" allowed). TUNING-IDEA = sample size and overfit risk always given.
13. **Ranked recommendations**: Keep / Investigate / Fix / Optimise-proposal, ranked by INR impact then confidence. Frozen check first, per `smi-strategy-performance-analyst` section 8 (frozen = bug fixes and investigation only; no freeze record is NOT permission to change anything: write "no freeze record found" and ask the owner). Every Optimise item gives sample size and overfit risk, names the area only (no parameter values), and is never proposed from fewer than 20 own sessions.
14. **Limitations**: fills come from the sandbox price feed (live differs in slippage, queueing, rejections); charges are estimates (the `pages_vs_fills` schedule, no contract notes); samples are small; R needs a matched signal stop; no regime tag is stored; shadow reports add 4 bps per side, so name the basis when quoting them.
15. **Plain-words summary**: 4 to 8 sentences for a trader, with a Rs 1,00,000 account example (what the day made or lost after charges on that account).
15a. **HUMAN** (for the owner): plain layman summary of the work so far on this topic, everyday words, no jargon, file names, hashes or test counts, 4-8 short bullets.
15b. **LLM** (for the external reviewer): copy-ready, self-contained fenced text block. Spec: Hermes skill orchestrator-policy, references/closing-sections.md. Final decisions stay with the owner.
16. **Bottom Line** (last): plain English, 3 to 5 bullets or under 100 words: effect on trading, signals, sandbox and live; decisions needed; next steps; risk (harmless / operational / trading). No hashes, file names or test counts.

## 3. Edge cases

- **No-trade day** (engine ran, no fills): say so; still report declines, gate skips and the funnel. Not a loss, not a failure. Never invent rows; `dpr.py` prints `n/a` and exits.
- **Strategy halted** (daily-loss lockout, operator `ENTRY_HOLD`, `halted` line): quote the trigger line and time, the signals after it that were not taken, mark the day not clean.
- **Engine down**: no `signal_engine_analyze_<DAY>.log` (or empty) and no fills. Check `open-day-<DAY>.md` and `liveness-<DAY>.md` under `signal_engine/reports/`. An engine that never started is HIGH: say so, hand off to `daily-workflow-audit`, P&L sections `n/a`.
- **Partial day** (restart or outage): give the window covered, list what could not run (for example exits that never fired while the feed was dead), mark not clean.
- **Still-open positions**: symbol, side, quantity, stop state (`dpr.py` prints positions still open from fills). P&L is realised only. A position without a stop is HIGH. After 16:31 OpenAlgo is down and nothing can be redone: say so.
- **A source is missing** (no `risk_counters` row, no EXIT context, no log): `n/a` for that field, never 0.

## 4. Notes

- Weekly (Monday to Friday) method moved intact to `references/weekly-report.md`; the Friday close-day review uses it.
- `references/query-recipes.md`: the `dpr.py` script and what each printed line means. `references/report-template.md`: the per-strategy file layout.
- Validated on 2026-12-02 (after the close): every command in section 1 ran. `dpr.py` matched `pages_vs_fills` for all six strategies (difference Rs 0.0). The pages ledger differed (BUG-054).
