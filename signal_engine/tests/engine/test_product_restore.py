"""Restart restore: the broker positionbook row is authoritative for a position's product.

The restore used to stamp every restored position with settings.product, silently dropped a
row whose product was not in the configured set (or a raw broker code), attributed a
position only from TODAY's entry (so an overnight CNC position was never tracked) and
adopted an untagged stop by symbol alone (so a CNC stop could land on a MIS leg).
Driven through reconcile_open_positions, with no database, broker or network.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from loguru import logger

from signal_engine.engine import startup
from signal_engine.engine.models import Direction
from signal_engine.tests.tracker_fixtures import _make_engine
from signal_engine.common.timeutils import IST
from signal_engine.engine.tracker import PositionTracker

SYM = "RELIANCE"
A = "STRAT-A"
B = "STRAT-B"
#: WARNING-level messages of the latest _reconcile() call (cleared in place at each call).
WARNINGS: list = []


def _entry(quantity, order_id="E-1", executed_at=None, direction=Direction.LONG):
    if executed_at is None:
        # "Today 09:40" as a naive IST isoformat string (the db.py format), computed at call
        # time because the MIS recovery compares the entry's date with today's IST date.
        executed_at = datetime.now(IST).replace(
            hour=9, minute=40, second=0, microsecond=0, tzinfo=None
        ).isoformat()
    return {
        "entry": 100.0, "sl": 98.0, "tp": 104.0, "quantity": quantity, "order_id": order_id,
        "direction": direction, "executed_at": executed_at, "sig_id": "", "fill_price": 100.0,
    }


def _row(quantity, product, symbol=SYM):
    row = {"symbol": symbol, "quantity": quantity, "average_price": 100.0, "exchange": "NSE"}
    if product is not None:
        row["product"] = product
    return row


def _stop(order_id, product, strategy="", quantity=10, symbol=SYM, action="SELL"):
    return {
        "orderid": order_id, "symbol": symbol, "action": action, "pricetype": "SL-M",
        "order_status": "trigger pending", "strategy": strategy, "quantity": quantity,
        "product": product,
    }


async def _reconcile(
    positions, today=None, earlier=None, book=(), product="MIS", strategies=(A, B),
    products=None, engine=None,
):
    """Run the real reconcile_open_positions; returns (tracker, critical log lines, cancels).

    `today` / `earlier` map (symbol, strategy) -> entry row for the today-only and the
    any_day (previous-day, still open) lookups of fetch_last_entry_trade. `products` maps a
    strategy to its configured profile product (others fall back to `product`). `book=None`
    makes the order book unreadable. `engine` lets a test pass its own (for example live) engine."""
    today, earlier = today or {}, earlier or {}
    products = products or {}
    engine = engine or _make_engine(trade_mode="analyze")
    tracker = PositionTracker(engine)
    cancels = []

    async def _cancel(*args, **kwargs):
        cancels.append(args)
        return True

    def _fetch(sym, strat, include_unconfirmed=False, any_day=False):
        return (earlier if any_day else today).get((sym, strat))

    dummy_local = [{
        "strategy": "ZZ", "symbol": "ZZZ", "direction": "LONG", "entry": 1.0, "sl": 1.0,
        "tp": 1.0, "quantity": 1, "order_id": "x", "executed_at": "", "sig_id": "",
        "fill_price": 1.0, "legs_pnl": 0.0,
    }]
    critical = []
    WARNINGS.clear()
    sink = logger.add(lambda m: critical.append(str(m)), level="CRITICAL", format="{message}")
    # Fix round 3: an unattributed canonical row is a WARNING (was CRITICAL); tests that used to
    # look for it in `critical` read it from WARNINGS (this call's WARNING-level messages only).
    warn_sink = logger.add(
        lambda m: WARNINGS.append(str(m)), level="WARNING", format="{message}",
        filter=lambda rec: rec["level"].name == "WARNING",
    )
    try:
        with (
            patch("signal_engine.engine.db.fetch_all_open_positions", return_value=dummy_local),
            patch("signal_engine.engine.api_client.fetch_positionbook", AsyncMock(return_value=positions)),
            patch("signal_engine.engine.api_client.fetch_orderbook",
                  AsyncMock(return_value=None if book is None else list(book))),
            patch("signal_engine.engine.api_client.cancel_order", _cancel),
            patch("signal_engine.engine.api_client.cancel_all_orders", _cancel),
            patch("signal_engine.engine.api_client.close_all_positions", _cancel),
            patch.object(startup, "fetch_last_entry_trade", side_effect=_fetch),
            patch.object(
                startup, "settings",
                SimpleNamespace(
                    product=product, exchange="NSE",
                    strategy_profiles={
                        s: ({"product": products[s]} if s in products else {}) for s in strategies
                    },
                ),
            ),
        ):
            await startup.reconcile_open_positions(engine, tracker)
    finally:
        logger.remove(sink)
        logger.remove(warn_sink)
    return tracker, critical, cancels


def _only(tracker):
    return list(tracker.tracked_positions())


class TestBrokerRowProductIsAuthoritative:
    @pytest.mark.asyncio
    async def test_mis_position_restores_as_mis_even_if_settings_product_is_cnc(self):
        tracker, _, _ = await _reconcile(
            [_row(10, "MIS")], today={(SYM, A): _entry(10)}, product="CNC",
            products={A: "MIS"},
        )
        legs = _only(tracker)
        assert [(p.strategy, p.product) for p in legs] == [(A, "MIS")]

    @pytest.mark.asyncio
    async def test_cnc_row_restores_as_cnc_with_settings_product_mis(self):
        tracker, _, _ = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10)}, product="MIS",
            products={A: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "CNC")]


class TestOvernightCncAttribution:
    @pytest.mark.asyncio
    async def test_overnight_cnc_restores_with_unique_previous_day_attribution(self):
        old = _entry(10, "E-OLD", "2026-12-11T10:00:00")
        tracker, critical, cancels = await _reconcile(
            [_row(10, "CNC")], earlier={(SYM, A): old}, product="MIS",
            products={A: "CNC"},
        )
        legs = _only(tracker)
        assert [(p.strategy, p.product, p.quantity) for p in legs] == [(A, "CNC", 10)]
        assert legs[0].entry_order_id == "E-OLD"
        assert cancels == []

    @pytest.mark.asyncio
    async def test_overnight_cnc_with_two_competing_candidates_stays_unattributed(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "CNC")],
            earlier={(SYM, A): _entry(10, "E-A", "2026-12-11T10:00:00"),
                     (SYM, B): _entry(10, "E-B", "2026-12-10T10:00:00")},
            products={A: "CNC", B: "CNC"},
        )
        assert _only(tracker) == []
        # Fix round 3: canonical row with no unique owner is a WARNING, not CRITICAL.
        assert any(SYM in m and "CNC" in m and A in m and B in m for m in WARNINGS), WARNINGS
        assert [m for m in critical if SYM in m] == []
        assert cancels == []

    @pytest.mark.asyncio
    async def test_overnight_cnc_with_quantity_mismatch_stays_unattributed(self):
        tracker, critical, _ = await _reconcile(
            [_row(10, "CNC")], earlier={(SYM, A): _entry(25, "E-A", "2026-12-11T10:00:00")},
            products={A: "CNC"},
        )
        assert _only(tracker) == []
        assert WARNINGS and [m for m in critical if SYM in m] == []  # was: assert critical

    @pytest.mark.asyncio
    async def test_mis_row_is_never_attributed_from_a_previous_day_entry(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "MIS")], earlier={(SYM, A): _entry(10, "E-OLD", "2026-12-11T10:00:00")}
        )
        assert _only(tracker) == []
        assert WARNINGS and [m for m in critical if SYM in m] == []  # was: assert critical
        assert cancels == []


class TestUnrecognisedProduct:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", [None, "", "I", "C", "M", "NRML", "mtf", "mis", "cnc"])
    async def test_se_related_row_is_not_tracked_but_reported_once(self, raw):
        # Fix round 2: an unknown-product row is never registered (no position with product
        # ''): one CRITICAL with the raw product, nothing cancelled, no stop adopted.
        tracker, critical, cancels = await _reconcile(
            [_row(10, raw)], today={(SYM, A): _entry(10)}, book=[_stop("S-1", "MIS", A)]
        )
        assert _only(tracker) == []
        hits = [m for m in critical if SYM in m and "product" in m.lower()]
        assert len(hits) == 1 and f"product={raw!r}" in hits[0], critical
        assert cancels == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", [None, "", "I", "C", "NRML", "mtf"])
    async def test_row_with_no_se_relation_is_not_tracked_but_flagged(self, raw):
        tracker, critical, cancels = await _reconcile(
            [_row(10, raw, symbol="OTHERCO")], today={(SYM, A): _entry(10)}
        )
        assert _only(tracker) == []
        assert cancels == []
        # Not tracked and nothing cancelled, but never silent: one CRITICAL for the row.
        assert len([m for m in critical if "OTHERCO" in m]) == 1, critical

    @pytest.mark.asyncio
    async def test_raw_code_row_with_only_a_previous_day_entry_is_flagged_not_dropped(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "C")], earlier={(SYM, A): _entry(10, "E-OLD", "2026-12-11T10:00:00")}
        )
        assert _only(tracker) == []  # product unknown: not attributed overnight
        assert any(SYM in m for m in critical), critical
        assert cancels == []

    @pytest.mark.asyncio
    async def test_unknown_product_is_never_registered_with_an_empty_product(self):
        tracker, _, _ = await _reconcile([_row(10, "I")], today={(SYM, A): _entry(10)})
        assert _only(tracker) == []  # no TrackedPosition with product '' exists after restore


class TestEntryOrderCrossCheck:
    @pytest.mark.asyncio
    async def test_entry_order_product_disagreeing_with_row_is_untracked_not_overridden(self):
        book = [
            {"orderid": "E-1", "symbol": SYM, "action": "BUY", "pricetype": "MARKET",
             "order_status": "complete", "product": "MIS", "strategy": A},
            _stop("S-CNC", "CNC", ""),
        ]
        tracker, critical, cancels = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10, "E-1")}, book=book,
            products={A: "CNC"},
        )
        # Fix round 3: a mismatch row is not registered at all (it used to be registered with
        # product ''), no stop is adopted; one CRITICAL names both products.
        assert _only(tracker) == []
        hits = [m for m in critical if "mismatch" in m.lower() and SYM in m]
        assert len(hits) == 1 and "CNC" in hits[0] and "MIS" in hits[0] and "E-1" in hits[0], critical
        assert cancels == []

    @pytest.mark.asyncio
    async def test_entry_order_product_agreeing_with_row_is_restored(self):
        book = [{"orderid": "E-1", "symbol": SYM, "action": "BUY", "pricetype": "MARKET",
                 "order_status": "complete", "product": "CNC", "strategy": A}]
        tracker, critical, _ = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10, "E-1")}, book=book,
            products={A: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "CNC")]
        assert not critical


class TestSharedSymbolMisAndCnc:
    ROWS = [_row(20, "CNC"), _row(10, "MIS")]  # CNC listed first on purpose
    TODAY = {(SYM, A): _entry(10, "E-A")}
    EARLIER = {(SYM, B): _entry(20, "E-B", "2026-12-11T10:00:00")}

    @pytest.mark.asyncio
    async def test_each_row_keeps_its_own_product_and_its_own_untagged_stop(self):
        book = [_stop("S-MIS", "MIS", quantity=10), _stop("S-CNC", "CNC", quantity=20)]
        tracker, critical, cancels = await _reconcile(
            self.ROWS, today=self.TODAY, earlier=self.EARLIER, book=book,
            products={A: "MIS", B: "CNC"},
        )
        got = {p.strategy: (p.product, p.quantity, p.sl_order_id) for p in _only(tracker)}
        assert got == {A: ("MIS", 10, "S-MIS"), B: ("CNC", 20, "S-CNC")}
        assert cancels == []

    @pytest.mark.asyncio
    async def test_untagged_cnc_stop_is_not_adopted_by_the_mis_leg(self):
        book = [_stop("S-CNC", "CNC", quantity=20)]
        tracker, _, _ = await _reconcile(
            self.ROWS, today=self.TODAY, earlier=self.EARLIER, book=book,
            products={A: "MIS", B: "CNC"},
        )
        got = {p.strategy: (p.product, p.sl_order_id) for p in _only(tracker)}
        assert got == {A: ("MIS", ""), B: ("CNC", "S-CNC")}

    @pytest.mark.asyncio
    async def test_untagged_mis_stop_is_not_adopted_by_the_cnc_leg(self):
        book = [_stop("S-MIS", "MIS", quantity=10)]
        tracker, _, _ = await _reconcile(
            self.ROWS, today=self.TODAY, earlier=self.EARLIER, book=book,
            products={A: "MIS", B: "CNC"},
        )
        got = {p.strategy: (p.product, p.sl_order_id) for p in _only(tracker)}
        assert got == {A: ("MIS", "S-MIS"), B: ("CNC", "")}

    @pytest.mark.asyncio
    async def test_same_strategy_on_both_products_restores_one_and_flags_the_other(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "MIS"), _row(20, "CNC")],
            today={(SYM, A): _entry(10, "E-A")},
            strategies=(A,),
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "MIS")]
        # Fix round 3: the CNC 20 row has no owner left: WARNING (was CRITICAL).
        assert any(SYM in m and "CNC" in m for m in WARNINGS), WARNINGS
        assert [m for m in critical if SYM in m] == []
        assert cancels == []

    @pytest.mark.asyncio
    async def test_quantity_that_cannot_separate_owners_is_unattributed(self):
        both_today = {(SYM, A): _entry(10, "E-A"), (SYM, B): _entry(10, "E-B")}
        tracker, critical, _ = await _reconcile(
            [_row(10, "MIS"), _row(10, "CNC")], today=both_today
        )
        assert _only(tracker) == []
        assert critical


class TestUntaggedStopMatchesProduct:
    @pytest.mark.asyncio
    async def test_order_row_with_empty_or_unknown_product_is_not_adopted(self):
        positions = [_row(10, "MIS")]
        for bad in ("", None, "I", "mis"):
            with patch(
                "signal_engine.engine.api_client.fetch_orderbook",
                AsyncMock(return_value=[_stop("S-1", bad)]),
            ):
                found = await startup._recover_sl_order_ids(positions)
            assert not [v for v in found.values() if v == "S-1"], bad

    @pytest.mark.asyncio
    async def test_same_product_stop_is_adopted(self):
        positions = [_row(10, "CNC")]
        with patch(
            "signal_engine.engine.api_client.fetch_orderbook",
            AsyncMock(return_value=[_stop("S-1", "CNC")]),
        ):
            found = await startup._recover_sl_order_ids(positions)
        assert "S-1" in found.values()
