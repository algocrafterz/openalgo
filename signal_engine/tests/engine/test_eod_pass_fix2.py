"""EOD pass fixes (review round): (1) a cancelled stop needs a READABLE zero fill (a missing
filled_quantity key is unreadable, not zero); (2) a restart catch-up never re-sends an exit for a
leg whose exit was already attempted today (found in the broker order book), never a second exit."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import tracker as tracker_mod
from signal_engine.common.timeutils import IST
from signal_engine.tests.engine.test_eod_pass import Run, _pos, _stop
from signal_engine.engine.tracker import TimeExitScheduler


# ---- (1) missing filled_quantity key is unreadable ----------------------------------------

@pytest.mark.asyncio
async def test_cancelled_stop_with_no_filled_quantity_key_sends_no_exit():
    r = Run([_pos(sl="SL-A")], details={"SL-A": {"order_status": "cancelled"}}, book=[])
    await r.go()
    assert r.send.await_count == 0
    assert r.logs.has("EOD unverifiable", "CRITICAL")


@pytest.mark.asyncio
async def test_cancelled_stop_with_filled_quantity_none_sends_no_exit():
    r = Run([_pos(sl="SL-A")], details={"SL-A": {"order_status": "cancelled", "filled_quantity": None}}, book=[])
    await r.go()
    assert r.send.await_count == 0
    assert r.logs.has("EOD unverifiable", "CRITICAL")


@pytest.mark.asyncio
async def test_cancelled_stop_with_filled_quantity_zero_sends_one_exit():
    r = Run([_pos(sl="SL-A")], details={"SL-A": _stop("cancelled", 0)}, book=[])
    await r.go()
    assert r.send.await_count == 1


# ---- (2) restart catch-up: no second exit --------------------------------------------------

def _market_sell(status="open", strategy="ORB", symbol="AAA"):
    return {"orderid": "EX-1", "symbol": symbol, "strategy": strategy, "action": "SELL",
            "pricetype": "MARKET", "order_status": status}


def _stop_row():
    return {"orderid": "SL-A", "symbol": "AAA", "strategy": "ORB", "action": "SELL",
            "pricetype": "SL-M", "order_status": "cancelled"}


async def _catch_up(orderbook, **kw):
    r = Run([_pos(sl="SL-A")], details={"SL-A": _stop("cancelled", 0)}, book=[], orderbook=orderbook, **kw)
    r.tracker._eod_catch_up = True
    return await r.go()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["open", "complete", "rejected", "cancelled"])
async def test_restart_after_the_pass_with_a_still_open_leg_sends_no_second_exit(status):
    r = await _catch_up([_stop_row(), _market_sell(status)])
    assert r.send.await_count == 0
    assert r.cancel.await_count == 0  # not even the stop is touched again
    assert r.summary()["still_open"] == "1" and r.summary()["exit_attempts"] == "0"
    assert r.logs.has("exit already attempted earlier today", "CRITICAL")
    assert r.logs.has("no retry (frozen design)", "CRITICAL")


@pytest.mark.asyncio
async def test_restart_before_any_pass_with_a_never_attempted_leg_exits_once():
    r = await _catch_up([_stop_row()])  # only the stop is on the book: never attempted
    assert r.send.await_count == 1
    assert not r.logs.has("exit already attempted", "CRITICAL")


@pytest.mark.asyncio
async def test_restart_catch_up_with_an_unreadable_order_book_sends_no_exit():
    r = await _catch_up(None)
    assert r.send.await_count == 0
    assert r.summary()["unverifiable"] == "1"
    assert r.logs.has("EOD unverifiable", "CRITICAL")


@pytest.mark.asyncio
async def test_another_strategys_or_symbols_or_side_order_is_not_a_prior_attempt():
    book = [_market_sell(strategy="EVWAP"), _market_sell(symbol="BBB"),
            {**_market_sell(), "action": "BUY"}]
    r = await _catch_up(book)
    assert r.send.await_count == 1


@pytest.mark.asyncio
async def test_normal_pass_does_not_look_for_prior_attempts():
    r = Run([_pos(sl="SL-A")], details={"SL-A": _stop("cancelled", 0)}, book=[], orderbook=[_market_sell()])
    await r.go()  # not a catch-up: the in-memory pass record is authoritative
    assert r.send.await_count == 1


@pytest.mark.asyncio
async def test_catch_up_flag_is_for_one_pass_only():
    r = await _catch_up([_market_sell()])
    assert r.tracker._eod_catch_up is False


# ---- scheduler: which passes are catch-up passes ------------------------------------------

def _at(h, m):
    return datetime(2026, 12, 14, h, m, 0, tzinfo=IST)


async def _run_scheduler(start, later):
    """Poll once at `start`, then at each time in `later`; return the catch-up flag seen per pass."""
    seen = []
    t = MagicMock()

    async def _pass(**kw):
        seen.append(t._eod_catch_up)

    t.time_exit_all = AsyncMock(side_effect=_pass)
    state = {"now": start}
    fake = MagicMock(wraps=datetime)
    fake.now = MagicMock(side_effect=lambda tz=None: state["now"])
    times = iter(later)
    s = TimeExitScheduler(t, 14, 45)

    async def _next(_s):
        try:
            state["now"] = next(times)
        except StopIteration:
            s.stop()

    with patch.object(tracker_mod, "datetime", fake), patch("asyncio.sleep", side_effect=_next):
        await s.start()
    return seen


@pytest.mark.asyncio
async def test_process_running_before_the_time_fires_a_normal_pass():
    assert await _run_scheduler(_at(9, 0), [_at(14, 45), _at(14, 46)]) == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("start", [(14, 46), (14, 52), (15, 5)])
async def test_process_started_after_the_time_fires_a_catch_up_pass_once(start):
    assert await _run_scheduler(_at(*start), [_at(start[0], start[1] + 1)]) == [True]
