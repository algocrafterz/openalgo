EVWAP-EARLY-PY-CAP4 paper run review, 2026-12-02 (IST)

Scope and status
  Read-only review. No code, config, orders, engine or Telegram touched. Nothing committed.
  Data cut-off: full session (reviewed 2026-12-02 20:40 IST, after the 15:30 close; engine log ends with the day done at 14:48:43 and square-off fills at 15:19:37-40).
  Day check: Wednesday 2026-12-02, trading session (trades.db has 35 entries); not a weekend, no holiday evidence.
  Mode: analyze (sandbox), broker Flattrade, capital 100,000 INR per strategy pool (analyze log line 1).
  Engine version: repo HEAD d91965804 (2026-12-02 20:28 IST); signal_engine tree had no uncommitted code changes except bugs/bugs.json (git status). Last config change: c20da4c1c (2026-12-01, adds CAP4). The engine process started 08:31:40; no restart seen before 19:52.
  Sources: signal_engine/logs/signal_engine_analyze_2026-12-02.log; signal_engine/data/trades.db (ro); signal_engine/data/runner_state.db shadow_events (ro); db/sandbox.db sandbox_trades (ro); signal_engine/reports/eod-2026-12-02.md and -claude-review.md; pages_vs_fills --mode analyze; analysis --declined; bug tracker (list --all).
  Account-wide context: the whole day was hit by BUG-048 (Flattrade quotes/history dead from 11:02 until the 15:19 square-off), so no stop, target or time exit could fire in that window. The account gross from all 62 sandbox fills is +8,397.65 INR (recomputed); every position was flat at the close, 0 open at the cut-off.
  Frozen: this is a paper-only variant of the frozen EVWAP-EARLY-PY (config c20da4c1c, 2026-12-01) with one added rule: at most 4 positions per direction. Treat as observation, no tuning. Day 2 of this variant. Signals: 20 (6 dispatched, 14 declined).

1. Trades and signals
  (slip: positive = worse than the signal price; R = abs(entry - sl); times IST; entry-sent time is the trades.db executed_at)
  09:25 sig | KALYANKJIL  SHORT entry 693.65 sl 708.50 tp 0.00 | DISPATCHED trades.db#5521 sent 09:30:16, fill 695.20, slip -1.55 (-0.10R, -22.3 bps) qty 61 | exit SQUAREOFF #5594 15:19:37 @ 712.00 | P&L -1,024.8 INR (-1.13R)
  09:35 sig | BSE         SHORT entry 4051.10 sl 4089.08 tp 0.00 | DISPATCHED trades.db#5523 sent 09:40:14, fill 4051.00, slip +0.10 (+0.00R, +0.2 bps) qty 23 | exit TRAILING_STOP #5570 10:21:13 @ 4017.40 | P&L +772.8 INR (+0.88R)
  09:35 sig | BEL         SHORT entry 415.35 sl 419.86 tp 0.00 | DISPATCHED trades.db#5524 sent 09:40:16, fill 415.15, slip +0.20 (+0.04R, +4.8 bps) qty 201 | exit TRAILING_STOP #5561 10:10:56 @ 415.10 | P&L +10.0 INR (+0.01R)
  09:35 sig | ADANIPORTS  LONG  entry 1884.00 sl 1868.35 tp 0.00 | DISPATCHED trades.db#5525 sent 09:40:18, fill 1884.00, slip +0.00 (+0.00R, +0.0 bps) qty 58 | exit TRAILING_STOP #5564 10:16:08 @ 1897.10 | P&L +759.8 INR (+0.84R)
  09:35 sig | INDUSINDBK  SHORT entry 951.55 sl 957.19 tp 0.00 | DISPATCHED trades.db#5527 sent 09:40:21, fill 951.45, slip +0.10 (+0.02R, +1.1 bps) qty 161 | exit TRAILING_STOP #5565 10:16:09 @ 941.05 | P&L +1,674.4 INR (+1.84R)
  10:25 sig | ETERNAL     LONG  entry 370.85 sl 367.56 tp 0.00 | DISPATCHED trades.db#5582 sent 10:30:20, fill 370.65, slip -0.20 (-0.06R, -5.4 bps) qty 275 | exit TRAILING_STOP #5588 10:45:24 @ 369.85 | P&L -220.0 INR (-0.24R)
  Declined or skipped before dispatch:
  09:35 sig | APOLLOTYRE  SHORT entry 423.80 sl 427.54 | DECLINED trades.db#5526 [symbol_rules] APOLLOTYRE is on broker MIS reject list (broker_restrictions.flattrade.mis_rejected) — skipping
  09:40 sig | COALINDIA   SHORT entry 393.75 sl 397.08 | DECLINED trades.db#5533 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:40 sig | SUNPHARMA   SHORT entry 1913.30 sl 1925.61 | DECLINED trades.db#5534 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:45 sig | RELIANCE    SHORT entry 1342.70 sl 1368.37 | DECLINED trades.db#5537 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:45 sig | BHARTIARTL  SHORT entry 2069.10 sl 2081.75 | DECLINED trades.db#5538 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:45 sig | SBIN        SHORT entry 1129.40 sl 1137.03 | DECLINED trades.db#5543 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:45 sig | ETERNAL     SHORT entry 367.90 sl 374.45 | DECLINED trades.db#5544 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:45 sig | PFC         SHORT entry 327.70 sl 331.23 | DECLINED trades.db#5546 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:50 sig | INFY        SHORT entry 1156.60 sl 1164.53 | DECLINED trades.db#5547 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:50 sig | TCS         SHORT entry 2548.90 sl 2569.36 | DECLINED trades.db#5548 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:50 sig | KOTAKBANK   SHORT entry 515.55 sl 517.68 | DECLINED trades.db#5549 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:55 sig | PAYTM       SHORT entry 1744.00 sl 1764.73 | DECLINED trades.db#5554 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  09:55 sig | KALYANKJIL  SHORT entry 699.20 sl 704.30 | DECLINED trades.db#5556 [risk_gates] symbol already held by this strategy
  09:55 sig | CHOLAFIN    SHORT entry 1766.00 sl 1776.28 | DECLINED trades.db#5558 [risk_gates] same-direction position limit reached: 4 of 4 SHORT positions already open or being entered
  Closed trades: 6. Gross realised P&L from sandbox fills: +1,972.25 INR (+2.20R summed, R = abs(signal entry - sl) x qty). Open positions at cut-off: 0.
  Pages vs fills: fills +1,972.25, page +2,997.1 (diff +1,024.8): the page is MISSING the KALYANKJIL -1,024.8 close, so it overstates P&L (BUG-054). Engine books +1,931.7 (BSE -34.5 and BEL -6.0 from BUG-053). Charges on the page figure 191.9.
  Win 4 of 6 (67%; BEL +10.05 counted as a win). Exits: TRAILING_STOP 5, SQUAREOFF 1 (KALYANKJIL).

2. Execution issues
  EXECUTION-1 (HIGH) BUG-048 (quote/history outage 11:02-15:19). KALYANKJIL was the only open position and went unmanaged.
  EXECUTION-2 (HIGH) BUG-043: 'EXIT UNCERTAIN' for BSE (10:20:39), KALYANKJIL (10:40:26) (log 667, 987). KALYANKJIL exit stayed open 58 min.
  EXECUTION-3 (MEDIUM) BUG-051: no outbound alert for the unprotected KALYANKJIL.

3. Logic review
  BUG-1 (HIGH) BUG-049: KALYANKJIL exit order waited then auto-cancelled; the exit was never re-sent. Position closed at 712 vs 695.2 entry. Loss -1,024.8 (-1.13R). The decision loss vs a timely 10:40 exit is a hypothesis recorded in the tracker, not proven.
  BUG-2 (HIGH) BUG-050: failed 14:45 time exit left no stop/exit from 14:48:43 to 15:19:37.
  BUG-3 (HIGH) BUG-054: page overstates P&L by 1,024.8; phantom KALYANKJIL -61 leg.
  BUG-4 (MEDIUM) BUG-053: BSE booked +738.3 vs true +772.8; BEL booked +4.02 vs true +10.05 (fills CAP4 SELL 415.15 / BUY 415.10 x 201; the BEL instance is added to the tracker today).
  BUG-5 (MEDIUM) BUG-052: 14:55 failsafe cancel-all collisions.
  Spec checks clean: the cap worked as specified. Declines at 09:45-10:00 all read 'same-direction position limit reached: 4 of 4 SHORT' with 4 SHORT open (KALYANKJIL, BSE, BEL, INDUSINDBK entered 09:30-09:40; recount from trades.db rows 5533-5558 = 12 cap declines plus APOLLOTYRE symbol rule plus KALYANKJIL already held = 14 declines). LONG ADANIPORTS and ETERNAL LONG were not blocked by the SHORT count, as designed (4 LONG and 4 SHORT may coexist). Baseline positions did not count toward the cap.
  Observation (not a defect): the 'symbol already held by this strategy' decline of KALYANKJIL 10:00 is the same gate the baseline used.
  Not checked: cap counting of 'entries being sent or watched' under a restart; cap release after exits at 10:10-10:21 (no later SHORT signals arrived except ETERNAL LONG).

4. Tuning ideas
  TUNING-IDEA-1 (cap of 4): not assessable. Today the cap kept 4 shorts and removed 12 signals; the baseline took them. Baseline minus CAP4 gross = +3,627.5 INR (5,599.75 - 1,972.25), mostly from names the cap blocked (COALINDIA +707.2, SUNPHARMA +956.3, PFC +1,362.1, TCS +1,117.6) while the cap also avoided small losses (CHOLAFIN -167.2, PAYTM -309.6); KALYANKJIL -1,024.8 was in both. Sample: 2 sessions, 1 with trades. Overfit risk: extreme. No recommendation until 20 sessions.

Clean evidence: NO. Reasons: partial outage 11:02-15:19; KALYANKJIL close was not strategy-driven; page P&L is wrong by 1,024.8; the cap behaviour itself in the first hour is usable as an observation of the rule. Do not count it toward the 20-session comparison with the baseline without noting this.

Summary in plain words
  The CAP4 variant of the strategy took only 6 of its 20 signals because it never holds more than 4 short trades at once; the other 14 were declined on purpose. Its raw fills show a gain of about 1,972 rupees before charges, roughly 2 percent of a 1,00,000 rupee pool. The strategy page shows about 2,997 because it left out a 1,025 rupee loss on KALYANKJIL, which sat open without a working stop for about half an hour after the broker price feed broke at 11 am and was only closed by the 3:19 pm square-off. The cap rule behaved as designed, but one day says nothing about whether it helps, and the baseline made more on the same day by taking the extra signals.
