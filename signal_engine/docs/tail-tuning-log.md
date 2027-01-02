# BREAKINGTRADE-TAIL tuning log

Owner: Anand. Strategy: BREAKINGTRADE-TAIL. Account: sandbox (paper).
Last updated: 2026-12-31 (seeded from 3 sessions, 2026-12-29 to 2026-12-31).
The owner decides. Nothing in this file changes trading by itself.

## A. Purpose and method

This file is the one place that tracks every rule change of the tail strategy. It holds the rule register, the daily log, the evidence counters, the open questions and the open defects. After each close the owner reviews new data and may tune rules. This file stops three errors: tuning on noise, forgetting why a rule exists, and testing a rejected rule again.

The 5 rules of the method:

1. Change one thing at a time where possible. Two changes at once cannot be separated later.
2. Write every change in this file BEFORE it goes live. Write the hypothesis, the baseline, the success criterion and the revert criterion.
3. Judge a rule only on sessions after it went live. Sessions before it are the baseline, not the proof.
4. Do not tune from fewer than 20 own sessions. Exceptions: bug fixes and data capture. Before 20 sessions, every rule is a hypothesis.
5. Never re-test a rejected rule without new data. The owner decides, and the owner's decision is final.

Terms:

- Session: one trading day with at least one tail trade.
- Gross: P&L before charges. Net: gross minus charges.
- Two charge bases: Flattrade (the real broker cost) and sandbox (the sandbox charge model, higher). Always show both.
- R: P&L divided by planned risk (entry minus stop) times quantity.
- Status words: ACTIVE, SHADOW, REVERTED, VALIDATED, REJECTED.

## B. Rule register

Types: automated (in code or config), discretionary (owner does it by hand, not automated), capture (data only, no trading effect).
"Sessions since live" and "Running result since live" are updated at each EOD. "n/a" means not yet measured.
Evidence at adoption is from the 3 seeded sessions (57 trades). Every item is a hypothesis.

| id | rule | type | live from | commit(s) | evidence at adoption | status | sessions since live | running result since live | review after | revert instruction |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | Runner stop fix after a late-confirmed TP1. Restart persistence of runner state. Label fix. | automated (bug fix) | n/a (committed 2026-12-31 and 2027-01-01; set at first session after restart) | 19603d153, deab194b6, 9a88cc271 | Bug fix. No sample rule applies. | ACTIVE | n/a | n/a | not needed | Revert the commits only if a new defect is traced to them. |
| T2 | Minimum stop 0.40 percent (was 0.25 percent). | automated (config) | n/a (committed, not restarted; set at first session after restart) | f686267aa | 57 trades, 3 sessions. Stop under 0.40 percent: n=19, gross -11 per trade. Stop 0.40 percent or more: n=38, +87 per trade. Same sign on 3 of 3 days. p about 0.054. Threshold chosen after the data. | ACTIVE (hypothesis) | n/a | n/a | 15 to 20 sessions | Set `strategy_profiles.BREAKINGTRADE-TAIL.min_sl_pct` back to 0.0025 in config.yaml. |
| T3 | Sell tails book 100 percent at TP1 (`multi_tp_sides: [long]`). | automated (config) | n/a (committed, not restarted; set at first session after restart) | ec21c27b1 | 8 closed sell runners gave back about Rs 1,430. Sell-only 100 percent TP1 simulation +813 versus actual rules. Simulation overstates R by about 1.8x. | ACTIVE (hypothesis) | n/a | n/a | 10 to 15 sell trades per TPO B | Remove `multi_tp_sides` from the profile. |
| T4 | Skip buy tails with gapUp opening (`skip_buy_openings: [gapUp]`). | automated (config) | n/a (committed, not restarted; set at first session after restart) | f7d0958e4 | gapUp buys: 5 trades, 0 winners, net -1,277 (gross -938 in the 57-trade file). p about 0.08. | ACTIVE (hypothesis) | n/a | n/a | 20 or more sessions | Remove `skip_buy_openings` from the profile. |
| T6 | Pre-entry stale-price skip: the poller skips a tail whose live quote is already 0.50R or more toward TP1 from the plan entry (`max_entry_adverse_r: 0.5`). Same value as the engine's post-fill bad-fill guard (`risk.max_entry_slippage_r`). | automated (config) | n/a (uncommitted 2027-01-01; set at first session after a poller restart) | none yet | 87 trades, 4 sessions. All 5 bad-fill guard trips were quoted at 0.50R or more before the order; 5 of the 6 quoted that far tripped, 0 of the 81 quoted below. What-if: 6 skipped, gross +54, net Sbx +495, net Flat +187; better on 3 sessions, same on 1 (12-30, none quoted that far), worse on 0; biggest single trade 26 percent of the gain. Not a statistical edge (perm p 0.34); it saves charges on trades the guard would close anyway. | ACTIVE (hypothesis) | n/a | n/a | 20 sessions or 10 more skips | Remove `max_entry_adverse_r` from the profile (or set it to null). Restart the poller. |
| T5 | Data capture additions: tail_decisions.db, runner_path.db, scan_summary, afternoon polls, index 1m bars. | capture | 2026-12-29 to 2026-12-31 | dc62a8dc3, a3607bf17, bb9895867, ef6a02671, a4080829f, 7b7962a40, d05759f71 | No trading effect. | ACTIVE | n/a | not applicable | not needed | Not applicable. |
| D1 | Sells: trade primarily TPO B. Full size. Book 100 percent at TP1. | discretionary | 2026-12-31 | none | Sell TPO B: n=11, 7 winners, gross +308 (3-day file; TPO of 14 sells is n/a). Small sample. | ACTIVE (hypothesis) | n/a | n/a | 10 to 15 sell trades per TPO B | Owner stops the practice. |
| D2 | Buys: trade TPO E (D acceptable). Half size. Book half at 1R. Move the rest to fill price. Then a loose trail. | discretionary | 2026-12-31 | none | Buy TPO E: n=9, 6 winners, gross +1,957. Buy TPO D: n=2, +241. Small sample. | ACTIVE (hypothesis) | n/a | n/a | 15 or more buy trades by TPO | Owner stops the practice. |
| D3 | Skip any trade with a stop under 0.40 percent. | discretionary | 2026-12-31 | none (same data as T2) | See T2. | ACTIVE (hypothesis) | n/a | n/a | 15 to 20 sessions | Owner stops the practice. |
| D4 | Price bands. Sells: Rs 1,000 to 10,000. Buys: Rs 1,000 to 5,000. | discretionary | 2026-12-31 | none | Under Rs 1,000: n=18, gross -20. Rs 1,000 and above: n=39, +89 (price_buckets.csv, fill-price basis may differ). Weak. | ACTIVE (hypothesis) | n/a | n/a | 8 to 10 days | Owner stops the practice. |
| D5 | Maximum 2 trades per sector. | discretionary | 2026-12-31 | none | Sector caps did not help profit in tests (see rejected list). Kept for risk control only. | ACTIVE (risk control) | n/a | n/a | not needed | Owner stops the practice. |
| D6 | Skip buys with gapUp, gapDown or belowVAL opening. | discretionary | 2026-12-31 | none (gapUp part is T4) | Buys gapUp: n=5, 0 winners, gross -938. Buys belowYesterdayVAL: n=2, 0 winners, gross -327. gapDown buys: n=0. | ACTIVE (hypothesis) | n/a | n/a | 20 or more sessions | Owner stops the practice. |
| D7 | Skip buys in TPO B and C. | discretionary | 2026-12-31 | none | Buy TPO B: n=2, gross -296. Buy TPO C: n=5, 0 winners, gross -891. | ACTIVE (hypothesis) | n/a | n/a | 15 or more buy trades by TPO | Owner stops the practice. |
| D8 | C and D sells are allowed with the same rules. | discretionary | 2026-12-31 | none | Sell TPO C: n=5, 4 winners, +439. Sell TPO D: n=1, +65. 2026-12-31 alone had 1 C sell and 1 D sell. The 3-day counts include 2026-12-30 C sells. | ACTIVE (hypothesis) | n/a | n/a | 10 to 15 sell trades per TPO | Owner stops the practice. |
| D9 | E sells: untested. | discretionary | not started | none | n=0. | untested | 0 | n/a | first E sell | Not applicable. |

Rejected rules. Do not test these again without new data. Each was tested on the 3-session sample (hypothesis level).

| id | rule | status | note |
| --- | --- | --- | --- |
| X1 | Sector caps to improve profit | REJECTED | No profit gain. |
| X2 | Wider stops | REJECTED | Tested on the 3 sessions. |
| X3 | Confirmation entries | REJECTED | Tested on the 3 sessions. |
| X4 | Limit order at plan price | REJECTED | Tested on the 3 sessions. |
| X5 | Skip stretched entries | REJECTED | Tested on the 3 sessions. Re-tested 2027-01-01 on 4 sessions (87 trades), quote at decision time: 0.15R, 0.25R, 0.33R caps still rejected (they drop winners; better on only 2 of 4 sessions at 0.25R and 0.33R; p 0.29 to 0.79). Only the 0.50R cap that pre-empts the bad-fill guard was adopted, as T6. |
| X6 | Scanner net bias filter | REJECTED | Needs 36 sessions to settle (see section E). |
| X7 | Trade against NIFTY direction | REJECTED | Needs 36 sessions to settle (see section E). |
| X8 | Closing-basis stop | REJECTED | Tested on the 3 sessions. |

Details of each rejected test (numbers) are n/a in this file. Add them when the owner supplies them.

## C. Daily log

Add one entry per session, newest last. Fill every field. Write "n/a" when unknown. Never leave a field blank.

Template:

```
### YYYY-MM-DD
- NIFTY: open n/a, close n/a, change n/a bps. Day type: trend / range / n/a.
- Trades: total n. Buy n, sell n. By TPO: B n, C n, D n, E n, unknown n.
- Gross: Rs n. Charges: Flattrade Rs n, sandbox Rs n.
- Net: Flattrade basis Rs n, sandbox basis Rs n.
- Per-rule effect (each ACTIVE rule): n trades, win rate, avg R, gross, net on both bases, versus baseline.
- Defects found: none / list (add to section F).
- Decisions: none / list. Written before going live. Owner approval: yes / no.
```

### 2026-12-29
- NIFTY: open n/a, close n/a, change -70 bps. Day type: trend.
- Trades: total 5. Buy 3, sell 2. By TPO: n/a (not in the trade file).
- Gross: Rs +28 (buys -308, sells +336). Charges: Flattrade n/a, sandbox Rs 337 (from the trade file).
- Net: Flattrade n/a, sandbox about Rs -309.
- Per-rule effect: n/a. No tuned rule was live. This is baseline data.
- Defects found: n/a.
- Decisions: n/a.

### 2026-12-30
- NIFTY: open n/a, close n/a, change -68 bps. Day type: range.
- Trades: total 25. Buy 9, sell 16. By TPO: C 6, E 2, unknown 17.
- Gross: Rs +1,250 (buys -587, sells +1,837). Charges: Flattrade Rs 406, sandbox Rs 1,570.
- Net: Flattrade basis Rs +844, sandbox basis Rs -320.
- Per-rule effect: n/a. No tuned rule was live. This is baseline data.
- Defects found: n/a.
- Decisions: n/a.

### 2026-12-31
- NIFTY: open n/a, close n/a, change +58 bps. Day type: trend.
- Trades: total 27. Buy 14, sell 13. By TPO: B 13, C 4, D 3, E 7.
- Gross: Rs +1,830 (buys +1,381, sells +449). Charges: Flattrade Rs 466, sandbox Rs 1,978.
- Net: Flattrade basis Rs +1,364, sandbox basis Rs -148.
- Per-rule effect: n/a. Rules T2 to T4 were adopted from this data. Their effect starts at the next session. 2026-12-31 is baseline for them.
- Defects found: see section F (SRF ledger label, index bars, 15:30 poll, 3 symbols without bars).
- Decisions: T2, T3, T4 adopted (see register). Owner approved.

Check: sum of day gross = 28 + 1,250 + 1,830 = 3,108. Sum of day charges, sandbox = 337 + 1,570 + 1,978 = 3,885. Both match the trade file.

## D. Evidence ledger

Cumulative counters. Update at each EOD. Source of the seed values: `z_trades3b.json` (57 trades) and `price_buckets.csv`, recomputed on 2026-12-31.
Wins here mean gross above zero per trade (from the trade file).

Sessions: 3 (2026-12-29, 2026-12-30, 2026-12-31). Own sessions needed for tuning: 20. Remaining: 17.
Trades: 57. Winners (gross above zero): 31. Gross +3,108. Charges sandbox 3,885. Net sandbox basis -777. Net Flattrade basis: n/a (12-29 charge missing; 12-30 and 12-31 only: +844 and +1,364).

By side:

| side | trades | winners | gross Rs |
| --- | --- | --- | --- |
| buy | 26 | 8 | +487 |
| sell | 31 | 23 | +2,621 |

By TPO (the trade file has no TPO for 22 trades: all of 12-29 and most of 12-30; counted as unknown):

| side | TPO | trades | winners | gross Rs |
| --- | --- | --- | --- | --- |
| buy | B | 2 | 0 | -296 |
| buy | C | 5 | 0 | -891 |
| buy | D | 2 | 1 | +241 |
| buy | E | 9 | 6 | +1,957 |
| buy | unknown | 8 | 1 | -524 |
| sell | B | 11 | 7 | +308 |
| sell | C | 5 | 4 | +439 |
| sell | D | 1 | 1 | +65 |
| sell | E | 0 | 0 | 0 |
| sell | unknown | 14 | 11 | +1,809 |

By opening:

| side | opening | trades | winners | gross Rs |
| --- | --- | --- | --- | --- |
| buy | gapUp | 5 | 0 | -938 |
| buy | belowYesterdayVAL | 2 | 0 | -327 |
| buy | aboveYesterdayVAH | 5 | 2 | +47 |
| buy | withinYesterdayValue | 14 | 6 | +1,705 |
| sell | gapDown | 2 | 2 | +38 |
| sell | gapUp | 1 | 1 | +130 |
| sell | aboveYesterdayVAH | 3 | 3 | +479 |
| sell | belowYesterdayVAL | 4 | 3 | +258 |
| sell | withinYesterdayValue | 21 | 14 | +1,715 |

By price bucket (Rs, from price_buckets.csv; counts verified against the trade file; gross is from the csv, rounded):

| bucket | all n | all gross | sell n | sell gross | buy n | buy gross |
| --- | --- | --- | --- | --- | --- | --- |
| 250-500 | 14 | -12 | 6 | +5 | 8 | -25 |
| 500-1000 | 4 | -50 | 2 | +50 | 2 | -150 |
| 1000-2500 | 26 | +69 | 14 | +111 | 12 | +20 |
| 2500-5000 | 10 | +125 | 6 | +85 | 4 | +185 |
| 5000-10000 | 3 | +142 | 3 | +142 | 0 | 0 |

The csv gross figures do not add to the trade file total (+3,108). The csv gross basis is not documented here. Use the csv for relative comparison only. Recompute from the trade file before any decision.

By stop percent (risk per share divided by fill price, recomputed from the trade file):

| stop bucket | trades | gross Rs |
| --- | --- | --- |
| 0.25 to under 0.40 | 19 | -208 |
| 0.40 to under 0.60 | 23 | n/a (not split out) |
| 0.60 and above | 15 | n/a (not split out) |
| 0.40 and above (total) | 38 | +3,316 |

By stop percent and side: buys under 0.40: n=9, gross -751. Buys 0.40 and above: n=17, +1,237. Sells under 0.40: n=10, +543. Sells 0.40 and above: n=21, +2,079.
Note: the stop under 0.40 percent effect is negative for buys only. Sells under 0.40 percent also made money. Treat as an open question (section E).

Max trades in one sector on one day: 9 (before the cap rule). Sectors seen: 12.

## E. Hypothesis queue

Sessions are counted from the date of the change, not from the first data. Bonferroni caution: many splits were tested on 57 trades. Expect some false signals. Use a stricter p for each new split.

| id | question | sessions or trades needed | status |
| --- | --- | --- | --- |
| H1 | Is minimum stop 0.40 percent better than 0.25 percent? Check buys and sells separately. | 15 to 20 sessions | open |
| H2 | Are gapUp buys always losers? | 20 or more sessions | open |
| H3 | Sell 100 percent at TP1 versus runner. | 10 to 15 sell trades per TPO B | open |
| H4 | Do prices under Rs 1,000 lose? | 8 to 10 days | open |
| H5 | Buys by TPO (B, C bad; D, E good?) | 15 or more buys per TPO group | open |
| H6 | Scanner bias and NIFTY direction as a filter. | 36 sessions | open |
| H7 | Do E sells work? | first 10 E sells | untested |
| H8 | Does the day type (trend or range) change which side wins? Only 3 days seen; sells follow a down day, buys follow an up day. | 20 or more sessions, both day types | open |

## F. Open defects and follow-ups

| id | item | status | next step |
| --- | --- | --- | --- |
| F1 | SRF 2026-12-31: ledger leg label undercount. Page shows 376.5. Fills show 460.5. | pending owner decision | Owner decides whether to fix the label or accept. |
| F2 | Index daily bars are missing for 2026-12-31. The `TOLERATE_D` list in `signal_engine/history/backfill_cron.sh` (line 95) holds the index symbols and CUPID, ENRIN, WOCKPHARMA. | open | After the bars exist, remove the index symbols from `TOLERATE_D`. |
| F3 | No 15:30 poll. The poller stops by itself at 15:20. | open | Owner decides whether to extend the poller. Last 10 minutes of tails are not captured. |
| F4 | CUPID, ENRIN, WOCKPHARMA cannot be back-filled (the broker does not serve them). | accepted | Keep them in `TOLERATE_D`. fill_results skips them. |
| F5 | ATHERENERG 2026-12-30: a timed-out entry really filled and sat in ENTRY HOLD with no stop. `LATE_ADOPTION_ENABLED` stays False (owner rule 2026-10-26; tests pin it). The engine logs a CRITICAL hold escalation (symbol, strategy, side, quantity, evidence, NO STOP, the `--resolve-entry` command): at once on a completed order or at 5 minutes, then every 600 seconds until resolved. Owner decision 2027-01-02: the same text now also goes to the signal-engine-analyze Telegram channel in paper mode (signal-engine-live in live mode), the single exception to the 2026-11-24 no-outgoing-Telegram rule. | done, commit 56c23895f | Switch: `hold_telegram.enabled` in config.yaml. Needs `SIGNAL_ENGINE_ANALYZE_CHAT_ID` and `SIGNAL_ENGINE_LIVE_CHAT_ID` in signal_engine/.env; without them nothing is sent and one warning is logged. |
| F6 | SUPREMEIND false TP alert on a bad-fill close: the entry had already overshot TP, so tp_watch fired a TP alert for a position that was being closed as a bad fill. | pending owner decision (leans 3) | Options: (1) the engine marks the entry as a bad fill before the close; (2) tp_watch skips a position whose entry already overshot TP; (3) leave it as harmless. |
| F7 | 2026-01-01 `sandbox_daily_pnl` row: the snapshot job does not run because OpenAlgo is stopped at 23:59. The catch-up row has NULL realised P&L and MTM. | open | Use fills for P&L, not this row. |
| F8 | Automatic shadow fill (commit 311d19737): close_day fills BREAKINGTRADE-TAIL shadow results after a clean backfill only. | done | After an unclean backfill, run the shadow fill by hand. |
| F9 | Late partial leg message fix (commit bda676f50): leg P&L is no longer counted twice in the message. | done | None. |
| F10 | T6 rule (commit acf316ddd, `max_entry_adverse_r`). Live-from date: n/a until the poller restart time is confirmed. | waiting | Record the poller restart time, then set the live-from date. |

Related fact: 4 symbols had no bars in past analysis. Only 3 are named in this file. The 4th name is n/a. Other names in TOLERATE_D: COCHINSHIP, GVT&D.

## G. Change entry template

Write this BEFORE a rule goes live. Then add a row to the rule register.

```
id: T<n> or D<n>
date written: YYYY-MM-DD
rule: one sentence
type: automated / discretionary / capture
hypothesis: one sentence
baseline: n trades, sessions, gross per trade, win rate
success: number and number of sessions
revert: number and number of sessions, plus the exact config line or commit
confound check: day type, side, TPO mix
owner approval: yes / no, date
```
