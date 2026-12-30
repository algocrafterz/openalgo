"""Restore fix round 5 (final safety correction).

R1: a readiness flag (executor.UNRESOLVED_REGISTRY_READY) that startup sets only after a
    validated positionbook; untracked-exit recovery refuses while it is false.
R2: untracked-exit recovery needs evidence of strategy ownership and product; it never
    rebuilds from the broker net quantity alone.
R3: ONE aggregate ERROR line per startup for unresolved broker exposure.

Real reconcile_open_positions and real recovery function; no database, broker or network.
Every destructive call is a recording mock and each refusal test asserts none was made.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from signal_engine.engine import executor as executor_module
from signal_engine.engine import main as main_module
from signal_engine.engine import startup
from signal_engine.engine.models import Direction
from signal_engine.tests.log_capture import capturing
from signal_engine.tests.engine.test_order_scope_pre_cancel import (
    _MainHarness, _pos, _signal, _tracker,
)
from signal_engine.tests.engine.test_product_restore import A, B, SYM, _entry, _only, _row
from signal_engine.tests.engine.test_product_restore_fix3 import (
    SUMMARY, _critical, _entry_order, _local, _nothing_destructive, _run,
)
from signal_engine.tests.engine.test_product_runtime import _cfg
from signal_engine.engine.tracker import PositionTracker

KEY = (SYM, "NSE")


@pytest.fixture(autouse=True)
def _clean_state():
    executor_module.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor_module.UNRESOLVED_REGISTRY_READY = False
    yield
    executor_module.UNRESOLVED_BROKER_IDENTITIES.clear()
    executor_module.UNRESOLVED_REGISTRY_READY = False


def _ready():
    return executor_module.UNRESOLVED_REGISTRY_READY


def _exit_signal(strategy=A, symbol=SYM):
    return MagicMock(symbol=symbol, strategy=strategy, exchange="NSE", product=None, tp_level="EXIT")


def _open(strategy, quantity=5, direction="LONG", symbol=SYM):
    """A fetch_all_open_positions row (an open SE entry in trades.db)."""
    return {
        "strategy": strategy, "symbol": symbol, "direction": direction, "entry": 100.0,
        "sl": 98.0, "tp": 104.0, "quantity": quantity, "order_id": "E-" + strategy,
        "executed_at": "", "sig_id": "", "fill_price": 100.0, "legs_pnl": 0.0,
    }


class _Rec:
    """Recording guards for everything the recovery must never call."""

    def __init__(self):
        self.send_order = AsyncMock()
        self.cancel_order = AsyncMock()
        self.place_sl = AsyncMock()
        self.fetch_own = AsyncMock(return_value=10)

    def silent(self):
        for mock in (self.send_order, self.cancel_order, self.place_sl):
            mock.assert_not_called()


async def _recover(
    strategy=A, *, ready=True, book=None, own=None, others=(), tracked=(), registry=(),
    product="MIS", profiles=None, other_any_day=None, book_error=None, entry_error=None,
    all_open_error=None,
):
    """Run the real _recover_position_from_broker. Returns (position, found, rec, reads)."""
    executor_module.UNRESOLVED_REGISTRY_READY = ready
    executor_module.UNRESOLVED_BROKER_IDENTITIES.update(registry)
    tracker = PositionTracker(MagicMock())
    for p in tracked:
        tracker.register(p)
    rec = _Rec()
    reads = SimpleNamespace(book=AsyncMock(), entry=MagicMock(), all_open=MagicMock())
    reads.book = AsyncMock(return_value=book, side_effect=book_error)
    other_any_day = other_any_day or {}

    def _entry_lookup(symbol, strat, include_unconfirmed=False, any_day=False):
        if entry_error is not None:
            raise entry_error
        if strat == strategy:
            return own
        return other_any_day.get(strat)

    reads.entry = MagicMock(side_effect=_entry_lookup)
    reads.all_open = MagicMock(return_value=list(others), side_effect=all_open_error)
    with patch.object(main_module, "settings", _cfg(product, profiles)), \
         patch.object(main_module, "tracker", tracker), \
         patch.object(main_module, "fetch_positionbook", reads.book), \
         patch.object(main_module, "fetch_last_entry_trade", reads.entry), \
         patch.object(main_module, "fetch_all_open_positions", reads.all_open), \
         patch.object(main_module, "send_order", rec.send_order), \
         patch.object(main_module, "cancel_order", rec.cancel_order), \
         patch.object(main_module, "place_sl_order", rec.place_sl), \
         patch.object(tracker, "fetch_own_position", rec.fetch_own), \
         capturing() as found:
        pos = await main_module._recover_position_from_broker(_exit_signal(strategy))
    return pos, found, rec, reads


def _crit(found):
    return [m for m in found.messages("CRITICAL")]


def _assert_refused(pos, found, rec, why):
    assert pos is None
    rec.silent()
    crit = _crit(found)
    assert len(crit) == 1, crit
    for needle in (SYM, "NSE", A, why):
        assert needle in crit[0], crit[0]


# ------------------------------------------------------------------ R1 readiness flag
class TestReadinessFlag:
    def test_false_initially(self):
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_stays_false_when_fetch_returns_none(self):
        await _run([], positionbook=AsyncMock(return_value=None))
        assert _ready() is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["oops", {"a": 1}, 5, ["x"], [{"symbol": "A", "quantity": "zz"}]])
    async def test_stays_false_for_malformed_data(self, bad):
        await _run([], positionbook=AsyncMock(return_value=bad))
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_stays_false_when_the_fetch_raises(self):
        with pytest.raises(RuntimeError):
            await _run([], positionbook=AsyncMock(side_effect=RuntimeError("down")))
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_stays_false_on_early_return_before_a_book(self):
        engine = MagicMock()
        with patch("signal_engine.engine.db.fetch_all_open_positions", side_effect=RuntimeError("db")), \
             pytest.raises(RuntimeError):
            await startup.reconcile_open_positions(engine, PositionTracker(engine))
        assert _ready() is False

    @pytest.mark.asyncio
    async def test_true_for_a_valid_non_empty_book(self):
        await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _ready() is True

    @pytest.mark.asyncio
    async def test_true_for_a_valid_empty_book(self):
        await _run([])
        assert _ready() is True

    @pytest.mark.asyncio
    async def test_a_later_bad_book_keeps_the_previous_value(self):
        await _run([])
        assert _ready() is True
        await _run([], positionbook=AsyncMock(return_value=None))
        assert _ready() is True  # documented: a bad book does not turn a good state false
        executor_module.UNRESOLVED_REGISTRY_READY = False
        await _run([], positionbook=AsyncMock(return_value=None))
        assert _ready() is False


class TestRecoveryRefusedWhileNotReady:
    @pytest.mark.asyncio
    async def test_refused_no_read_no_order_no_cancel(self):
        pos, found, rec, reads = await _recover(
            ready=False, book=[_row(10, "MIS")], own=_entry(10), others=[_open(A, 10)],
        )
        _assert_refused(pos, found, rec, "positionbook not reconciled at startup")
        reads.book.assert_not_called()
        reads.entry.assert_not_called()
        reads.all_open.assert_not_called()
        rec.fetch_own.assert_not_called()

    @pytest.mark.asyncio
    async def test_full_handler_sends_nothing_while_not_ready(self):
        h = _MainHarness(PositionTracker(MagicMock()), 10, True)
        fetch = AsyncMock(return_value=10)
        with patch.object(main_module, "settings", _cfg("MIS")), \
             patch.object(h.tracker, "fetch_own_position", fetch):
            found = await h.run(_exit_signal(A))
        fetch.assert_not_called()
        for mock in h.sends():
            mock.assert_not_called()
        assert len(found.messages("CRITICAL")) == 1


# ------------------------------------------------------------ R2 evidence-based recovery
class TestEvidenceBasedRecovery:
    @pytest.mark.asyncio
    async def test_reviewer_probe_two_strategies_one_row_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5, "E-A"),
            others=[_open(A, 5), _open(B, 5)],
        )
        _assert_refused(pos, found, rec, B)

    @pytest.mark.asyncio
    async def test_other_strategy_open_overnight_entry_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5, "E-A"), others=[_open(A, 5)],
            profiles={B: {}}, other_any_day={B: _entry(5, "E-B")},
        )
        _assert_refused(pos, found, rec, B)

    @pytest.mark.asyncio
    async def test_other_strategy_tracked_on_symbol_refused(self):
        other = _pos(symbol=SYM, product="MIS", strategy=B)
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5, "E-A"), others=[_open(A, 5)],
            tracked=[other],
        )
        _assert_refused(pos, found, rec, B)

    @pytest.mark.asyncio
    async def test_single_strategy_still_recovers_exactly_its_own_quantity(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5, "E-A"), others=[_open(A, 5)],
        )
        rec.silent()
        assert pos is not None
        assert (pos.symbol, pos.strategy, pos.exchange, pos.product) == (SYM, A, "NSE", "MIS")
        assert pos.quantity == 5  # the entry's own quantity, not the broker net of 10
        assert pos.direction == Direction.LONG and pos.entry_order_id == "E-A"
        assert (pos.entry_price, pos.sl, pos.tp) == (100.0, 98.0, 104.0)
        assert _crit(found) == []

    @pytest.mark.asyncio
    async def test_quantity_never_exceeds_the_broker_net(self):
        pos, _, rec, _ = await _recover(
            A, book=[_row(3, "MIS")], own=_entry(5, "E-A"), others=[_open(A, 5)],
        )
        rec.silent()
        assert pos is not None and pos.quantity == 3

    @pytest.mark.asyncio
    async def test_short_entry_matches_a_short_row(self):
        short = _entry(4, "E-A", direction=Direction.SHORT)
        pos, _, rec, _ = await _recover(
            A, book=[_row(-10, "MIS")], own=short, others=[_open(A, 4, "SHORT")],
        )
        rec.silent()
        assert pos is not None and pos.quantity == 4 and pos.direction == Direction.SHORT

    @pytest.mark.asyncio
    async def test_direction_mismatch_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(-10, "MIS")], own=_entry(5, "E-A"), others=[_open(A, 5)],
        )
        _assert_refused(pos, found, rec, "direction")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row", [_row(10, "CNC"), _row(10, "NRML"), _row(10, None), _row(10, "I")])
    async def test_product_mismatch_between_row_and_resolved_product_refused(self, row):
        pos, found, rec, _ = await _recover(
            A, book=[row], own=_entry(5, "E-A"), others=[_open(A, 5)],
        )
        _assert_refused(pos, found, rec, "product")

    @pytest.mark.asyncio
    async def test_no_row_for_the_symbol_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS", symbol="INFY")], own=_entry(5, "E-A"), others=[_open(A, 5)],
        )
        _assert_refused(pos, found, rec, "product")

    @pytest.mark.asyncio
    async def test_no_open_entry_for_the_strategy_refused(self):
        pos, found, rec, _ = await _recover(A, book=[_row(10, "MIS")], own=None, others=[])
        _assert_refused(pos, found, rec, "entry")

    @pytest.mark.asyncio
    async def test_unreadable_trades_db_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5), entry_error=RuntimeError("locked"),
        )
        _assert_refused(pos, found, rec, "trades.db")

    @pytest.mark.asyncio
    async def test_unreadable_open_entries_refused(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5), all_open_error=RuntimeError("locked"),
        )
        _assert_refused(pos, found, rec, "trades.db")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("book", [None, "oops", {"a": 1}])
    async def test_unreadable_book_refused(self, book):
        pos, found, rec, _ = await _recover(A, book=book, own=_entry(5), others=[_open(A, 5)])
        _assert_refused(pos, found, rec, "positionbook")

    @pytest.mark.asyncio
    async def test_book_read_raising_refused(self):
        pos, found, rec, _ = await _recover(
            A, book_error=RuntimeError("down"), own=_entry(5), others=[_open(A, 5)],
        )
        _assert_refused(pos, found, rec, "positionbook")

    @pytest.mark.asyncio
    async def test_registry_entry_refused(self):
        pos, found, rec, reads = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5), others=[_open(A, 5)], registry={KEY},
        )
        assert pos is None
        rec.silent()
        assert len(_crit(found)) == 1 and "unresolved broker position" in _crit(found)[0]
        reads.book.assert_not_called()

    @pytest.mark.asyncio
    async def test_flat_row_is_nothing_to_exit(self):
        pos, found, rec, _ = await _recover(
            A, book=[_row(0, "MIS")], own=_entry(5), others=[_open(A, 5)],
        )
        rec.silent()
        assert pos is None and _crit(found) == []

    @pytest.mark.asyncio
    async def test_a_refusal_never_reads_through_the_old_net_path(self):
        _, _, _, _ = await _recover(A, book=[_row(10, "MIS")], own=None)
        # the net-quantity read is not used by recovery at all
        pos, found, rec, _ = await _recover(
            A, book=[_row(10, "MIS")], own=_entry(5), others=[_open(A, 5)],
        )
        rec.fetch_own.assert_not_called()

    @pytest.mark.asyncio
    async def test_tracked_position_is_unaffected(self):
        tracked = _pos(symbol="SBIN", product="MIS", strategy="S1")
        h = _MainHarness(_tracker(tracked), 100, True)
        recover = AsyncMock()
        with patch.object(main_module, "_recover_position_from_broker", recover):
            await h.run(_signal(tracked, "EXIT"))
        recover.assert_not_called()  # a tracked exit never goes through recovery
        assert not _ready()  # and does not need the flag


# ------------------------------------------------------------------- R3 reporting
def _level_lines(r, level):
    return [m for lvl, m in r.logs if lvl == level]


class TestAggregateError:
    @pytest.mark.asyncio
    async def test_one_error_line_with_count_rows_and_pnl(self):
        r = await _run(
            [{**_row(5, "NRML", symbol="SBIN"), "pnl": 1.5}, {**_row(10, "CNC", symbol="INFY")}]
        )
        errors = _level_lines(r, "ERROR")
        assert len(errors) == 1, errors
        line = errors[0]
        assert line.startswith(SUMMARY) and "count=2" in line
        assert "SBIN" in line and "INFY" in line and "reason=unknown product" in line
        assert "reason=unattributed" in line
        assert "broker unrealised P&L 1.50" in line and "unrealised P&L unavailable" in line
        assert [m for m in _level_lines(r, "WARNING") if m.startswith(SUMMARY)] == []

    @pytest.mark.asyncio
    async def test_absent_when_nothing_unresolved(self):
        r = await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _level_lines(r, "ERROR") == []
        assert any(m == "Unresolved broker positions: count=0" for _, m in r.logs)

    @pytest.mark.asyncio
    async def test_absent_with_an_empty_book(self):
        r = await _run([])
        assert _level_lines(r, "ERROR") == []

    @pytest.mark.asyncio
    async def test_canonical_unmanaged_row_is_warning_only_no_critical_no_row_error(self):
        r = await _run([_row(10, "CNC")])
        assert _critical(r) == [], r.logs
        assert any(l == "WARNING" and "no entry trade in trades.db today" in m for l, m in r.logs)
        errors = _level_lines(r, "ERROR")
        assert len(errors) == 1 and errors[0].startswith(SUMMARY)  # only the aggregate

    @pytest.mark.asyncio
    async def test_unknown_product_row_is_critical_once(self):
        r = await _run([{**_row(5, "NRML", symbol="SBIN"), "pnl": 2.0}])
        crit = [m for m in _critical(r) if "SBIN" in m]
        assert len(crit) == 1, r.logs
        assert len(_level_lines(r, "ERROR")) == 1

    @pytest.mark.asyncio
    async def test_mismatch_row_is_critical_once(self):
        r = await _run(
            [_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
            orderbook=[_entry_order("E-1", "CNC")],
        )
        crit = [m for m in _critical(r) if SYM in m]
        assert len(crit) == 1 and "PRODUCT MISMATCH" in crit[0], r.logs
        assert len(_level_lines(r, "ERROR")) == 1

    @pytest.mark.asyncio
    async def test_unavailable_pnl_is_never_zero_and_not_in_strategy_books(self):
        r = await _run([_row(5, "NRML", symbol="SBIN")])
        line = _level_lines(r, "ERROR")[0]
        assert "unrealised P&L unavailable" in line
        assert "broker unrealised P&L" not in line and "0.00" not in line
        assert _only(r.tracker) == []
        _nothing_destructive(r)
