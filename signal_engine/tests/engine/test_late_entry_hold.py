"""Late-entry timeout MVP: an unresolved timed-out ENTRY is a durable, instrument-level hold.

Policy under test (owner-selected):
  * An empty / unreadable book, an unreadable filled quantity or any ambiguity NEVER releases.
  * Release is NEVER automatic (BUG-084): dead zero-fill rows are reported as evidence only; the
    operator releases through --resolve-entry.
  * Adoption of a late fill is disabled; matching rows are reported as evidence.
  * The hold is stored in the TIMEOUT row's context.timeout_hold, restored at startup (any date),
    blocks every strategy's new entry on the same (exchange, symbol), and is reconciled by the
    operator through ingest_outbox --resolve-entry.
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import db, executor, main, order_reconcile, startup
from signal_engine.intake import ingest_outbox
from signal_engine.engine.models import Action, Direction, Order, OrderStatus, Signal, TradeResult
from signal_engine.tests.risk_fixtures import _engine
from signal_engine.common.timeutils import IST

KEY = ("NTPC", "NSE")


def _signal(symbol="NTPC", strategy="BREAKOUT-PY"):
    return Signal(
        strategy=strategy, direction=Direction.LONG, symbol=symbol, entry=315.25, sl=314.3,
        tp=0.0, sig_id=f"{strategy}-{symbol}-1",
    )


def _order(symbol="NTPC", strategy="BREAKOUT-PY", qty=961):
    return Order(
        symbol=symbol, exchange="NSE", action=Action.BUY, quantity=qty, price=0.0,
        order_type="MARKET", product="MIS", strategy_tag=strategy,
    )


def _row(status="complete", order_id="L1", filled=None, qty=961, stamp="2099-01-01 00:00:00", symbol="NTPC"):
    row = {
        "symbol": symbol, "action": "BUY", "quantity": qty, "order_status": status,
        "orderid": order_id, "timestamp": stamp, "strategy": "BREAKOUT-PY",
    }
    if filled is not None:
        row["filled_quantity"] = filled
    return row


@pytest.fixture(autouse=True)
def _clean():
    def wipe():
        order_reconcile._uncertain.clear()
        order_reconcile._last_checked.clear()
        order_reconcile._last_alerted.clear()
        order_reconcile._last_aggregate.clear()
        order_reconcile._late_duplicates.clear()
        executor.UNRESOLVED_BROKER_IDENTITIES.clear()
        main._direction_claims.clear()

    wipe()
    yield
    wipe()


@pytest.fixture(autouse=True)
def _no_real_sleep():
    with patch("asyncio.sleep", AsyncMock()):
        yield


@pytest.fixture
def engine():
    eng = _engine(max_open_positions=3, max_trades_per_day=10)
    with patch.object(main, "risk_engine", eng):
        yield eng


def _hold(engine, state=order_reconcile.UNRESOLVED, symbol="NTPC", strategy="BREAKOUT-PY",
          age=400.0, watch=None, persist=True, qty=961):
    """A held entry exactly as the timeout path creates it, with its durable TIMEOUT row."""
    signal, order = _signal(symbol, strategy), _order(symbol, strategy, qty)
    since = datetime.now(IST).replace(microsecond=0) - timedelta(seconds=age)
    pending = main._begin_entry_hold(
        signal, order, since, state=state, watch_until=watch, evidence="seed"
    )
    if persist:
        row_id = db.save(signal, order, TradeResult(status=OrderStatus.TIMEOUT, message="t"))
        main._persist_entry_hold(pending, row_id)
    return pending


def _criticals():
    messages = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="CRITICAL")
    return messages, sink


# --- no release by empty book, repeated CRITICAL --------------------------------------------------


@pytest.mark.asyncio
async def test_empty_book_after_watch_keeps_hold_and_repeats_critical_every_600s(engine):
    pending = _hold(engine, state=order_reconcile.WATCHED, watch=datetime.now(IST) - timedelta(seconds=1))
    messages, sink = _criticals()
    try:
        with patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])):
            await main.sweep_unresolved_orders()
            first = [m for m in messages if "ENTRY UNRESOLVED" in m]
            assert len(first) == 1 and "row_id=" in first[0] and "NTPC" in first[0]
            order_reconcile._last_checked.clear()
            await main.sweep_unresolved_orders()  # inside 600 s: no repeat
            assert len([m for m in messages if "ENTRY UNRESOLVED" in m]) == 1
            order_reconcile._last_checked.clear()
            order_reconcile._last_alerted[("BREAKOUT-PY", "NTPC")] -= timedelta(seconds=601)
            await main.sweep_unresolved_orders()
            assert len([m for m in messages if "ENTRY UNRESOLVED" in m]) == 2
    finally:
        logger.remove(sink)
    assert pending.state == order_reconcile.UNRESOLVED
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert engine.pending_entries_for("BREAKOUT-PY") == 1
    assert any("Unresolved entry holds: count=1" in m for m in messages)  # one aggregate line


@pytest.mark.asyncio
async def test_unreadable_and_empty_payloads_are_not_proof(engine):
    _hold(engine)
    for book in (None, []):
        order_reconcile._last_checked.clear()
        with patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)):
            await main.sweep_unresolved_orders()
        assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is not None
    assert not order_reconcile.release_proof(
        order_reconcile.classify_book_detail([], "NTPC", "BUY", 961, datetime.now(IST))
    )


# --- no replacement entry; instrument-level block --------------------------------------------------


@pytest.mark.asyncio
async def test_no_replacement_entry_same_or_other_strategy_but_other_symbol_free(engine):
    _hold(engine)
    declined = AsyncMock()
    with patch.object(main, "_decline", declined):
        assert await main._entry_held_by_unresolved_order(_signal("NTPC", "BREAKOUT-PY")) is True
        assert await main._entry_held_by_unresolved_order(_signal("NTPC", "OTHER-STRAT")) is True
        assert await main._entry_held_by_unresolved_order(_signal("HAL", "BREAKOUT-PY")) is False
        other_exchange = _signal("NTPC", "OTHER-STRAT")
        other_exchange.exchange = "BSE"
        assert await main._entry_held_by_unresolved_order(other_exchange) is False
    assert declined.await_count == 2
    assert declined.await_args_list[0].kwargs["stage"] == "unresolved_entry_hold"


@pytest.mark.asyncio
async def test_instrument_block_warns_naming_the_holder(engine):
    _hold(engine)
    messages = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        with patch.object(main, "_decline", AsyncMock()):
            await main._entry_held_by_unresolved_order(_signal("NTPC", "OTHER-STRAT"))
    finally:
        logger.remove(sink)
    assert any("ENTRY REFUSED" in m and "BREAKOUT-PY" in m for m in messages)


@pytest.mark.asyncio
async def test_exit_of_a_tracked_position_is_not_blocked_by_an_instrument_hold(engine):
    """The block lives only in the NEW-entry gate; the exit path never consults it."""
    _hold(engine)
    import inspect

    assert "instrument_holder" not in inspect.getsource(main._handle_exit_locked)
    assert "_entry_held_by_unresolved_order" not in inspect.getsource(main._handle_exit_locked)


# --- evidence classification ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_fill_in_either_mode_is_reported_not_adopted(engine):
    pending = _hold(engine)
    adopt = AsyncMock()
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=[_row()])),
        patch.object(main, "_establish_position", adopt),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main.sweep_unresolved_orders()
        await main._adopt_untracked_entry(pending, "L1")
    adopt.assert_not_awaited()
    assert "complete=['L1']" in pending.evidence
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending


@pytest.mark.asyncio
async def test_ambiguous_candidates_stay_unresolved_and_are_listed(engine):
    pending = _hold(engine)
    book = [_row(order_id="A1", stamp="bad"), _row(order_id="A2", stamp="bad")]
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main.sweep_unresolved_orders()
    assert "A1" in pending.evidence and "A2" in pending.evidence
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending


def test_cancelled_with_partial_fill_is_partial_not_absent():
    match = order_reconcile.classify_book_detail(
        [_row(status="cancelled", order_id="P1", filled=300)], "NTPC", "BUY", 961, datetime.now(IST) - timedelta(days=1)
    )
    assert match.partial == ["P1"] and not match.dead_zero
    assert not order_reconcile.release_proof(match)


def test_unreadable_filled_quantity_is_never_read_as_zero():
    for bad in (None, "", "abc", -1, 1.5, True):
        row = {"filled_quantity": bad}
        assert order_reconcile.read_filled_quantity(row) is None
    assert order_reconcile.read_filled_quantity({}) is None
    assert order_reconcile.read_filled_quantity({"filled_quantity": "0"}) == 0
    match = order_reconcile.classify_book_detail(
        [_row(status="cancelled", order_id="U1")], "NTPC", "BUY", 961, datetime.now(IST) - timedelta(days=1)
    )
    assert match.dead_unknown == ["U1"] and not order_reconcile.release_proof(match)


@pytest.mark.asyncio
async def test_partial_fill_sets_partial_unresolved_state(engine):
    pending = _hold(engine)
    book = [_row(status="cancelled", order_id="P1", filled=300)]
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main.sweep_unresolved_orders()
    assert pending.state == order_reconcile.PARTIAL_UNRESOLVED
    assert db.get_timeout_hold(pending.row_id)["state"] == order_reconcile.PARTIAL_UNRESOLVED


# --- automatic release only on dead + readable zero fill ------------------------------------------


@pytest.mark.asyncio
async def test_dead_candidates_with_zero_fill_never_release_and_are_reported(engine):
    # INVERTED (BUG-084): was test_dead_candidates_with_zero_fill_release_and_clear_registry.
    # Dead zero-fill rows are evidence only: the hold, slot and registry key stay.
    pending = _hold(engine)
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    book = [_row(status="cancelled", order_id="D1", filled=0), _row(status="rejected", order_id="D2", filled="0")]
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    assert engine.pending_entries_for("BREAKOUT-PY") == 1
    assert not (db.get_timeout_hold(pending.row_id) or {}).get("resolution")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "book",
    [
        [_row(status="cancelled", order_id="D1", filled=0), _row(status="open", order_id="W1")],
        [_row(status="cancelled", order_id="D1")],  # fill unreadable
        [_row(status="cancelled", order_id="D1", filled=0), _row(status="cancelled", order_id="D2", filled=5)],
        [_row(status="cancelled", order_id="D1", filled=0), _row(status="complete", order_id="C1")],
    ],
)
async def test_mixed_or_unreadable_evidence_keeps_the_hold(engine, book):
    _hold(engine)
    with (
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
    ):
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is not None
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES


# --- tracker: cancelled tracked entry with a fill is not an orphan --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("book,expect_release", [
    ([{"orderid": "E1", "filled_quantity": 40}], False),
    ([], False),
    (None, False),
    ([{"orderid": "E1", "filled_quantity": 0}], True),
])
async def test_tracker_cancelled_entry_reads_the_fill_before_releasing(book, expect_release):
    from signal_engine.engine import tracker as tracker_mod

    trk = tracker_mod.PositionTracker(_engine(max_open_positions=3, max_trades_per_day=10))
    pos = MagicMock(fill_price=0.0, entry_order_id="E1", strategy="S", ever_seen_nonzero_qty=False)
    release = AsyncMock()
    with (
        patch.object(tracker_mod, "fetch_order_status", AsyncMock(return_value="cancelled")),
        patch.object(tracker_mod, "fetch_orderbook", AsyncMock(return_value=book)),
        patch.object(trk, "_release_orphan", release),
    ):
        result = await trk._verify_unconfirmed_fill("k", pos, timedelta(minutes=1), MagicMock())
    assert release.await_count == (1 if expect_release else 0)
    assert result == (tracker_mod._FILL_ORPHANED if expect_release else tracker_mod._FILL_WAIT)


# --- durability, restart, legacy rows -------------------------------------------------------------


def test_hold_is_persisted_in_trades_context_and_restored_at_restart(engine):
    pending = _hold(engine)
    hold = db.get_timeout_hold(pending.row_id)
    assert hold["state"] == "UNRESOLVED" and hold["quantity"] == 961 and hold["exchange"] == "NSE"
    assert hold["side"] == "BUY" and hold["strategy"] == "BREAKOUT-PY" and hold["symbol"] == "NTPC"
    # simulate a restart: memory gone, slot gone, registry gone
    order_reconcile._uncertain.clear()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    fresh = _engine(max_open_positions=3, max_trades_per_day=10)
    restored = startup._restore_entry_holds(fresh)
    assert len(restored) == 1 and restored[0].row_id == pending.row_id
    assert fresh.pending_entries_for("BREAKOUT-PY") == 1
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES
    assert startup._restore_entry_holds(fresh) == []  # idempotent: never doubled
    assert fresh.pending_entries_for("BREAKOUT-PY") == 1


def test_legacy_timeout_row_without_the_key_is_not_restored():
    db.save(_signal(), _order(), TradeResult(status=OrderStatus.TIMEOUT, message="Request timed out"))
    assert startup._restore_entry_holds(_engine(max_open_positions=3, max_trades_per_day=10)) == []
    assert not order_reconcile.entry_holds()


def test_timeout_context_keeps_the_entry_criteria_and_stays_json(engine):
    import json

    pending = _hold(engine)
    ctx = json.loads(
        db._get_connection().execute("SELECT context FROM trades WHERE id = ?", (pending.row_id,)).fetchone()[0]
    )
    assert "timeout_hold" in ctx and isinstance(ctx, dict)


@pytest.mark.asyncio
async def test_rollover_does_not_release_and_logs_held_across_day(engine):
    pending = _hold(engine, age=3 * 86400.0)
    messages, sink = _criticals()
    try:
        with (
            patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])),
            patch.object(main, "fetch_order_ids_today", MagicMock(return_value=set())),
        ):
            await main.sweep_unresolved_orders()
    finally:
        logger.remove(sink)
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is pending
    assert any("HELD ACROSS DAY" in m for m in messages)


def test_carried_hold_uses_position_capacity_but_not_the_new_days_trade_cap():
    eng = _engine(max_open_positions=1, max_trades_per_day=1)
    yesterday = (datetime.now(IST) - timedelta(days=1)).date()
    eng.reserve_entry("watch:BREAKOUT-PY:NTPC", "BREAKOUT-PY", "NTPC", since=yesterday)
    # trades/day cap 1 is untouched by the carried hold, but the one position slot is taken
    assert eng.pending_entries_for("BREAKOUT-PY") == 1
    assert not eng.check_exposure("BREAKOUT-PY")  # position cap (max 1) consumed
    roomy = _engine(max_open_positions=3, max_trades_per_day=1)
    roomy.reserve_entry("watch:BREAKOUT-PY:NTPC", "BREAKOUT-PY", "NTPC", since=yesterday)
    assert roomy.check_exposure("BREAKOUT-PY")  # not blocked by Max trades/day
    same_day = _engine(max_open_positions=3, max_trades_per_day=1)
    same_day.reserve_entry("watch:BREAKOUT-PY:NTPC", "BREAKOUT-PY", "NTPC", since=datetime.now(IST).date())
    assert not same_day.check_exposure("BREAKOUT-PY")  # same-day hold keeps today's semantics


@pytest.mark.asyncio
async def test_untracked_exit_recovery_refused_for_a_held_symbol(engine):
    _hold(engine)
    sig = MagicMock(symbol="NTPC", strategy="BREAKOUT-PY", exchange="NSE", product=None)
    with (
        patch.object(executor, "UNRESOLVED_REGISTRY_READY", True),
        patch.object(main, "fetch_positionbook", AsyncMock(side_effect=AssertionError("no read"))),
    ):
        assert await main._recover_position_from_broker(sig) is None


@pytest.mark.asyncio
async def test_time_exit_sends_and_cancels_nothing_for_a_held_symbol(engine):
    from signal_engine.engine import tracker as tracker_mod

    _hold(engine)
    trk = tracker_mod.PositionTracker(engine)
    boom = AsyncMock(side_effect=AssertionError("must not touch a held, untracked symbol"))
    with patch.object(tracker_mod, "cancel_order", boom), patch.object(tracker_mod, "place_sl_order", boom):
        await trk.time_exit_all()
    boom.assert_not_awaited()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is not None


@pytest.mark.asyncio
async def test_entry_cutoff_keeps_the_hold(engine):
    _hold(engine)
    late = datetime.now(IST).replace(hour=15, minute=29)
    with (
        patch.object(main, "_now_ist", lambda: late),
        patch.object(main, "fetch_orderbook", AsyncMock(return_value=[])),
    ):
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is not None


# --- operator reconciliation ----------------------------------------------------------------------


def _resolve(row, **kw):
    args = dict(
        symbol="NTPC", exchange="NSE", order_id="B123", status="cancelled", filled_qty="0",
        note="seen cancelled in broker UI", confirm_none=False,
    )
    args.update(kw)
    return ingest_outbox.resolve_entry_hold(
        row, args["symbol"], args["exchange"], args["order_id"], args["status"], args["filled_qty"],
        args["note"], confirm_none=args["confirm_none"],
    )


@pytest.mark.asyncio
async def test_operator_resolution_dead_zero_releases_without_restart(engine):
    pending = _hold(engine)
    ok, _msg = _resolve(pending.row_id)
    assert ok
    res = db.get_timeout_hold(pending.row_id)["resolution"]
    assert res["operator"] and res["at"] and res["order_id"] == "B123" and res["note"]
    with patch.object(main, "fetch_orderbook", AsyncMock(side_effect=AssertionError("no book needed"))):
        await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
    assert KEY not in executor.UNRESOLVED_BROKER_IDENTITIES
    assert engine.pending_entries_for("BREAKOUT-PY") == 0
    assert db.fetch_unresolved_timeout_holds() == []


@pytest.mark.asyncio
async def test_operator_resolution_with_a_fill_releases_slot_keeps_registry(engine):
    pending = _hold(engine)
    ok, _ = _resolve(pending.row_id, status="complete", filled_qty="961")
    assert ok
    await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain("BREAKOUT-PY", "NTPC") is None
    assert engine.pending_entries_for("BREAKOUT-PY") == 0
    assert KEY in executor.UNRESOLVED_BROKER_IDENTITIES  # manual exposure stays unresolved


@pytest.mark.parametrize(
    "kw",
    [
        dict(note=""), dict(note="   "), dict(order_id=""), dict(status=""), dict(status="open"),
        dict(status="unknown"), dict(filled_qty=""), dict(filled_qty="-1"), dict(filled_qty="1.5"),
        dict(filled_qty="abc"), dict(status="complete", filled_qty="0"),
        dict(status="complete", filled_qty="5"),  # complete must equal the order quantity
        dict(filled_qty="99999"), dict(order_id="B1", confirm_none=True),
        dict(order_id="NONE"),  # NONE without --confirm-none
        dict(order_id="NONE", confirm_none=True, filled_qty="3", status="cancelled"),
        dict(order_id="NONE", confirm_none=True, status="complete"),
        dict(symbol="HAL"), dict(exchange="BSE"),
    ],
)
def test_operator_resolution_refuses_missing_or_contradictory_evidence(engine, kw):
    pending = _hold(engine)
    ok, msg = _resolve(pending.row_id, **kw)
    assert not ok and msg.startswith("refused")
    assert not db.get_timeout_hold(pending.row_id).get("resolution")  # hold retained


def test_operator_none_with_confirm_and_note_is_accepted(engine):
    pending = _hold(engine)
    ok, _ = _resolve(pending.row_id, order_id="NONE", confirm_none=True, note="no order in broker book")
    assert ok


def test_operator_resolution_refuses_a_wrong_row_and_a_second_resolution(engine):
    pending = _hold(engine)
    plain = db.save(_signal("HAL"), _order("HAL"), TradeResult(status=OrderStatus.TIMEOUT, message="t"))
    ok, msg = _resolve(plain, symbol="HAL")
    assert not ok and "not an unresolved entry hold" in msg  # legacy row
    ok, msg = _resolve(99999)
    assert not ok
    assert _resolve(pending.row_id)[0]
    ok, msg = _resolve(pending.row_id)
    assert not ok and "not an unresolved entry hold" in msg


def test_cli_main_dispatches_resolve_entry(engine, capsys):
    pending = _hold(engine)
    code = ingest_outbox.main([
        "--resolve-entry", str(pending.row_id), "--symbol", "NTPC", "--exchange", "NSE",
        "--order-id", "B1", "--status", "rejected", "--filled-qty", "0", "--note", "checked",
    ])
    assert code == 0 and "resolved" in capsys.readouterr().out


# --- disabled adoption hook, regression -----------------------------------------------------------


def test_adoption_is_disabled_by_default_and_the_identifier_hook_is_evidence_only():
    assert order_reconcile.LATE_ADOPTION_ENABLED is False
    since = datetime.now(IST) - timedelta(seconds=5)
    absent = order_reconcile.classify_book_detail([_row(stamp="2099-01-01 00:00:00")], "NTPC", "BUY", 961, since)
    assert absent.identified == []
    found = order_reconcile.classify_book_detail(
        [_row(order_id="ID9")], "NTPC", "BUY", 961, since, identifier="ID9"
    )
    assert found.identified == ["ID9"] and not order_reconcile.release_proof(found)


@pytest.mark.asyncio
async def test_on_time_entry_success_path_is_unchanged(engine):
    """A normal accepted entry creates no hold and no TIMEOUT row."""
    sig, order = _signal(), _order()
    with (
        patch.object(main, "send_order", AsyncMock(return_value=TradeResult(order_id="OK1", status=OrderStatus.SUCCESS))),
        patch.object(main, "_notify_entry_outcome", AsyncMock()),
        patch.object(main, "_establish_position", AsyncMock()) as establish,
        patch.object(main, "_entry_held_by_unresolved_order", AsyncMock(return_value=False)),
        patch.object(main, "_resolve_entry_capital", AsyncMock(return_value=100000.0)),
        patch.object(main, "_resolve_entry_quantity", AsyncMock(return_value=(961, True, 961))),
        patch.object(main, "_log_entry_sizing", MagicMock(return_value=1.0)),
        patch.object(main, "_build_entry_order", lambda s, q, a: order),
        patch.object(main, "_entry_stale_before_send", AsyncMock(return_value=False)),
    ):
        await main._place_reserved_entry(sig)
    establish.assert_awaited_once()
    assert not order_reconcile.entry_holds()
    assert db.fetch_unresolved_timeout_holds() == []
