"""EOD pass fixes (checkpoint 4): a malformed positionbook quantity never aborts the pass; a leg
already flat at the broker is closed (INFO, no CRITICAL); a blocked leg is never read as closed."""

import pytest

from signal_engine.tests.engine.test_eod_pass import Run, _pos, _row, _stop


# ---- (1) malformed quantity must not abort the pass (real booking path, no stub) -----------

@pytest.mark.asyncio
@pytest.mark.parametrize("junk", ["junk", "", None, [], {"a": 1}])
async def test_junk_quantity_in_the_book_does_not_abort_the_pass(junk):
    legs = [_pos("AAA", sl="SL-A"), _pos("BBB", strategy="ORB", sl="SL-B")]
    r = Run(legs, details={"SL-A": _stop(), "SL-B": _stop()},
            book=[_row("AAA", junk), _row("BBB", 0)], real_booking=True, orderbook=[])
    await r.go()  # must not raise
    assert r.tracker.send_day_summary.await_count == 1  # day summary + reset still ran
    s = r.summary("EOD DAY SUMMARY")
    assert s["unverifiable"] == "1" and s["closed"] == "1"
    assert r.logs.has("EOD unverifiable", "CRITICAL")
    # the junk leg is never read as flat: still tracked
    assert [p.symbol for p in r.tracker._positions.values()] == ["AAA"]


@pytest.mark.asyncio
async def test_junk_row_for_one_symbol_does_not_touch_another_group():
    legs = [_pos("AAA", strategy="ORB", sl="SL-A"), _pos("BBB", strategy="EVWAP", sl="SL-B")]
    r = Run(legs, details={"SL-A": _stop(), "SL-B": _stop()},
            book=[_row("AAA", "x1"), _row("BBB", 0)], real_booking=True, orderbook=[])
    await r.go(only={"ORB"}, final=False)
    assert r.tracker.send_day_summary.await_count == 0  # not final: no day summary yet
    assert r.summary()["unverifiable"] == "1"


@pytest.mark.asyncio
async def test_whole_book_malformed_makes_every_leg_unverifiable_and_completes():
    legs = [_pos("AAA", sl="SL-A"), _pos("BBB", sl="SL-B")]
    r = Run(legs, details={"SL-A": _stop(), "SL-B": _stop()},
            book=["junk", 5, {"symbol": "AAA", "quantity": "zz"}], real_booking=True, orderbook=[])
    await r.go()
    assert r.summary()["unverifiable"] == "2" and r.summary()["closed"] == "0"
    assert r.tracker.send_day_summary.await_count == 1
    assert len(r.tracker._positions) == 2


# ---- (2) flat before the exit -> closed, INFO; blocked leg -> never closed -----------------

@pytest.mark.asyncio
async def test_leg_already_flat_at_the_broker_is_closed_with_no_critical_and_no_exit():
    r = Run([_pos("AAA", sl="SL-A")], details={"SL-A": _stop()}, book=[], net=0)
    await r.go()
    assert r.send.await_count == 0
    assert r.summary()["closed"] == "1" and r.summary()["still_open"] == "0"
    assert r.summary()["exit_attempts"] == "0"
    assert not r.logs.text("CRITICAL")
    assert r.logs.has("already flat", "INFO")


@pytest.mark.asyncio
async def test_leg_flat_row_present_with_zero_quantity_is_closed():
    r = Run([_pos("AAA", sl="SL-A")], details={"SL-A": _stop()}, book=[_row("AAA", 0)], net=0)
    await r.go()
    assert r.summary()["closed"] == "1"
    assert not r.logs.text("CRITICAL")


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,outcome", [
    (_stop("complete", 10), "still_open"),
    (_stop("cancelled", 4), "still_open"),
    (_stop("trigger pending", 0), "still_open"),
    (None, "unverifiable"),
])
@pytest.mark.parametrize("row", [[], [_row("AAA", 0)]])
async def test_blocked_leg_with_a_flat_broker_row_is_never_closed(detail, outcome, row):
    r = Run([_pos("AAA", sl="SL-A")], details={"SL-A": detail}, book=row)
    await r.go()
    assert r.send.await_count == 0
    assert r.summary()["closed"] == "0"
    assert r.summary()[outcome] == "1"
    assert r.logs.has("no exit sent", "CRITICAL")
    assert r.still_open() == set(r.tracker._positions)
