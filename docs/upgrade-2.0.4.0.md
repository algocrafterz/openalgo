# Upgrade record: OpenAlgo 2.0.2.8 to 2.0.4.0

- Previous: 2.0.2.8 (merge base b4cf56ded). Target: 2.0.4.0 (tag commit e781b43e4, remote `upstream`).
- Date: 2026-12-04. Branch: `task/upstream-2.0.4.0` (merge commit fb811e649, then the commits below).
- Recovery: branch `task/upstream-2.0.4.0`; INT tip 207064cec; tag `pre-upgrade-2.0.2.8`.

## Adopted from upstream
- Server-started broker login (one broker at a time), sign-out reaching every sign-in, 3 AM rollover,
  broker keys, lost-reply order safety (placeorder 502 "may have been placed", never auto-resent),
  Flattrade order updates over the market-data socket, Flattrade SL-M priced off the trigger (trigger 0
  refused, 400), Flattrade per-fill tradebook (#2464), sandbox feed worker (#2192), sandbox charges,
  trigger-pending stops reported as `open`, alert channels, device sign-in, chart sync, react-router and
  ws security bumps, SDK 2.4.1.

## Retained fork code
- Discretionary ledger and per-fill reader, strategy P&L / performance / backtest pages and APIs, bug
  tracker view, strategy columns in books, `cancelAllOutcome`, place-order source tag, Flattrade
  floored-volume report, Angel chunk end, in-flight guard and reduce-only ladder in
  `sandbox/order_manager.py`, BUG-048 token re-check on upstream's `_auth_record`, Flattrade OAuth
  re-login, `lightweight-charts`.

## Conflicts and resolutions
- Upstream taken: Flattrade `transform_data`/`order_data`, `sandbox/websocket_execution_engine.py`,
  `services/sandbox_service.py`, `sandbox/order_manager.py` order-id code, PnLTracker.
- Both kept: app.py, restx_api, subscribers, db_sessions, place_order_service, flattrade/angel data,
  test/conftest.py, migrate_all.py, docs/INDEX.md.
- Manual: `database/auth_db.py` (`_auth_record` returns the record, caller decrypts; fork re-check on
  cache hit and fill), `blueprints/brlogin.py` (Flattrade code while logged in uses the started-login checks).
- Frontend: upstream tabs; fork P&L, Performance, Backtests always under More. `frontend/dist` rebuilt
  with Node 22.23.4; uv.lock regenerated.

## Migrations and config
- `migrate_all.py`: 46 entries; the 8 fork migrations run before upstream's new block (a test pins chart
  sync last). Fresh scratch DB and a copy of the live DB: 46 of 46, re-run 46 of 46.
- Run migrations before restart. An in-progress broker login will not complete after restart.

## Commits after the merge
- 49fe5ff9f migration order; ee0f9a99d first version of this record.
- d30534309 code fixes from the independent review:
  - `services/orderstatus_service.py`: /orderstatus average_price is the quantity-weighted average of ALL
    tradebook rows of the order (was the first row, which since #2464 is one fill's price: 5@105 + 20@100
    gave 105.0, true 101.0). It feeds signal_engine fill price and the bad-fill guard.
  - `signal_engine/analysis/__main__.py` `_merge_fills`: counts repeats of the no-trade-id key, so two
    same-second equal fills are not collapsed; trade-id dedupe kept.
  - New tests, failing before the fix: `test/test_orderstatus_multifill_avg.py`,
    `signal_engine/tests/test_merge_fills_repeats.py`.
- 5a51132a4 tests updated for upstream per-fill semantics: 6 Flattrade tradebook tests (order
  261117000004 is rows of 23 and 2; raw mapper 5 @ 101.25) and 2 Navbar More-menu expectations.
- d6d701406 retired `test/test_ws_exec_async_unsubscribe.py` (pinned the removed fork unsubscribe worker;
  no other references; replacement covered by `test_gthread_sandbox_lifecycle.py`).

## Operational notes
- Flattrade login: a code that did not start in OpenAlgo is refused (LOGIN_NOT_STARTED). A browser still
  logged in with a stale token goes to /dashboard and starts no login. Recovery: Logout, Select Broker,
  log in.
- Scheduler login (`openalgoscheduler.py`, writes via `upsert_auth`, bypasses the login fence): if
  `register_session` fails (only logged), a stale logged-in browser can revoke the fresh token and the
  08:00 master-contract refresh is skipped; no LoginAttempt row is written (strategy_module broker binding
  cannot attribute its orders); an intraday restart with a stale master contract downloads during
  market hours. Flattrade keys must stay in `.env` for the headless login.
- Do not upgrade mid-day after an EOD snapshot: pre-upgrade order-level rows would double count.

## Open owner decisions
- CLAUDE.md merge: proposal at `~/.hermes/cache/scratch/upgrade/CLAUDE.merged.proposed.md`, not applied
  (CLAUDE.md is at the INT version).
- `docs/CHANGELOG.md` not touched.
- Sandbox charges shift paper P&L; performance pages are not comparable across the upgrade.
- Flattrade SL-M modify still sends SL-MKT (pre-existing; Noren refuses it).
- Let start_broker_login restart when the stored token fails a broker check, or keep the rule above.
- Not verified: Playwright `navbar-fit.spec.ts`, WS reconnect after login, shadow recorder reconnect.

## Final test results (explicit files, scratch env; full suite not run)
- New tests + `test_tradebook_snapshot.py`: 35 passed (5 of 9 new tests failed before the fix).
- 5 Flattrade tradebook files: 52 passed.
- 8 orderstatus-referencing `test/` files: 147 passed, 3 skipped. 30 signal_engine files using
  `fetch_order_fill_price`: 708 passed.
- vitest Navbar, Positions, OrderBook: 25 passed.
- Earlier review batches (auth 54, sandbox lifecycle 84, scheduler) passed. `test/test_auto_login.py` has
  16 env-dependent failures, untouched by the merge.

## Merge of INT db4598ebc (BUG-007 stop trigger on feed, BUG-059 runner stop adoption)
- Merge commit 24daf13e8, 0 conflicts (`sandbox/order_manager.py` auto-merged).
- Interaction verdict SAFE: upstream order-id scheme (`_generate_order_id`, process-wide `_order_id_lock`, leaf lock)
  and our feed stop check (`order_manager.py` ~L740-800) do not share locks; the engine's `_lock` is released
  before it fires a tick, so no lock-order inversion. `api_order_status` reports trigger pending as "open";
  signal_engine treats "trigger pending" and "open" alike (`executor.py:24`, `tracker.py:468`).
- Not covered: two worker processes could draw the same millisecond id (check-then-insert; unique index rejects).
- Tests, explicit files, scratch env: sandbox/stop/runner-adoption 445 passed 10 skipped; gthread sandbox +
  sandbox files 244 passed 2 skipped; Flattrade/orderstatus/fills 175 passed 3 skipped; 9 auth files 50 passed;
  signal_engine executor/tracker/main/stop files 724 passed.
- `test/test_device_auth_api_gate.py` fails to collect here: stdlib `test` package shadows `test/` (no `__init__.py`).
  New upstream file, not caused by this merge. gunicorn and eventlet are not installed in this venv.

## Post-merge fixes (Flattrade failed read, SL-M zero trigger, tracker test)
- Flattrade `get_api_response` (`broker/flattrade/api/order_api.py`): a reply that is not JSON (HTML gateway page, 502 body) now returns
  `{"status":"error",...}` instead of `{"stat":"Not_Ok",...}`. The order, position and trade book services answer 500 for it, so
  signal_engine reads an unreadable book, not an empty one. A JSON `Not_Ok` "no data" is still an empty success. New file
  `test/test_flattrade_failed_read.py` (15 tests; 10 failed before the fix); `test_flattrade_issue_2386.py` follows the new shape.
- SL-M zero trigger: cannot reach the Flattrade adapter by design. Validator (`sl > 0`), parser (finite) and `round_to_tick`
  (raises on 0, negative, NaN) stop it before send. Only a SHORT stop under 0.01 would round down to 0, which no NSE price does. If it did,
  the adapter refuses (SLMOrderRefused, 400). `test_sl_m_with_zero_trigger_price` now expects the refusal.
- Unprotected position with sl=0 (NOT fixed by this upgrade; pre-existing; tracked separately as proposed BUG-065, entry awaiting
  owner approval in `~/.hermes/trackers/sl0-guard-bug-entry.md`): a recovered position with sl=0 makes `round_to_tick` raise ValueError
  inside `tracker._retry_missing_sl`, not caught per position. The exception reaches the poll loop, which survives and logs
  'Position tracker poll failed' with a rate-limited poll-failed alert. The 'SL FAILED / STILL UNPROTECTED' alert is NOT reached,
  that position never gets a stop, and other positions' stop retries are skipped for that cycle.
- `test_the_real_tracker_copy_still_loads_and_lists` no longer hardcodes 24 bugs (the register has 41); it compares with the file.
- Final status of the two earlier failures: both fixed, test-only. `test/test_position_read_failure.py` fails to collect
  (`KeyError: 'sahi'`) on the unchanged tip too; upstream, not touched.
- Re-merge of INT `0c0a47e5c` (lifecycle incident classifier and reconciler, `signal_engine/ops/lifecycle.py` + test): not wired
  (no importer outside its own test and `__main__`), no import-time I/O; no conflicts; 790 ops tests and 180 regression tests passed.
