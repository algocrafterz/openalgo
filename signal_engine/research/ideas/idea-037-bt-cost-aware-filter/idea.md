---
id: IDEA-037
title: BreakingTrade cost-aware entry filter, forward evaluation
stage: inbox
research_state: active
strategy_category: Breakout
strategy_tags: [breakingtrade, cost-aware, filter, forward-test, pre-registered]
horizon: intraday
source:
  type: self
  author: Owner
  ref: owner decision 2026-12-02 (offline evaluation of a frozen feature; BT and RI unchanged)
  captured: 2026-12-02
summary: Test, on fresh forward sandbox sessions only, whether skipping BT and RI positions whose planned TP1 reward is small relative to planned charges plus synthetic slippage would have raised net P&L. Offline and read-only. Nothing trades differently. The rules, cutoffs and verdict logic are frozen in PREREG.md.
analysis_doc: research/ideas/idea-037-bt-cost-aware-filter/PREREG.md
revisit_when: The pre-registered 20-session checkpoint is reached and the verdict is recorded, the 2027-03-31 deadline passes, or the owner withdraws the study.
last_reviewed: 2026-12-02
---

# IDEA-037 - BreakingTrade cost-aware entry filter, forward evaluation

## Idea

A feature = planned TP1 gross reward in INR divided by planned charges plus synthetic
slippage in INR. A low value means costs eat most of the planned reward. The study asks
whether removing positions below a frozen cutoff improves net P&L on sessions that were
not used to choose the cutoff. The full frozen specification is `PREREG.md` in this folder.
That file is committed once and never edited. This file records status only.

The hypothetical "IDEA-036" in `signal_engine/docs/BREAKINGTRADE-RESEARCH-RESULTS.md` is
unrelated to this idea.

## Files

- `PREREG.md`: frozen protocol, cutoffs, pins, verdict rules.
- `frozen.json`: machine-readable copy of the frozen values.
- `forward_eval.py`: the offline, read-only evaluation (`--help` for the flags).
- `golden/feature_positions_golden.csv`: 233 historical positions (Phase 2) used as the
  regression check for the feature and the two P&L bases.
- `golden/legs_golden.csv`: the 246 ledger legs of those positions, for an offline recompute
  of B2 and B3 (both golden CSV files are ignored by `.gitignore` and need `git add -f`).
- Test: `signal_engine/tests/test_idea037_forward_eval.py`.

## Pins

The script checks the fee schedule files and the cost estimator against the pinned values
at every run and refuses to run if they differ. A later fee-schedule or estimator change
therefore makes the script refuse, and the pin-dependent tests skip (they do not fail).
The estimator pin is an AST fingerprint, so a Python version change can also move it.
Re-registration of the pins would be a new, dated deviation, not an edit of `PREREG.md`.

## Decision log

- 2026-12-02: Pre-registration written. BT and RI stay frozen. No engine, poller, config or
  strategy change. Evaluation starts at the first session whose open is after the commit time
  of `PREREG.md`, determined after that commit exists (see PREREG.md section 5).
