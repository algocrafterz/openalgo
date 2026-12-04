# Upgrade record: OpenAlgo 2.0.2.8 to 2.0.4.0

- Previous: 2.0.2.8 (merge base b4cf56ded). Target: 2.0.4.0 (tag commit e781b43e4, remote `upstream`).
- Date: 2026-12-04. Branch: `task/upstream-2.0.4.0` (merge commit fb811e649, one follow-up commit).
- Recovery: branch `task/upstream-2.0.4.0`; INT tip 207064cec; tag `pre-upgrade-2.0.2.8`.

## Adopted from upstream
- Server-started broker login, one broker at a time, sign-out reaching every sign-in, 3 AM rollover,
  broker keys (`utils/broker_keys`, `migrate_broker_keys.py`), lost-reply order safety (placeorder
  answers 502 "may have been placed" and is never auto-resent), Flattrade order updates over the
  market-data socket, Flattrade SL-M priced off the trigger with tick snapping (trigger 0 refused, 400),
  Flattrade per-fill tradebook quantities (#2464), pre-open history bars dropped, sandbox order ids
  unique, sandbox feed worker (#2192), sandbox charges, trigger-pending stops reported as `open`,
  alert channels, device sign-in, chart sync, react-router and ws security bumps, SDK 2.4.1.

## Retained fork code
- Discretionary ledger and per-fill reader, strategy P&L / performance / backtest pages and APIs,
  bug tracker view, strategy columns in order/trade/position books, `cancelAllOutcome`.
- Place-order source tag (inside upstream's lost-reply watch), Flattrade history floored-volume report,
  Angel chunk end, in-flight guard and reduce-only ladder in `sandbox/order_manager.py`.
- BUG-048 token re-check (`_cached_record_is_current`) on upstream's `_auth_record`; Flattrade OAuth re-login.
- `lightweight-charts` kept in `frontend/package.json` (fork charts still use it; upstream dropped it).

## Conflicts and resolutions
- Upstream taken: Flattrade `transform_data`/`order_data` (fork ledger block, rejection_reason kept),
  `sandbox/websocket_execution_engine.py`, `services/sandbox_service.py`, `sandbox/order_manager.py`
  order-id code (class-level fork lock dropped).
- Both kept: app.py, restx_api, subscribers, db_sessions, place_order_service, flattrade/angel data,
  test/conftest.py, migrate_all.py, docs/INDEX.md.
- Manual: `database/auth_db.py` (`_auth_record` returns the record, caller decrypts; fork re-check on
  cache hit and fill), `blueprints/brlogin.py` (a Flattrade OAuth code while already logged in goes
  through the normal started-login checks instead of a bare token store).
- Frontend: Navbar/navigation take upstream tabs; fork P&L, Performance, Backtests are always under
  More (`collapseBelow: 'always'`, More shown at every width). PnLTracker taken from upstream.
  `frontend/dist` rebuilt with Node 22.23.4; uv.lock regenerated with `uv lock`.
- CLAUDE.md: kept at the INT version (edit of a protected file was not approved). Proposed merged
  text: scratch `upgrade/CLAUDE.merged.proposed.md`.

## Migrations and config
- Upstream added: alert_channels, broker_keys, chart_sync, device_auth, muhurat_2026,
  password_reset_grants, sandbox_charges; `qty_freeze_oct` renamed to `qty_freeze_nov_2026`.
- `migrate_all.py`: 46 entries; the 8 fork migrations that exist in the tree run before upstream's
  new block (a test pins chart sync last). Fresh scratch DB and a copy of the live DB: 46 of 46
  succeeded, re-run also 46 of 46, exit 0.
- Run migrations before restart. An in-progress broker login will not complete after restart.

## signal_engine
- No file under `signal_engine/` changed. Place-order reply 5xx is already treated as unknown
  outcome (`executor.py:672`); working-status sets include `open` (`executor.py:23`, `tracker.py:467`).
- Headless scheduler login writes through `upsert_auth` (still compatible) and bypasses the new
  login fence; not exercised against a live broker.

## Tests (explicit files, scratch env)
- 38 `test/` files (auth cross-process, cache invalidation, broker keys, Flattrade, sandbox, cancel-all,
  migrations): 620 passed, 15 failed, 1 skipped, 13 errors.
- Failures: 6 Flattrade tradebook tests pin the old per-order quantity that upstream #2464 changed
  (pass at 207064cec); 9 failures and 13 errors in `test_ws_exec_async_unsubscribe.py` pin the removed
  fork unsubscribe worker. Tests were not edited.
- 8 `signal_engine/tests` files: 270 passed. `test_openalgoscheduler.py`: 96 passed (a generated
  `.env` in the worktree breaks one test; none present for the final run).
- App boots on a throwaway port set (5055, 18765, 15555): `/` 200, `/health` 200, `/login` 200.
- Not run: full suite, gthread suite (left to the orchestrator).

## Known limitations
- Tests listed above need an owner decision (replace or retire).
- Navbar e2e (`navbar-fit.spec.ts`) not run; More is now always visible.
