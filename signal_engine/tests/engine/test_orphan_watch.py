"""Orphan detector, hold escalation and the safer --resolve-entry output (all alert-only).

2026-12-30 ATHERENERG and LAURUSLABS: a timed-out entry filled at the broker, the sweep found the
completed row, and nothing protected the position. These tests pin the alert-only answer: the
detector and the escalation log CRITICAL and never place or cancel an order.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from signal_engine.engine import api_client, db, executor, main, order_reconcile, orphan_config, orphan_watch
from signal_engine.intake import ingest_outbox
from signal_engine.common import config
from signal_engine.engine.models import Action, Direction, Order, OrderStatus, Signal, TradeResult
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position

NOW = datetime(2026, 12, 30, 10, 30, 0, tzinfo=IST)
TAIL = "BREAKINGTRADE-TAIL"


def _cfg(**over):
    base = dict(
        enabled_analyze=True, enabled_live=True, check_interval_seconds=60.0, min_age_seconds=90.0,
        confirm_checks=2, re_alert_seconds=600.0, re_alert_backoff=1.0, max_re_alert_seconds=600.0,
        max_alerts_per_symbol_per_day=30, hold_escalation_age_minutes=5.0, hold_re_alert_seconds=600.0,
    )
    base.update(over)
    return orphan_config.OrphanConfig(**base)


def _fill(symbol="ATHERENERG", action="BUY", qty=100, tag=TAIL, order_id="F1", status="complete"):
    return {"symbol": symbol, "action": action, "quantity": qty, "order_status": status,
            "orderid": order_id, "strategy": tag, "exchange": "NSE", "filled_quantity": qty}


def _pos(symbol="ATHERENERG", qty=100, product="MIS"):
    return {"symbol": symbol, "exchange": "NSE", "product": product, "quantity": qty}


def _tracked(symbol="ATHERENERG", qty=100, strategy=TAIL, direction=Direction.LONG):
    return SimpleNamespace(symbol=symbol, strategy=strategy, exchange="NSE", direction=direction, quantity=qty)


def _hold_obj(symbol="ATHERENERG", qty=100, action="BUY", strategy=TAIL, evidence="", age_min=0.0, row_id=7):
    return order_reconcile.UncertainOrder(
        strategy=strategy, symbol=symbol, action=action, quantity=qty,
        since=NOW - timedelta(minutes=age_min), kind="ENTRY", state=order_reconcile.UNRESOLVED,
        row_id=row_id, exchange="NSE", product="MIS", evidence=evidence,
    )


def _eval(det, at, *, book, pos, tracked=(), holds=(), ack=()):
    return det.evaluate(orderbook=book, positionbook=pos, tracked=list(tracked), holds=list(holds),
                        acknowledged=set(ack), now=at)


def _run_until_alert(det, *, book, pos, tracked=(), holds=(), start=NOW, checks=4, step=60):
    found = []
    for i in range(checks):
        found += _eval(det, start + timedelta(seconds=step * i), book=book, pos=pos,
                       tracked=tracked, holds=holds)
    return found


# --- detector ----------------------------------------------------------------------------------


def test_true_positive_untracked_tagged_fill_is_attributed():
    det = orphan_watch.OrphanDetector(_cfg())
    found = _run_until_alert(det, book=[_fill()], pos=[_pos()])
    assert len(found) == 1
    f = found[0]
    assert (f.symbol, f.kind, f.surplus, f.strategies, f.order_ids) == ("ATHERENERG", "TAGGED", 100, (TAIL,), ("F1",))
    text = f.message()
    assert "NO STOP" in text and "SELL 100 ATHERENERG" in text and "Alert only" in text


def test_no_alert_until_confirmed_and_old_enough():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _eval(det, NOW, book=[_fill()], pos=[_pos()]) == []  # first sighting
    assert _eval(det, NOW + timedelta(seconds=30), book=[_fill()], pos=[_pos()]) == []  # < 90 s
    assert len(_eval(det, NOW + timedelta(seconds=95), book=[_fill()], pos=[_pos()])) == 1


def test_no_false_positive_when_the_position_is_tracked():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det, book=[_fill()], pos=[_pos()], tracked=[_tracked()]) == []


def test_no_false_positive_after_a_partial_exit_or_a_closed_trade():
    det = orphan_watch.OrphanDetector(_cfg())
    book = [_fill(), _fill(action="SELL", qty=50, order_id="X1")]
    assert _run_until_alert(det, book=book, pos=[_pos(qty=50)], tracked=[_tracked(qty=50)]) == []
    det2 = orphan_watch.OrphanDetector(_cfg())
    closed = [_fill(), _fill(action="SELL", qty=100, order_id="X2")]
    assert _run_until_alert(det2, book=closed, pos=[_pos(qty=0)]) == []


def test_a_held_entry_is_expected_exposure_the_escalation_owns_it():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det, book=[_fill()], pos=[_pos()], holds=[_hold_obj()]) == []


def test_tagged_fill_with_a_flat_broker_is_not_an_orphan():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det, book=[_fill()], pos=[_pos(qty=0)]) == []
    # An overnight leg closed today: tagged net is -10, tracked 0, broker flat.
    det2 = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det2, book=[_fill(action="SELL", qty=10)], pos=[_pos(qty=0)]) == []


def test_broker_surplus_without_a_tagged_fill_is_reported_unattributed():
    det = orphan_watch.OrphanDetector(_cfg())
    found = _run_until_alert(det, book=[], pos=[_pos(qty=30)])
    assert [(f.kind, f.surplus) for f in found] == [("UNATTRIBUTED", 30)]
    assert "no strategy tag" in found[0].message()


def test_less_at_the_broker_than_tracked_is_not_an_orphan():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det, book=[_fill()], pos=[_pos(qty=40)], tracked=[_tracked(qty=100)]) == []


def test_unreadable_position_book_never_claims_an_orphan():
    det = orphan_watch.OrphanDetector(_cfg())
    assert _run_until_alert(det, book=[_fill()], pos=None) == []


def test_acknowledged_symbol_is_silent():
    det = orphan_watch.OrphanDetector(_cfg())
    found = []
    for i in range(4):
        found += _eval(det, NOW + timedelta(seconds=60 * i), book=[_fill()], pos=[_pos()],
                       ack={("ATHERENERG", "NSE")})
    assert found == []


def test_shared_symbol_attributes_only_the_untracked_strategy():
    det = orphan_watch.OrphanDetector(_cfg())
    book = [_fill(qty=100, tag="BREAKINGTRADE", order_id="A1"), _fill(qty=40, tag=TAIL, order_id="B1")]
    found = _run_until_alert(det, book=book, pos=[_pos(qty=140)],
                             tracked=[_tracked(qty=100, strategy="BREAKINGTRADE")])
    assert len(found) == 1 and found[0].strategies == (TAIL,) and found[0].surplus == 40


def test_short_orphan_reads_as_short_and_the_close_is_a_buy():
    det = orphan_watch.OrphanDetector(_cfg())
    found = _run_until_alert(det, book=[_fill(action="SELL", qty=25)], pos=[_pos(qty=-25)])
    assert found[0].surplus == -25 and "BUY 25 ATHERENERG" in found[0].message()


# --- throttling and restart ---------------------------------------------------------------------


def test_one_alert_per_symbol_then_the_configured_interval():
    det = orphan_watch.OrphanDetector(_cfg(re_alert_seconds=600.0, max_re_alert_seconds=600.0))
    first = _run_until_alert(det, book=[_fill()], pos=[_pos()], checks=3)
    assert len(first) == 1
    # still orphaned, inside 600 s of the alert: silent
    quiet = _run_until_alert(det, book=[_fill()], pos=[_pos()], start=NOW + timedelta(seconds=300), checks=3)
    assert quiet == []
    again = _eval(det, NOW + timedelta(seconds=120 + 601), book=[_fill()], pos=[_pos()])
    assert len(again) == 1


def test_backoff_doubles_the_wait_and_is_capped():
    cfg = _cfg(re_alert_seconds=100.0, re_alert_backoff=2.0, max_re_alert_seconds=300.0)
    assert [orphan_watch._backoff_wait(cfg, n) for n in (1, 2, 3, 4)] == [100.0, 200.0, 300.0, 300.0]


def test_daily_cap_stops_the_repeats_and_a_new_day_resets():
    det = orphan_watch.OrphanDetector(_cfg(re_alert_seconds=30.0, max_re_alert_seconds=30.0,
                                           max_alerts_per_symbol_per_day=2))
    sent = 0
    for i in range(12):
        sent += len(_eval(det, NOW + timedelta(seconds=60 * i), book=[_fill()], pos=[_pos()]))
    assert sent == 2
    nxt = NOW + timedelta(days=1)
    sent = sum(len(_eval(det, nxt + timedelta(seconds=60 * i), book=[_fill()], pos=[_pos()])) for i in range(3))
    assert sent == 1


def test_cleared_mismatch_starts_a_new_episode():
    det = orphan_watch.OrphanDetector(_cfg())
    assert len(_run_until_alert(det, book=[_fill()], pos=[_pos()])) == 1
    _eval(det, NOW + timedelta(minutes=10), book=[_fill()], pos=[_pos()], tracked=[_tracked()])  # cleared
    again = _run_until_alert(det, book=[_fill()], pos=[_pos()], start=NOW + timedelta(minutes=11))
    assert len(again) == 1


def test_restart_realerts_once_and_a_restored_position_is_not_an_orphan():
    det1 = orphan_watch.OrphanDetector(_cfg())
    assert len(_run_until_alert(det1, book=[_fill()], pos=[_pos()])) == 1
    det2 = orphan_watch.OrphanDetector(_cfg())  # restart: state is in memory only
    assert len(_run_until_alert(det2, book=[_fill()], pos=[_pos()], start=NOW + timedelta(minutes=30))) == 1
    det3 = orphan_watch.OrphanDetector(_cfg())  # restart, startup reconcile restored the leg
    assert _run_until_alert(det3, book=[_fill()], pos=[_pos()], tracked=[_tracked()]) == []


# --- no orders, ever ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_reads_only_the_order_book_and_position_book(logged):
    calls = []

    async def fake_post(endpoint, payload=None, *a, **k):
        calls.append(endpoint)
        if endpoint == "orderbook":
            return {"status": "success", "data": {"orders": [_fill()]}}
        if endpoint == "positionbook":
            return {"status": "success", "data": [_pos()]}
        raise AssertionError(f"detector called {endpoint}")

    det = orphan_watch.OrphanDetector(_cfg(confirm_checks=1, min_age_seconds=0.0))
    src = orphan_watch.Sources(
        fetch_orderbook=api_client.fetch_orderbook, fetch_positionbook=api_client.fetch_positionbook,
        tracked=lambda: [], holds=lambda: [], acknowledged=set, now=lambda: NOW,
    )
    with patch.object(api_client, "_post_json", fake_post), patch.object(api_client, "_auth", lambda: {}):
        found = await orphan_watch.run_pass(det, src)
    assert len(found) == 1 and sorted(set(calls)) == ["orderbook", "positionbook"]
    assert logged.has("ORPHAN POSITION ATHERENERG", "CRITICAL")


def test_module_has_no_order_placing_or_cancelling_code():
    src = Path(orphan_watch.__file__).read_text()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    for word in ("placeorder", "place_order", "cancelorder", "cancel_order", "send_order", "closeposition",
                 "executor", "api_client", "build_order"):
        assert word not in code.lower(), word


# --- tracker wiring -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tracker_starts_one_background_pass_per_interval_in_enabled_modes():
    tracker = PositionTracker(_make_engine())
    started = []

    async def fake_pass(detector, src):
        started.append(src)
        await asyncio.sleep(0)
        return []

    with patch.object(orphan_config, "get", lambda: _cfg(enabled_live=False)), \
         patch.object(orphan_watch, "run_pass", fake_pass), \
         patch.object(db, "_TRADE_MODE", "analyze"):
        tracker._maybe_start_orphan_check()
        tracker._maybe_start_orphan_check()  # inside the interval, and one already in flight
        await tracker._orphan_task
        assert len(started) == 1
        tracker._orphan_last_started -= 61.0
        tracker._maybe_start_orphan_check()
        await tracker._orphan_task
        assert len(started) == 2
    with patch.object(orphan_config, "get", lambda: _cfg(enabled_live=False)), \
         patch.object(orphan_watch, "run_pass", fake_pass), patch.object(db, "_TRADE_MODE", "live"):
        t2 = PositionTracker(_make_engine())
        t2._maybe_start_orphan_check()
        assert t2._orphan_task is None
    with patch.object(orphan_config, "get", lambda: _cfg()), \
         patch.object(orphan_watch, "run_pass", fake_pass), patch.object(db, "_TRADE_MODE", "unknown"):
        t3 = PositionTracker(_make_engine())
        t3._maybe_start_orphan_check()
        assert t3._orphan_task is None


@pytest.mark.asyncio
async def test_a_failing_pass_never_raises_into_the_poll():
    tracker = PositionTracker(_make_engine())

    async def boom(detector, src):
        raise RuntimeError("book exploded")

    with patch.object(orphan_config, "get", lambda: _cfg()), patch.object(orphan_watch, "run_pass", boom), \
         patch.object(db, "_TRADE_MODE", "analyze"):
        tracker._maybe_start_orphan_check()
        with pytest.raises(RuntimeError):
            await tracker._orphan_task
    # the done-callback logged it; starting again later is allowed
    assert tracker._orphan_task.done()


@pytest.mark.asyncio
async def test_tracker_pass_sees_tracked_positions_and_holds_as_expected():
    tracker = PositionTracker(_make_engine())
    tracker.register(_make_position(symbol="ATHERENERG", strategy=TAIL, quantity=100))
    captured = {}

    async def spy(detector, src):
        captured["tracked"] = [p.symbol for p in src.tracked()]
        captured["now"] = src.now()
        return []

    with patch.object(orphan_config, "get", lambda: _cfg()), patch.object(orphan_watch, "run_pass", spy), \
         patch.object(db, "_TRADE_MODE", "analyze"):
        tracker._maybe_start_orphan_check()
        await tracker._orphan_task
    assert captured["tracked"] == ["ATHERENERG"] and captured["now"].tzinfo is not None


# --- config -------------------------------------------------------------------------------------


def test_real_config_section_parses_and_defaults_to_alert_in_both_modes():
    cfg = orphan_config.parse(config._load_yaml())
    assert cfg.enabled_analyze is True and cfg.enabled_live is True


@pytest.mark.parametrize("key", [
    "enabled_analyze", "enabled_live", "check_interval_seconds", "min_age_seconds", "confirm_checks",
    "re_alert_seconds", "re_alert_backoff", "max_re_alert_seconds", "max_alerts_per_symbol_per_day",
    "hold_escalation_age_minutes", "hold_re_alert_seconds",
])
def test_every_key_is_required(key):
    raw = config._load_yaml()
    section = dict(raw[orphan_config.SECTION])
    del section[key]
    with pytest.raises(config.ConfigError, match=f"orphan_watch.{key}"):
        orphan_config.parse({**raw, orphan_config.SECTION: section})


def test_missing_section_and_bad_values_fail_fast():
    raw = config._load_yaml()
    with pytest.raises(config.ConfigError, match="Missing required section 'orphan_watch'"):
        orphan_config.parse({k: v for k, v in raw.items() if k != orphan_config.SECTION})
    good = dict(raw[orphan_config.SECTION])
    for bad in ({"enabled_live": "yes"}, {"confirm_checks": 0}, {"re_alert_backoff": 0.5},
                {"max_re_alert_seconds": 10}, {"min_age_seconds": "90"}):
        with pytest.raises(config.ConfigError):
            orphan_config.parse({**raw, orphan_config.SECTION: {**good, **bad}})


# --- hold escalation ----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean():
    orphan_watch.reset_hold_escalation()
    yield
    orphan_watch.reset_hold_escalation()


@pytest.mark.parametrize("evidence,verdict", [
    ("complete=['2612300001']", "COMPLETE"),
    ("complete=['1'], ambiguous=['2']", "COMPLETE"),
    ("partial_fill=['1']", "PARTIAL"),
    ("working=1", "WORKING"),
    ("ambiguous=['1']", "AMBIGUOUS"),
    ("dead_zero_ambiguous=['1']", "AMBIGUOUS"),
    ("dead_zero=['1']", "NONE"),
    ("no matching row", "NONE"),
    ("order book unreadable", "NONE"),
    ("", "NONE"),
])
def test_evidence_verdict_reads_the_hold_row(evidence, verdict):
    assert orphan_watch.evidence_verdict(evidence) == verdict


def test_verdict_matches_the_engines_own_evidence_format():
    match = order_reconcile.BookMatch(complete=["O9"], working=0, ambiguous=[])
    assert orphan_watch.evidence_verdict(main._match_evidence(match)) == "COMPLETE"
    match = order_reconcile.BookMatch(complete=[], working=0, ambiguous=["O1"])
    assert orphan_watch.evidence_verdict(main._match_evidence(match)) == "AMBIGUOUS"
    assert orphan_watch.evidence_verdict(main._match_evidence(order_reconcile.BookMatch([], 0, []))) == "NONE"


def test_a_definite_fill_escalates_at_once_with_the_command_then_at_the_interval():
    hold = _hold_obj(evidence="complete=['2612300099']", age_min=0.5)
    cfg = _cfg()
    text = orphan_watch.hold_escalation(hold, NOW, cfg)
    assert text and "ATHERENERG" in text and "BUY 100" in text and "evidence=COMPLETE" in text
    assert "NO STOP EXISTS" in text and "age=0 min" in text
    assert "python -m signal_engine.intake.ingest_outbox --resolve-entry 7 --symbol ATHERENERG" in text
    assert orphan_watch.hold_escalation(hold, NOW + timedelta(seconds=599), cfg) is None
    assert orphan_watch.hold_escalation(hold, NOW + timedelta(seconds=601), cfg)


def test_an_old_hold_escalates_by_age_and_a_young_inconclusive_one_does_not():
    cfg = _cfg(hold_escalation_age_minutes=5.0)
    young = _hold_obj(evidence="no matching row", age_min=4.0)
    assert orphan_watch.hold_escalation(young, NOW, cfg) is None
    old = _hold_obj(evidence="no matching row", age_min=6.0, row_id=8)
    text = orphan_watch.hold_escalation(old, NOW, cfg)
    assert text and "evidence=NONE" in text and "shows no matching order, or could not be read" in text


def test_escalation_throttle_forgets_released_holds():
    hold = _hold_obj(evidence="complete=['1']")
    assert orphan_watch.hold_escalation(hold, NOW, _cfg(), live_holds=[hold])
    assert len(orphan_watch._hold_alerts) == 1
    orphan_watch.hold_escalation(_hold_obj(row_id=99), NOW, _cfg(), live_holds=[])  # the first is gone
    assert orphan_watch._hold_alerts == {}


# --- the sweep: real hold, real escalation, nothing sent -----------------------------------------


def _signal(symbol="ATHERENERG", strategy=TAIL):
    return Signal(strategy=strategy, direction=Direction.LONG, symbol=symbol, entry=1000.0, sl=990.0,
                  tp=0.0, sig_id=f"{strategy}-{symbol}-1")


def _order(symbol="ATHERENERG", strategy=TAIL, qty=100):
    return Order(symbol=symbol, exchange="NSE", action=Action.BUY, quantity=qty, price=0.0,
                 order_type="MARKET", product="MIS", strategy_tag=strategy)


@pytest.fixture
def swept_hold():
    from signal_engine.tests.risk_fixtures import _engine

    order_reconcile._uncertain.clear()
    order_reconcile._last_checked.clear()
    order_reconcile._last_alerted.clear()
    order_reconcile._last_aggregate.clear()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    eng = _engine(max_open_positions=3, max_trades_per_day=10)
    with patch.object(main, "risk_engine", eng), patch("asyncio.sleep", AsyncMock()):
        since = datetime.now(IST).replace(microsecond=0) - timedelta(seconds=60)
        pending = main._begin_entry_hold(_signal(), _order(), since, state=order_reconcile.UNRESOLVED,
                                         evidence="seed")
        row_id = db.save(_signal(), _order(), TradeResult(status=OrderStatus.TIMEOUT, message="t"))
        main._persist_entry_hold(pending, row_id)
        yield pending
    order_reconcile._uncertain.clear()
    order_reconcile._last_checked.clear()
    order_reconcile._last_alerted.clear()
    order_reconcile._last_aggregate.clear()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    main._direction_claims.clear()


@pytest.mark.asyncio
async def test_sweep_escalates_a_definite_fill_once_and_places_nothing(swept_hold, logged):
    stamp = (datetime.now(IST) + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
    row = {**_fill(order_id="2612300077"), "timestamp": stamp}
    with patch.object(main, "fetch_orderbook", AsyncMock(return_value=[row])):
        await main.sweep_unresolved_orders()
        order_reconcile._last_checked.clear()
        await main.sweep_unresolved_orders()  # second pass inside the interval
    assert logged.count("ENTRY HOLD ESCALATION", "CRITICAL") == 1
    text = next(m for m in logged.messages("CRITICAL") if "ENTRY HOLD ESCALATION" in m)
    assert "evidence=COMPLETE" in text and "--resolve-entry" in text and "NO STOP EXISTS" in text
    assert order_reconcile.get_uncertain(TAIL, "ATHERENERG") is swept_hold  # never released or adopted


@pytest.mark.asyncio
async def test_hold_uncertain_entry_text_follows_the_evidence(logged):
    from signal_engine.tests.risk_fixtures import _engine

    order_reconcile._uncertain.clear()
    eng = _engine(max_open_positions=3, max_trades_per_day=10)
    with patch.object(main, "risk_engine", eng):
        since = datetime.now(IST)
        res = await main._hold_uncertain_entry(_signal(), _order(), since, evidence="complete=['9']")
        assert "COMPLETED order" in res.message and "evidence=COMPLETE" in res.message
        assert "could not confirm" not in res.message
        order_reconcile._uncertain.clear()
        res = await main._hold_uncertain_entry(_signal("OTHER"), _order("OTHER"), since,
                                               evidence="order book unreadable")
        assert "evidence=NONE" in res.message and "could not be read" in res.message
    order_reconcile._uncertain.clear()
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
    main._direction_claims.clear()


# --- the operator workflow ----------------------------------------------------------------------


def test_resolve_entry_complete_prints_manual_exposure_and_the_close_step(swept_hold, logged):
    ok, message = ingest_outbox.resolve_entry_hold(
        swept_hold.row_id, "ATHERENERG", "NSE", "2612300077", "complete", "100", "saw it complete"
    )
    assert ok
    assert "UNTRACKED MANUAL EXPOSURE WITH NO STOP" in message
    assert "does NOT adopt" in message and "time exit skips it" in message
    assert "MARKET SELL 100 ATHERENERG exchange=NSE" in message
    assert "never an account-wide square-off" in message


def test_resolve_entry_dead_zero_has_no_exposure_warning(swept_hold):
    ok, message = ingest_outbox.resolve_entry_hold(
        swept_hold.row_id, "ATHERENERG", "NSE", "NONE", "cancelled", "0", "no order", confirm_none=True
    )
    assert ok and "MANUAL EXPOSURE" not in message


@pytest.mark.asyncio
async def test_applying_a_complete_resolution_logs_the_manual_close_step(swept_hold, logged):
    ok, _ = ingest_outbox.resolve_entry_hold(
        swept_hold.row_id, "ATHERENERG", "NSE", "2612300077", "complete", "100", "saw it complete"
    )
    assert ok
    await main.sweep_unresolved_orders()
    assert order_reconcile.get_uncertain(TAIL, "ATHERENERG") is None  # slot released, nothing adopted
    text = next(m for m in logged.messages("CRITICAL") if m.startswith("MANUAL EXPOSURE"))
    assert "Close it by hand: SELL 100 ATHERENERG" in text and "NOT close it" in text
    assert ("ATHERENERG", "NSE") in executor.UNRESOLVED_MANUAL_KEYS
    executor.UNRESOLVED_MANUAL_KEYS.clear()


def test_adoption_stays_disabled():
    assert order_reconcile.LATE_ADOPTION_ENABLED is False
    assert re.search(r"LATE_ADOPTION_ENABLED = False", Path(order_reconcile.__file__).read_text())
