# Runbook: broker position with no entry row (untracked position)

> **LIMITATION - read before step 3B and before integrating `fix/entry-row-on-accept`.**
> Restart attribution is reliable for a symbol traded by ONE strategy that day. When several
> strategies trade the same symbol, splitting the broker position back into one tracked position per
> strategy depends on fix **F3** (`startup._direction_name`) in branch **#3**
> (`fix/audit-fixes-2026-10-22`). Without F3 the side never matches, the per-strategy split never
> runs, and the restore falls back to one merged position under one strategy. Integrate #3 before
> relying on 3B for a multi-strategy symbol.
>
> **Tested 2026-10-23:** step 3B, run as written (placeholders filled) against a temporary
> trades.db for a single-strategy PFC long of 930 (BREAKOUT-PY, entry order `ENTRY-1`, average
> fill 326.10), wrote exactly one entry row (`row id 1`), and the restart lookup
> (`startup._lookup_entry_legs("PFC", broker_qty=930, is_long=True)`) found it with order id
> `ENTRY-1`, quantity 930 and side LONG. No production database was touched.

Applies after branch `fix/entry-row-on-accept`. The engine writes the entry row the moment the
broker accepts an order, so an engine position without a row means that write failed twice, or the
position was not opened by the engine. Either way the engine is not managing it.

**The account-wide square-offs are not the fix.** The 14:45 engine time exit and the 14:55
`openAlgoSquareOff` task call OpenAlgo's close-all, which happens to close every open position, and
the broker squares MIS off itself. They only limit damage at the end of the day. Until then the
position has no take-profit, no trailing, no no-progress exit and no ledger record. Act on the alert
the same session.

## 1. How it is detected

| When | Signal | Where |
| --- | --- | --- |
| At entry, both writes failed | `ENTRY NOT RECORDED: <SYM> [<STRATEGY>] order <ID> is open at the broker but trades.db could not record it` | Log line; CRITICAL in `signal_engine/logs/errors_<DAY>.jsonl` |
| At any engine restart | `RESTART: broker positions with no entry trade in trades.db today: <SYM> <+/-QTY>, ...` (event `untracked_broker_position`) | Log line; CRITICAL `Tracker restore [<SYM>]: broker holds <QTY> but there is no entry trade in trades.db today` |
| At EOD | the symbol's fills listed as broker fills with no matching engine order | `reports/eod-<DAY>.md` |

Both are safety alerts. They are written to the logs and `/logs/workflow`; nothing is sent to Telegram (removed November 2026).

## 2. Identify the position (read-only)

1. Broker side: OpenAlgo **Positions** page (or `positionbook` API): symbol, product, net quantity,
   average price. **Order book**: the entry order id from the alert, and any working SL / SL-M order on
   the symbol with its strategy tag and trigger price.
2. Engine side, confirm there is no entry row:

   ```bash
   sqlite3 "file:/home/anand/github/openalgo/signal_engine/data/trades.db?mode=ro" \
     "SELECT id, strategy, direction, status, order_id, quantity, executed_at FROM trades
      WHERE symbol = '<SYM>' AND date(executed_at) = date('now', 'localtime') ORDER BY id"
   ```

3. Classify:
   * The order id is one the engine sent (strategy tag of a configured strategy, matches a `Parsed
     signal` / `Order placed for` log line): an engine entry whose row was lost. Continue with 3A or 3B.
   * Otherwise: a manual or external trade. The engine is right not to manage it; handle it at the
     broker and stop here.

## 3. Reconcile (choose one; both change production state and need the operator's decision)

### 3A. Flatten (default, same session)

1. Cancel the symbol's working stop order first (a stop left on a flat position can open a new one).
2. Close the position (OpenAlgo Positions page, close that symbol only).
3. Confirm in the order book: no working order on the symbol; in the positions page: quantity 0.
4. Note the order ids in the day's EOD review; the ledger keeps showing them as unmatched fills,
   which is correct (no engine trade record exists).

### 3B. Re-adopt (keep the trade under engine management)

Restart restores a position only from a matching SUCCESS entry row: same side and the exact broker
quantity (`startup._lookup_entry_legs`). Write that row with the engine's own writer, then restart.

1. From the order book take: strategy tag, side, quantity, average fill price, entry order id, the
   stop's trigger price; from the original alert or signal log take the signal entry and target.
2. Write the row (nothing else should be writing trades.db at that moment):

   ```bash
   cd /home/anand/github/openalgo && PYTHONPATH=. uv run python - <<'PY'
   from signal_engine import db
   from signal_engine.engine.models import Action, Direction, Order, OrderStatus, Signal, TradeResult
   db.set_trade_mode("analyze")          # or "live": must match OpenAlgo's mode
   sig = Signal(strategy="<STRATEGY>", direction=Direction.LONG, symbol="<SYM>",
                entry=<SIGNAL_ENTRY>, sl=<STOP_TRIGGER>, tp=<TARGET_OR_0>,
                raw_message="manual re-adoption: entry row lost (runbook 3B)")
   order = Order(symbol="<SYM>", exchange="NSE", action=Action.BUY, quantity=<BROKER_QTY>,
                 price=0.0, order_type="MARKET", product="MIS", strategy_tag="<STRATEGY>")
   result = TradeResult(order_id="<ENTRY_ORDER_ID>", status=OrderStatus.SUCCESS,
                        message="re-adopted after lost entry row")
   result.fill_price = <AVG_FILL>
   print("row id", db.save(sig, order, result))
   PY
   ```

   For a short, use `Direction.SHORT` and `Action.SELL`. A printed `row id None` means the write
   failed again: stop and use 3A.
3. Restart the engine through the normal control script. Expect in the log:
   `Tracker restored [<SYM>:<STRATEGY>]: qty=<QTY> entry=... sl=... tp=... sl_order=<ID>` and no
   `RESTART: broker positions with no entry trade` alert for the symbol.
4. If the stop was not recovered (`sl_order=UNKNOWN`), the next poll re-places it
   (`_retry_missing_sl`); confirm one working stop in the order book, not two.

## 4. Afterwards

* Find why both writes failed (`errors_<DAY>.jsonl`: `Failed to save trade`), for example a locked
  database or a full disk, before the next session.
* Record the incident and the chosen path in the EOD review.

## 5. Unresolved late-entry hold (timed-out entry): operator reconciliation

Symptom: CRITICAL "ENTRY HOLD OPENED / ENTRY UNRESOLVED ... row_id=N" (repeated every 600 s) and
"Unresolved entry holds: count=..". No new entry goes out on that (exchange, symbol) for any
strategy. Nothing is adopted and nothing is closed automatically. A hold is NEVER released
automatically (BUG-084): an empty book, a cancelled / rejected row with zero fill or the date do not
release it. Only the operator command below does. A dead zero-fill row is shown in the CRITICAL
evidence ("candidates dead with zero fill: operator may confirm via --resolve-entry"); confirm it at
the broker first. A tracked entry whose order reads 0 filled but whose stop filled, whose order is
complete, or whose position was seen open is kept the same way (CRITICAL "operator reconciliation is
required", registry key kept, nothing released or booked): check the broker position by hand.

Possible shared-symbol pin: If a `previously observed with a nonzero quantity` CRITICAL occurs on a symbol traded by multiple strategies, another strategy's position may have triggered the quantity check. The affected entry remains unresolved. Do not clear it based on this explanation alone; inspect broker positions, orders and executions, then reconcile.

1. At the broker (UI or order book) find the order of that strategy and symbol sent at "since".
2. Record what you saw (the engine reads it at its next sweep, about 30 s; no restart):

       python -m signal_engine.intake.ingest_outbox --resolve-entry ROW_ID --symbol S --exchange E \
           --order-id BROKER_ORDER_ID --status cancelled|rejected|expired|complete \
           --filled-qty N --note "what you saw"

   No such order exists: `--order-id NONE --confirm-none --status cancelled --filled-qty 0` with a
   note that states the evidence. Missing, unknown or contradictory evidence is refused and the
   hold stays. The operator (OS user) and time are stored in the row.
3. Dead with filled 0: slot, symbol block and registry entry are released. A confirmed fill
   (filled-qty > 0): the slot is released but (exchange, symbol) stays unresolved as manual
   exposure (no stop, not tracked): protect or close it at the broker by hand; the registry entry
   clears when a later startup positionbook shows the symbol flat.
4. Not done in this MVP: `--clear-manual-exposure`, automatic adoption, listing holds in `ops exits`.

## EOD time passes (checkpoint 1)

- Each distinct configured EOD time runs one pass (log line `Time exit triggered ... configured: HH:MM`).
- A pass for an earlier group does not send the day summary; the last group does, once.
- Per leg (NSE+MIS, strategy-owned): cancel ONLY the leg's own stop id, read that stop once. Only a
  CANCELLED stop with filled quantity exactly 0 permits ONE MARKET exit. A stop that is complete, partly
  filled, pending/open, unreadable or ambiguous sends no exit: outcome `still open` (or `unverifiable` when
  unreadable) with a CRITICAL naming strategy, symbol, quantity and evidence. A leg with no stop id exits
  directly once. No retry, no replacement order, no stop restore.
- Never closed, reported as `unresolved exposure` (CRITICAL): symbols in the unresolved broker-identity
  registry (startup/manual/kept unknown-fill entries) and symbols under an unresolved late-entry hold.
  CNC and non-NSE legs are untouched.
- After the group's exits: ONE positionbook read. Per leg: `closed` (row flat/absent after a successful
  read), `partial` (remaining smaller), `still open` (unchanged, no exit sent, shared symbol row nonzero,
  or `UNEXPECTED OPPOSITE POSITION / REVERSAL`, CRITICAL), `unverifiable` (read failed or malformed: all legs,
  never flat). No extra read is made to confirm fills.
- One INFO line per pass group: `EOD GROUP SUMMARY eod_time=.. strategies=.. eligible=.. exit_attempts=..
  closed=.. partial=.. still_open=.. unverifiable=.. unresolved_exposure=.. working_stops_remaining=<int|unavailable>
  account_wide_ops=0`, and one `EOD DAY SUMMARY` line (same fields, totals) after the final group.
  `working_stops_remaining` is `unavailable` when the order book cannot be read, never 0 for unknown.
- The pass makes no account-wide call (no closeposition / cancelallorder).

### EOD pass: restart behaviour

- The record of which passes already ran lives in memory only. A process that starts at or after an
  EOD time (a restart) therefore cannot know whether an earlier process already ran that pass, so
  its pass for that time is a catch-up pass.
- A catch-up pass reads the broker order book once before any cancel or exit. A leg that already has
  a MARKET order on the exit side for the same symbol and strategy today (any state) is reported
  `still open: exit already attempted earlier today (order .., status ..); no retry (frozen design)`
  with a CRITICAL; its stop is not touched and no exit is sent. An unreadable order book makes every
  leg `unverifiable` (CRITICAL, no exit): an earlier attempt cannot be ruled out. A leg with no such
  order is exited once, as in a normal pass.
- Known false positive (fails safe, no exit): an earlier MARKET exit of the same symbol and strategy
  today from a previous trade (signal exit before a re-entry) is read as an attempt on the new leg.
  Close such a leg by hand or leave it to the 14:55 task.
- A cancelled stop needs a READABLE filled quantity of 0 to permit the exit: a missing, null or
  junk `filled_quantity` is `unverifiable` (CRITICAL), never read as zero.

### EOD pass: accepted limitations (MVP)

1. Stop cancelled, then the exit is rejected: the leg has no stop until the 14:55 task.
2. A leg with no stop id exits directly; a live stop the engine lost track of may remain at the broker.
3. The 14:50-14:55 window overlaps the account-wide 14:55 task: a double close is possible.
4. An unreadable net position closes the tracked quantity (unchanged behaviour).
5. `_time_exit_active` is global, not per group.
6. Old unused helpers (cancel/restore/confirm family) are kept, annotated, for existing tests.
