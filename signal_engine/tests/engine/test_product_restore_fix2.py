"""Restore fix round 2: unknown-product broker rows are visible and CRITICAL-logged but never
tracked, and the startup early return no longer skips the positionbook.

Real reconcile_open_positions, no database, broker or network. Every destructive call is a
recording mock; each test asserts none was made.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import startup
from signal_engine.tests.engine.test_product_restore import A, B, SYM, _entry, _only, _row
from signal_engine.tests.tracker_fixtures import _make_engine
from signal_engine.engine.tracker import PositionTracker

RAW = "SBIN-EQ"


def _local(strategy=A, symbol=SYM):
    return {
        "strategy": strategy, "symbol": symbol, "direction": "LONG", "entry": 100.0, "sl": 98.0,
        "tp": 104.0, "quantity": 10, "order_id": "E-1", "executed_at": "", "sig_id": "",
        "fill_price": 100.0, "legs_pnl": 0.0,
    }


async def _run(
    positions, locally=(), today=None, earlier=None, unconfirmed=None, products=None,
    strategies=(A, B), positionbook=None,
):
    """Returns a SimpleNamespace(tracker, engine, critical, calls, fetch, exits, closes).

    `positions` is the positionbook; `positionbook` overrides it with a fetch mock (for the
    failure case). `locally` is what trades.db shows open (empty: empty trades.db)."""
    today, earlier, unconfirmed = today or {}, earlier or {}, unconfirmed or {}
    products = products or {}
    engine = _make_engine(trade_mode="live")
    tracker = PositionTracker(engine)
    calls = []

    def _forbidden(name):
        async def _call(*args, **kwargs):
            calls.append(name)
            return True

        return _call

    def _fetch_entry(sym, strat, include_unconfirmed=False, any_day=False):
        if include_unconfirmed:
            return unconfirmed.get((sym, strat))
        return (earlier if any_day else today).get((sym, strat))

    fetch = positionbook or AsyncMock(return_value=positions)
    exits = MagicMock()
    critical = []
    warnings = []
    sink = logger.add(lambda m: critical.append(str(m)), level="CRITICAL", format="{message}")
    warn_sink = logger.add(
        lambda m: warnings.append(str(m)), level="WARNING", format="{message}",
        filter=lambda rec: rec["level"].name == "WARNING",
    )
    try:
        with (
            patch("signal_engine.engine.db.fetch_all_open_positions", return_value=list(locally)),
            patch("signal_engine.engine.db.save_reconciled_exit", exits),
            patch("signal_engine.engine.api_client.fetch_positionbook", fetch),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=[])),
            patch("signal_engine.engine.api_client.cancel_order", _forbidden("cancel_order")),
            patch("signal_engine.engine.api_client.cancel_all_orders", _forbidden("cancel_all_orders")),
            patch("signal_engine.engine.api_client.close_all_positions", _forbidden("close_all_positions")),
            patch("signal_engine.engine.api_client._post_json", _forbidden("_post_json")),
            patch("signal_engine.engine.api_client._post_tolerant", _forbidden("_post_tolerant")),
            patch("signal_engine.engine.executor.send_order", _forbidden("send_order")),
            patch("signal_engine.engine.executor.place_sl_order", _forbidden("place_sl_order")),
            patch.object(startup, "fetch_last_entry_trade", side_effect=_fetch_entry),
            patch.object(
                startup, "settings",
                SimpleNamespace(
                    product="MIS", exchange="NSE",
                    strategy_profiles={
                        s: ({"product": products[s]} if s in products else {}) for s in strategies
                    },
                ),
            ),
            patch.object(engine, "record_close") as record_close,
        ):
            await startup.reconcile_open_positions(engine, tracker)
    finally:
        logger.remove(sink)
        logger.remove(warn_sink)
    return SimpleNamespace(
        tracker=tracker, engine=engine, critical=critical, warnings=warnings, calls=calls,
        fetch=fetch,
        exits=exits, closes=record_close,
    )


def _nothing_destructive(r):
    assert r.calls == []
    r.exits.assert_not_called()
    r.closes.assert_not_called()


class TestEarlyReturnReadsThePositionbook:
    @pytest.mark.asyncio
    async def test_open_cnc_row_with_empty_trades_db_is_reported_counted_not_tracked(self):
        r = await _run([_row(10, "CNC")])
        r.fetch.assert_awaited_once()
        assert _only(r.tracker) == []
        # Fix round 3: an unattributed canonical row is a WARNING (was CRITICAL).
        per_row = [m for m in r.warnings if SYM in m and "broker holds" in m]
        assert len(per_row) == 1 and "no entry trade in trades.db today" in per_row[0], r.warnings
        assert len([m for m in r.warnings if m.startswith("RESTART: broker positions with no")]) == 1
        assert r.critical == []
        assert r.engine.open_positions_for("live") == 1  # pooled count includes the row
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_flat_positionbook_with_empty_trades_db_returns_cleanly(self):
        r = await _run([_row(0, "CNC"), _row(0, "MIS", symbol="OTHERCO")])
        r.fetch.assert_awaited_once()
        assert r.critical == []
        assert _only(r.tracker) == []
        assert r.engine.open_positions_for("live") == 0
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_empty_positionbook_with_empty_trades_db_returns_cleanly(self):
        r = await _run([])
        assert r.critical == [] and _only(r.tracker) == []
        _nothing_destructive(r)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("locally", [(), (_local(),)])
    async def test_positionbook_fetch_failure_does_not_crash_and_changes_nothing(self, locally):
        failing = AsyncMock(return_value=None)
        r = await _run(None, locally=locally, positionbook=failing)
        failing.assert_awaited_once()
        assert r.critical == [] and _only(r.tracker) == []
        assert r.engine.open_positions_for("live") == 0
        _nothing_destructive(r)


class TestUnknownProductRowWithEmptyTradesDb:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["I", "NRML", "", None])
    async def test_one_critical_with_raw_evidence_counted_not_tracked(self, raw):
        r = await _run([_row(-5, raw, symbol=RAW)])
        hits = [m for m in r.critical if RAW in m]
        assert len(hits) == 1, r.critical
        assert f"product={raw!r}" in hits[0] and "-5" in hits[0] and "'NSE'" in hits[0]
        assert "NOT managed by SE" in hits[0]
        assert _only(r.tracker) == []
        assert r.engine.open_positions_for("live") == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_two_unknown_rows_are_two_criticals_and_count_two(self):
        r = await _run([_row(5, "I", symbol=RAW), _row(7, "NRML", symbol="OTHERCO")])
        assert len([m for m in r.critical if RAW in m]) == 1
        assert len([m for m in r.critical if "OTHERCO" in m]) == 1
        assert r.engine.open_positions_for("live") == 2
        _nothing_destructive(r)


class TestUnknownRowsAreVisibleButNotTracked:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["NRML", "I", "", None])
    async def test_sum_split_shape(self, raw):
        r = await _run(
            [_row(10, raw)], locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(5, "E-A"), (SYM, B): _entry(5, "E-B")},
        )
        assert _only(r.tracker) == []
        hits = [m for m in r.critical if SYM in m and "unrecognised product" in m]
        assert len(hits) == 1, r.critical
        assert A in hits[0] and B in hits[0]  # strategy candidates are named
        assert r.engine.open_positions_for("live") == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["NRML", "I", "", None])
    async def test_best_match_shape(self, raw):
        r = await _run([_row(7, raw)], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert _only(r.tracker) == []
        hits = [m for m in r.critical if SYM in m and "unrecognised product" in m]
        assert len(hits) == 1, r.critical
        assert A in hits[0]
        assert r.engine.open_positions_for("live") == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["NRML", "I", "", None])
    async def test_timed_out_entry_shape(self, raw):
        r = await _run([_row(10, raw)], locally=[_local(A)], unconfirmed={(SYM, A): _entry(10)})
        assert _only(r.tracker) == []
        assert len([m for m in r.critical if SYM in m and "unrecognised product" in m]) == 1
        assert not any("adopting it" in m for m in r.critical), r.critical
        assert r.engine.open_positions_for("live") == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_overnight_shape(self):
        r = await _run(
            [_row(10, "NRML")], locally=[_local(A)],
            earlier={(SYM, A): _entry(10, "E-OLD", "2026-12-11T10:00:00")},
        )
        assert _only(r.tracker) == []
        assert len([m for m in r.critical if SYM in m and "unrecognised product" in m]) == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_unknown_row_does_not_disturb_the_canonical_row_of_the_symbol(self):
        r = await _run(
            [_row(7, "NRML"), _row(10, "MIS")], locally=[_local(A)],
            today={(SYM, A): _entry(10)},
        )
        assert [(p.strategy, p.product, p.quantity) for p in _only(r.tracker)] == [(A, "MIS", 10)]
        assert len([m for m in r.critical if "unrecognised product" in m]) == 1
        assert r.engine.open_positions_for("live") == 2
        _nothing_destructive(r)


class TestUnknownRowsCauseNoDestructiveAction:
    @pytest.mark.asyncio
    async def test_open_unknown_row_is_never_booked_as_a_closed_exit(self):
        # trades.db shows A open on SYM; the only SYM broker row is non-flat and unknown. No
        # entry of ours is found for the symbol, so the row is unmanaged: it must not be taken
        # for the symbol's flat broker record and used to book a reconciled close.
        r = await _run([_row(10, "I")], locally=[_local(A)])
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert len([m for m in r.critical if SYM in m and "'I'" in m]) == 1
        assert r.engine.open_positions_for("live") == 1
        assert _only(r.tracker) == []
        assert r.calls == []

    @pytest.mark.asyncio
    async def test_flat_row_of_the_symbol_does_not_hide_the_open_unknown_row(self):
        r = await _run([_row(0, "MIS"), _row(10, "NRML")], locally=[_local(A)])
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert r.engine.open_positions_for("live") == 1
        assert r.calls == []

    @pytest.mark.asyncio
    async def test_genuinely_flat_symbol_is_still_booked(self):
        r = await _run(
            [{**_row(0, "MIS"), "today_realized_pnl": -12.5, "ltp": 99.0}], locally=[_local(A)]
        )
        r.exits.assert_called_once()
        r.closes.assert_called_once()
        assert r.calls == []
