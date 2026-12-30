"""A held ENTRY on strategy X must not stop strategy Y's own tracked leg from the time exit.

The close is Y's tracked quantity only, capped by the broker net in Y's direction, so X's
possible untracked fill is never sold. A hold of the leg's own strategy, a startup or manual flag
and a net that leaves nothing for the leg still stop it. 2026-12-30 LAURUSLABS: a CAP4 hold kept
EVWAP-EARLY-PY's 9-share leg open at 14:45.
"""

from datetime import datetime
from unittest.mock import patch

import pytest

from signal_engine.engine import executor, order_reconcile
from signal_engine.tests.engine.test_eod_pass import Run, _pos, _row, _stop

SYM = "LAURUSLABS"
Y = "EVWAP-EARLY-PY"
X = "EVWAP-EARLY-PY-CAP4"
IDENT = (SYM, "NSE")


def _hold(strategy, symbol=SYM, exchange="NSE"):
    return order_reconcile.UncertainOrder(
        strategy=strategy, symbol=symbol, action="BUY", quantity=9, since=datetime.now(),
        kind="ENTRY", exchange=exchange,
    )


@pytest.fixture(autouse=True)
def _clean_registry():
    saved = (
        set(executor.UNRESOLVED_BROKER_IDENTITIES),
        set(executor.UNRESOLVED_STARTUP_KEYS),
        set(executor.UNRESOLVED_MANUAL_KEYS),
    )
    yield
    for target, old in zip(
        (executor.UNRESOLVED_BROKER_IDENTITIES, executor.UNRESOLVED_STARTUP_KEYS,
         executor.UNRESOLVED_MANUAL_KEYS), saved, strict=True,
    ):
        target.clear()
        target.update(old)


def _run(holds, **kw):
    leg = _pos(SYM, strategy=Y, qty=9, sl="SL-Y")
    return leg, Run([leg], details={"SL-Y": _stop()}, **kw), holds


async def _go(run, holds):
    with patch("signal_engine.engine.order_reconcile.entry_holds", return_value=holds):
        await run.go()
    return run


@pytest.mark.asyncio
async def test_another_strategys_hold_does_not_block_the_leg_and_only_its_own_quantity_is_sold():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)  # what opening the hold does
    done = [{"orderid": f"X-{SYM}", "status": "complete"}]
    _, run, holds = _run([_hold(X)], net=18, book=[_row(SYM, 9)], orderbook=done)
    await _go(run, holds)
    assert run.send.await_count == 1
    assert run.send.await_args.args[0].quantity == 9  # never the 18 in the broker net
    assert run.summary()["unresolved_exposure"] == "0"
    # The 9 left at the broker are X's: the leg is closed because its own order completed.
    assert run.tracker._eod_outcomes[next(iter(run.tracker._eod_outcomes))][0] == "closed"


@pytest.mark.asyncio
async def test_the_leg_is_not_reported_closed_while_its_own_order_is_not_complete():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)
    _, run, holds = _run([_hold(X)], net=18, book=[_row(SYM, 18)], orderbook=[])
    await _go(run, holds)
    assert run.send.await_count == 1
    outcome = next(iter(run.tracker._eod_outcomes.values()))
    assert outcome[0] == "still open"


@pytest.mark.asyncio
async def test_a_net_in_the_opposite_direction_sends_nothing():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)
    _, run, holds = _run([_hold(X)], net=-11, book=[_row(SYM, -11)])
    await _go(run, holds)
    assert run.send.await_count == 0


@pytest.mark.asyncio
async def test_a_hold_of_the_legs_own_strategy_still_blocks_it():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)
    _, run, holds = _run([_hold(Y)], net=9, book=[_row(SYM, 9)])
    await _go(run, holds)
    assert run.send.await_count == 0
    assert run.summary()["unresolved_exposure"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", ["UNRESOLVED_STARTUP_KEYS", "UNRESOLVED_MANUAL_KEYS"])
async def test_a_startup_or_manual_flag_on_the_symbol_still_blocks_every_strategy(keys):
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)
    getattr(executor, keys).add(IDENT)
    _, run, holds = _run([_hold(X)], net=18, book=[_row(SYM, 18)])
    await _go(run, holds)
    assert run.send.await_count == 0
    assert run.summary()["unresolved_exposure"] == "1"


@pytest.mark.asyncio
async def test_a_registry_entry_with_no_hold_behind_it_still_blocks():
    executor.UNRESOLVED_BROKER_IDENTITIES.add(IDENT)
    _, run, holds = _run([], net=9, book=[_row(SYM, 9)])
    await _go(run, holds)
    assert run.send.await_count == 0
