# IDEA-033 / CAP4 evaluations

Append-only log, newest at the bottom. Never edit earlier entries. Baseline: `baseline-cap4.md`. Variant: `variant-cap4.md`.

## Evaluation 2026-12-01 (report date; recorded 2026-12-02)

Evaluator / run id: CAP4 replay report supplied in Hermes Desktop chat (state.db messages id 47879, session 20261201_233700_f46967, 2026-12-01 23:50:29 IST). Recorded by a Hermes subagent on 2026-12-02 as a transcription. No evaluation was run by the recorder.

Evaluation type: REPLAY (simulation on the baseline paper ledger). This is NOT a live paper forward result and must never be pooled with one.

### Data period and sessions

- Window 2026-10-09 to 2026-12-01 (cut-off is a complete session, no positions open).
- Sessions: 31. Ledger rows 1,285, positions 1,281.
- Arm basis: paired same-day (CAP4 replay is derived from the baseline's own trades). Sessions excluded: none reported.
- CAP4 live paper sessions: 0. The report found 0 CAP4 rows anywhere; the engine log shows the CAP4 runner started at 21:50 IST on 2026-12-01 with 0 cycles. Report says first live paper session will be 2026-12-02.
- Reliability start dates (SPA section 3a): not checked in the report.

### Provenance

All numbers below are REPORTED from the source above. Not recomputed. Original replay dataset/artifact: NOT LOCATED in repo or searched history; not independently verified; numbers not recomputed. The report states a second independent method (pandas event sweep) picked the identical admitted set and gave gross -17,253.90, charges 39,951.89, net -57,205.79 (REPORTED, also not re-run here).

### Metrics, baseline vs CAP4 replay (REPORTED, 31 sessions)

R figures use only trades matched to a recorded stop.

| Metric | Baseline | CAP4 simulation | Tag |
| --- | --- | --- | --- |
| Positions / rows | 1,281 / 1,285 | 802 / 806 (479 skipped, 37.4%) | REPORTED |
| Skipped LONG / SHORT | - | 285 of 711 (40%) / 194 of 570 (34%) | REPORTED |
| Win rate | 47.55% | 48.64% | REPORTED |
| Profit factor (gross) | 0.89 | 0.91 | REPORTED |
| Average win / loss, INR | 453 / 470 | 465 / 492 | REPORTED |
| Average win / loss, R | 0.49 / -0.49 | 0.50 / -0.52 | REPORTED |
| R coverage | 1003/1285 | 621/806 | REPORTED |
| Expectancy per trade, gross / net INR | -31.15 / -73.98 | -26.29 / -70.97 | REPORTED |
| Expectancy, gross / net R | 0.03 / -0.02 | 0.03 / -0.02 | REPORTED |
| Total gross | -33,921 | -17,254 | REPORTED |
| Estimated charges | 61,145 | 39,952 | REPORTED |
| Total net | -95,067 | -57,206 | REPORTED |
| Daily net mean / median | -3,067 / -2,738 | -1,845 / -2,072 | REPORTED |
| Daily net std dev | 7,383 | 4,795 | REPORTED |
| Lowest / highest day | -20,302 (10-12) / +16,103 (11-25) | -14,961 (10-12) / +10,084 (11-25) | REPORTED |
| Positive days | 11/31 | 9/31 | REPORTED |
| Max drawdown, cumulative net | -110,973 | -67,711 | REPORTED |
| Peak open positions, either direction | 26 (median day 15) | 8 (every day) | REPORTED |
| Peak LONG / SHORT | 20 / 16 | 4 / 4 | REPORTED |
| Net without best and worst day | -90,868 | -52,329 | REPORTED |

Worst 5 baseline days, baseline vs CAP4 (REPORTED, thousands INR): 10-12 -20.3k vs -15.0k; 10-21 -19.8k vs -6.7k; 11-16 -11.6k vs -7.3k; 11-03 -10.3k vs -7.5k; 10-26 -9.4k vs -6.5k.
Best 5 baseline days, baseline vs CAP4 (REPORTED): 11-25 +16.1k vs +10.1k; 11-12 +7.9k vs +4.4k; 11-20 +7.1k vs +6.2k; 11-13 +5.0k vs +1.7k; 11-17 +3.0k vs +3.3k.
Cap applied on all 31 days (REPORTED), so a no-cap-day comparison cannot be made.

Stability windows (REPORTED; base net, CAP4 net, base std dev, CAP4 std dev):

| Window | Base net | CAP4 net | Base std dev | CAP4 std dev |
| --- | --- | --- | --- | --- |
| First half, 15 sessions | -90.5k | -53.7k | 6,388 | 4,228 |
| Second half, 16 sessions | -4.5k | -3.5k | 7,338 | 4,843 |
| Before 10-28 (0.20% stop), 11 sessions | -73.1k | -42.9k | 7,369 | 4,669 |
| From 10-28 (0.40% stop), 20 sessions | -22.0k | -14.3k | 6,781 | 4,587 |

Neighbour caps, in-sample sensitivity only, not a tuning signal (REPORTED):

| Cap | Positions | Gross | Estimated charges | Net | Daily std dev | Max drawdown |
| --- | --- | --- | --- | --- | --- | --- |
| 3 | 661 | -12.8k | 33.1k | -45.9k | 3,759 | -54.6k |
| 4 | 802 | -17.3k | 40.0k | -57.2k | 4,795 | -67.7k |
| 5 | 913 | -17.4k | 45.6k | -63.1k | 5,538 | -74.8k |

Report's reading: the result follows trade count in a straight line.

### Attribution

Source's own analysis, copied as reported. The skill's formula split (activity / selection) was not computed by the source and is not computed here.

| Part | Measure | Result | Label / tag |
| --- | --- | --- | --- |
| (a) Trade selection | skipped (removed) positions vs admitted | Skipped 479: gross -16,667, win rate 45.7%, average -34.8 per position. Admitted 802: win rate 48.5%, average -21.5. Skipped positions slightly worse than admitted. | EVIDENCE, REPORTED |
| (a) Selection vs chance (random-drop test) | same number dropped at random each day, 10,000 times | Average kept gross -23,582 (5-95% range -41,110 to -6,108). CAP4 gross -17,254 beats only 72% of random draws (p = 0.28). Report: selection no better than chance. | EVIDENCE, REPORTED |
| (a) Selection by side | skipped gross by direction | Skipped LONG gross -19,119; skipped SHORT gross +2,452. | EVIDENCE, REPORTED |
| (a) Selection by period | skipped gross around the 10-28 stop change | Since 10-28 skipped gross +4,011 (whole net gain from cap +7.7k is saved charges, about 11.7k, partly offset by gross given up). Before 10-28 skipped gross -20,678; the gross gain came entirely from before 10-28. | EVIDENCE, REPORTED |
| (b) Fewer trades / lower activity | trade-count effect | Positions cut from 1,281 to 802 (479 skipped, 37.4%). Report: net gain comes from trading less while gross expectancy is negative; cut in daily std dev (0.65x) is about the same as trade-count cut (0.63x), so mostly a smaller book. Formula split (N_e - N_c) x a_c: n/a - not measured. | EVIDENCE, REPORTED |
| (c) Exposure and turnover | concurrency | Peak open positions 26 (median day 15) vs 8 (every day); peak LONG/SHORT 20/16 vs 4/4. Skip rate by entry hour: 09h 49%, 10h 40%, 11h 33%, 12h 23%, 13h 30%, 14h 23%. Capital time at risk: n/a - not measured. | EVIDENCE, REPORTED |
| (d) Charges | charge difference separate from gross | Baseline charges 61,145 vs CAP4 39,952; gross -33,921 vs -17,254. Report: net gain is mostly saved charges. Charge difference itself not stated by the source. | EVIDENCE, REPORTED |
| (e) Slippage and fills | fill differences | n/a - not measured | - |
| (f) Residual | unexplained remainder | n/a - not measured | - |

Removed-trades test (REPORTED): 479 baseline positions not admitted by CAP4; gross -16,667; net of removed trades: not reported (only the gross, win rate and average per position are given). Gross is negative, so the cap removed mostly losing trades before charges, but the random-drop test shows this is not better than chance.

Overlapping vs one-arm-only expectancy R: not reported. Paired-day median of daily net differences: not reported (only each arm's own daily median is reported).

### Statistical results (REPORTED)

Bootstrap: sessions resampled as pairs, 10,000 resamples, seed 20261201.

- Net difference (CAP4 minus baseline): +37,861. 90% interval [+5,119, +70,964]; 2.8% of resamples showed no gain or a loss.
- Sign-flip permutation test on the daily differences: two-sided p = 0.074.
- Daily std dev difference: -2,588. 90% interval [-3,590, -1,464]; no resample showed an increase.
- Random-drop test (selection vs chance): p = 0.28 (see attribution).
- Report's reading: "CAP4 reduces swings" supported (EVIDENCE), but mostly a smaller book. "CAP4 improves net" only weakly supported, and not as an edge: gain from trading less, mostly saved charges, selection no better than random, after 10-28 the gross effect turned negative.
- Sharpe and Sortino: not computed (need 60 sessions; there are 31). Percentage drawdown: not computed (no starting equity stored). MAE/MFE: not computed. NIFTY regime: skipped.

### Limitations

From source section 8 (REPORTED):

- Assumption that a skipped trade changes nothing later. EVIDENCE: baseline has 403 same-day re-entries in the same symbol; 174 skipped positions had a later same-symbol entry that day; 29 of 71 baseline declines for "symbol already held" or "concentration" fell inside a skipped position's holding window (in real CAP4 those signals could trade).
- HYPOTHESIS: real CAP4 sees different, possibly extra, entries competing for the 4 slots. Direction of the P&L bias is unknown.
- Pending entries: the real cap counts entries still pending; the replay counts filled positions only, so it slightly under-blocks.
- Paper fills come from the sandbox price feed; charges are estimates. The cost estimator treats 2 pairs of positions as one because they share an entry price, so charges are slightly understated.
- Not captured: cycle time (a third strategy adds about 3-5 s per cycle), netting of shared symbols with the baseline, small changes in sandbox funds.
- NIFTY regime skipped (no regime tag stored). Sharpe and Sortino omitted (need 60 sessions). Percentage drawdown omitted (no starting equity). MAE/MFE not computed.
- In-sample only. The 31 sessions are the same sessions the variant was designed on.

Added by the recorder:

- The replay is a simulation, not forward paper trading.
- The original replay artifact is not located; the scripts were deleted per the report.
- Nothing here is independently verified; all numbers are REPORTED, not recomputed.
- Charges are estimates. Attribution is first-order and the source did not use the skill's formula split.
- Several looks at one experiment raise the false positive chance; this is the first look.

### Predictions check

Verbatim from source section 9. Status for each: not yet testable (CAP4 has 0 live paper sessions as of the report; first expected 2026-12-02).

| # | Prediction (verbatim) | Status | Trigger for next evaluation |
| --- | --- | --- | --- |
| 1 | "From 10-28 on, the simulation predicts about 22-25 positions per day, std dev about 0.65x the baseline, and net about +380/day better than the baseline, almost all from charges." | not yet testable | After CAP4 has completed forward paper sessions; check per-session positions, daily std dev ratio and net per day difference vs baseline, on matching sessions. |
| 2 | "With 20 sessions or more (around early January) you can judge direction. Before that the result is low confidence, and with fewer than 20 sessions no conclusion is safe." | not yet testable | CAP4 reaches 20 completed forward paper sessions of its own. |
| 3 | "Check whether the real CAP4 trade set matches this simulation's admitted set. A mismatch measures the re-entry bias from section 8." | not yet testable | First evaluation with CAP4 trades: compare real admitted set against the replay admitted set. |

Items the source also asks to compare per session once live (not predictions): net and gross; estimated charges; daily net std dev and max drawdown; skip count from cap declines (stage `risk_gates`) by hour and direction; realised P&L of the skipped baseline trades.

### Verdict

Source's own conclusion, quoted as REPORTED: "the cap would have cut daily swings by about a third and reduced the loss, but the strategy still loses money with it. The smaller loss is the effect you'd expect from trading less when each trade loses on average. The cap was no better at picking trades than dropping the same number at random."

Source's plain-English summary, quoted as REPORTED: "If a 4-position limit per direction had been in place since 9 October, the strategy would have made about 37% fewer trades. Its daily ups and downs would have been about a third smaller, and it would have lost about 57,000 instead of 95,000 after estimated charges. It still loses money. The smaller loss comes mainly from paying fewer charges on a strategy that loses per trade, not from the limit picking better trades. Since the stop rule changed on 28 October, the trades the limit would have dropped were slightly profitable before charges. The live paper test from 2 December will show whether this holds; give it about 20 sessions."

Skill verdict: **INCONCLUSIVE**

- Reasoning (from reported numbers only): net and per-trade expectancy point the same way (net -57,206 vs -95,067; net expectancy -70.97 vs -73.98), but the paired-day median of differences is not reported, so the three-way agreement test cannot be confirmed. The net difference is not clearly distinguished from zero: permutation p = 0.074 (two-sided), though the 90% bootstrap interval [+5,119, +70,964] excludes zero. The selection test is p = 0.28. And the result is a replay, not a forward paper result: CAP4 has no trades of its own, so the experiment arm has 0 live sessions against the SPA gates. The source itself calls net improvement "only weakly supported, and not as an edge".
- Dominant source of difference: activity reduction and cost saving (REPORTED: trade count down, gain mostly saved charges); trade selection not supported (random-drop p = 0.28). Skill category: mixed, leaning cost saving.
- Confidence: LOW. Replay only, in-sample, skipped-trade independence assumption unverified (403 re-entries, 174 skipped with later same-symbol entry), artifact not located, nothing independently verified. The source itself says low confidence before 20 sessions.
- More sample needed: yes. CAP4 has 0 forward sessions; the source says about 20 completed sessions of its own are needed to judge direction (REPORTED).
- Data-quality concerns: artifact not located; two windows of baseline totals in the source (30 and 31 sessions); charge estimates slightly understated; sandbox feed fills; replay under-blocks pending entries; reliability start dates not checked.
- This verdict does not promote, reject or tune anything.

### Next evaluation

Monthly. The first forward paper-based evaluation comes after CAP4 runs as its own paper strategy and has completed sessions of its own. No claim is made about when it starts.

## Evaluation 2026-12-02 (first CAP4 paper session; recorded 2026-12-02)

Evaluator / run id: forensic incident review of 2026-12-02 (two read-only reports), recorded by a Hermes subagent as a transcription. No new analysis was run by the recorder. Evaluation type: LIVE PAPER (Sandbox/analyze mode), 1 session. Not pooled with the 31-session replay above.

### Classification

Operationally successful, performance-invalidated first session. Not clean evidence of CAP4 edge. The 20-session evaluation plan is unchanged and this session does not count toward it as a clean session. It counts as session 1 of N for operational checks only.

### Start and cap enforcement (EVIDENCE)

- CAP4 started in ANALYZE mode: runner started 08:31:41, first dispatch 09:30:15, no "NOT started" line.
- Cap enforcement worked: 11 cap declines between 09:45:22 and 10:00:38, all correct (exactly 4 CAP4 shorts open at each: KALYANKJIL, BSE, BEL, INDUSINDBK; BEL closed first at 10:10:54). Peak 4 short and 1 long, no breach.
- 4 long plus 4 short coexistence was not exercised (only 2 long signals).
- Signals: 20 CAP4 and 20 baseline at the same bars. CAP4 entries 6, declines 14 (11 cap, 1 APOLLOTYRE broker reject list, 1 KALYANKJIL already held, 1 at risk_gates). AXISBANK was lost by both tags to "stale before submit".
- The 6 CAP4 entries each matched a baseline entry with the same bar, stop and quantity (quantity recompute floor(1000/(abs(entry-sl)*1.1)) matched on all 24 trades).
- Replay of the day's baseline entries with the cap-4 rule admitted the same 6 trades (6 match, 0 extra, 0 missing). This answers prediction 3 for this session only.

### Session disruption (EVIDENCE)

A broker session failure from about 11:02 (recorded as BUG-048; no root cause confirmed) disrupted the session: no entries after about 11:05, price-based exits blind until 15:19. Related entries: BUG-043 (second occurrence, KALYANKJIL), BUG-049, BUG-050, BUG-051, BUG-052, BUG-053 (BSE cross-tag fill price), BUG-054 (phantom open legs), BUG-055 (EOD review time). One session proves nothing about edge.

### Performance, 1 session (charges ESTIMATED)

| Item | Baseline | CAP4 |
| --- | --- | --- |
| Trades | 18 | 6 |
| Gross | 5,599.75 | 1,972.25 |
| Est. charges | 705.06 | 207.07 |
| Net | 4,894.69 | 1,765.18 |

- Paired view on the 6 shared trades: baseline +2,018.45 vs CAP4 +1,972.25 (fill timing only, -46.2).
- The cap removed 12 baseline trades with gross +3,581.30, est. charges 498.0, net about +3,083, of which +2,491.6 gross came from PFC, TCS and SBIN, which were stranded by the outage and closed at 15:19. HYPOTHESIS: outage artefact.
- The CAP4 ledger (strategy_closed_trades) shows 2,997.05 while sandbox fills show 1,972.25, because of the untagged KALYANKJIL square-off (BUG-054). Sandbox fills are used above.
- KALYANKJIL actual: closed 15:19:37 at 712, CAP4 -1,024.80 (-1.13R), baseline -994.30. HYPOTHESIS (see BUG-049): an exit filled at 10:40 would have lost about -156 for CAP4; market-order fill price unknown.

### Predictions check against the replay (EVIDENCE for numbers; HYPOTHESIS for causes)

- Positions per day: 22-25 expected, 6 today. Admission 33% against about 62.6% expected. Peak open 5 against 8. HYPOTHESIS: caused by the outage (entries stopped about 11:05) and an 89% short-signal day, not a replay error.
- Baseline impact: NOT ASSESSED (the outage dominates).

### Observation, not a bug and not attributed to CAP4: cycle time

Window 09:20 to 11:00, all cycle log lines pooled (the cycle log line carries no strategy name, so the three runners cannot be separated). p90 seconds by session: 11-25 39.2, 11-26 30.9, 11-27 28.8, 11-30 29.1, 12-01 26.1, 12-02 55.7 (median 27.9, max 70.7). Stale-cycle messages: 0, 1, 0, 0, 1 before, and 63 on 12-02, of which only 1 inside 09:20-11:00. Broker data was already slow before 11:02 on 12-02: rate-limiter pacing refusals 3,450 against 10 on 12-01 over the same window; critical-lane requests 1,619 against 44; max critical wait 18.8 s; normal-lane max wait 17.7 s against 2.0 s; normal-lane request count up only 13%; this began with the 10:05 websocket drop. The data cannot separate "third runner added load" from "broker data slowness". Not an established CAP4 effect.

### Plan and what to watch next session

The 20-session plan is unchanged: compare CAP4 and baseline per session on gross and net, estimated charges, daily net std dev, drawdown and skip counts. The 31-session counterfactual replay above remains the benchmark (CAP4 would admit about 62.6% of positions, daily std dev about 0.65x, net about 37.9k better mostly from saved charges, selection no better than random). Watch next session: recovery after any re-login (quotes and history 200), cap declines still correct, shared-symbol exits using each tag's own fill price, pages_vs_fills for CAP4, p90 cycle time before 11:00.
