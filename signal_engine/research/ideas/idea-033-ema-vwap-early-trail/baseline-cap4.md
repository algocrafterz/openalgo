# IDEA-033 / CAP4 baseline: EVWAP-EARLY-PY (control)

FROZEN 2026-12-02

Written once. Later changes only by a dated `Addendum` section with the reason. Control rows are preserved as reported and are not recomputed.

## Experiment

| Field | Value |
| --- | --- |
| Experiment id | IDEA-033 / CAP4 |
| Variant file | `variant-cap4.md` (same folder) |
| Control strategy | EVWAP-EARLY-PY (baseline, paper ledger, `mode='analyze'`) |
| Experiment strategy | EVWAP-EARLY-PY-CAP4 (cap of 4 same-direction open positions) |
| Control config fingerprint or commit | not reported |
| Window | 2026-10-09 (first baseline trade) to 2026-12-01 (complete session, no positions open, last exit 14:45:15) |
| Sessions | 31 (individual session dates list: not reported) |
| Evaluation type for this baseline | REPLAY (simulation on the baseline ledger). Not forward paper trading. |

## Accounting basis

- Net = gross minus estimated charges. Charges are ESTIMATED from the Performance page fee schedule (REPORTED).
- Slippage model: none stated. Paper fills come from the sandbox price feed (REPORTED).
- Sizing: 1% fixed-fractional (from `variant-cap4.md`, not from the report).
- Capital / starting equity: not reported. The report states no starting equity is stored, so no percentage drawdown exists.
- Position counting in the report: 1,281 positions from 1,285 ledger rows; four positions closed in two parts, each counted as one position (REPORTED).
- Stop regime: 0.20% stop before 2026-10-28, 0.40% stop from 2026-10-28 (REPORTED).

## Assumptions (REPORTED, from the source report)

- Replay processes positions in entry-time order; same-time entries ordered by lowest ledger id.
- A position is admitted if fewer than 4 already-admitted same-direction positions are open at its entry time; otherwise it is skipped for good and never takes a slot.
- A position closing at exactly the entry time frees its slot first. Source reports 0 exact ties, so both tie conventions give identical results.
- A skipped trade is assumed to change nothing later (source flags this as a bias, see evaluations-cap4.md).
- Pending entries are not counted by the replay (the real cap counts them).
- Not captured: cycle-time effect, netting of shared symbols with the baseline, small sandbox fund changes.

## Baseline metrics (REPORTED, copied verbatim from source section 3 and 4; 31 sessions)

R figures use only trades matched to a recorded stop.

| Metric | EVWAP-EARLY-PY baseline | Tag |
| --- | --- | --- |
| Positions / rows | 1,281 / 1,285 | REPORTED |
| Skipped LONG / SHORT (baseline positions by direction) | LONG 711, SHORT 570 | REPORTED |
| Win rate | 47.55% | REPORTED |
| Profit factor (gross) | 0.89 | REPORTED |
| Average win / loss, INR | 453 / 470 | REPORTED |
| Average win / loss, R | 0.49 / -0.49 | REPORTED |
| R coverage | 1003/1285 | REPORTED |
| Expectancy per trade, gross / net INR | -31.15 / -73.98 | REPORTED |
| Expectancy, gross / net R | 0.03 / -0.02 | REPORTED |
| Total gross | -33,921 | REPORTED |
| Estimated charges | 61,145 | REPORTED |
| Total net | -95,067 | REPORTED |
| Daily net mean / median (INR) | -3,067 / -2,738 | REPORTED |
| Daily net std dev | 7,383 | REPORTED |
| Lowest / highest day | -20,302 (10-12) / +16,103 (11-25) | REPORTED |
| Positive days | 11/31 | REPORTED |
| Max drawdown, cumulative net | -110,973 | REPORTED |
| Peak open positions, either direction | 26 (median day 15) | REPORTED |
| Peak LONG / SHORT | 20 / 16 | REPORTED |
| Net without best and worst day | -90,868 | REPORTED |

Source's own earlier-total cross-check (a different window, quoted as reported): recomputed up to 11-30, 30 sessions, 1,243 rows, gross -28,119.85, estimated charges 59,422.57, net -87,542.42.

Worst 5 baseline days (REPORTED): 10-12 -20.3k; 10-21 -19.8k; 11-16 -11.6k; 11-03 -10.3k; 10-26 -9.4k.
Best 5 baseline days (REPORTED): 11-25 +16.1k; 11-12 +7.9k; 11-20 +7.1k; 11-13 +5.0k; 11-17 +3.0k.

Stability windows, baseline (REPORTED; net, daily std dev): first half 15 sessions -90.5k, 6,388; second half 16 sessions -4.5k, 7,338; before 10-28 (0.20% stop) 11 sessions -73.1k, 7,369; from 10-28 (0.40% stop) 20 sessions -22.0k, 6,781.

## Provenance

- Source: CAP4 evaluation report supplied in the Hermes Desktop chat. Store `/home/anand/.hermes/state.db`, table `messages`, id 47879, session id 20261201_233700_f46967, role assistant, 2026-12-01 23:50:29 IST. Verbatim copy: `/home/anand/.hermes/cache/scratch/cap4-report-source.md` (scratch, not in repo).
- Every number in this file is tagged REPORTED: copied from that report, not recomputed, not rounded, not fixed.
- Original replay dataset/artifact: NOT LOCATED in repo or searched history. Not independently verified. Numbers not recomputed. The report states its scratch scripts (`replay.py`, `extra.py`) were deleted.
- Report-internal note: the report gives baseline totals for two different windows (30 sessions to 11-30 and 31 sessions to 12-01). Both are kept as reported.
- Nothing here may move from REPORTED to VERIFIED without a recomputation that names its command.
