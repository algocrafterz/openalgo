EVWAP-EARLY-PY paper run review, 2026-12-02 (IST)

Scope and status
  Read-only review. No code, config, orders, engine or Telegram touched. Nothing committed.
  Data cut-off: full session (reviewed 2026-12-02 20:40 IST, after the 15:30 close; engine log ends with the day done at 14:48:43 and square-off fills at 15:19:37-40).
  Day check: Wednesday 2026-12-02, trading session (trades.db has 35 entries); not a weekend, no holiday evidence.
  Mode: analyze (sandbox), broker Flattrade, capital 100,000 INR per strategy pool (analyze log line 1).
  Engine version: repo HEAD d91965804 (2026-12-02 20:28 IST); signal_engine tree had no uncommitted code changes except bugs/bugs.json (git status). Last config change: c20da4c1c (2026-12-01, adds CAP4). The engine process started 08:31:40; no restart seen before 19:52.
  Sources: signal_engine/logs/signal_engine_analyze_2026-12-02.log; signal_engine/data/trades.db (ro); signal_engine/data/runner_state.db shadow_events (ro); db/sandbox.db sandbox_trades (ro); signal_engine/reports/eod-2026-12-02.md and -claude-review.md; pages_vs_fills --mode analyze; analysis --declined; bug tracker (list --all).
  Account-wide context: the whole day was hit by BUG-048 (Flattrade quotes/history dead from 11:02 until the 15:19 square-off), so no stop, target or time exit could fire in that window. The account gross from all 62 sandbox fills is +8,397.65 INR (recomputed); every position was flat at the close, 0 open at the cut-off.
  Frozen: yes (EVWAP-EARLY-PY is frozen for observation; bug fixes only, no tuning from early P&L). Universe: shared 40 symbols (analyze log line 7). Signals: 20 in shadow_events (18 dispatched, 2 declined).

1. Trades and signals
  (slip: positive = worse than the signal price; R = abs(entry - sl); times IST; entry-sent time is the trades.db executed_at)
  09:25 sig | KALYANKJIL  SHORT entry 693.65 sl 708.50 tp 0.00 | DISPATCHED trades.db#5522 sent 09:30:23, fill 695.70, slip -2.05 (-0.14R, -29.6 bps) qty 61 | exit SQUAREOFF #5595 15:19:37 @ 712.00 | P&L -994.3 INR (-1.10R)
  09:35 sig | BSE         SHORT entry 4051.10 sl 4089.08 tp 0.00 | DISPATCHED trades.db#5528 sent 09:40:22, fill 4051.30, slip -0.20 (-0.01R, -0.5 bps) qty 23 | exit TRAILING_STOP #5569 10:21:04 @ 4018.90 | P&L +745.2 INR (+0.85R)
  09:35 sig | BEL         SHORT entry 415.35 sl 419.86 tp 0.00 | DISPATCHED trades.db#5529 sent 09:40:26, fill 415.10, slip +0.25 (+0.06R, +6.0 bps) qty 201 | exit TRAILING_STOP #5563 10:11:15 @ 415.10 | P&L -0.0 INR (-0.00R)
  09:35 sig | ADANIPORTS  LONG  entry 1884.00 sl 1868.35 tp 0.00 | DISPATCHED trades.db#5530 sent 09:40:28, fill 1884.00, slip +0.00 (+0.00R, +0.0 bps) qty 58 | exit TRAILING_STOP #5566 10:16:30 @ 1897.80 | P&L +800.4 INR (+0.88R)
  09:35 sig | INDUSINDBK  SHORT entry 951.55 sl 957.19 tp 0.00 | DISPATCHED trades.db#5532 sent 09:40:30, fill 951.45, slip +0.10 (+0.02R, +1.1 bps) qty 161 | exit TRAILING_STOP #5567 10:17:00 @ 940.80 | P&L +1,714.7 INR (+1.89R)
  09:40 sig | COALINDIA   SHORT entry 393.75 sl 397.08 tp 0.00 | DISPATCHED trades.db#5535 sent 09:45:27, fill 393.85, slip -0.10 (-0.03R, -2.5 bps) qty 272 | exit TRAILING_STOP #5579 10:25:50 @ 391.25 | P&L +707.2 INR (+0.78R)
  09:40 sig | SUNPHARMA   SHORT entry 1913.30 sl 1925.61 tp 0.00 | DISPATCHED trades.db#5536 sent 09:45:28, fill 1912.00, slip +1.30 (+0.11R, +6.8 bps) qty 73 | exit TRAILING_STOP #5571 10:21:13 @ 1898.90 | P&L +956.3 INR (+1.06R)
  09:45 sig | RELIANCE    SHORT entry 1342.70 sl 1368.37 tp 0.00 | DISPATCHED trades.db#5539 sent 09:50:27, fill 1342.10, slip +0.60 (+0.02R, +4.5 bps) qty 35 | exit TRAILING_STOP #5572 10:21:13 @ 1343.00 | P&L -31.5 INR (-0.04R)
  09:45 sig | BHARTIARTL  SHORT entry 2069.10 sl 2081.75 tp 0.00 | DISPATCHED trades.db#5540 sent 09:50:27, fill 2069.40, slip -0.30 (-0.02R, -1.4 bps) qty 71 | exit TRAILING_STOP #5573 10:21:13 @ 2067.30 | P&L +149.1 INR (+0.17R)
  09:45 sig | SBIN        SHORT entry 1129.40 sl 1137.03 tp 0.00 | DISPATCHED trades.db#5541 sent 09:50:27, fill 1129.10, slip +0.30 (+0.04R, +2.7 bps) qty 119 | exit SQUAREOFF #5596 15:19:37 @ 1129.00 | P&L +11.9 INR (+0.01R)
  09:45 sig | ETERNAL     SHORT entry 367.90 sl 374.45 tp 0.00 | DISPATCHED trades.db#5542 sent 09:50:27, fill 367.80, slip +0.10 (+0.02R, +2.7 bps) qty 138 | exit TRAILING_STOP #5559 10:05:31 @ 368.55 | P&L -103.5 INR (-0.11R)
  09:45 sig | PFC         SHORT entry 327.70 sl 331.23 tp 0.00 | DISPATCHED trades.db#5545 sent 09:50:29, fill 327.55, slip +0.15 (+0.04R, +4.6 bps) qty 257 | exit SQUAREOFF #5597 15:19:38 @ 322.25 | P&L +1,362.1 INR (+1.50R)
  09:50 sig | TCS         SHORT entry 2548.90 sl 2569.36 tp 0.00 | DISPATCHED trades.db#5550 sent 09:55:36, fill 2549.00, slip -0.10 (-0.00R, -0.4 bps) qty 44 | exit SQUAREOFF #5598 15:19:38 @ 2523.60 | P&L +1,117.6 INR (+1.24R)
  09:50 sig | KOTAKBANK   SHORT entry 515.55 sl 517.68 tp 0.00 | DISPATCHED trades.db#5551 sent 09:55:36, fill 515.25, slip +0.30 (+0.14R, +5.8 bps) qty 427 | exit TRAILING_STOP #5580 10:25:50 @ 515.35 | P&L -42.7 INR (-0.05R)
  09:50 sig | INFY        SHORT entry 1156.60 sl 1164.53 tp 0.00 | DISPATCHED trades.db#5552 sent 09:55:37, fill 1156.70, slip -0.10 (-0.01R, -0.9 bps) qty 114 | exit TRAILING_STOP #5574 10:21:13 @ 1157.30 | P&L -68.4 INR (-0.08R)
  09:55 sig | CHOLAFIN    SHORT entry 1766.00 sl 1776.28 tp 0.00 | DISPATCHED trades.db#5555 sent 10:00:35, fill 1765.80, slip +0.20 (+0.02R, +1.1 bps) qty 88 | exit TRAILING_STOP #5575 10:21:13 @ 1767.70 | P&L -167.2 INR (-0.18R)
  09:55 sig | PAYTM       SHORT entry 1744.00 sl 1764.73 tp 0.00 | DISPATCHED trades.db#5557 sent 10:00:36, fill 1740.80, slip +3.20 (+0.15R, +18.3 bps) qty 43 | exit TRAILING_STOP #5576 10:21:13 @ 1748.00 | P&L -309.6 INR (-0.35R)
  10:25 sig | ETERNAL     LONG  entry 370.85 sl 367.56 tp 0.00 | DISPATCHED trades.db#5584 sent 10:30:28, fill 370.75, slip -0.10 (-0.03R, -2.7 bps) qty 275 | exit TRAILING_STOP #5587 10:45:23 @ 369.85 | P&L -247.5 INR (-0.27R)
  Declined or skipped before dispatch:
  09:35 sig | APOLLOTYRE  SHORT entry 423.80 sl 427.54 | DECLINED trades.db#5531 [symbol_rules] APOLLOTYRE is on broker MIS reject list (broker_restrictions.flattrade.mis_rejected) — skipping
  09:55 sig | KALYANKJIL  SHORT entry 699.20 sl 704.30 | DECLINED trades.db#5553 [risk_gates] symbol already held by this strategy
  Closed trades: 18. Gross realised P&L from sandbox fills: +5,599.75 INR (+6.21R summed, R = abs(signal entry - sl) x qty). Open positions at cut-off: 0.
  Pages vs fills: fills +5,599.75, Strategy P&L page +4,102.4 (diff -1,497.3). The page omits KALYANKJIL -994.3, PFC +1,362.1, SBIN +11.9, TCS +1,117.6 (all closed by the 15:19 square-off; BUG-054) and BSE is booked +776.25 against true +745.2 (BUG-053). Engine books +5,630.8 (the +31.05 is BUG-053). Estimated charges on the page figure 572.8, so the page figure after charges is 3,529.7; gross-from-fills is the number used here.
  Exit mix: TRAILING_STOP 14, SQUAREOFF 4 (KALYANKJIL, SBIN, PFC, TCS), per eod table. Win 9 of 18 (50%).
  Slippage (recomputed, positive = worse): worst entries PAYTM +18.3 bps (3.2 on 1744, 0.15R), SUNPHARMA +6.8 bps, BEL +6.0 bps; the rest are within a few bps. KALYANKJIL was sold 2.05 above the signal (better) but the 15:19 square-off fill at 712 is -1.27R against a 14.85 stop distance.

2. Execution issues
  EXECUTION-1 (HIGH) BUG-048. Flattrade quote/history outage from 11:02 (health check re-login invalidated the app's token). Evidence: tracker entry BUG-048; analyze log shows bars history 500s from 11:03 and runner late-bar skips (shadow_events: 1,584 'bar late' skips for this strategy from 11:00). Impact: trail driver could not evaluate; SBIN, PFC, KALYANKJIL, TCS stayed open until 15:19 and were closed by the sandbox square-off, not by the strategy.
  EXECUTION-2 (HIGH) BUG-043 (second occurrence today). 16 'EXIT UNCERTAIN' lines 10:11:00-10:45:24 (analyze log 515-1022) for 15 symbols: MARKET exits accepted but left open (no fresh tick). Most completed within 5-50 s (e.g. INDUSINDBK 10:16:50, log 620), but SBIN, KALYANKJIL, PFC remained working for 53-68 minutes (see BUG-049).
  EXECUTION-3 (MEDIUM) BUG-007. Order/history calls and cycles were slow after candle closes (10:15 cycle 65.9-70.7 s against 60 s limit, log 598-610). Median exit slippage 133.7 bps per eod (all strategies, SL legs excluded, n=11) is dominated by late MARKET exits.
  EXECUTION-4 (MEDIUM) BUG-051. No outbound alert that KALYANKJIL (and later others) were held with no working exit.

3. Logic review
  BUG-1 (HIGH) BUG-049. SBIN (68 min), KALYANKJIL (58 min), PFC (53 min) exit orders waited with no limit, then the 11:37:25 websocket drop auto-cancelled them and the exit decision was dropped (log 3375-3381 'restoring its stop'). Candidate fix: per-symbol staleness cap plus re-send; owner approval needed (core and tracker paths).
  BUG-2 (HIGH) BUG-050. The 14:45 time exit made 3 attempts for KALYANKJIL, all cancelled; 14:48:43 'kept tracked, no close recorded', no stop and no exit order until 15:19:37 (about 31 min). Candidate fix: re-place the stop after a failed time exit; owner approval needed.
  BUG-3 (HIGH) BUG-054. Square-off fills 4.5 min late are not reconciled into strategy legs: pages show phantom open legs (KALYANKJIL -61, PFC -257, SBIN -119, TCS -44) and page P&L misses +1,496.7 net. Fills net to flat, so the pages are wrong, not the broker.
  BUG-4 (MEDIUM) BUG-053. BSE: baseline booked +776.25 but fills give +745.2 (4051.3 -> 4018.9); CAP4 booked the mirror image. Records only.
  BUG-5 (MEDIUM) BUG-052. 14:55 failsafe loop cancels the previous strategy's account-wide close orders; closes delayed to the 15:15 sandbox square-off.
  Spec checks clean: signals match runner shadow_events 1:1 (20 signals, 18 dispatched, 2 declined: APOLLOTYRE on MIS reject list, KALYANKJIL already held); stop distances per signal row; no TP (0.0) as the exit_plan trailing_stop requires; 0 initial-stop hits; long ETERNAL reversal 10:25 allowed (no re-entry limit configured).
  Not checked: stop basis SWING vs FALLBACK_EXTREME parity against the .lipi; trail driver math per bar; 14:45 time exit for names that exited earlier; risk.db counters (eod smoke shows daily_net_pnl 0.0, unconfirmed).
  evwap_early_report: 17 trades, 3 exit-reason mismatches (SBIN, KALYANKJIL, PFC: driver says trailing, trades.db says SQUAREOFF, which is the real fill path). Not a new defect; it is the BUG-049/054 symptom.

4. Tuning ideas
  None recommended. One session; the strategy is frozen. Notable only as observation: all 3 SWING-stop trades lost (-408 INR) against 14 FALLBACK_EXTREME trades +4,921 (evwap_early_report); n=17 trades on 1 session, overfit risk very high, no change proposed (needs 20 sessions).

Clean evidence: NO. Reasons: data outage 11:02-15:19 (BUG-048) meant exits were not strategy-driven for 4 positions (SBIN, PFC, KALYANKJIL, TCS); 16 uncertain exits; strategy pages disagree with fills by 1,497.3; the time exit failed. Do not count it toward parity or the 20-session evidence set, except the 10:00-11:00 entry/trail behaviour.

Summary in plain words
  Strategy EVWAP-EARLY-PY took 18 trades and made about 5,600 rupees before charges according to the raw fills, on a 1,00,000 rupee pool that is about 5.6 percent. The first hour looked normal: most trades closed on the trailing stop. Around 11 in the morning the broker price feed broke and the system could not see prices, so four trades (SBIN, PFC, KALYANKJIL, TCS) were not managed and were closed by the end-of-day square-off at 3:19 pm. One of them, KALYANKJIL, lost about 994 rupees and sat for half an hour with no safety stop. The strategy page shows only about 4,100 because it left out four of those late closes, so the page is wrong and the fills are right. Because this strategy is frozen, nothing to change in its rules; the defects are in the plumbing and are logged in the tracker.
