"""Restore fix round 6 (N1, N2).

N1: untracked-exit recovery of a MIS position needs an open entry dated TODAY (IST). trades.db
    stores executed_at as a NAIVE IST isoformat string, so the entry's calendar date is compared
    with the current IST date; a previous-day MIS entry is refused. CNC is unchanged.
N2: startup sets executor.UNRESOLVED_REGISTRY_READY only after the unresolved registry has been
    filled (a valid empty book and the nothing-known early return included).

Real reconcile_open_positions and real recovery function; no database, broker or network.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor as executor_module
from signal_engine.engine import main as main_module
from signal_engine.engine import startup
from signal_engine.engine.models import Direction
from signal_engine.tests.engine.test_product_restore import A, SYM, _entry, _row
from signal_engine.tests.engine.test_product_restore_fix3 import _local, _run
from signal_engine.tests.engine.test_product_restore_fix5 import (  # noqa: F401 - _clean_state autouse
    _assert_refused, _clean_state, _crit, _open, _ready, _recover,
)
from signal_engine.common.timeutils import IST

# _clean_state (imported above) is an autouse fixture: importing it applies it to this module.

#: The frozen instant: 2026-12-12 01:30 IST == 2026-12-11 20:00 UTC. The IST date and the UTC
#: date differ here, so an implementation that used the UTC date would get the boundary wrong.
_NOW_IST = datetime(2026, 12, 12, 1, 30, tzinfo=IST)
_REFUSAL = "MIS entry is not from today; ownership not established"


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return _NOW_IST.astimezone(tz) if tz is not None else _NOW_IST.replace(tzinfo=None)


@pytest.fixture
def frozen():
    with patch.object(main_module, "datetime", _FrozenDatetime):
        yield


async def _mis(executed_at, product="MIS", row=None):
    return await _recover(
        A, book=[row or _row(10, product)], own=_entry(5, "E-A", executed_at=executed_at),
        others=[_open(A, 5)], product=product,
    )


# ------------------------------------------------------------------ N1: MIS needs today
class TestMisEntryDate:
    @pytest.mark.asyncio
    async def test_entry_dated_today_recovers_exactly_its_own_quantity(self, frozen):
        pos, found, rec, _ = await _mis("2026-12-12T09:40:00")
        rec.silent()
        assert pos is not None
        assert (pos.symbol, pos.strategy, pos.product, pos.quantity) == (SYM, A, "MIS", 5)
        assert pos.entry_order_id == "E-A"
        assert _crit(found) == []

    @pytest.mark.asyncio
    async def test_entry_dated_today_quantity_capped_by_the_broker_row(self, frozen):
        pos, _, rec, _ = await _recover(
            A, book=[_row(3, "MIS")], own=_entry(5, "E-A", executed_at="2026-12-12T09:40:00"),
            others=[_open(A, 5)],
        )
        rec.silent()
        assert pos is not None and pos.quantity == 3

    @pytest.mark.asyncio
    async def test_entry_dated_yesterday_refused(self, frozen):
        pos, found, rec, reads = await _mis("2026-12-11T09:40:00")
        _assert_refused(pos, found, rec, _REFUSAL)
        assert "2026-12-11" in _crit(found)[0]
        rec.fetch_own.assert_not_called()  # no read-and-rebuild

    @pytest.mark.asyncio
    async def test_entry_at_2359_yesterday_refused(self, frozen):
        pos, found, rec, _ = await _mis("2026-12-11T23:59:00")
        _assert_refused(pos, found, rec, _REFUSAL)

    @pytest.mark.asyncio
    async def test_entry_at_0001_today_accepted_although_utc_date_is_yesterday(self, frozen):
        # 00:01 IST on the 12th is 18:31 UTC on the 11th: the comparison is on the IST date.
        pos, found, rec, _ = await _mis("2026-12-12T00:01:00")
        rec.silent()
        assert pos is not None and pos.quantity == 5
        assert _crit(found) == []

    @pytest.mark.asyncio
    async def test_timezone_aware_stamps_are_converted_to_ist(self, frozen):
        today_utc = (_NOW_IST - timedelta(hours=1)).astimezone(timezone.utc).isoformat()
        pos, _, rec, _ = await _mis(today_utc)  # 00:30 IST today, 19:00 UTC yesterday
        rec.silent()
        assert pos is not None
        old = datetime(2026, 12, 11, 18, 29, tzinfo=timezone.utc).isoformat()  # 23:59 IST on 11th
        pos, found, rec, _ = await _mis(old)
        _assert_refused(pos, found, rec, _REFUSAL)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stamp", ["", "not-a-date", "2026-12-1"])
    async def test_unreadable_entry_date_refused(self, frozen, stamp):
        pos, found, rec, _ = await _mis(stamp)
        _assert_refused(pos, found, rec, _REFUSAL)

    @pytest.mark.asyncio
    async def test_yesterday_refused_without_the_clock_patch_too(self):
        stamp = (datetime.now(IST) - timedelta(days=1)).replace(tzinfo=None).isoformat()
        pos, found, rec, _ = await _mis(stamp)
        _assert_refused(pos, found, rec, _REFUSAL)

    @pytest.mark.asyncio
    async def test_full_handler_sends_nothing_for_a_previous_day_mis_entry(self, frozen):
        pos, found, rec, reads = await _mis("2026-12-11T10:00:00")
        assert pos is None
        rec.silent()
        assert len(_crit(found)) == 1


# ------------------------------------------------------------------ N1: CNC unchanged
class TestCncUnchanged:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("stamp", ["2026-12-11T09:40:00", "2026-11-02T09:40:00", ""])
    async def test_cnc_entry_from_an_earlier_day_still_recovers(self, frozen, stamp):
        pos, found, rec, reads = await _recover(
            A, book=[_row(10, "CNC")], own=_entry(5, "E-A", executed_at=stamp),
            others=[_open(A, 5)], product="CNC",
        )
        rec.silent()
        assert pos is not None
        assert (pos.product, pos.quantity, pos.entry_order_id) == ("CNC", 5, "E-A")
        assert _crit(found) == []
        for call in reads.entry.call_args_list:  # the lookup still spans any day
            assert call.kwargs.get("any_day") is True


# ------------------------------------------------------------------ N2: ready after the fill
class _SpySet(set):
    """Records the readiness flag at the moment the registry is filled."""

    def __init__(self):
        super().__init__()
        self.seen: list = []

    def update(self, *others):
        self.seen.append(("before", _ready()))
        super().update(*others)
        self.seen.append(("after", _ready()))


class TestReadyOnlyAfterTheFill:
    @pytest.mark.asyncio
    async def test_flag_is_false_while_the_fill_is_pending_and_true_after(self):
        spy = _SpySet()
        with patch.object(startup, "UNRESOLVED_BROKER_IDENTITIES", spy):
            await _run([_row(10, "NRML")])
        # the flag is still false when the fill starts and when it finishes; it is set after it
        assert spy.seen == [("before", False), ("after", False)]
        assert _ready() is True
        assert len(spy) == 1  # the unknown-product row is registered

    @pytest.mark.asyncio
    async def test_flag_is_false_during_the_sl_recovery_await(self):
        seen = []

        async def _sl(rows):
            seen.append(_ready())
            return {}

        with patch.object(startup, "_recover_sl_order_ids", _sl):
            await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert seen == [False]
        assert _ready() is True

    @pytest.mark.asyncio
    async def test_flag_is_false_during_the_tracker_restore(self):
        seen = []
        real = startup._restore_tracker_positions

        def _spy(*args, **kwargs):
            seen.append(_ready())
            return real(*args, **kwargs)

        with patch.object(startup, "_restore_tracker_positions", _spy):
            await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert seen == [False]
        assert _ready() is True

    @pytest.mark.asyncio
    async def test_failure_before_the_fill_leaves_the_previous_value_false(self):
        with patch.object(startup, "_recover_sl_order_ids", AsyncMock(side_effect=RuntimeError("x"))), \
             pytest.raises(RuntimeError):
            await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_failure_in_the_tracker_restore_leaves_it_false(self):
        with patch.object(startup, "_restore_tracker_positions", MagicMock(side_effect=RuntimeError("x"))), \
             pytest.raises(RuntimeError):
            await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_failure_before_the_fill_keeps_a_previous_true(self):
        executor_module.UNRESOLVED_REGISTRY_READY = True
        with patch.object(startup, "_recover_sl_order_ids", AsyncMock(side_effect=RuntimeError("x"))), \
             pytest.raises(RuntimeError):
            await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _ready() is True  # documented: the previous value is kept

    @pytest.mark.asyncio
    async def test_valid_empty_book_is_ready(self):
        await _run([])
        assert _ready() is True

    @pytest.mark.asyncio
    async def test_valid_book_of_only_flat_rows_and_nothing_known_is_ready(self):
        await _run([_row(0, "MIS")])
        assert _ready() is True
        assert executor_module.UNRESOLVED_BROKER_IDENTITIES == set()

    @pytest.mark.asyncio
    async def test_valid_book_with_nothing_unresolved_is_ready_and_registry_empty(self):
        await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _ready() is True
        assert executor_module.UNRESOLVED_BROKER_IDENTITIES == set()

    @pytest.mark.asyncio
    async def test_valid_book_with_an_unresolved_row_is_ready_with_it_registered(self):
        await _run([_row(10, "NRML")])
        assert _ready() is True
        assert len(executor_module.UNRESOLVED_BROKER_IDENTITIES) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [None, "oops", {"a": 1}, 5, ["x"], [{"symbol": "A", "quantity": "zz"}]])
    async def test_invalid_books_stay_false(self, bad):
        await _run([], positionbook=AsyncMock(return_value=bad))
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_fetch_exception_stays_false(self):
        with pytest.raises(RuntimeError):
            await _run([], positionbook=AsyncMock(side_effect=RuntimeError("down")))
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_a_later_bad_book_keeps_the_previous_value(self):
        await _run([])
        assert _ready() is True
        await _run([], positionbook=AsyncMock(return_value=None))
        assert _ready() is True
        executor_module.UNRESOLVED_REGISTRY_READY = False
        await _run([], positionbook=AsyncMock(return_value=None))
        assert _ready() is False
