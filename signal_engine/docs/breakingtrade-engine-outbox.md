# BreakingTrade engine outbox

BreakingTrade signals reach the engine through `data/breakingtrade.db`, not Telegram.
Telegram answered the bot post with "chat not found" from 2026-11-25, so nothing reached the engine.

## Flow

1. The poller (`analysis/breakingtrade`) writes each trade signal and each TP exit as an
   `alerts` row with `engine_status = 'pending'`, `engine_channel` (the config.yaml channel name
   for the strategy and the current analyze/live phase) and a dedupe key.
2. The engine drain (`ingest_outbox.py`, started beside the listener in `startup._serve_until_shutdown`)
   polls every 1.5 s. It claims a row with one `UPDATE ... WHERE engine_status = 'pending'`,
   then calls `main.handle_message` inside `freshness.origin_scope(created_at)`.
3. Gates, same as the Telegram path: the channel must be `enabled: true` in
   `config.yaml telegram.channels`, and its phase suffix must match OpenAlgo's running phase.
   A refusal sets `declined` and dispatches nothing.

## States

`pending`, `claimed`, `consumed` (sets `delivered = 1`), `declined`, `expired`, `failed`, `unconfirmed`.
An entry older than `stale_signal_seconds` is refused by the engine and set `expired`.
An EXIT is never refused for age.
The `engine_consumed_at` column means the time the row reached its final status. It is also written for `expired`, `failed` and `unconfirmed` rows, so it is not proof that the order was consumed or sent.

## Crash rule (a row left `claimed` at engine start)

- Entry: the deterministic `SigID` (`BTO...`, from the dedupe key) is looked up in `trades.db`.
  Found: `consumed`. Not found: `unconfirmed`, logged at CRITICAL (`ENTRY UNCONFIRMED`), at any
  age. The entry is not released and not dispatched again, because a crash can land after the
  order was sent and before the ledger row was written, and nothing durable can prove otherwise.
  An entry still `pending` (never claimed) is not affected and dispatches normally while fresh.
- Exit: a SUCCESS EXIT row in `trades.db` since the claim means `consumed`. None: `unconfirmed`,
  logged at CRITICAL, full exit or partial. Nothing durable can prove the dead run stopped before
  the order step (a crash can land after the send and before any write), so it is not repeated.

## Entry rule (an entry is never sent twice)

An entry is dispatched at most once, unless its failure is proven to be BEFORE the send boundary.
The same probe as for exits decides: it is set the instant `main.send_order` or
`executor.send_order` is entered.

- Raised with the probe unset (for example the order build or the validation raised): the entry
  goes back to `pending` while it is fresh (younger than `stale_signal_seconds`) and is retried;
  once stale it is `expired`. The `SigID` check runs before every dispatch.
- Raised with the probe set, or any case that cannot say (a send that raised, an accepted order
  followed by a raise before the ledger row, a drain error after the send): the row ends
  `unconfirmed`, never `pending`, and is never sent again.
- A restart cannot prove the order was not sent, so a claimed entry whose `SigID` is not in the
  ledger also ends `unconfirmed` (above). A claimed entry whose `SigID` is in the ledger is
  `consumed`.

The CRITICAL line reads `ENTRY UNCONFIRMED: strategy=.. symbol=.. side=<BUY|SELL> row=<id>
sig_id=.. kind=.. attempts=<n> claimed=<time> tracked_position=.. reason=..`.

### What the operator does after an interrupted entry

An `unconfirmed` entry means a BUY or SELL may have been sent and may have filled, with no stop
placed by this engine. It is listed on close-day and open-day (`unconfirmed-exits-<day>.md`,
`python -m signal_engine.ops exits`, wording says ENTRY) until resolved.

1. Find the line in `log/` (search `ENTRY UNCONFIRMED`) or read the row on the report.
2. Check the broker position for that strategy and symbol.
3. If a position is open and unwanted, close it by hand. If it is flat, nothing more.
4. Record it with `--resolve ROW --symbol SYMBOL --note "what you found"` (same command as an
   exit; see the symbol rule below). The entry is still never resent.

## Exit retry rule

An exit is retried automatically ONLY when the failure is proven to be BEFORE any order was sent.

- The proof is a per-dispatch probe. Before `handle_message` runs, the drain places a fresh flag in
  a context variable. `main.send_order` and `executor.send_order` are wrapped once; the wrapper
  sets the flag the instant it is entered, before the call. A raise with the flag unset is
  pre-send. A raise with the flag set, or any caller that cannot say, is treated as sent (fail
  closed). `main.py` is not changed. The flag lives in memory only: a crash loses it, which is why
  a restart settles a claimed exit as `unconfirmed` (above) and never retries it.
- Pre-send failure (for example the order build raised): the row goes back to `pending` and the
  validator duplicate key is cleared so the retry is not answered IGNORED. A retry first reads the
  ledger; a SUCCESS exit there means `consumed`. After 10 attempts the row ends `failed`, CRITICAL.
  `failed` therefore only ever means no order was sent, so a row tp_watch queues again for that
  level follows the same pre-send rule.
- Failure at or after the order step (send raised, accepted order then a raise, pending order,
  fill then an exception in a post step): a SUCCESS exit row in the ledger means `consumed`.
  Otherwise the row ends `unconfirmed`, logged at CRITICAL, and is never sent again: not by a later
  drain pass, not after a restart, not by tp_watch (an `unconfirmed` level counts as sent).
- A partial exit is never retried, even before the send: `unconfirmed`, CRITICAL.
- An unexpected drain error after the dispatch started also ends the row `unconfirmed`, never
  `pending`.

The CRITICAL line reads `EXIT UNCONFIRMED: strategy=.. symbol=.. tracked_position=<qty> <side>
sig_id=.. level=.. kind=.. row=<id> attempts=<n> reason=..` (`PARTIAL EXIT UNCONFIRMED` for a
partial). `sig_id` is `-` for a TP exit, which has none; the row id identifies it.

### What the operator does after `unconfirmed`

1. Find the line in `log/` (search `EXIT UNCONFIRMED`).
2. Check the broker position for that strategy and symbol (OpenAlgo position book).
3. If it is still open, close it by hand. If it is flat or reduced as expected, nothing more.
4. Record that you checked: `PYTHONPATH=. uv run python -m signal_engine.intake.ingest_outbox --resolve
   <row id> --symbol <symbol> --note "what you found"`. The symbol must match the row
   (case and spaces ignored), so a mistyped row id changes nothing. This sets
   `engine_resolved_at` and `engine_resolved_note` only. It sends nothing and the row stays
   `unconfirmed`, so the order is still never resent.
5. The existing reconcilers (order reconcile, the tracker position poll, the missing-stop retry)
   keep running; they book a position the broker shows flat. Nothing edits trade history.

A row with no recorded symbol has nothing to match. For such a row you must pass the symbol you
checked at the broker AND `--confirm-no-symbol`. Without the flag the command changes nothing and
says: "Row N was not changed: it has no recorded symbol, so SYMBOL cannot be checked against it.
Check the broker position for that symbol yourself. Then run the same command again with
--confirm-no-symbol. Nothing was sent and nothing was altered."

`--resolve` never changes a schema. On a database that has not been migrated it refuses and says:
"Row N was not changed: it is not an unresolved unconfirmed order (entry or exit), or the outbox
has not been migrated yet. Nothing was sent and nothing was altered." Run
`cd upgrade && uv run migrate_breakingtrade_outbox.py` (or `migrate_all.py`) first. A path that does not exist is refused too, and the
file is never created.

Unresolved means `unconfirmed` with an empty `engine_resolved_at`, at any age. Close-day (the
`logs` step, `unconfirmed-exits-<day>.md`, and `python -m signal_engine.ops exits`) and open-day
list every unresolved row with its strategy, symbol, tracked position, sig_id, level, kind, row id,
attempts and reason, and make the step RED. MIS auto-square-off does not clear a row: it is not
proof the exit was resolved. A drain cancelled while an exit is in flight tries to settle the row
(`unconfirmed` unless the pipeline ended without reaching the order step); see the next section. A ledger that cannot
be read is retried up to 10 times, then an entry ends `failed` and an exit `unconfirmed`.

- An unreadable cutover in `outbox_meta` is logged once per pass at CRITICAL. Entries are marked
  `failed` (they cannot be told from old-poller rows), exits still go ahead.
- A drain that finds no BreakingTrade database file, or no `alerts` table, creates nothing. It
  logs one WARNING ("The BreakingTrade database has no signal table yet ...") and checks again
  every 5 seconds until the signal poller creates the table. A database that exists but cannot
  be read still logs CRITICAL.
- An exception raised by the drain's own handling of a row is logged with the row id, kind,
  strategy and symbol (CRITICAL for an exit, ERROR for an entry). The row keeps its state and the
  other rows in that pass still run.
- A row with an unreadable `created_at` is marked `failed` and logged with its id, strategy,
  symbol and kind (CRITICAL as well for an exit). The drain and start-up recovery carry on with
  the other rows.

## Cancelled exits and restarts: what to expect

- When the engine stops while an exit is running, the exit may be marked `unconfirmed` even
  though it finished and left no booked fill. This can be a false alarm. The exit
  is never sent again.
- The engine does not wait for that mark to be written at shutdown. If the write is lost, the next
  start settles the row (start-up recovery, see "Crash rule").
- After a restart, a full exit that was claimed and has no SUCCESS exit row in the ledger becomes
  `unconfirmed`. This holds even if the exit never started. So you may see an alarm for an
  exit that did nothing, and the position may still be open.
- What to do for each such row:
  1. Check the broker position for that strategy and symbol.
  2. If it is open, close it by hand.
  3. Record it: `PYTHONPATH=. uv run python -m signal_engine.intake.ingest_outbox --resolve ROW
     --symbol SYMBOL --note "what you found"`.

## Cutover

The first schema run records `outbox_meta.cutover_at` and sets every undelivered signal row older
than it to `expired` without dispatch. The drain also refuses any row created before the cutover.

## Upgrade

`cd upgrade && uv run migrate_breakingtrade_outbox.py --status` shows what would change.
`uv run migrate_all.py` runs it. The poller and the engine apply the same schema on connect. The engine only does so when the
database file and its `alerts` table already exist; it never creates the file.

## Not changed

The Telethon listener and the Pine strategy channels. `alerts.send()` stays, guarded by
`test_no_outgoing_telegram.py`, but no signal kind calls it.

## Review notes

- Start-up: the drain retries `prepare` and `recover` with a bounded backoff and never exits except on cancel.
- Claims record `engine_owner` (pid and start time). Recovery leaves a claim held by another live engine alone, unless it is older than one hour.
- A row an old poller writes after the cutover (`engine_status` NULL, `delivered` 0): an exit is adopted as `pending`; an entry older than 60 s is set `expired` with a WARNING.
- Accepted as they are: a declined exit re-queues and logs a decline each time, so it is noisy until the operator acts.
- Accepted as they are: the status label `consumed` can come before an engine stale refusal at 60.1 s.
- Accepted as they are: the drain reads `trades.db` synchronously on the loop, as the listener does.
