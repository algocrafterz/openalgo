---
name: smi-paper-strategy-evaluator
description: Use when asked "monthly paper experiment evaluation", "evaluate CAP4", "experiment vs control", "is the experiment improving" or "update experiment record" - "/smi-paper-strategy-evaluator [IDEA-NNN|name]". Read-only experiment-vs-control evaluation with attribution, a frozen baseline and an append-only record in the IDEA folder. General trend reports are smi-strategy-performance-analyst; one session or day is smi-daily-paper-review.
---

# Paper strategy evaluator

One run: `/smi-paper-strategy-evaluator [IDEA-NNN|experiment name] [YYYY-MM-DD cut-off]`. Default: every experiment with a `variant-*.md` file. Default cut-off: the last session with data for both arms.

This skill is thin. It does not define metrics. It does not define sample-size gates, reliability dates or evidence labels. It reuses `smi-strategy-performance-analyst` (SPA) by reference. Load that skill first.

## Scope

Owns: the monthly experiment-vs-control comparison, attribution (section 5), the verdict (IMPROVING, DETERIORATING, INCONCLUSIVE) and the baseline and evaluation records in the IDEA folder.
Does not own: metrics, sample-size gates, reliability dates, evidence labels and frozen rules (smi-strategy-performance-analyst), one-day reviews (smi-daily-paper-review), promoting or tuning a strategy (the owner).
Reads from: `signal_engine/research/ideas/idea-NNN-*/variant-*.md`, `REGISTRY.md`, the SPA output. Hands off to: the owner (the decision).

## 0. Scope and safety

- Strictly read-only for trading. Do not edit code, config, strategies, sandbox or live. Do not restart anything. Do not place, change or cancel orders.
- An evaluation never promotes, rejects, tunes or changes a strategy. A recommendation is analytical only. It needs a separate owner decision.
- The only files written are `baseline-<name>.md` (once) and `evaluations-<name>.md` (append only), in the IDEA folder, and only when the owner asks for the run.
- An evaluation of a variant is an analysis. It is not a change to the frozen control.
- Do not commit. Do not post to Telegram.
- Reuse SPA section 0 (read-only DB access, no `.env`, no invented data, no unicode in log lines, no emojis).
- Frozen-strategy rule: check memory and freeze as SPA section 8 says. A frozen strategy gets bug fixes and investigation only. No freeze record is not permission to change anything.
- If data for an arm is missing, say so and stop for that arm. Do not estimate.

## 1. Where records live

Path: `signal_engine/research/ideas/idea-NNN-<slug>/`. Per experiment:

| File | Role | Write rule |
| --- | --- | --- |
| `variant-<name>.md` | The change and the hypothesis (exists) | Read only |
| `baseline-<name>.md` | Frozen baseline | Written once |
| `evaluations-<name>.md` | Chronological log, newest at the bottom | Append only |

First pass (discovery):

```bash
ls signal_engine/research/ideas/*/variant-*.md
grep -n '| evaluating |' signal_engine/research/REGISTRY.md | grep IDEA-
```

List each experiment found and each REGISTRY entry with status `evaluating`. Do not create a new index, tracker or dashboard. First tracked experiment: `signal_engine/research/ideas/idea-033-ema-vwap-early-trail/variant-cap4.md`.

## 2. Establish the baseline

Do this once, when an experiment enters evaluation and no `baseline-<name>.md` exists. If it exists, reuse it. Never rebuild it. If a baseline exists and needs a correction, append a dated `Addendum` section. Never edit earlier text.

Required fields:

- Experiment id and the control strategy tag.
- Control config fingerprint or commit. Link the variant file.
- Date range, sessions list and count.
- Accounting basis: gross or net, charges (estimated or actual), slippage model, sizing, capital.
- Assumptions.
- Metrics: SPA output, quoted with its labels. Do not restate formulas.
- Provenance of every number (section 9).
- Artifact location, or `artifact not located`.

## 3. Freeze and preserve

- Put `FROZEN <YYYY-MM-DD>` on the first line under the title of the baseline file.
- Later changes only by a dated `Addendum` with the reason.
- Preserve the control strategy rows unmodified. Do not change the control.

## 4. Experiment versus control

1. Compare over matching sessions: same dates, same universe. A session counts when both arms ran the whole session.
2. List every session excluded in either arm and why. Use the MISSING SESSION, NO-TRADE SESSION and OTHER-MODE DAY classes of SPA section 3. Never count a MISSING SESSION as a quiet day or a loss.
3. Use the reliability start dates of SPA section 3a for each source.
4. Keep replay results (if the experiment was evaluated by replay) separate from live-paper forward results. Never pool them.
5. State the arm basis: paired same-day or unpaired.
6. If both arms share one sandbox account, read per-tag P&L from the engine tag attribution, not from the account position (see the variant file).
7. Never mix paper and live. Never sum across modes.

## 5. Attribution

Split the net difference D = net(experiment) - net(control) into parts. The two-term split is exact (activity + selection = D). The split depends on term order: weighting selection by N_e (as here) differs from weighting by N_c. State the order used.

Notation: N = trade count, a = net per trade (net P&L / N). Subscript e = experiment, c = control, o = trades in both arms (overlap).

```
D = (N_e - N_c) x a_c          term 1, activity: trade count at the control average
  + N_e x (a_e - a_c)          term 2, selection: per-trade quality difference
```

Example: N_c=10, a_c=100, N_e=6, a_e=250. D = 1500 - 1000 = 500 = -400 (activity) + 900 (selection).

Split term 2 into:

- overlap = N_o x (a_e,o - a_c,o)
- one-arm-only = N_e,only x a_e,only - N_c,only x a_c,only

Charges: restate each term with gross per trade (a_gross = a + charge per trade). Report the charge difference as its own line.

Report a table. Label each part EVIDENCE (with source) or HYPOTHESIS (SPA section 6 rules).

| Part | Measure | Label |
| --- | --- | --- |
| (a) Trade selection = term 2 | expectancy R and net per trade: overlap, and one-arm-only | |
| (b) Activity (trade count) = term 1 | trade-count effect at the control per-trade average | |
| (c) Exposure and turnover | position count, concurrency, capital time at risk | |
| (d) Charges | charge difference, separate from gross | |
| (e) Slippage and fills | fill differences, if measured | |
| (f) Residual | D minus the sum of the measured parts | |

- Parts (a), (b), (d), (e) add to D. Part (c) is descriptive only. It is not added.
- (f) must be 0 when all parts are measured. Otherwise it equals the unmeasured parts.

- If a part cannot be measured, write `n/a - not measurable`. Never write 0.
- Removed-trades test (where a cap or filter applies): sum the P&L of trades in the control that are not in the experiment. Net negative means the rule removed losers. Net positive or within +-1 trade of zero means it removed gains or just removed trades. State the count and the gross and net of the removed trades.
- Paired-day comparison: daily net difference per matching session. Report the median and the spread. Add a sign test only when matching sessions are 20 or more (SPA section 5 rule 3). Otherwise write `uncertainty not estimated`.
- No Sharpe or Sortino unless SPA allows it (SPA section 10).
- A favourable result is never proof of an edge.

## 6. Verdict

Give exactly one of: IMPROVING, DETERIORATING, INCONCLUSIVE (experiment against control).

The window is the full matching-session period. IMPROVING or DETERIORATING only if all of these hold:

1. Net P&L difference, per-trade expectancy and paired-day median agree in direction. A zero or n/a metric counts as not agreeing.
2. Both arms have at least 20 matching sessions and at least 20 trades over that period (SPA section 5 rules 2 and 3).

Otherwise INCONCLUSIVE. This gate overrides the `no minimum sample` text of the variant file. The 10-point and 25% trend thresholds of SPA are not used here.

Also give:

- Dominant source of difference: trade selection, activity (trade count), exposure, cost saving, mixed or unknown.
- Confidence: LOW, MEDIUM or HIGH, with the reason.
- More sample needed: yes or no. If yes, the number of sessions needed to reach 20 own sessions of the experiment arm.
- Data-quality concerns.
- Predictions check: each prediction recorded earlier (variant file or earlier entries) as hit, miss or not yet testable.

The verdict does not promote, reject or tune.

## 7. Evaluation record entry

Append to `evaluations-<name>.md`. Never overwrite or edit earlier entries.

```
## Evaluation <YYYY-MM-DD>

Evaluator / run id:
Data period and sessions N:     (matching sessions; excluded sessions and why)
Provenance:                     VERIFIED by this run (command/source) or REPORTED from <source>
Metrics, experiment vs control: table, SPA labels, sample size beside each figure
Attribution:                    table from section 5; state the term order
Removed-trades test:           trades in control not in experiment: count, gross, charges, net, winners vs losers
Predictions check:              hit / miss / not yet testable, each one
Limitations:                    section 10 items that apply
Verdict:                        IMPROVING | DETERIORATING | INCONCLUSIVE
                                dominant source; confidence + reason; more sample needed + number;
                                data-quality concerns
Open questions / next trigger:  monthly, or after N sessions
```

## 8. Monthly workflow

1. Find the record (section 1). If no baseline exists, do section 2 first.
2. Read the baseline and the last evaluation entry.
3. Run SPA (mode paper, cut-off date), then read the rows for the control and experiment strategy tags.
4. Compare on matching sessions (section 4).
5. Attribute the difference (section 5).
6. Check the predictions (section 6).
7. Append the entry (section 7), only if the owner asked for the run.
8. Reply in chat with a summary, then User action required, HUMAN, LLM and the Bottom Line.

If a prior evaluation is REPORTED only, do not call it verified. Re-verification is optional and must be labelled VERIFIED with its command.

## 9. Provenance rule

- Tag every number in a record: REPORTED (copied from a named source, not recomputed) or VERIFIED (recomputed in this run, with the command).
- A missing original artifact is recorded as `artifact not located`. Never reconstruct it.
- Do not move a number from REPORTED to VERIFIED without recomputing it.

## 10. Limitations and reply format

Every record and reply states the limits that apply. Include SPA section 10 limits, plus:

- Experiment arms may share one sandbox account that nets positions per symbol. Per-tag attribution is needed.
- Small samples: the verdict is often INCONCLUSIVE. That is a valid result.
- Parts interact. The residual is not an error bound.
- Several looks at the same experiment (monthly) raise the chance of a false positive. Do not stop the experiment, or choose a result, because one month looks good.

HUMAN and LLM sections go before the Bottom Line; spec in Hermes orchestrator-policy references/closing-sections.md.

Bottom Line: same format as SPA section 9. Include the verdict and the decision needed from the owner.
