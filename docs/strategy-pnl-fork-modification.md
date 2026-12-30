# Strategy P&L — Fork Modification (Core OpenAlgo Changes)

**Status:** Implemented and deployed to production. 2026-09-24 to 2026-09-25.
Verified live against a trading session on 2026-09-25 — this page's Realized
P&L figure checked out against an independent trade-ledger recomputation; two
open OpenAlgo core bugs were found in the process (not in this feature's own
code) — see "Known OpenAlgo core P&L bugs" below.

**Follow-up, 2026-09-28:** root-caused and fixed Bug 1 below (it was a whole
class of bug, not a one-off — see "Square-off/settlement reconciliation gap"),
added a Strategy column to the Positions page, and did a full merge-conflict
risk assessment against `upstream/main` ahead of the next OpenAlgo version
bump. See the three new sections below. Deployed: `frontend/dist/` rebuilt
and verified the Positions chunk contains the new column code, served from
the correct path (`blueprints/react_app.py`'s `FRONTEND_DIST`) — a build
that lands while a browser tab is already open needs a hard reload of that
tab to pick it up, since client-side page navigation in this SPA never
re-fetches the JS bundle.

This is a **local fork modification to OpenAlgo core**, not a `signal_engine/`-only
change. It exists because `signal_engine/` (this repo's custom trading pipeline)
had no way to see, in the OpenAlgo GUI, which strategy placed a given order or
whether it was paper (Analyze mode) or live — visibility that previously
required checking EOD reports or Telegram. See `signal_engine/docs/PRD.md` and this
repo's other `signal_engine/` docs for the pipeline itself; this file covers
only the core-side surface it now relies on.

**Read this file before merging or rebasing onto a newer `upstream/main`.** It
exists specifically so this change is not silently lost or half-broken by a
future OpenAlgo upgrade.

## What this is

Four phases, built on a per-strategy position/P&L tracker
(`database/strategy_book_db.py`) that OpenAlgo's own maintainers already
built upstream in July 2026 for the Flow no-code builder's `StrategyPnlNode`
— this work extends that existing foundation rather than inventing a new one.

1. **Strategy column on Order Book / Trade Book** — every order/trade row now
   shows the `strategy` tag it was placed with (already present for sandbox
   orders; enriched for live orders by looking up the tag recorded at
   `order.placed`), plus a filter dropdown.
2. **Strategy P&L page** (`/strategy-pnl`) — a new, session-authed, UI-only
   page showing per-strategy open quantity, average price, realized P&L,
   today's realized P&L, and unrealized P&L (marked to the live position
   book). Live during market hours: realized P&L and quantity update
   immediately on a fill (Socket.IO), unrealized P&L polls every 30s.
3. **Live/paper mode separation in the strategy book** — a schema migration
   so a paper position and a live position of the same
   `(strategy, symbol, exchange, product)` are tracked as separate rows
   instead of silently merging into one blended figure.
4. **Strategy column on the Positions page** (added 2026-09-28) — same
   visibility as phase 1, extended to `/positions`. Unlike Order Book/Trade
   Book, a position has no `orderid` to look up and OpenAlgo's own
   `SandboxPositions`/broker positionbook carry no strategy column at all
   (by design — the broker only knows the *net* quantity per symbol, and
   more than one strategy can share it, confirmed for JIOFIN, HDFCBANK, TCS
   and others during the 2026-09-28 audit below). So this column is resolved
   differently: matched against every currently-open leg in
   `database/strategy_book_db.py` by `(symbol, exchange, product)`, joining
   every strategy with a nonzero quantity there — one name normally, several
   comma-separated when genuinely shared, blank when untagged.

## Files touched (core, not `signal_engine/`)

Watch these specifically during a future `git merge upstream/main` /
`git rebase` — a conflict here is a normal, resolvable git conflict, not data
corruption, but it needs a human to reconcile rather than a blind
`git checkout --theirs`.

**Backend:**
- `database/strategy_book_db.py` — added `get_strategies_for_orderids()`
  (bulk lookup for the orderbook/tradebook column), added `mode` to
  `StrategyOrderTag` and to `StrategyPosition`'s unique constraint, made
  `record_order_tag`/`_apply_fill_locked`/`get_strategy_legs` mode-aware.
  Also fixed a pre-existing bug here: `_prune_old_tags()` was skipping
  `commit()` on the common 0-row path, holding SQLite's write lock
  indefinitely in a process that never restarts.
- `subscribers/strategy_book_subscriber.py` — passes `event.mode` through to
  `record_order_tag`.
- `services/orderbook_service.py`, `services/tradebook_service.py` — enrich
  live rows with their strategy tag (sandbox already had it).
- `services/strategy_tag_enrichment.py` (new) — the enrichment helper.
- `services/strategy_performance_service.py` (new) — adapts the existing
  `services/strategy_pnl_service.pnl_from_book()` (untouched) for this page,
  filtered to the current live/analyze mode.
- `blueprints/strategy_pnl.py` (new) — `GET /api/strategy-pnl`, session-authed,
  rate-limited, **not** exposed on `/api/v1`.
- `blueprints/react_app.py`, `app.py` — route/blueprint registration.
- `upgrade/migrate_strategy_book_mode.py` (new), `upgrade/migrate_all.py` —
  migration 012. Idempotent, `--status` support, rebuilds `strategy_positions`
  (SQLite can't alter a UNIQUE constraint in place) following the existing
  `upgrade/migrate_sandbox_trigger_pending.py` pattern. Already applied to the
  live database on 2026-09-24 23:57 IST — the pre-migration backup
  `db/openalgo.db.pre-strategy-mode-migration-20260924-235551.bak` was deleted
  on 2026-10-24 during disk cleanup (the migration was verified long before).
- `database/strategy_book_db.py` (2026-09-28) — added
  `close_all_legs_for_position(user_id, symbol, exchange, product, mode,
  exit_price, book_today_pnl)`, a force-close helper for legs that went flat
  outside the normal order-tag/`apply_fill` path. See "Square-off/settlement
  reconciliation gap" below.
- `sandbox/position_manager.py` (2026-09-28) — `close_position()` no longer
  tags its reversing order `"AUTO_SQUARE_OFF"` (that tag never reached
  `apply_fill` anyway — see below); it now calls
  `close_all_legs_for_position()` directly with the real fill price.
  `_settle_expired_position()` and `cleanup_expired_contracts()` do the same
  at the settlement price. Deleted `process_session_settlement()` (dead code,
  no caller anywhere, and would have raised `AttributeError` on
  `position.realized_pnl` — a column that does not exist — if ever wired up).
- `sandbox/catch_up_processor.py` (2026-09-28) —
  `catch_up_mis_squareoff()` now also calls `close_all_legs_for_position()`
  (`book_today_pnl=False`, matching its own funds accounting) after settling
  a stale MIS position, for the same reason. (2026-09-29) It also skips any
  MIS row that has a trade dated today: the sandbox reuses one
  `sandbox_positions` row per symbol, so a symbol reopened today keeps its
  original `created_at` and was being force-settled as "from a previous day".
- `services/strategy_performance_service.py` (2026-09-28) — also fetches
  holdings (`services/holdings_service.get_holdings()`) and merges their LTP
  into the position-book lookup `pnl_from_book()` uses to mark unrealized
  P&L. Needed because T+1 settlement moves a CNC leg out of the position
  book into holdings entirely (`sandbox/holdings_manager.py`'s
  `process_t1_settlement()`) while the leg is still genuinely open in the
  strategy book — **deliberately not** treated as a close (see below).
- `services/strategy_tag_enrichment.py` (2026-09-28) — added
  `attach_strategy_to_positions()`, the position-book equivalent of
  `attach_strategy()` (see phase 4 above for why it works differently).
- `services/positionbook_service.py` (2026-09-28) — calls
  `attach_strategy_to_positions()` on both the sandbox and live-broker
  branches of `get_positionbook_with_auth()` before returning.
- `frontend/src/pages/StrategyPnL.tsx` (2026-09-28) — the "P&L" page now
  shows only today's figures (`today_realized`, `unrealized`, `today_total`);
  the all-time cumulative `realized`/`total` fields it used to display are
  gone from this page (they belong on `/strategy-pnl/daily` "Performance",
  which already did this correctly). No backend field was removed — this was
  a display-only fix for the page showing past-day data it was never meant to.
- `signal_engine/engine/main.py` (2026-09-28, not core but related) —
  `_send_exit_with_retries()` gained a duplicate-fill recovery check
  (`_find_recent_market_exit_fill()`) before retrying a timed-out MARKET
  exit, mirroring the guard `signal_engine/engine/executor.py`'s `place_sl_order()`
  already has after a confirmed production incident (2026-09-24) where
  "failed" SL retries had actually succeeded on the broker.

**Frontend:**
- `frontend/src/types/trading.ts`, `frontend/src/pages/OrderBook.tsx`,
  `frontend/src/pages/TradeBook.tsx` — strategy column + filter.
- `frontend/src/pages/StrategyPnL.tsx`, `frontend/src/api/strategyPnl.ts` (new)
  — the P&L page.
- `frontend/src/App.tsx`, `frontend/src/config/navigation.ts`,
  `frontend/src/hooks/usePageTitle.ts` — route/nav registration.
- `frontend/e2e/strategy-pnl.spec.ts` (new).

**Explicitly NOT touched** (a different, unrelated feature with an easily
confused name): `database/strategy_db.py`, `blueprints/strategy.py`,
`frontend/src/pages/StrategyPortfolio.tsx` — TradingView/Chartink webhook
automation config, nothing to do with the free-text `strategy` tag on
`/api/v1/placeorder`.

- `services/sandbox_service.py` (2026-10-12, owner-approved core fix, not P&L) —
  `sandbox_cancel_all_orders` now selects `"trigger pending"` SL/SL-M orders (it filtered
  `"trigger_pending"`, a spelling the sandbox never stores since upstream 3e7132a52, so cancel-all
  skipped every stop). A partial failure follows the documented API contract like live brokers:
  status `success` (request processed) with `failed_cancellations` naming the orders still working. Test: `test/sandbox/test_cancel_all_trigger_pending.py`.
  Incident: `signal_engine/docs/INCIDENT-2026-10-12-TIME-EXIT-STOP-NOT-CANCELLED.md`. On an upstream
  merge, keep the fix unless upstream has corrected the filter itself.
- `services/cancel_all_order_service.py` (2026-10-12, follow-up, not P&L) — publishes
  `AllOrdersCancelledEvent` only when no order failed to cancel (otherwise `OrderFailedEvent`
  naming the failures), with counts from the canceled/failed lists in both sandbox and live paths.
  HTTP responses unchanged. Test: `test/test_cancel_all_order_events.py`.
- `frontend/src/pages/OrderBook.tsx`, `frontend/src/pages/Scalping.tsx`, `frontend/src/types/scalping.ts`,
  `frontend/src/lib/cancelAllOutcome.ts` (new) (2026-10-12) — a non-empty `failed_cancellations` is
  shown as an error whatever the status says; the Order Book refreshes after a failed or partial
  cancel too. Test: `frontend/src/lib/cancelAllOutcome.test.ts`.
- `blueprints/orders.py` (2026-10-12) — `_cancel_all_ui_payload`: "No open orders to cancel" only when
  nothing was cancelled and nothing failed (every-cancel-failed used to be answered that way).
  Test: `test/test_cancel_all_ui_payload.py`.
- `broker/flattrade/api/data.py` (2026-10-24, commit `973442303`, not P&L) — `_report_floored_volume`:
  OpenAlgo 2.0.2.8 floors a negative TPSeries bar volume (`intv`) to 0 in `get_history`, which hides
  a feed fault from `signal_engine`'s intraday dataset rule C3. The returned frame is unchanged; each
  history request now logs its floored bars, a warning outside the NSE/BSE closing session (from
  15:15) and a debug line inside it, where a negative volume is the documented counter switch. Tests:
  `test/test_flattrade_history_floored_volume.py`, and
  `signal_engine/tests/test_intraday_convert.py::test_a_source_that_floors_negative_volume_is_invisible_to_c3`
  for the limitation that remains. On an upstream merge, keep the report and the unchanged floor;
  drop it only if upstream itself starts reporting floored bars.

## Deliberate design decisions

- **No legacy/pre-migration data shown.** Rows recorded before the mode-
  separation migration (`mode='unknown'`) are excluded entirely from
  `/strategy-pnl`, not shown as a separate "legacy" group as originally
  built. Decision made 2026-09-25: this data predates several known
  accounting bugs already fixed in this fork (see `signal_engine/docs/PRD.md`'s
  P&L reliability history — the sandbox today_realized_pnl undercount and
  the EOD partial-exit fill/ledger-date bug), so it is untrusted rather than
  merely unattributed. The rows still exist in the database (nothing was
  deleted); only the page's query excludes `mode='unknown'`.
- **`/api/v1/orderbook` and `/api/v1/tradebook` gained an additive `strategy`
  field** in their JSON response. Treated as non-breaking (existing API
  consumers ignore unknown fields) but is a public API contract change if
  anyone downstream does strict schema validation.
- **No per-row Live/Paper badge** on Order Book/Trade Book — the app's
  existing global Navbar mode badge already covers this, so a duplicate
  would be redundant.

## Known OpenAlgo core P&L bugs (found 2026-09-25; Bug 1 resolved 2026-09-28)

Found while verifying this page's numbers against a live trading session. Both
are in OpenAlgo core (sandbox engine), not in this fork's `signal_engine/` or
in the Strategy P&L files above — out of scope to fix here, but worth
checking against the fixed-issues list on any future upstream sync, and worth
reporting upstream if not already known.

### Bug 1 — sandbox position silently zeroed without a covering trade (RESOLVED 2026-09-28)

Around 12:19:41-42 IST, two open sandbox positions (BHARTIARTL/BREAKOUT short
168 @ 1797.1; INFY/BREAKINGTRADE long 90 @ 1000.0) had their resting SL-M
order **cancelled** (not filled — `sandbox_orders.filled_quantity=0`,
`order_status='cancelled'`, order ids `26092504800203` and `26092507423916`).
Immediately after, OpenAlgo's live `/api/v1/positionbook` and
`sandbox_positions.quantity` began reporting both as flat (0) — but
`sandbox_trades` (the append-only execution ledger) has no covering BUY/SELL
for either. As of 14:00 IST the same day, ~1h40m later, nothing had
self-corrected: both are still reported flat everywhere except
`strategy_positions` (this feature's table), which still correctly shows them
open because it only updates on a real fill event and none occurred.

Net effect: two real open positions became invisible to the OpenAlgo UI and
to `signal_engine`'s tracker (which polls the same, now-wrong, positionbook
and concluded they had closed - it cancelled the stale SL and logged an EXIT,
in good faith, off a corrupted read). They are now unmonitored and
unprotected for the rest of that session. Coincided with a `signal_engine`-
side positionbook `403` outage (12:18:07-12:19:13 IST, see `tracker.py`'s
`_note_positionbook_failure`) — plausibly the same root incident, but the
zeroing is a core OpenAlgo behavior, not something `signal_engine` triggered
or can correct from outside.

Repro signature: cross-check `sandbox_trades` (grouped by symbol+strategy,
net quantity) against `sandbox_positions.quantity` and the live
`/api/v1/positionbook` response for the same symbol - a nonzero ledger net
with a zero reported position is this bug.

**Root cause found 2026-09-28, three days later, while investigating a user
report of the exact same two positions still showing as open on the P&L
page.** `sandbox/position_manager.py:close_position()` (used by both the
3:15 PM MIS auto-square-off and the manual "close position" action) placed
its reversing order tagged `strategy="AUTO_SQUARE_OFF"`. That tag never
reached `database/strategy_book_db.py` at all: `close_position()` calls
`sandbox.order_manager.OrderManager.place_order()` directly, which is a
lower-level entry point than the generic `/api/v1/placeorder` service layer
that normally publishes the `order.placed` event `record_order_tag()`
listens for — so no `StrategyOrderTag` row was ever created for these
orders, regardless of what string was in `strategy`, and the fill was
silently buffered and pruned. `sandbox/catch_up_processor.py:
catch_up_mis_squareoff()` (the 3 AM stale-MIS-position catch-up) had the
same defect from the other direction: it mutates `SandboxPositions` directly
and never places an order at all, so no event fires for it either.

The "SL-M cancelled, position flattened seconds later" sequence above is
consistent with a manual or scheduled square-off action triggering both (a
close typically cancels the resting SL first, then reverses the position) -
but the exact trigger for *that specific instance* was not reconstructable
three days after the fact; what mattered for the fix was the mechanism, which
is deterministic and fully reproduced.

**Fix:** `close_position()` no longer tags the reversing order at all (a
literal `"AUTO_SQUARE_OFF"` string would have opened a bogus strategy bucket
of its own via the normal path, not helped); it now calls the new
`database/strategy_book_db.py:close_all_legs_for_position()` directly with
the order's actual fill price. `catch_up_mis_squareoff()` does the same.
Audited for the same defect class and found two more live occurrences
(`_settle_expired_position()`, `cleanup_expired_contracts()` — both F&O
expiry settlement, one gated behind viewing the positions page, one on a
1-minute background timer) and fixed identically; one dead-code landmine
(`process_session_settlement()`, unreachable, deleted). See "Files touched"
above for the full list. The two stale legs from this incident were also
manually reconciled in the live database at their actual sandbox settlement
price (recovered from `sandbox_positions.ltp`, which the original settlement
had left unchanged).

#### Bug 1 follow-up (2026-09-29): same-day position settled as stale, and the reconcile silently skipped

Symptom: Strategy P&L showed ORB "Open qty -45" with no real position, while
the order book and trade book still showed the entry. ORB shorted INFY 45 @
986 at 09:55 IST; at 10:25 IST the sandbox position went flat with no exit
order and the SL-M BUY stayed "trigger pending".

Two independent causes, both fixed:

1. **`catch_up_mis_squareoff()` settled a live position.** It selects
   `product='MIS' AND quantity != 0 AND created_at < today`. INFY's row was
   created 2026-09-22 and reused when ORB reopened it, so the 10:25 catch-up
   (run by the scheduler after its mid-morning broker re-login) settled it at
   `ltp` with P&L 0. Fix: exclude rows with a `sandbox_trades` entry dated
   today for the same user/symbol/exchange/MIS. Test:
   `test/sandbox/test_catch_up_stale_mis.py`.
2. **The strategy book was never told.** The catch-up ran inside the
   scheduler's short-lived process, which never calls
   `init_strategy_book_db()`, so `close_all_legs_for_position()` hit its
   `if not _initialized: return []` guard and returned without logging. This
   also meant the 2026-09-28 fix above only worked when the catch-up ran
   inside the Flask app. Fix: the function now initialises the book on demand
   (logging and returning `[]` only if that fails). Test:
   `test_closes_leg_even_when_book_not_initialized` in
   `test/test_close_all_legs_for_position.py`.

Live data repair (2026-09-29): the orphan SL-M order was cancelled through
`OrderManager.cancel_order()` (margin released) and the phantom ORB/INFY leg
set to quantity 0. No `strategy_closed_trades` row was written for it, since
the real exit price is unknowable and any row would be invented; the leg's own
`realized_pnl` is unchanged. The signal engine's `trades.db` still lists that
ORB INFY entry as SUCCESS with no exit; the EOD review may flag it.

Merge risk: `sandbox/catch_up_processor.py` now has a second local change
(the trade-dated-today filter, plus its `SandboxTrades` import).

### Bug 2 — `sandbox_funds.today_realized_pnl` drifts from the trade ledger

Dashboard's "Realized P&L" card reads `m2mrealized` from `/api/v1/funds`,
which is `sandbox_funds.today_realized_pnl` - an incrementally-updated
counter, not something recomputed from trades. On 2026-09-25 it read
**-3672.51**, while an independent bottom-up FIFO recomputation from
`sandbox_trades` for the same day gave **-2773.19** - a **-899.32** gap that
did not change across a 1h40m window with no new trades. The FIFO figure
exactly matched the sum of `strategy_positions.today_realized_pnl` (also
-2773.19) and a manual sum of the Strategy P&L page's Realized column -
three independent methods agreeing, against one drifted counter.

This is the same class of issue already tracked in `signal_engine/docs/PRD.md`'s
P&L reliability history (the sandbox `today_realized_pnl` undercount noted
2026-09-21) - evidently still present. No partial-exit (>2-leg) closes
occurred on 2026-09-25, so this specific occurrence was not the previously-
identified multi-leg trigger; Bug 1's phantom close may be a second, separate
trigger for the same counter.

**Which number to trust:** Strategy P&L's Realized figure (this page, or
`strategy_positions.today_realized_pnl` summed). It is the only one verified
against the raw execution ledger. Do not trust Dashboard's "Realized P&L" for
reconciliation purposes.

**Positions page "Total P&L" is a different, non-comparable metric** (see
`frontend/src/pages/Positions.tsx`): it sums a per-symbol `pnl` field across
*every* returned row, not just open ones, and that field does not appear to
clear to 0 once a position closes - so it converges to neither the realized
total nor 0, even with zero genuinely-open positions. It answers a different
question ("mark-to-market of the position book as OpenAlgo currently sees
it") and will not match Strategy P&L's realized/total by design, independent
of the two bugs above.

## T+1/holdings pricing gap (found and fixed 2026-09-28)

A CNC swing position surviving T+1 settlement
(`sandbox/holdings_manager.py:process_t1_settlement()`) is moved from
`sandbox_positions` into `sandbox_holdings` — the underlying position is
still genuinely open, nothing was sold. `get_open_positions()` (which feeds
the position-book lookup the Strategy P&L page marks unrealized P&L against)
only ever reads `sandbox_positions`, never holdings — so a swing leg past
T+1 read as "unpriced" with zero unrealized P&L for its entire holding
period on the P&L page, even though it was correctly still shown as open.

**Deliberately not fixed with the same `close_all_legs_for_position()`
pattern used for the square-off bugs above** — that would have booked a
fake realized close on a position nothing had actually sold, which is worse
than the bug it would "fix" for a fork whose whole point is trustworthy
paper-trading data. Confirmed instead that selling a CNC holding later
correctly routes through the normal `order_manager.place_order()` path with
the strategy tag intact (`order_manager.py`'s "CNC SELL of owned shares"
validation checks holdings + positions together), so the eventual sale
self-heals the strategy leg's realized P&L against its original,
untouched cost basis. The only real gap was pricing during the holding
window, fixed by having `services/strategy_performance_service.py` also
fetch holdings and feed their LTP into the same lookup - see "Files touched"
above.

## Crash/restart recovery and stale-data warnings (added 2026-09-29)

**Gap.** The strategy book is fed only by live `order.update` events. A fill
that happens while the app is down, or while an order-update feed is
disconnected, is never re-delivered: websocket adapters do not replay on
reconnect and the polling adapter seeds its baseline silently. The book then
keeps an open leg that is really flat, or misses a closed trade. The startup
`audit_ledger_consistency` cannot see this, because it only compares a leg
with its own ledger rows.

**Fix: `services/strategy_book_reconciler.py`.**
- `replay_missed_fills` re-applies fills from the broker order book through
  the existing idempotent `apply_fill` (per-order applied-quantity watermark),
  oldest first so an exit is never booked before its entry. Only orders whose
  tag mode matches the current mode are touched.
- `find_mismatches` compares open legs with the broker position book (legs on
  one symbol are summed; CNC legs absent from positions are skipped because
  they may be in holdings).
- A leg that still disagrees after replay is only flagged, never force-closed
  at a guessed price.
- Runs at boot (`app.py`, right after `app.db_ready.set()`) and in the
  background whenever a P&L or Performance endpoint is read, at most once per
  `STRATEGY_BOOK_RECONCILE_MIN_INTERVAL_SEC` (default 60) per mode, on one
  shared single-thread executor.

**Warnings.** `/api/strategy-pnl`, `/daily` and `/compare` return a
`data_health` object (`status` ok/stale/unverified, `warnings`, `mismatches`,
`recovered_fills`, `last_reconciled_at` in IST, `feed_connected`). Status is
stale when a leg mismatches the broker, the broker check failed, or live order
updates are disconnected and the last check is older than
`STRATEGY_BOOK_FEED_DOWN_MAX_AGE_SEC` (default 600). Both pages render it via
`frontend/src/components/DataHealthBanner.tsx`. The Performance page also
polls every 60 seconds now.

**Limits.** Recovery runs at boot and while a page is open. An exit with no
order behind it (for example a stale-MIS catch-up settlement) cannot be
reconstructed and stays a warning. Tests:
`test/test_strategy_book_reconciler.py`,
`test/test_strategy_pnl_data_health_route.py`.

**Merge note.** New core files: `services/strategy_book_reconciler.py`,
`frontend/src/components/DataHealthBanner.tsx`. Small edits in `app.py` (boot
hook) and `blueprints/strategy_pnl.py` (`_with_data_health`).

## Live prices on the Strategy P&L page (added 2026-09-29)

The page now marks open legs to live prices the same way the Positions page
does: `useLivePrice` (WebSocket LTP while the market is open, MultiQuotes
fallback every 30s, paused while the tab is hidden), with a Live/Paused badge
next to the title.

- Only unrealized P&L is re-marked in the browser, using the server's own
  formula (`quantity x (ltp - average_price)`), so a live figure and the next
  server refresh agree. Strategy and portfolio totals roll up from the legs.
  Realized P&L and open quantity still come from the server (order events plus
  the 30s poll), since they change only on fills.
- Legs with no live price keep the server's numbers; a leg the server could not
  price is priced as soon as a live price arrives.
- The formula ignores contract multipliers (for example Delta Exchange lot
  sizes), matching `pnl_from_book`.
- New core files: `frontend/src/lib/strategyPnlLive.ts` (pure helpers) and
  `frontend/src/lib/strategyPnlLive.test.ts`. Edited:
  `frontend/src/pages/StrategyPnL.tsx`.

## Flat legs hidden by default (added 2026-10-08)

The strategy book never prunes a leg that has gone flat, so each strategy
accumulated rows with quantity 0, average 0.00, no LTP and 0.00 P&L (the "ghost
entries"). The page now hides a leg when its quantity is 0 and it booked
nothing today (`today_realized` is 0).

- Display only. The `/api/strategy-pnl` payload and the strategy book are not
  changed.
- Each strategy shows a "N flat leg(s) with no P&L today hidden" line with a
  "Show flat legs" / "Hide flat legs" toggle.
- Helper: `visibleLegs()` in `frontend/src/lib/strategyPnlLive.ts`, covered by
  `strategyPnlLive.test.ts` and `StrategyPnL.test.tsx`.
- `frontend/dist/` must be rebuilt (`cd frontend && npm run build`) for the
  change to reach the served page. A browser tab that was already open needs a
  hard reload.

## Sandbox place_order stage timing (diagnostic, added 2026-10-26)

Owner-approved core change, logging only, no behaviour change. On 2026-10-15/22/23, 18-22% of
sandbox MARKET orders took longer than the signal engine's 5 s client timeout (up to 125 s); the
time was spent before the order insert (around the Flattrade quote call), but which stage is not
proven.

- `sandbox/order_manager.py` — `place_order` is now a thin wrapper around the unchanged body
  (`_place_order_impl`) with a per-call `_StageTimer`. A call slower than
  `_STAGE_LOG_THRESHOLD_MS` (2000 ms) logs one WARNING line, "Slow sandbox place_order ...",
  with the time per stage (validate, position_lookup, price, margin, insert, execute, rest)
  and each live quote fetch. Return values and exceptions are unchanged.
- `test/sandbox/test_place_order_stage_timing.py` (new) — slow call logs its stages, fast call
  logs nothing, an exception still propagates.

Merge risk: low. An upstream change to `place_order`'s body applies to `_place_order_impl`; the
`timer.mark(...)` lines are single inserts at stage boundaries. Remove the wrapper once the cause
of the delay is known.

## Bug tracker page (added 2026-10-31)

Owner-approved core change, read-only page. Shows `signal_engine/bugs/bugs.json` (written only by
`python -m signal_engine.bugs`) at `/logs/bugs`.

- `blueprints/bug_tracker.py` (new): `GET /api/bugs`, session-authed, rate limited, reads the file.
- `app.py`: import and register `bug_tracker_bp`.
- `blueprints/react_app.py`: `/logs/bugs` serves the React app.
- `frontend/src/api/bugs.ts`, `frontend/src/pages/monitoring/BugTracker.tsx` (new), a route in
  `frontend/src/App.tsx`, a card in `frontend/src/pages/LogsIndex.tsx`.
- `test/test_bug_tracker_blueprint.py` (new).

Merge risk: low. Additive lines only in `app.py`, `react_app.py`, `App.tsx` and `LogsIndex.tsx`.

## Daily workflow page (added 2026-10-31)

Owner-approved core change, read-only page. Shows the signal_engine ops phases (open-day 09:12,
liveness 09:27, close-day 15:36) from `signal_engine/reports/*-status.tsv`, their check results
(`<phase>-<day>.json`) and reports at `/logs/workflow`.

- `blueprints/ops_workflow.py` (new): `GET /api/ops/workflow?day=`, `GET /api/ops/report?name=`;
  session-authed, rate limited; a report is served only for a whitelisted file name inside
  `signal_engine/reports/`.
- `app.py`: import and register `ops_workflow_bp`. `blueprints/react_app.py`: `/logs/workflow`.
- `frontend/src/api/opsWorkflow.ts`, `frontend/src/pages/monitoring/DailyWorkflow.tsx` (new), a
  route in `frontend/src/App.tsx`, a card in `frontend/src/pages/LogsIndex.tsx`.
- `test/test_ops_workflow_blueprint.py` (new).

Merge risk: low, additive lines only.

## Scheduler login INVALID_IP alert (added 2026-11-17)

signal_engine-only change (BUG-029); no OpenAlgo core package (`broker/`, `services/`, `utils/`,
`blueprints/`) was modified, so it adds no merge risk against `upstream/main`.

- `signal_engine/scripts/openalgoscheduler.py` (scheduler login) and `signal_engine/ops/loginalert.py`
  (new): when the broker rejects the login with INVALID_IP, one Telegram alert is sent from a
  background thread. It never raises into the login and logs no credentials or IP.
- Dedupe: one alert per IST day per process, plus a 23-hour cross-process cooldown in
  `alerts.deliver`. A genuine second INVALID_IP after an allow-list fix inside that window sends no
  new alert; the existing startup-failure notice still goes out.

## Merge-conflict risk assessment (2026-09-28)

Checked ahead of the next OpenAlgo version bump
(`project_openalgo_rms_upgrade_eval.md` tracks 2.0.2.1 → 2.0.2.5). Method:
`git log <merge-base>..upstream/main -- <file>` for every file this fork
modifies, then read the actual hunks to see whether upstream touched the
same functions.

**Elevated but currently manageable risk.** Upstream has independently and
substantially reworked the exact files this fork's square-off reconciliation
touches, all within the last ~5 weeks:

- `sandbox/catch_up_processor.py` — upstream commit `5292719f9` ("square off
  MIS by updated_at session boundary", #1801) rewrote
  `catch_up_mis_squareoff()`'s query and removed `get_last_session_boundary()`
  entirely in favor of `sandbox/session_boundary.py`. As read on 2026-09-28,
  this rewrite stops short of the loop body our reconciliation call is
  anchored to (`db_session.commit()` + the "Catch-up: Settled..." log line
  right after it are untouched context), so a 3-way merge should apply
  cleanly - but re-verify this by hand after merging, not just trust this
  note, since upstream could touch that region next. Commit `e49181051`
  ("resolve the T+1 settlement cutoff in the database clock") touches the
  same file but a different function (`catch_up_t1_settlement`) - no overlap.
- `sandbox/position_manager.py` — upstream commit `7403631b0` ("resolve the
  position-book session boundary in the DB clock", #1789) rewrote
  `get_open_positions()`'s session-boundary logic - a different function
  from the three this fork touches (`close_position`,
  `_settle_expired_position`, `cleanup_expired_contracts`). No overlap as of
  2026-09-28, but this file is clearly under active upstream development for
  exactly the class of bug (session-boundary/timezone correctness) this
  fork's own fix is adjacent to - watch it closely on every future sync.
- `database/strategy_book_db.py` — upstream commit `e62d6cc7f` ("cash and
  equity leg parity, and three defects that stranded runs", #1976) touched
  `_prune_old_tags()`/`_prune_pending_fills()` near the top of the file
  (independently fixing the same "commit() skipped on the 0-row path" bug
  this fork already fixed locally - convergent discovery, not a conflict).
  This fork's addition (`close_all_legs_for_position()`) lives near the
  bottom of the file, before `list_strategies()`. No overlap.

**What this means in practice:** a future `git merge upstream/main` will
very likely show *some* conflict noise in these three files, but based on
what upstream has done so far, the actual overlapping lines should be
minimal-to-none - expect the merge tool to auto-resolve most of it, with a
human pass needed only to confirm the auto-resolution kept both sides'
intent. This is a normal, resolvable git conflict, not a sign of impending
data loss - same characterization as the original "Files touched" section
above, now with concrete evidence behind it. If upstream's activity in these
files continues at this pace, revisit "Longer-term option" below sooner
rather than later.

**Files with no conflict risk found:** `services/strategy_performance_service.py`,
`services/strategy_tag_enrichment.py`, `services/positionbook_service.py`,
`frontend/src/pages/StrategyPnL.tsx`, `frontend/src/pages/Positions.tsx` -
either fork-only additions or files upstream has not touched since the
merge-base at all.

## Upgrade safety checklist

When syncing from `upstream/marketcalls/openalgo`:

1. `git diff`/`git merge` will flag conflicts, if any, in the files listed
   above under "Files touched" — resolve by hand, don't auto-accept either
   side blindly.
2. If upstream has independently modified `database/strategy_book_db.py`
   (e.g. for Flow), re-verify after merging that:
   - `StrategyOrderTag` and `StrategyPosition` still have the `mode` column.
   - `get_strategy_legs()` still accepts an optional `mode` kwarg.
   - `_prune_old_tags()` still calls `commit()` unconditionally (the lock
     fix) — this is easy to silently lose in a three-way merge.
   - `close_all_legs_for_position()` is still present and still called from
     `sandbox/position_manager.py`'s `close_position()`,
     `_settle_expired_position()`, `cleanup_expired_contracts()`, and from
     `sandbox/catch_up_processor.py`'s `catch_up_mis_squareoff()` — a merge
     that silently drops one of these four call sites reopens Bug 1 for that
     specific settlement path without any error to notice it by.
   - `close_position()` still does NOT put anything in the reversing order's
     `strategy` field (see "Merge-conflict risk assessment" above for why a
     literal string there is actively wrong, not just unhelpful).
3. Run `cd upgrade && uv run migrate_strategy_book_mode.py --status` after
   any upgrade — if it reports "Migration needed", something reset the
   schema (e.g. a fresh install) and the migration needs to run again. It is
   idempotent and safe to re-run.
4. Run `uv run pytest test/test_strategy_tag_enrichment.py
   test/test_strategy_performance_service.py test/test_strategy_pnl_route.py
   test/test_orderbook_tradebook_strategy_tag.py
   test/test_strategy_book_prune_lock.py test/test_migrate_strategy_book_mode.py
   test/test_strategy_book_mode_separation.py
   test/test_close_all_legs_for_position.py -v` after any merge touching
   these files. `test_close_all_legs_for_position.py` (2026-09-28) covers
   long/short close, the `book_today_pnl` flag, the closed-trade ledger
   write, the no-op-on-no-match case, and the multi-strategy-sharing-one-
   symbol case — a failure here means the merge broke the fix for Bug 1.
   `attach_strategy_to_positions()` still has no dedicated test beyond the
   service-level ones above.
5. If upstream ships its own future migration touching `strategy_positions`
   or `strategy_order_tags`, check it against migration 012 in
   `upgrade/migrate_all.py` for ordering/compatibility before applying both.

## Longer-term option

Since the underlying per-strategy book (`database/strategy_book_db.py`) is
itself an upstream-authored file, this extension is a plausible candidate to
propose back to `marketcalls/openalgo` as a PR — doing so would eliminate the
upgrade-conflict risk in this checklist entirely rather than managing it
indefinitely. Not done as of 2026-09-25; revisit if merge conflicts on these
files become a recurring cost.

## Execution-contention changes, 2026-10-28 (Stage 1)

Core files changed so that background reads cannot queue ahead of orders and strategy data.
Read this before merging a newer `upstream/main`.

- `broker/flattrade/api/rate_limit.py`: `SlidingWindowLimiter` gains optional lanes (orders,
  background), a bounded background wait and per-class metrics. All lane settings are unset by
  default, so behaviour is unchanged. Env keys: `FLATTRADE_DATA_RESERVE_PER_SECOND`,
  `FLATTRADE_DATA_RESERVE_PER_MINUTE`, `FLATTRADE_DATA_BACKGROUND_PER_SECOND`,
  `FLATTRADE_DATA_BACKGROUND_PER_MINUTE`, `FLATTRADE_BACKGROUND_MAX_WAIT_SECONDS`.
- `broker/flattrade/api/data.py`: records latency and timeouts; sets `PACES_OWN_HISTORY = True`.
- `utils/broker_priority.py` (new): carries a call's priority to the limiter.
- `services/history_service.py`: skips the fixed 0.35 s spacer for a broker that sets
  `PACES_OWN_HISTORY`; identical overlapping history requests share one broker call.
- `sandbox/execution_engine.py`, `sandbox/position_manager.py`: quote calls are tagged critical
  (order pricing) or background (position valuation).
- `sandbox/websocket_execution_engine.py`: feed releases run on one worker, not on the fill path.
- `sandbox/order_manager.py`: order IDs are milliseconds since IST midnight, unique in-process.
- `restx_api/quotes.py`, `restx_api/data_schemas.py`, `services/quotes_service.py`,
  `sandbox/feed_price.py` (new): opt-in `max_age_seconds` answers a quote from the live feed.
  Sandbox order pricing does not use it.
- `services/strategy_performance_service.py`, `database/strategy_book_db.py`: the P&L page shows
  the current trading session only.
- `database/master_contract_cache_hook.py`: the `cache_loaded` notification is skipped when no Socket.IO server is bound to the process (the scheduler startup CLI) and never lets a failed emit stop the cache load or the Python strategy restore; the restore is not started from a process with no server (BUG-015).
- `sandbox/order_manager.py` (2026-11-16, BUG-019): `place_order` refuses, before the position lock, an identical strategy order (same symbol, side, quantity, price type and prices; MARKET orders ignore price) still being placed (409, "Duplicate order in flight", marker expires after 300 s, single process only). Entries from a strategy-tagged order can also receive this 409 while an identical one is in flight. A strategy-tagged MARKET order that only reduces the held position (netting is per user, symbol, exchange and product, not per strategy) makes no REST quote call (the ladder applies to strategy-tagged reduce-only MARKET exits only; untagged orders such as auto square-off and manual close keep the REST quote path and its fallback unchanged): a feed tick at most 10 s old (`sandbox/feed_price.py`, no bid/ask) fills it at the last traded price; otherwise it is accepted open at the position's last known price and filled by the execution engine on the next tick (with no feed and no REST, the poll loop auto-cancels such an accepted-open tagged exit after `SANDBOX_MAX_MARKET_ORDER_AGE_SECONDS`, default 300 s; with REST up, the polling fallback fills it from REST multiquotes); "Strategy-tagged" covers every REST API client, since the order schema requires `strategy`; untagged orders come only from the UI and internal paths. It is refused (400) only when there is no price at all. Other entries are unchanged.
- `sandbox/order_manager.py`, `broker/flattrade/api/data.py` (2026-12-01): logging only. SL, SL-M and LIMIT REST quote calls are timed into the existing "Slow sandbox place_order" line (`quote_calls_ms`); a Flattrade call slower than 5 s logs one warning with the endpoint and seconds. No change to execution, retries, timeouts, return values or the rate limiter.
- `signal_engine/engine/executor.py` (2026-12-02, BUG-042): a protective stop that the sandbox refused as "duplicate order in flight" is treated as unknown, not failed. The engine holds the stop for up to 300 s from the first refusal (the sandbox's own in-flight bound) instead of re-sending, so a stop that lands late is adopted and no twin is placed. Known limitations (sandbox only):
  - The hold belongs to the position, not to the strategy, symbol and side (2026-12-03, owner-approved policy A). Every caller passes `owner`, the entry order id of the position the stop protects. When a new position with another owner needs a stop while the old position's stop is still being placed (sandbox in-flight refusal only), the old episode is retired: the new stop is sent at once, and the old one is watched in memory (at most 4 episodes per key, 1800 s). `tracker.unregister` retires the episode of a closed position in the same way. A late old stop is cancelled by `resolve_stray_stops` only when it matches the retired episode's size and trigger and was placed after that episode started. A stop is not targeted while it is a tracked stop, the stop the executor recorded for the current position, or a carried-over stop; this is checked again under the key's stop lock just before the cancel, and a stop placement on the key waits for the cancel and its check (2026-12-03). On a closed position it is cancelled only after two consecutive checks and a readable position row with zero quantity. Every cancel is checked by a fresh order-book read; a cancel that fills is logged CRITICAL and no automatic order is placed; three failed cancels raise one escalation; after the key's watch ends or a new episode is retired onto it, a later problem can escalate again. When the duplicate cleanup must choose between several live stops it keeps, in order, the recorded kept id, `prior_keep`, then the executor's recorded stop for the current position, and only then the first in the book; a new position's stop sent while the stray watch holds a retired episode is recorded as the kept id only when the owner is not empty and a duplicate cleanup is pending on the key (2026-12-03). The preference for the executor's recorded stop over the first stop in the book also applies to live brokers: the recorded id is the tracked stop, so it is the stop to keep. When twin stops exist on a live broker, the only change is which twin is kept. The tracker runs the twin audit, then this stray check, then the duplicate cleanup, then escalations.
  - Same size and trigger as the old stop: the sandbox refuses the new stop while the old copy is in flight, so the new position has no stop for up to 300 s from the old episode's first refusal (the sandbox's own marker, not 300 s from the re-entry). If the old copy lands, it is taken over explicitly: a WARNING `STOP CARRIED OVER ... placed for entry E1 now protects entry E2` and the new entry is flagged `execution_issue` for performance analysis (a failed flag never breaks the stop path). If it never lands, the hold ends with the marker and the stop is sent.
  - An empty owner (a restored position with no entry order id) keeps the old per-key hold. A plain timeout with no in-flight refusal (live brokers) is never retired, so the in-flight hold is unchanged for live brokers (the duplicate cleanup preference described above still applies to them).
  - If the original stop never lands, the position has no stop for about 300 s, against about 25 to 30 s before this change. The 120 s twin audit is the backstop for stops that do land twice.
  - A placement that takes longer than 300 s can still be duplicated.
  - The hold, the episode owner and the stray watch are in memory. After an engine restart nothing remembers them: the first retry sends, and nothing watches a late old stop. The 120 s twin audit finds it only when it is an exact twin (same size and trigger) of the other live stops on the key and hands it to the duplicate cleanup; a late old stop of another size is neither cancelled nor alerted (restart seeding is not implemented).
  - An untracked stop of another size beside a tracked stop on an open position is escalated, not cancelled.
  - The key's stop lock can delay a stop placement on the same key for one stray cancel and its checking read (normally under 1 s, worst case about 24 s).
  - An in-flight refusal on a key that has live twin stops forgets the tracked stop id but keeps it as `prior_keep`. The next duplicate cleanup keeps that stop when it is still live, whatever the order of the book, so the tracked stop is not the one cancelled (2026-12-03). Tests: `TestKeptIdResetWithLiveTwinsPriorKeep` in `signal_engine/tests/test_stop_pending_duplicates.py`; the re-entry tests are in `signal_engine/tests/test_stop_reentry_episodes.py`.
- `sandbox/order_manager.py`, `sandbox/feed_price.py` (2026-12-04, BUG-007): a sandbox SL/SL-M order with a non-empty `strategy` field and no GTT leg (this includes chart-trading and TradingView orders, because the API requires a strategy value; empty-strategy and GTT orders keep the REST quote) checks its trigger against the symbol's live-feed tick, at most 5 s old, when this process's feed is alive (any tick in the last 30 s, `is_data_fresh` without a symbol). No REST quote is made when the feed is alive. A crossed trigger fills at once at the tick's last price (an SL whose limit is not met starts open); a missing, stale, future-dated or invalid tick leaves the order resting as trigger pending, and one INFO line records the decision. When the feed is not alive the REST quote check runs as before. A pre-fetched quote still takes precedence; margin still uses the trigger price; empty-strategy, GTT, MARKET and LIMIT orders are unchanged. Known limitation: under gunicorn (eventlet or gthread) and Docker the websocket proxy runs out of process, so this process never receives ticks and the REST path stays in use; the change only takes effect on the development server. Tests: `test/test_sandbox_stop_trigger_feed.py`.
- `signal_engine/engine/executor.py`, `signal_engine/engine/main.py`, `signal_engine/engine/tracker.py` (2026-12-04, BUG-059, KOTAKBANK [ORB-PY]): a runner stop moved to a new level whose placement outcome is unknown. Active in the sandbox only (`executor.sandbox_stop_rules()`: the engine started in analyze mode and no mode change has been detected yet (a flip can take up to about 90 s to be noticed)). On a live broker every changed path runs as before; `TestLiveUnchanged` in `signal_engine/tests/test_runner_stop_adoption.py` pins the tip's live trace. What the sandbox now does:
  - When a runner stop re-placement ends without success and a stop of exactly that quantity and new level was sent with an unknown outcome in the current episode (`executor.stop_outcome_unknown`), the tracked level moves to the new level with no stop id. The retry then looks for the late stop at the new level and adopts it; a stop at the old level is not sent while the outcome is unknown. A clear refusal with nothing outstanding keeps the old level, as before.
  - Quantity guard: the tracker's missing-stop retry, its reconcile-only adoption, the stop restore after a failed exit, the time-exit stop re-placement and the runner move read the order book before any send. A working stop of this strategy, symbol and side with the position's quantity is adopted instead of sending a second one, even at an older, looser level, and the tracked level follows it. A working stop of another quantity holds the send (logged) and is not cancelled by the guard. An unreadable book: a key with an unconfirmed submission is not re-sent (unchanged); a confirmed key sends (unchanged). The entry bracket is unchanged.
  - A valid stop is never cancelled to obtain a tighter one. When a late copy lands beside a working stop of the position's quantity, the working stop is kept and the copy is removed by the verified duplicate sweep. A stop larger than the position (for example the pre-partial 104 on a 52 runner) is not a valid stop: the correct-quantity stop is kept and the larger one cancelled by the same sweep. While the episode's copy may still land (up to 300 s), the duplicate resolver defers a mixed set (the copy beside a stop of another shape) to the retry instead of keeping the first stop in the book.
  Known limitations (2026-12-04):
  - Live crossed-level recovery is not implemented. Live behaviour is unchanged: a live position whose stop cannot be placed stays unprotected until an exit signal, a manual exit or the 14:45 time exit. No real-time notification exists, because outgoing Telegram was removed; the "SL FAILED" line is in the error log only.
  - The ambiguous-outcome level recording, the resolver deferral and the quantity guard are sandbox only.
  - A restart loses the in-memory episode state and the tracked level. If the late copy has landed before the first retry, the guard adopts it. If it lands after the first retry, a stop at the restored level is already working and the copy sits beside it (twice the position), with nothing that knows to remove it (pinned by `test_restart_mid_episode_documented_limit`).
  - A working stop of the wrong quantity with no correct-quantity stop beside it is held, logged and not cancelled; it stays until the trader acts or the copy lands.
  - A copy landing more than 300 s after its send, after the retry has already sent a stop at the same level, is an exact twin that the 120 s twin audit removes (unchanged).
  - The no-progress break-even move (`_no_progress_break_even`) has the same defect and is not changed (BUG-061).
  - R-multiple: the trades.db EXIT row `sl` and the engine's `_compute_r` log value use the stop at close, not the planned stop (the EXIT row has no planned-stop field). The R on the strategy P&L page uses the planned signal stop from the ENTRY row. No reporting or schema change (pinned by `test_close_row_sl_is_the_stop_at_close_after_a_moved_runner`).
