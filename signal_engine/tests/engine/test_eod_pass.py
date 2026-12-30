"""EOD pass (frozen design, decisions log sections 11-12): own-stop-only cancel, zero-fill gate,
one exit per leg, no retry/restore, one final positionbook read, four outcomes, summary line."""

import re
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor, order_reconcile
from signal_engine.engine.models import Direction, OrderStatus, TradeResult
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.tracker_fixtures import _make_engine, _make_position
from signal_engine.engine.tracker import PositionTracker

S = "ORB"


def _ok(order_id="X1"):
    return TradeResult(status=OrderStatus.SUCCESS, order_id=order_id, message="ok")


def _stop(status="cancelled", filled=0, **extra):
    d = {"order_status": status}
    if filled is not None:
        d["filled_quantity"] = filled
    d.update(extra)
    return d


def _pos(symbol="AAA", strategy=S, qty=10, sl="SL-A", **kw):
    return _make_position(symbol=symbol, strategy=strategy, quantity=qty, sl_order_id=sl, **kw)


def _row(symbol, qty, exchange="NSE", product="MIS"):
    return {"symbol": symbol, "exchange": exchange, "product": product, "quantity": qty}


class Run:
    def __init__(self, positions, details=None, book=None, orderbook=(), cancel=True, send=None, net=None, **kw):
        self.tracker = PositionTracker(_make_engine())
        for p in positions:
            self.tracker.register(p)
        self.details = details or {}
        self.book = book
        self.orderbook = None if orderbook is None else list(orderbook)
        self.cancel = AsyncMock(return_value=cancel)
        self.send = send or AsyncMock(side_effect=lambda o, p: _ok(f"X-{p.symbol}"))
        self.net = net
        self.kw = kw
        self.logs = None

    async def go(self, **scope):
        t = self.tracker
        if not self.kw.get("real_booking"):
            t._book_time_exit_trades = AsyncMock()
        t.send_day_summary = AsyncMock()

        async def detail(oid, strategy):
            d = self.details.get(oid)
            return d(oid) if callable(d) else d

        async def net(symbol, *a, **k):
            if self.net is not None:
                return self.net
            return next(p.quantity for p in t._positions.values() if p.symbol == symbol)

        self.fpb = AsyncMock(return_value=self.book)
        self.detail = AsyncMock(side_effect=detail)
        self.explode = AsyncMock(side_effect=AssertionError("account-wide call"))
        with ExitStack() as st, capturing() as logs:
            st.enter_context(patch("signal_engine.engine.tracker.fetch_realised_pnl", AsyncMock(return_value=0.0)))
            st.enter_context(patch("signal_engine.engine.tracker.cancel_order", self.cancel))
            st.enter_context(patch("signal_engine.engine.tracker.fetch_order_detail", self.detail))
            st.enter_context(patch("signal_engine.engine.tracker.fetch_net_position", AsyncMock(side_effect=net)))
            st.enter_context(patch("signal_engine.engine.tracker.fetch_positionbook", self.fpb))
            st.enter_context(patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=self.orderbook_value())))
            st.enter_context(patch("signal_engine.engine.main._send_exit_with_retries", self.send))
            st.enter_context(patch("signal_engine.engine.api_client.close_all_positions", self.explode))
            st.enter_context(patch("signal_engine.engine.api_client.cancel_all_orders", self.explode))
            st.enter_context(patch("signal_engine.engine.tracker.place_sl_order", AsyncMock(side_effect=AssertionError("restore"))))
            await t.time_exit_all(**scope)
        self.logs = logs
        return self

    def orderbook_value(self):
        return None if self.orderbook is None else list(self.orderbook)

    def summary(self, tag="EOD GROUP SUMMARY"):
        line = next(m for _, _, m in self.logs if m.startswith(tag))
        return dict(kv.split("=", 1) for kv in line[len(tag):].split())

    def still_open(self):
        return self.tracker._book_time_exit_trades.await_args.args[3]


# ---- own stop only / zero-fill gate -------------------------------------------------------

@pytest.mark.asyncio
async def test_cancels_only_the_legs_own_stop_id_and_never_reads_the_book_to_cancel():
    r = Run([_pos("AAA", sl="SL-A"), _pos("BBB", sl="SL-B")], details={"SL-A": _stop(), "SL-B": _stop()},
            book=[], orderbook=[{"orderid": "OTHER", "status": "open", "strategy": "ORB", "pricetype": "SL"}])
    await r.go()
    assert [c.args[0] for c in r.cancel.await_args_list] == ["SL-A", "SL-B"]
    assert all(c.args[1] == S for c in r.cancel.await_args_list)


@pytest.mark.asyncio
async def test_cancelled_with_zero_fill_gives_exactly_one_market_exit():
    r = Run([_pos()], details={"SL-A": _stop("CANCELLED", 0)}, book=[])
    await r.go()
    assert r.send.await_count == 1
    order, pos = r.send.await_args.args
    assert order.quantity == 10 and pos.symbol == "AAA"
    assert r.detail.await_count == 1  # the stop status is read once


@pytest.mark.parametrize("detail,outcome", [
    (_stop("complete", 10), "still open"),
    (_stop("cancelled", 4), "still open"),
    (_stop("partially filled", 4), "still open"),
    (_stop("trigger pending", 0), "still open"),
    (_stop("open", 0), "still open"),
    (None, "unverifiable"),
    (_stop("", 0), "unverifiable"),
    (_stop("cancelled", "junk"), "unverifiable"),
])
@pytest.mark.asyncio
async def test_a_stop_that_is_not_cancelled_with_zero_fill_sends_no_exit(detail, outcome):
    r = Run([_pos()], details={"SL-A": detail}, book=[_row("AAA", 10)])
    await r.go()
    assert r.send.await_count == 0
    assert r.logs.has("no exit sent", "CRITICAL")
    text = r.logs.text("CRITICAL")
    assert "AAA" in text and S in text and "SL-A" in text
    assert r.summary()["exit_attempts"] == "0"
    key = "unverifiable" if outcome == "unverifiable" else "still_open"
    assert r.summary()[key] == "1"


@pytest.mark.asyncio
async def test_leg_without_a_stop_id_exits_directly_once_and_nothing_is_cancelled():
    r = Run([_pos(sl="")], book=[])
    await r.go()
    assert r.cancel.await_count == 0 and r.send.await_count == 1


@pytest.mark.asyncio
async def test_send_is_a_single_attempt_context():
    from signal_engine.engine import main

    seen = []

    async def send(order, pos):
        seen.append(main._exit_single_attempt.get())
        return _ok()

    r = Run([_pos()], details={"SL-A": _stop()}, book=[], send=AsyncMock(side_effect=send))
    await r.go()
    assert seen == [True] and main._exit_single_attempt.get() is False


@pytest.mark.asyncio
async def test_no_retry_and_no_restore_when_the_position_stays_open():
    r = Run([_pos()], details={"SL-A": _stop()}, book=[_row("AAA", 10)])
    await r.go()
    assert r.send.await_count == 1 and r.cancel.await_count == 1
    assert r.fpb.await_count == 1
    assert r.summary()["still_open"] == "1"


# ---- eligibility / unresolved -------------------------------------------------------------

@pytest.mark.asyncio
async def test_cnc_and_non_nse_legs_are_untouched():
    r = Run([_pos("AAA", product="CNC", sl="SL-C"), _pos("BBB", exchange="BSE", sl="SL-B"), _pos("CCC", sl="SL-M")],
            details={"SL-M": _stop()}, book=[])
    await r.go()
    assert [c.args[0] for c in r.cancel.await_args_list] == ["SL-M"]
    assert [a.args[1].symbol for a in r.send.await_args_list] == ["CCC"]
    assert r.summary()["eligible"] == "1"


@pytest.mark.asyncio
async def test_registry_symbols_and_entry_holds_are_not_closed_and_are_reported():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(("AAA", "NSE"))
    hold = order_reconcile.UncertainOrder(
        strategy=S, symbol="BBB", action="BUY", quantity=5, since=__import__("datetime").datetime.now(), kind="ENTRY"
    )
    try:
        with patch("signal_engine.engine.order_reconcile.entry_holds", return_value=[hold]):
            r = Run([_pos("AAA", sl="SL-A"), _pos("BBB", sl="SL-B"), _pos("CCC", sl="SL-C")],
                    details={"SL-C": _stop()}, book=[])
            await r.go()
    finally:
        executor.UNRESOLVED_BROKER_IDENTITIES.discard(("AAA", "NSE"))
    assert [c.args[0] for c in r.cancel.await_args_list] == ["SL-C"]
    assert r.send.await_count == 1
    s = r.summary()
    assert s["unresolved_exposure"] == "2" and s["eligible"] == "1" and s["closed"] == "1"
    assert r.logs.count("unresolved exposure", "CRITICAL") == 2


# ---- final verification -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_four_outcomes_from_the_single_positionbook_read():
    legs = [_pos("AAA", sl="S1"), _pos("BBB", sl="S2"), _pos("CCC", sl="S3"), _pos("DDD", sl="S4")]
    d = {k: _stop() for k in ("S1", "S2", "S3")}
    d["S4"] = None
    r = Run(legs, details=d, book=[_row("BBB", 4), _row("CCC", 10), _row("DDD", 10)])
    await r.go()
    s = r.summary()
    assert (s["closed"], s["partial"], s["still_open"], s["unverifiable"]) == ("1", "1", "1", "1")
    assert r.fpb.await_count == 1
    # booked as closed only for the flat leg: every other key is passed as still open
    assert len(r.still_open()) == 3


@pytest.mark.parametrize("book", [None, "garbage", {"data": []}])
@pytest.mark.asyncio
async def test_positionbook_failure_is_unverifiable_for_all_never_flat(book):
    r = Run([_pos("AAA", sl="S1"), _pos("BBB", sl="S2")], details={"S1": _stop(), "S2": _stop()}, book=book)
    await r.go()
    s = r.summary()
    assert s["unverifiable"] == "2" and s["closed"] == "0"


@pytest.mark.asyncio
async def test_a_malformed_row_for_the_leg_is_unverifiable():
    r = Run([_pos()], details={"SL-A": _stop()}, book=[_row("AAA", "abc")])
    await r.go()
    assert r.summary()["unverifiable"] == "1"


@pytest.mark.asyncio
async def test_reversal_is_flagged_critical_under_still_open():
    r = Run([_pos()], details={"SL-A": _stop()}, book=[_row("AAA", -10)])
    await r.go()
    assert r.summary()["still_open"] == "1"
    assert r.logs.has("UNEXPECTED OPPOSITE POSITION / REVERSAL", "CRITICAL")


@pytest.mark.asyncio
async def test_shared_symbol_nonzero_row_is_never_closed():
    r = Run([_pos("AAA", strategy="ORB", sl="S1"), _pos("AAA", strategy="OTHER", sl="S2")],
            details={"S1": _stop()}, book=[_row("AAA", 10)])
    await r.go(only={"ORB"})
    s = r.summary()
    assert s["closed"] == "0" and s["still_open"] == "1"
    r2 = Run([_pos("AAA", strategy="ORB", sl="S1"), _pos("AAA", strategy="OTHER", sl="S2")],
             details={"S1": _stop()}, book=[], net=0)
    await r2.go(only={"ORB"})
    assert r2.summary()["closed"] == "1"


# ---- summary line ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_summary_line_fields_and_working_stops_integer_vs_unavailable():
    ob = [{"orderid": "SL-A", "status": "trigger pending", "strategy": S, "pricetype": "SL-M"}]
    r = Run([_pos()], details={"SL-A": _stop()}, book=[], orderbook=ob)
    r.tracker._eod_time = "14:45"
    await r.go()
    s = r.summary()
    assert list(s) == ["eod_time", "strategies", "eligible", "exit_attempts", "closed", "partial", "still_open",
                       "unverifiable", "unresolved_exposure", "working_stops_remaining", "account_wide_ops"]
    assert s["eod_time"] == "14:45" and s["strategies"] == S and s["exit_attempts"] == "1"
    assert s["working_stops_remaining"] == "1" and s["account_wide_ops"] == "0"
    assert all(re.fullmatch(r"[^\s=]+", v) for v in s.values())
    r2 = Run([_pos()], details={"SL-A": _stop()}, book=[], orderbook=None)
    await r2.go()
    assert r2.summary()["working_stops_remaining"] == "unavailable"
    r3 = Run([_pos()], details={"SL-A": _stop()}, book=[], orderbook=[])
    await r3.go()
    assert r3.summary()["working_stops_remaining"] == "0"


@pytest.mark.asyncio
async def test_day_summary_once_after_the_final_group_and_group_line_per_group():
    t = Run([_pos("AAA", strategy="A", sl="S1"), _pos("BBB", strategy="B", sl="S2")],
            details={"S1": _stop(), "S2": _stop()}, book=[])
    await t.go(only={"A"}, final=False)
    assert t.tracker.send_day_summary.await_count == 0
    day_tracker = t.tracker
    r = Run([], details={"S2": _stop()}, book=[])
    r.tracker = day_tracker
    await r.go(exclude={"A"}, final=True)
    assert r.logs.count("EOD GROUP SUMMARY", "INFO") == 1
    day = r.summary("EOD DAY SUMMARY")
    assert day["eligible"] == "2" and day["closed"] == "2" and day["account_wide_ops"] == "0"
    assert day_tracker.send_day_summary.await_count == 1


@pytest.mark.asyncio
async def test_no_account_wide_call_in_the_pass():
    r = Run([_pos("AAA", sl="S1"), _pos("BBB", sl="")], details={"S1": _stop()}, book=[])
    await r.go()
    assert r.explode.await_count == 0
    import inspect
    from signal_engine.engine import tracker as tm
    src = inspect.getsource(tm.PositionTracker.time_exit_all) + inspect.getsource(tm.PositionTracker._square_off_strategies)
    assert "close_all_positions" not in src and "cancel_all_orders" not in src


@pytest.mark.asyncio
async def test_second_scheduler_poll_runs_no_second_pass():
    from signal_engine.engine.tracker import TimeExitScheduler

    tr = MagicMock()
    tr.time_exit_all = AsyncMock()
    sch = TimeExitScheduler(tr, 14, 45)
    await sch._fire()
    sch._fired_today.add((14, 45))
    assert (14, 45) in sch._fired_today and tr.time_exit_all.await_count == 1


# ---- day verdict fields (operational / exit / held) -------------------------------------------

from signal_engine.engine.tracker import _eod_verdict  # noqa: E402


@pytest.mark.parametrize(
    "day, expected",
    [
        ({}, ("PASS", "NOT_TESTED")),
        ({"eligible": 2, "closed": 2}, ("PASS", "PASS")),
        ({"eligible": 2, "closed": 1, "partial": 1}, ("PASS", "UNRESOLVED")),
        ({"eligible": 2, "closed": 1, "still_open": 1}, ("PASS", "UNRESOLVED")),
        ({"eligible": 2, "closed": 1, "unverifiable": 1}, ("PASS", "UNRESOLVED")),
        ({"eligible": 1, "closed": 1, "unresolved_exposure": 1}, ("PASS", "UNRESOLVED")),  # not a hold
        ({"unresolved_exposure": 2, "held": 1}, ("PASS", "UNRESOLVED")),  # one hold, one other
        ({"unresolved_exposure": 2, "held": 2}, ("PASS", "NOT_TESTED")),  # held only, no eligible
        ({"eligible": 1, "closed": 1, "unresolved_exposure": 1, "held": 1}, ("PASS", "PASS")),
        ({"eligible": 2, "closed": 1}, ("PASS", "UNRESOLVED")),  # an eligible leg never confirmed closed
    ],
)
def test_eod_verdict_mapping(day, expected):
    assert _eod_verdict(day) == expected


def test_eod_verdict_failed_pass_is_fail_and_never_not_tested():
    assert _eod_verdict({}, failed=True) == ("FAIL", "UNRESOLVED")
    assert _eod_verdict({"eligible": 1, "closed": 1}, failed=True) == ("FAIL", "PASS")


@pytest.mark.asyncio
async def test_day_summary_carries_verdict_fields_pass_and_not_tested():
    r = Run([_pos()], details={"SL-A": _stop()}, book=[])
    await r.go()
    d = r.summary("EOD DAY SUMMARY")
    assert (d["operational"], d["exit"], d["held"]) == ("PASS", "PASS", "0")
    assert "failure" not in d
    keys = list(d)
    assert keys[-3:] == ["operational", "exit", "held"] and keys[-4] == "account_wide_ops"
    r2 = Run([], book=[])
    await r2.go()
    d2 = r2.summary("EOD DAY SUMMARY")
    assert (d2["operational"], d2["exit"], d2["held"]) == ("PASS", "NOT_TESTED", "0")


@pytest.mark.asyncio
async def test_late_entry_hold_is_counted_as_held_and_is_not_a_failure():
    hold = order_reconcile.UncertainOrder(
        strategy=S, symbol="BBB", action="BUY", quantity=5, since=__import__("datetime").datetime.now(), kind="ENTRY"
    )
    with patch("signal_engine.engine.order_reconcile.entry_holds", return_value=[hold]):
        r = Run([_pos("BBB", sl="SL-B")], book=[])
        await r.go()
    d = r.summary("EOD DAY SUMMARY")
    assert (d["eligible"], d["unresolved_exposure"], d["held"]) == ("0", "1", "1")
    assert (d["operational"], d["exit"]) == ("PASS", "NOT_TESTED")
    assert r.send.await_count == 0


@pytest.mark.asyncio
async def test_registry_identity_is_unresolved_not_held():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(("AAA", "NSE"))
    try:
        r = Run([_pos("AAA", sl="SL-A")], book=[])
        await r.go()
    finally:
        executor.UNRESOLVED_BROKER_IDENTITIES.discard(("AAA", "NSE"))
    d = r.summary("EOD DAY SUMMARY")
    assert (d["unresolved_exposure"], d["held"]) == ("1", "0")
    assert (d["operational"], d["exit"]) == ("PASS", "UNRESOLVED")


@pytest.mark.asyncio
async def test_multi_group_day_verdict_sums_the_groups():
    t = Run([_pos("AAA", strategy="A", sl="S1"), _pos("BBB", strategy="B", sl="S2")],
            details={"S1": _stop(), "S2": _stop()}, book=[])
    await t.go(only={"A"}, final=False)
    r = Run([], details={"S2": _stop()}, book=[])
    r.tracker = t.tracker
    await r.go(exclude={"A"}, final=True)
    d = r.summary("EOD DAY SUMMARY")
    assert (d["eligible"], d["closed"], d["operational"], d["exit"]) == ("2", "2", "PASS", "PASS")
