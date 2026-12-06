BREAKINGTRADE-RI paper run review, 2026-12-02 (IST)

Scope and status
  Read-only review. No code, config, orders, engine or Telegram touched. Nothing committed.
  Data cut-off: full session (reviewed 2026-12-02 20:40 IST, after the 15:30 close; engine log ends with the day done at 14:48:43 and square-off fills at 15:19:37-40).
  Day check: Wednesday 2026-12-02, trading session (trades.db has 35 entries); not a weekend, no holiday evidence.
  Mode: analyze (sandbox), broker Flattrade, capital 100,000 INR per strategy pool (analyze log line 1).
  Engine version: repo HEAD d91965804 (2026-12-02 20:28 IST); signal_engine tree had no uncommitted code changes except bugs/bugs.json (git status). Last config change: c20da4c1c (2026-12-01, adds CAP4). The engine process started 08:31:40; no restart seen before 19:52.
  Sources: signal_engine/logs/signal_engine_analyze_2026-12-02.log; signal_engine/data/trades.db (ro); signal_engine/data/runner_state.db shadow_events (ro); db/sandbox.db sandbox_trades (ro); signal_engine/reports/eod-2026-12-02.md and -claude-review.md; pages_vs_fills --mode analyze; analysis --declined; bug tracker (list --all).
  Account-wide context: the whole day was hit by BUG-048 (Flattrade quotes/history dead from 11:02 until the 15:19 square-off), so no stop, target or time exit could fire in that window. The account gross from all 62 sandbox fills is +8,397.65 INR (recomputed); every position was flat at the close, 0 open at the cut-off.
  Frozen: no. Signal source: BreakingTrade scanner (1 signal, delivered 2 of 2 per eod review). Same signal drives BREAKINGTRADE and BREAKINGTRADE-RI.

1. Trades and signals
  (slip: positive = worse than the signal price; R = abs(entry - sl); times IST; entry-sent time is the trades.db executed_at)
  10:20 sig | PNBHOUSING  SHORT entry 1153.10 sl 1176.38 tp 1132.80 | DISPATCHED trades.db#5578 sent 10:25:35, fill 1153.10, slip -0.00 (-0.00R, -0.0 bps) qty 39 | exit SQUAREOFF #5603 15:19:39 @ 1156.70 | P&L -140.4 INR (-0.15R)
  Closed trades: 1. Gross realised P&L from sandbox fills: -140.40 INR (-0.15R summed, R = abs(signal entry - sl) x qty). Open positions at cut-off: 0.
  Pages vs fills: fills -140.40, page 0.0 (MISMATCH), phantom open leg -39 PNBHOUSING (BUG-054). Engine books -140.4.
  Entry: scanner bar 10:20, parsed 10:25:29, filled 10:25:33-36 (about 5 minutes from the bar close; the entry price is the signal close, so slip is measured against it). SL 1176.38 (R = 23.28), TP 1132.80. Neither fired.

2. Execution issues
  EXECUTION-1 (HIGH) BUG-048: no prices from 11:02; the stop and TP were blind. Log line 11:39:16 'PNBHOUSING: price 1155.30 unchanged for 124s while held'.
  EXECUTION-2 (HIGH) BUG-050: 14:45 time exit failed for PNBHOUSING (14:48:43 'still open at the broker'); closed at 15:19:38 by the square-off at 1156.70.
  EXECUTION-3 (MEDIUM) BUG-051: no alert.
  Position sharing: BREAKINGTRADE and BREAKINGTRADE-RI both hold PNBHOUSING SHORT 39 (netted 78 in the sandbox; the untagged fills show -78).

3. Logic review
  BUG-1 (HIGH) BUG-054: page 0.0 vs fills -140.40, phantom -39 leg.
  Spec checks clean: qty 39 x 23.28 = 908 INR at the stop, within the 1% (1,000 INR) risk. No same-day duplicate. Not checked: scanner selection rules; BreakingTrade tie-breaking between the two variants (they are identical today, a one-signal sample).

4. Tuning ideas
  None. One trade; the RI vs base comparison needs 15-20 sessions.

Clean evidence: NO. Single trade, exit was a square-off during an outage, pages disagree. Do not count toward the BREAKINGTRADE vs RI decision.

Summary in plain words
  The scanner flagged one stock (PNBHOUSING) to short and both versions of BreakingTrade took it at about 1153. Neither the target nor the stop was reached; the broker price feed broke after 11 am, the 2:45 pm exit failed, and the trade was closed by the 3:19 pm square-off at 1156.7, a small loss of about 140 rupees. The strategy page shows zero because of a reporting bug, while the real fills show the small loss. One trade is too little to say anything about the strategy.
