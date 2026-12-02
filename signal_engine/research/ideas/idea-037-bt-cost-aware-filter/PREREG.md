# IDEA-037 pre-registration: BreakingTrade cost-aware entry filter, forward evaluation

Once this file is committed it is never edited. Any later change is a new dated section at the
end, titled "Deviation", and is reported with the verdict.

Formula version: `feature_v1`. Evaluation protocol version: `fwd_eval_v1`.

Note on the number: a hypothetical "IDEA-036" appears in
`signal_engine/docs/BREAKINGTRADE-RESEARCH-RESULTS.md`. It is unrelated to this study.

## 1. Purpose and hypothesis

Purpose: find out, on sessions that were not used to choose the cutoffs, whether a cost-aware
feature would have separated BreakingTrade (BT) and BreakingTrade-RI (RI) positions that lose
net of costs from the ones that do not.

Hypothesis (research only, not a trading rule): positions whose planned TP1 gross reward is
small relative to their planned charges plus synthetic slippage have lower net P&L than the
rest, so removing them would have raised net P&L.

Nothing trades differently. BT and RI stay frozen. This study changes no engine, poller,
configuration, strategy, risk or order code. It reads databases read-only and writes only
report files outside the repository databases. A PASS verdict is not an instruction to
filter. Any filter would be a separate, owner-approved change with its own plan.

## 2. Frozen feature

For one position (section 4):

    plan_reward_inr = abs(planned_tp1 - signal_entry) * qty
    plan_charges    = estimate_trade_cost(exchange NSE, product MIS, broker flattrade,
                        direction = entry-row direction, entry_price = signal_entry,
                        exit_price = planned_tp1, closed_quantity = qty)
                      (2 orders; round trip; INR; rounded to 2 decimals by that function)
    plan_slip       = 2 * 0.0004 * signal_entry * qty        (8 bps of entry notional, INR)
    FEATURE         = plan_reward_inr / (plan_charges + plan_slip)      (no unit)

Field sources (signal DB `signal_engine/data/trades.db`, table `trades`, the executed ENTRY row
of the position): `signal_entry` = column `entry`; `planned_tp1` = column `tp`; `qty` = column
`quantity`; `direction` = column `direction` (LONG or SHORT). The stop (`sl`) is not used.

`estimate_trade_cost` is `services.strategy_trade_enrichment.estimate_trade_cost`. The script
calls it and never copies it. See section 3 for how the implementation and the schedule are
pinned.

A position is kept when FEATURE >= cutoff and removed when FEATURE < cutoff. FEATURE equal to
the cutoff is kept.

## 3. Frozen cutoffs, charge schedule and estimator pin

Cutoffs (used exactly as written, 4 decimals):

| Strategy | 20% cutoff | 30% cutoff |
| --- | --- | --- |
| BT | 11.7773 | 13.9127 |
| RI | 12.4620 | 13.7361 |

Provenance: the 20% and 30% quantiles (numpy default linear interpolation) of FEATURE over the
174 BT positions (2026-09-25 to 2026-12-01) and 59 RI positions (2026-10-28 to 2026-12-01) in
the Phase 2 study. Full-precision values, for provenance only: BT 11.777272556719383 and
13.912729669555075; RI 12.462005370478849 and 13.736132897653636. The rule and the script use
the 4-decimal values above. The cutoffs are in-sample. They are never recalculated, tuned or
replaced on forward data.

Cost assumption: charges follow the existing schedule (Flattrade, NSE, MIS: brokerage 0, STT
0.025% on sell, exchange transaction 0.00307%, SEBI, stamp duty, GST 18% on taxed lines) plus
synthetic slippage of 8 bps of entry notional. The slippage is an assumption. The sandbox fills
at last traded price, so no measured slippage exists.

### 3.1 Dependency chain of the feature and of B2

    feature (plan_charges) -> estimate_trade_cost
        -> _schedule_for -> portfolio.costs.india_intraday (schedule object, .charge)
        -> _dp_charge    -> portfolio.broker_fees.fees_for  (only for CNC; returns 0 for MIS)
    B2 charges -> estimate_trade_costs
        -> estimate_trade_cost (as above)
        -> _schedule_for, _entry_order_charge, _dp_charge

Everything outside `services/strategy_trade_enrichment.py` that these functions reach lives in
`portfolio/costs.py` (schedules, `india_intraday`, `india_delivery`, the charge arithmetic) and
`portfolio/broker_fees.py` (per-broker fees). Both files are pinned by file hash. No module
constant of `services/strategy_trade_enrichment.py` is used by these functions.

### 3.2 Pin 1: schedule files

SHA-256 of `portfolio/costs.py` and of `portfolio/broker_fees.py` after replacing CRLF with LF.
A raw `git hash-object` of the working file is not used because it depends on the checkout's
line endings: on the registration machine the working copy of `portfolio/costs.py` has CRLF and
hashes to `626f754d...` while the committed blob is `311a226d...`.

- `portfolio/costs.py` sha256 (LF): `de4676850c9844b679946f97f478a4a0e4b6757fe9632537afe748aaf495656f`
- `portfolio/broker_fees.py` sha256 (LF): `fd462ea297863a569b98a6d44b14db76810b6fa6bf56596b7a98d35cee16cf59`
- git blob (HEAD, informational) `portfolio/costs.py`: `311a226de85436858ab132f7cbe6f7e46421f85b`
- git blob (HEAD, informational) `portfolio/broker_fees.py`: `64eaf4e7d5872b85f939e7ff8dd140e872d64f28`

### 3.3 Pin 2: estimator implementation, function level

A whole-file hash of `services/strategy_trade_enrichment.py` is not used. That module holds
about 40 unrelated functions (reports, excursions, breakdowns) that change often, so a file
hash would stop the evaluation for edits that cannot change a charge. The pin is a fingerprint
of exactly the code that computes the charge.

Design: parse the module source (`ast.parse`, after CRLF to LF and trailing whitespace strip)
and hash `ast.dump` (no line numbers, docstrings removed) of these five functions:
`_schedule_for`, `_dp_charge`, `estimate_trade_cost`, `_entry_order_charge`,
`estimate_trade_costs`. Also hash the module-level `from ... import` statements, reduced to the
names `fees_for`, `india_delivery`, `india_intraday`, because re-pointing an import would change
behaviour without touching a function body. The fingerprint is the SHA-256 of the sorted
`name:hash` lines.

Why an AST dump and not the raw function text: comments, blank lines, quote style, wrapping
and docstring edits cannot change a charge, so they must not stop the study. Any change to an
expression, constant, call, argument or control flow does change the dump. Limit: `ast.dump`
output can differ between Python minor versions. A Python upgrade can therefore move the value
without any code change. That makes the script refuse, which is the safe direction. The golden
charge values (Pin 3) are version independent and then tell the owner whether behaviour
moved. The registration used Python 3.12.

Stability proof recorded at registration: the fingerprint computed on the working-tree file
and on the committed HEAD version of the file (loaded from `git show HEAD:...`) is the same
value, although the two files differ byte for byte (another session had an uncommitted edit to
`timeout_rate` in the working copy). A test repeats this check, and a second test shows that
an edit to an unrelated function does not move the value while an edit inside
`estimate_trade_cost` does.

Registered fingerprint: `39548c46f12b626fb919f31d1f6197ba3320ca76c0b92e81c010fd05eba44800`.
Parts: `_schedule_for` cfe32cb61880685b..., `_dp_charge` 54f21f4c286f3b0b...,
`estimate_trade_cost` f151a5a33b7d3da9..., `_entry_order_charge` c25fb91b8d5c5e4d...,
`estimate_trade_costs` 45cf613ec805ce34..., import `portfolio.broker_fees` 8f67aef4c5ee0c53...,
import `portfolio.costs` 1a417d43ddd7778c... (first 16 hex digits).

### 3.4 Pin 3: golden charge values

- `plan_charges(signal_entry, planned_tp1, qty, direction)`:
  (100.0, 101.0, 100, LONG) = 3.58; (1000.0, 990.0, 50, SHORT) = 17.71;
  (2500.5, 2540.0, 35, LONG) = 31.45; (450.0, 441.25, 200, SHORT) = 31.82;
  (5000.0, 5100.0, 20, LONG) = 36.06.
- Breakdown, Rs 1,00,000 buy and Rs 1,00,000 sell, 2 orders: brokerage 0.00, STT 25.00,
  exchange 6.14, SEBI 0.20, stamp duty 3.00, GST 1.1412, total 35.4812.

All three pins run at the start of every evaluation. If any differs, the script refuses to run.
The `--allow-schedule-drift` flag lets it run and stamps every output "SCHEDULE DRIFT". A
drifted run is reported as a deviation and is not used for the verdict unless the owner
accepts it in writing.

The pins are a runtime refusal of this script only. They are not a repository-wide gate. A
later change to the fee schedule (`portfolio/costs.py`, `portfolio/broker_fees.py`) or to the
estimator functions makes the script refuse to run, and the unit tests that need the live code
to match the pins (end-to-end runs that expect success, direct checks of the live pins) skip
with a stated reason instead of failing. The tests that build their own modified copies and
assert refusal, drift stamping and the fingerprint rules still run. The fingerprint is an AST
dump, so a Python version change can also move it (see Pin 2). When the pins match, no test
skips.

## 4. Population and unit

Source tables (all read-only): ledger `strategy_closed_trades` in `db/openalgo.db`; signal rows
`trades` in `signal_engine/data/trades.db`; `market_holidays` in `db/openalgo.db`. The BT
alerts DB is not needed.

Unit: one position = all ledger rows (exit legs) with the same strategy, `trade_date`, symbol
and `mode`. Strategies: `BREAKINGTRADE` (BT) and `BREAKINGTRADE-RI` (RI).
`BREAKINGTRADE-WATCHLIST` is a different strategy and is excluded.

Executed means the position has at least one ledger row. A signal row with status SUCCESS and no
ledger row is not a position (it is reported). A TIMEOUT entry row counts only when a ledger row
for the same strategy, date and symbol confirms execution. A TIMEOUT row with no ledger row is
reported as `timeout_unconfirmed`. Only executed positions are analysed. Declined and
unexecuted signals are never added, ranked or simulated.

Entry row selection: the SUCCESS or TIMEOUT row with direction LONG or SHORT for the same
strategy, date, symbol and mode. If there are several, prefer the SUCCESS row whose `fill_price`
equals the first ledger entry price; otherwise take the one closest in time to the first ledger
leg. The case is flagged `multi_entry_candidates` (informational, not an exclusion).

Position net P&L, per basis (unit INR):

- B1 (gross, reported only): sum of ledger `realized_pnl` over the legs.
- B2 = B1 minus estimated charges. Charges are
  `services.strategy_trade_enrichment.estimate_trade_costs` over the ledger legs: actual
  ledger fill prices and leg quantities, the entry brokerage counted once per position.
- B3 = B2 minus synthetic slippage: 2 x 0.0004 x the realised entry notional of the whole
  position (sum of ledger `entry_price` x leg quantity), computed once per position. The
  Phase 2 file rounded the slippage per leg to 2 decimals, so B3 here can differ from the Phase 2
  value by less than 0.01 INR per position. B2 matches Phase 2 to 1e-9.

## 5. Forward window, fresh sessions, start rule

Data used to freeze the cutoffs ends with the 2026-12-01 session. Nothing on or before that
session counts.

A session is a weekday that is not a `TRADING_HOLIDAY` in `market_holidays`.

Start rule: the first session whose NSE regular open (09:15 IST on that date) is strictly after
the committer timestamp of the commit that first adds this file. Reason: no signal for a
session can exist before its open, so such a session cannot have been seen when the rules were
fixed, while a session that was already open at commit time may have been seen in part.
The start session is determined AFTER that commit exists. It is not written in this file and
not in `frozen.json`. The script takes `--start` and computes the rule itself. It reads the
commit with `git log --diff-filter=A` on this file, or takes `--commit-ts`. It records the
commit and its timestamp in the report. It refuses a `--start` earlier than the rule start
unless `--allow-early-start` is given, and then stamps the report "INVALID FOR PREREG
EVALUATION". A later `--start` is accepted and reported as a deviation. A rebase or
cherry-pick rewrites the committer timestamp. If that happens, the operator passes the
original timestamp with `--commit-ts` and the report shows both.

A fresh qualifying session is a session on or after the start session with at least one
executed BT position that passes the exclusions in section 6. The sample is the first 20
qualifying sessions in date order. Sessions after the 20th are not used. The evaluation runs
once, at the 20-session checkpoint.

Calendar deadline: 2027-03-31. If 20 qualifying sessions do not exist on or before that date,
the verdict is NOT EVALUATED. Before that date, fewer than 20 qualifying sessions is "not yet
evaluable", and the report shows progress. No verdict is issued early. No extension of the
sample.

Non-qualifying days are listed in the report with a reason, never silently dropped: holiday;
`missing` (no engine evidence: no ledger row, no `trades.db` row of any strategy dated that
day, and no non-empty engine log `signal_engine/logs/signal_engine_<mode>_<date>.log` of any
mode name, that is `analyze`, `live` or `unknown`: unknown, not zero); `quiet` (engine ran,
that is any of those evidence items exists, but no executed BT position); `excluded_only` (BT
positions exist and all are excluded). `market_holidays` may not list every year. When it has
no row for the year of a `missing` day, the report adds the deviation note "holiday calendar
does not cover this date" instead of implying an outage. The class stays `missing`.

RI is evaluated on the same 20-session window. RI positions on other dates are ignored.
Sessions in the window with no RI position contribute a zero difference to the RI statistic.

Checkpoint closing (clarification of how the checkpoint is read; it changes no cutoff, basis,
window rule, PASS, ABANDON or INCONCLUSIVE rule): the checkpoint is evaluated only after the
day of the 20th qualifying session has fully ended. A run whose date (IST) is on or before the
date of the 20th qualifying session has the state "PENDING CLOSE", at any time of that day and
whether or not every position seen so far is closed, because a session still in progress can
add positions or ledger rows. A run on a later date has the state "EVALUATED". The strictly
later date is the stricter of the two readings considered (a later date, or 15:30 IST on the
same day plus a complete ledger), so it is the one used. The count of SUCCESS entry rows of
that session without a ledger row is reported beside the result but does not change the state.
The run is repeated on a later day with the same window. This adds no session.

Protocol deviations to report: any change to BT or RI rules, configuration or the engine that
changes entries, exits, sizing or order handling inside the window, and any engine outage
inside the window. The report lists the commits touching those paths in the window and the
`missing` days. This study does not stop for them. It reports them.

## 6. Exclusions

Each exclusion has a detector. Excluded positions are written to `excluded_positions.csv` with
their flag, their B2 and B3 and their FEATURE (if computable), and are summarised separately.
They are in neither the baseline nor any kept set. A position with several flags is counted
once, under its first flag in this order.

| Flag | Detector |
| --- | --- |
| `ledger_unmatched` | no entry row found for the position |
| `other_mode` | ledger `mode` is not `analyze` |
| `imputed_qty` | entry-row `quantity` is null or 0 (feature would need an invented quantity) |
| `feature_inputs_missing` | `entry` or `tp` is null, or equal to each other |
| `closed_outside_session` | any leg `closed_at` is null, after 15:30:00 on `trade_date`, or on a later date (post-market back-write, overnight carry, late reconciliation) |
| `ledger_direction_conflict` | a ledger leg direction differs from the entry row direction |
| `qty_mismatch` | sum of ledger leg quantities differs from the entry-row quantity |
| `duplicate_leg_suspect` | a 2-leg position with a leg whose `opened_at` is null and a quantity mismatch (the INFY 2026-09-25 pattern) |

Reported, not excluded: `multi_entry_candidates`, `entry_timeout_ledger_confirmed`,
`broker_not_flattrade` (B2 then uses that broker's schedule; the feature still uses Flattrade).

Historical check (not forward evidence): on 2026-09-25 to 2026-12-01 these detectors flag 4
positions (TCS, HCLTECH, INFY and PHOENIXLTD, all on 2026-09-25, all with ledger `closed_at`
16:18:03 or later; each has `closed_outside_session` as its first flag, and INFY also has
`qty_mismatch`, `ledger_direction_conflict` and `duplicate_leg_suspect` as secondary flags). They are excluded from the primary analysis and reported separately. That
leaves 229 of 233 (BT 170, RI 59). The INFY 2026-09-25 position has entry-row quantity 90 and
ledger quantity 180; the feature uses the entry-row quantity 90 (10.863484), and the Phase 2
file used 180 (10.864005). The golden file keeps the Phase 2 row. The test uses 90 for it.

## 7. Statistic

Per strategy S in {BT, RI}, basis b in {B2, B3}, cutoff c in {20%, 30%}, session d in the
window of N = 20 sessions:

    base_d(S,b) = sum of b over all primary-population positions of S in session d
    kept_d(S,b,c) = sum of b over those positions with FEATURE >= cutoff(S,c)
    diff_d(S,b,c) = kept_d - base_d = minus (sum of b over the removed positions in session d)

The forward baseline is every executed, non-excluded position of S in the window, unfiltered.

    total(S,b,c) = sum over d of diff_d          (the point estimate, INR)

Total differences are used, not means. A cutoff "improves" a basis when its total is strictly
greater than 0. A total of exactly 0 (including the case that no position was removed) is not
an improvement. It counts as non-positive for ABANDON.

Sample sizes reported beside every number: sessions N, positions in baseline, positions removed,
positions kept, and the basis (B2 or B3).

## 8. Bootstrap

Session-clustered, paired. The unit resampled is the session, with its `diff_d` as the single
paired value.

- 10,000 draws; `numpy.random.default_rng(20261202)`, re-created for every
  (S, b, c, variant) cell so results do not depend on cell order.
- One call per cell: `idx = rng.integers(0, n, size=(10000, n))`; each draw's statistic is the
  sum of `diff[idx]` over its row, in INR. Sessions are ordered by date first.
- Reported: point estimate (the total), 5th and 95th percentile (`numpy.percentile`, linear
  interpolation), and the share of draws above 0.
- "All sessions" variant: all N sessions (information).
- "Drop best baseline session" variant (gating): drop the one session with the highest
  `base_d` for that strategy and that basis (ties: the earliest date), then bootstrap the
  remaining N-1. The removal is done per basis: B2 cells drop the B2-best session and B3 cells
  drop the B3-best session.
- "Drop top diff session" variant (information only, not gating): drop the session with the
  largest positive `diff_d`, if any.

## 9. Verdict rules

The verdict is decided per strategy. The primary verdict is BT. RI is reported with the same
rules as a secondary result.

PASS (per strategy): all four combinations (20% and 30% cutoffs on B2 and B3) have strictly
positive totals AND positive 5th percentile of the "drop best baseline session" bootstrap.

ABANDON: at the 20-session checkpoint all four totals are less than or equal to 0.

Otherwise INCONCLUSIVE. No extension of the sample, no retuning, no extra variants.

If 20 qualifying sessions are not reached by 2027-03-31, the verdict is NOT EVALUATED.

RI positions are a subset of BT positions (59 of 59 historically, same day, symbol and side),
so RI agreement is not independent confirmation. BT and RI are reported separately.

## 10. Limitations

- Slippage is synthetic. The sandbox fills at last price. A real fill would differ.
- The cutoffs are in-sample on 233 positions. They are the best case for the feature, not an
  honest estimate. The forward test is the honest one.
- Small n. 20 sessions is about 100 BT positions and fewer RI positions. Session-level
  bootstrap with 20 clusters is wide. INCONCLUSIVE is the expected outcome for a modest effect.
- Multiple looks. Eight cells (2 strategies x 2 bases x 2 cutoffs) are produced. PASS needs
  four BT cells to hold together, which limits but does not remove the chance of a lucky pass.
  No p-value is claimed.
- Executed positions only. The filter's effect on unexecuted or declined signals, and any
  change in order flow (a removed position frees capacity or margin for others), is not
  modelled. A real filter could change what is executed next.
- BT and RI share the same dispatch and the same market days. They are not independent.
- Ledger and sandbox only. No live fills.
- Estimated charges, not broker contract notes.

## 11. Nothing trades differently

This study adds no import into, and no call from, the signal engine, the BreakingTrade poller,
the strategy host, the risk code or any order path. It opens `trades.db` and `openalgo.db`
with `mode=ro`. Its output directory is named by the operator and the script refuses one inside
`db/` or `signal_engine/data/`.

## 12. Files

Folder `signal_engine/research/ideas/idea-037-bt-cost-aware-filter/`: `idea.md` (status),
`PREREG.md` (this file, frozen), `frozen.json` (cutoffs, seed, window rule, schedule and
estimator pins, golden values: machine-readable copy of sections 2, 3, 5, 8 and 9),
`forward_eval.py` (the evaluation), `golden/feature_positions_golden.csv` (233 historical
positions with FEATURE, B2, B3) and `golden/legs_golden.csv` (the 246 ledger legs of those
positions, with per-leg quantity, prices, gross P&L and estimated charge, so B2 and B3 can be
recomputed without a database). Both golden files are ignored by `*.csv` in `.gitignore` and
are added with `git add -f`. Test: `signal_engine/tests/test_idea037_forward_eval.py`.

Outputs of a run, in the directory given by `--out`: `positions.csv`, `excluded_positions.csv`,
`sessions.csv`, `per_session_diff.csv`, `results.csv`, `bootstrap.csv`, `report.md`,
`report.json`.
