"""BUG-084 fix round 5: check (a) of tracker._refuse_contradicted_zero (shared by Guard 2,
main._abort_exit_on_rejected_entry, Guard 3 and the close path). On a readable exact-zero entry fill
the zero is released as an orphan ONLY when the protective stop is positively reported cancelled /
rejected / expired. A stop that is filled, unreadable, pending or ambiguous (complete with no average
price) retains the unresolved entry. An entry with no stop order id keeps the old genuine-zero
release (nothing to read). The stop is read only in the exact-zero entry path."""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor
from signal_engine.engine.strategies import ORB
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_bug084_fix2 import _setup

_AGE = timedelta(minutes=5)


def _ob(filled=0, status="cancelled"):
    return [{"orderid": "EA", "filled_quantity": filled, "order_status": status}]


class _Stop:
    """Dispatching status mock: the entry order EA reads 'cancelled', the stop SLA reads `stop_status`."""

    def __init__(self, stop_status):
        self.stop_status = stop_status
        self.stop_reads = 0

    async def __call__(self, order_id, strategy):
        if order_id == "EA":
            return "cancelled"
        self.stop_reads += 1
        return self.stop_status


async def _guard2(tr, a, orderbook, stop_status, price=None):
    stop = _Stop(stop_status)
    fill = AsyncMock(return_value=price)
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", stop),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", fill),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch.object(tr, "_release_orphan", AsyncMock()) as orphan,
        patch.object(tr._risk_engine, "record_close") as risk_close,
        patch.object(tr, "_record_closed_trade", AsyncMock()) as rec,
        capturing() as logs,
    ):
        verdict = await tr._verify_unconfirmed_fill(tr._key("RELIANCE", ORB), a, _AGE, MagicMock())
        again = await tr._verify_unconfirmed_fill(tr._key("RELIANCE", ORB), a, _AGE, MagicMock())
    return verdict, again, orphan, risk_close, rec, stop, logs


async def _abort(tr, a, orderbook, stop_status, price=None):
    from signal_engine.engine import main

    stop = _Stop(stop_status)
    fill = AsyncMock(return_value=price)
    a.exit_pending = True
    with (
        patch.object(main, "fetch_order_status", AsyncMock(return_value="cancelled")),
        patch("signal_engine.engine.tracker.fetch_order_status", stop),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", fill),
        patch("signal_engine.engine.tracker.fetch_orderbook", AsyncMock(return_value=orderbook)),
        patch.object(main, "tracker", tr),
        patch.object(main, "risk_engine", MagicMock()) as risk,
        patch.object(main, "cancel_order", AsyncMock()) as cancel,
        patch.object(tr, "unregister", MagicMock()) as unreg,
        patch.dict(main._sl_hit_unproven_alerted, {}, clear=True),
        capturing() as logs,
    ):
        sig = MagicMock(symbol="RELIANCE", strategy="ORB")
        result = await main._abort_exit_on_rejected_entry(sig, a)
        again = await main._abort_exit_on_rejected_entry(sig, a)
    return result, again, cancel, unreg, risk, stop, logs


# (stop status text, average price, expected evidence word in the CRITICAL)
_RETAIN = [
    ("complete", 2480.0, "confirmed filled"),  # confirmed filled
    ("", None, "unreadable"),  # failed read / non-success reply (fetch_order_status returns "")
    (None, None, "unreadable"),  # a None read
    ("open", None, "pending"),
    ("trigger pending", None, "pending"),
    ("pending", None, "pending"),
    ("complete", None, "ambiguous"),  # complete without an average price
]
_RELEASE = ["cancelled", "canceled", "rejected", "expired", "CANCELLED"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,price,word", _RETAIN)
async def test_guard2_stop_not_confirmed_not_filled_retains(status, price, word):
    a, tr, _book = _setup()
    verdict, again, orphan, risk_close, rec, stop, logs = await _guard2(tr, a, _ob(0), status, price)
    assert verdict == "wait" and again == "wait"
    orphan.assert_not_awaited()
    rec.assert_not_awaited()
    risk_close.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert executor.UNRESOLVED_BROKER_IDENTITIES  # registry key kept
    crit = logs.text("CRITICAL")
    assert "(a)" in crit and "SLA" in crit and word in crit
    assert logs.count("operator reconciliation", "CRITICAL") == 1  # rate limited (600 s)
    assert stop.stop_reads == 2  # one status read per call, none cached
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _RELEASE)
async def test_guard2_stop_confirmed_not_filled_still_releases(status):
    a, tr, _book = _setup()
    verdict, _again, orphan, _risk, rec, stop, logs = await _guard2(tr, a, _ob(0), status)
    assert verdict == "orphaned"
    orphan.assert_awaited()
    rec.assert_not_awaited()
    assert not logs.text("CRITICAL")
    assert stop.stop_reads >= 1
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_guard2_no_stop_order_id_keeps_the_genuine_zero_release():
    # An entry may legitimately have no stop (never placed): nothing to read, so the existing
    # genuine zero-fill orphan release is kept (stated decision, round 5).
    a, tr, _book = _setup()
    a.sl_order_id = ""
    verdict, _again, orphan, _risk, _rec, stop, logs = await _guard2(tr, a, _ob(0), "open")
    assert verdict == "orphaned"
    orphan.assert_awaited()
    assert stop.stop_reads == 0
    assert not logs.text("CRITICAL")
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_guard2_stop_is_not_read_when_quantity_is_positive_or_unreadable():
    for ob in (_ob(30), []):
        a, tr, _book = _setup()
        verdict, _again, orphan, _risk, _rec, stop, _logs = await _guard2(tr, a, ob, "open")
        assert verdict == "wait"
        orphan.assert_not_awaited()
        assert stop.stop_reads == 0
        executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,price,word", _RETAIN)
async def test_abort_exit_stop_not_confirmed_not_filled_retains(status, price, word):
    a, tr, _book = _setup()
    result, again, cancel, unreg, risk, stop, logs = await _abort(tr, a, _ob(0), status, price)
    assert result is True and again is True and a.exit_pending is False
    cancel.assert_not_awaited()
    unreg.assert_not_called()
    risk.record_rejection.assert_not_called()
    assert tr._key("RELIANCE", ORB) in tr._positions
    assert executor.UNRESOLVED_BROKER_IDENTITIES
    crit = logs.text("CRITICAL")
    assert "(a)" in crit and word in crit
    assert logs.count("operator reconciliation", "CRITICAL") == 1  # rate limited (600 s)
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", _RELEASE)
async def test_abort_exit_stop_confirmed_not_filled_still_cancels_and_unregisters(status):
    a, tr, _book = _setup()
    result, _again, cancel, unreg, risk, stop, logs = await _abort(tr, a, _ob(0), status)
    assert result is True
    cancel.assert_awaited()
    unreg.assert_called()
    risk.record_rejection.assert_called()
    assert not logs.text("CRITICAL")
    assert stop.stop_reads >= 1
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_no_stop_order_id_keeps_the_genuine_zero_release():
    a, tr, _book = _setup()
    a.sl_order_id = ""
    result, _again, cancel, unreg, _risk, stop, logs = await _abort(tr, a, _ob(0), "open")
    assert result is True
    unreg.assert_called()
    assert stop.stop_reads == 0
    assert not logs.text("CRITICAL")
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_abort_exit_stop_is_not_read_when_quantity_is_positive_or_unreadable():
    for ob in (_ob(30), []):
        a, tr, _book = _setup()
        result, _again, cancel, unreg, _risk, stop, _logs = await _abort(tr, a, ob, "open")
        assert result is True
        cancel.assert_not_awaited()
        unreg.assert_not_called()
        assert stop.stop_reads == 0
        executor.UNRESOLVED_BROKER_IDENTITIES.clear()


@pytest.mark.asyncio
async def test_shared_helper_unreadable_stop_retains_for_every_caller():
    # The helper is shared (Guard 2, abort-exit, Guard 3, close path): called directly it applies the
    # same rule, so an unreadable stop now retains in Guard 3 / the close path too (intended).
    a, tr, _book = _setup()
    key = tr._key("RELIANCE", ORB)
    with (
        patch("signal_engine.engine.tracker.fetch_order_status", _Stop("")),
        patch("signal_engine.engine.tracker.fetch_order_fill_price", AsyncMock(return_value=None)),
        capturing() as logs,
    ):
        assert await tr._refuse_contradicted_zero(key, a, order_status="cancelled") is True
    assert "unreadable" in logs.text("CRITICAL")
    a.sl_order_id = ""
    with capturing():
        assert await tr._refuse_contradicted_zero(key, a, order_status="cancelled") is False
    executor.UNRESOLVED_BROKER_IDENTITIES.clear()
