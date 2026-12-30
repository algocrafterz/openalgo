"""Restore fix round 1: attribution respects the configured product, unknown-product rows claim
no owner, and raw-code rows no strategy can own are flagged and counted.

Same harness as test_product_restore.py (real reconcile_open_positions, no database, broker or
network).
"""

import pytest

from signal_engine.tests.engine.test_product_restore import (
    A,
    B,
    SYM,
    WARNINGS,
    _entry,
    _only,
    _reconcile,
    _row,
    _stop,
)
from signal_engine.tests.tracker_fixtures import _make_engine

OLD = "2026-12-11T10:00:00"


class TestAttributionRespectsConfiguredProduct:
    @pytest.mark.asyncio
    async def test_mis_configured_strategy_is_not_given_a_cnc_row_overnight(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "CNC")], earlier={(SYM, A): _entry(10, "E-OLD", OLD)},
            strategies=(A,), products={A: "MIS"},
        )
        assert _only(tracker) == []
        assert cancels == []
        hit = [m for m in WARNINGS if SYM in m and "CNC" in m and A in m and "MIS" in m]
        assert hit, WARNINGS  # Fix round 3: WARNING (was CRITICAL)
        assert [m for m in critical if SYM in m] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("book", [(), None])
    async def test_mis_configured_strategy_is_not_given_a_cnc_row_same_day(self, book):
        # book=None: the order book is unreadable, so the entry-order cross-check is unavailable.
        tracker, critical, cancels = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10)}, book=book,
            strategies=(A,), products={A: "MIS"},
        )
        assert _only(tracker) == []
        assert cancels == []
        # Fix round 3: WARNING (was CRITICAL)
        assert any(SYM in m and "CNC" in m and A in m and "MIS" in m for m in WARNINGS), WARNINGS
        assert [m for m in critical if SYM in m] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("book", [(), None])
    async def test_cnc_configured_strategy_still_attributes_same_day(self, book):
        tracker, critical, _ = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10)}, book=book,
            strategies=(A,), products={A: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "CNC")]
        assert not critical

    @pytest.mark.asyncio
    async def test_cnc_configured_strategy_still_attributes_overnight_book_unreadable(self):
        tracker, critical, _ = await _reconcile(
            [_row(10, "CNC")], earlier={(SYM, A): _entry(10, "E-OLD", OLD)}, book=None,
            strategies=(A,), products={A: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "CNC")]

    @pytest.mark.asyncio
    async def test_only_the_strategy_with_the_matching_product_is_a_candidate(self):
        # A (MIS) and B (CNC) both entered 10 today; the CNC row can only be B's.
        tracker, _, _ = await _reconcile(
            [_row(10, "CNC")], today={(SYM, A): _entry(10, "E-A"), (SYM, B): _entry(10, "E-B")},
            products={A: "MIS", B: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(B, "CNC")]

    @pytest.mark.asyncio
    async def test_only_the_cnc_strategy_is_a_candidate_overnight(self):
        tracker, critical, _ = await _reconcile(
            [_row(10, "CNC")],
            earlier={(SYM, A): _entry(10, "E-A", OLD), (SYM, B): _entry(10, "E-B", OLD)},
            products={A: "MIS", B: "CNC"},
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(B, "CNC")]

    @pytest.mark.asyncio
    async def test_mis_row_is_not_given_to_a_cnc_configured_strategy(self):
        tracker, critical, cancels = await _reconcile(
            [_row(10, "MIS")], today={(SYM, A): _entry(10)}, strategies=(A,),
            products={A: "CNC"},
        )
        assert _only(tracker) == []
        assert cancels == []
        # Fix round 3: WARNING (was CRITICAL)
        assert any(SYM in m and A in m for m in WARNINGS), WARNINGS
        assert [m for m in critical if SYM in m] == []


class TestUnknownProductRowClaimsNoOwner:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", [None, "", "NRML", "M"])
    async def test_unknown_row_listed_first_does_not_take_the_mis_legs_owner(self, raw):
        tracker, critical, cancels = await _reconcile(
            [_row(7, raw), _row(10, "MIS")], today={(SYM, A): _entry(10)}, strategies=(A,),
        )
        legs = _only(tracker)
        assert [(p.strategy, p.product, p.quantity) for p in legs] == [(A, "MIS", 10)]
        assert any(SYM in m and "product" in m.lower() for m in critical), critical
        assert cancels == []

    @pytest.mark.asyncio
    async def test_unknown_row_does_not_block_the_cnc_row_overnight(self):
        tracker, critical, cancels = await _reconcile(
            [_row(7, "NRML"), _row(10, "CNC")], earlier={(SYM, A): _entry(10, "E-OLD", OLD)},
            strategies=(A,), products={A: "CNC"},
        )
        assert [(p.strategy, p.product, p.quantity) for p in _only(tracker)] == [(A, "CNC", 10)]
        assert critical
        assert cancels == []

    @pytest.mark.asyncio
    async def test_unknown_row_takes_no_stop_and_no_second_strategy_leg(self):
        tracker, _, _ = await _reconcile(
            [_row(7, "NRML"), _row(10, "MIS")], today={(SYM, A): _entry(10)},
            book=[_stop("S-1", "MIS", A)], strategies=(A,),
        )
        (leg,) = _only(tracker)
        assert (leg.product, leg.sl_order_id) == ("MIS", "S-1")


class TestRawCodeRowNoStrategyCanOwn:
    RAW = "SBIN-EQ"

    @pytest.mark.asyncio
    async def test_raw_code_row_with_raw_symbol_is_critical_once_counted_and_not_managed(self):
        engine = _make_engine(trade_mode="live")
        tracker, critical, cancels = await _reconcile(
            [_row(5, "I", symbol=self.RAW), _row(0, "C", symbol="FLATCO")],
            today={(SYM, A): _entry(10)}, engine=engine,
        )
        assert _only(tracker) == []
        assert cancels == []
        hits = [m for m in critical if self.RAW in m]
        assert len(hits) == 1, critical
        assert "'I'" in hits[0] and "5" in hits[0]
        assert "unrecognised product" in hits[0] and "NOT managed by SE" in hits[0]
        assert not any("FLATCO" in m for m in critical), critical  # flat rows stay silent
        assert engine.open_positions_for("live") == 1  # pooled live count includes the row

    @pytest.mark.asyncio
    async def test_pooled_count_adds_canonical_and_raw_rows(self):
        engine = _make_engine(trade_mode="live")
        tracker, critical, _ = await _reconcile(
            [_row(10, "MIS"), _row(-3, "C", symbol=self.RAW)],
            today={(SYM, A): _entry(10)}, strategies=(A,), engine=engine,
        )
        assert [(p.strategy, p.product) for p in _only(tracker)] == [(A, "MIS")]
        assert engine.open_positions_for("live") == 2
        assert len([m for m in critical if self.RAW in m]) == 1
