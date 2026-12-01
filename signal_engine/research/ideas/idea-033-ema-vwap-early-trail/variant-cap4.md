# IDEA-033 variant: EVWAP-EARLY-PY-CAP4

Paper only (Sandbox mode). Added 2026-12-01 at the owner's request. Not a promotion.

## What changes

One rule only: at most 4 positions open at a time per direction. 4 LONG and 4 SHORT may be
open together; the opposite direction never counts. The count is this tag's tracked positions
plus its entries being sent or watched after a timeout, so signals on the same bar cannot take
a fifth place. A signal over the cap is declined (stage `risk_gates`, reason "same-direction
position limit reached ..."). It is not queued and not retried.

Everything else is the EVWAP-EARLY-PY baseline: the same strategy core and default parameters,
filters, initial stop, trailing stop, no take-profit, 1% fixed-fractional sizing, `min_sl_pct`
0.004, the 14:45 time exit, universe and price band. It has its own tag, so its capital pool,
risk book, trades.db rows and P&L stay separate. The baseline's positions never count toward
the CAP4 cap, and CAP4's positions never count toward anything of the baseline's.

Where it lives: `runner.strategies.EVWAP-EARLY-PY-CAP4` (key `max_open_per_direction: 4`) and
`strategy_profiles.EVWAP-EARLY-PY-CAP4` in `signal_engine/config.yaml`; the check is in
`main._entry_passes_risk_gates`.

## Hypothesis

The 30-session analysis of the baseline's paper trades that led to this variant is not
reproduced in this folder, and its numbers are not restated here. The hypothesis under test:
holding at most 4 same-direction positions at a time gives a better result after charges than
the baseline on the same days, with fewer trades. This note records the test, not a result.

## How to compare

- Same days only: a session counts when both tags ran the whole session.
- Report gross and net (after estimated charges) separately for each tag, with the trade count
  and session count beside every figure.
- Also report the baseline's trades that CAP4 declined (decline reason above) and their gross
  and net, since the claim is about those trades.
- No minimum sample is set. Show the sample size and let the owner judge.
- Both books share one sandbox account that nets positions per symbol; read per-tag P&L from
  the engine's tag attribution, not from the account position.
