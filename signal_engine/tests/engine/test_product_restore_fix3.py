"""Restore fix round 3: product-mismatch rows are untracked and visible, an unresolved-positions
summary line (with the broker's own unrealised P&L or "unavailable"), log levels, identity-keyed
close-booking exclusion, and explicit fetch-failure handling.

Real reconcile_open_positions, no database, broker or network. Every destructive call is a
recording mock; each test asserts none was made.
"""

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger

from signal_engine.engine import startup
from signal_engine.tests.engine.test_product_restore import A, B, SYM, _entry, _only, _row
from signal_engine.tests.tracker_fixtures import _make_engine
from signal_engine.engine.tracker import PositionTracker

SUMMARY = "Unresolved broker positions"


def _local(strategy=A, symbol=SYM):
    return {
        "strategy": strategy, "symbol": symbol, "direction": "LONG", "entry": 100.0, "sl": 98.0,
        "tp": 104.0, "quantity": 10, "order_id": "E-1", "executed_at": "", "sig_id": "",
        "fill_price": 100.0, "legs_pnl": 0.0,
    }


def _entry_order(order_id, product, symbol=SYM):
    return {
        "orderid": order_id, "symbol": symbol, "action": "BUY", "pricetype": "MARKET",
        "order_status": "complete", "strategy": "", "quantity": 10, "product": product,
    }


async def _run(
    positions, locally=(), today=None, earlier=None, unconfirmed=None, products=None,
    strategies=(A, B), positionbook=None, orderbook=(), engine=None,
):
    """Returns SimpleNamespace(tracker, engine, logs, calls, fetch, exits, closes).

    `logs` is a list of (LEVEL, message) for every level."""
    today, earlier, unconfirmed = today or {}, earlier or {}, unconfirmed or {}
    products = products or {}
    engine = engine or _make_engine(trade_mode="live")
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
    logs = []
    sink = logger.add(
        lambda m: logs.append((m.record["level"].name, str(m.record["message"]))),
        level="DEBUG", format="{message}",
    )
    try:
        with (
            patch("signal_engine.engine.db.fetch_all_open_positions", return_value=list(locally)),
            patch("signal_engine.engine.db.save_reconciled_exit", exits),
            patch("signal_engine.engine.api_client.fetch_positionbook", fetch),
            patch("signal_engine.engine.api_client.fetch_orderbook", AsyncMock(return_value=list(orderbook))),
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
    return SimpleNamespace(
        tracker=tracker, engine=engine, logs=logs, calls=calls, fetch=fetch, exits=exits,
        closes=record_close,
    )


def _critical(r):
    return [m for lvl, m in r.logs if lvl == "CRITICAL"]


def _summary(r):
    lines = [(lvl, m) for lvl, m in r.logs if m.startswith(SUMMARY) and "count=0" not in m]
    assert len(lines) == 1, r.logs
    return lines[0]


def _nothing_destructive(r):
    assert r.calls == []
    r.exits.assert_not_called()
    r.closes.assert_not_called()


def _mismatch_run(**kw):
    return _run(
        [_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
        orderbook=[_entry_order("E-1", "CNC")], **kw,
    )


class TestProductMismatchRow:
    @pytest.mark.asyncio
    async def test_not_tracked_one_critical_naming_both_products(self):
        r = await _mismatch_run()
        assert _only(r.tracker) == []
        crit = [m for m in _critical(r) if SYM in m]
        assert len(crit) == 1, r.logs
        text = crit[0]
        for needle in ("PRODUCT MISMATCH", "MIS", "CNC", "E-1", A, "qty 10"):
            assert needle in text, text

    @pytest.mark.asyncio
    async def test_counted_in_pooled_total_and_in_unresolved_summary(self):
        r = await _mismatch_run()
        assert r.engine.open_positions_for("live") == 1
        level, line = _summary(r)
        assert level == "ERROR" and "count=1" in line
        assert SYM in line and "reason=product mismatch" in line and "qty=10" in line

    @pytest.mark.asyncio
    async def test_no_cancel_order_stop_close_and_never_booked_closed(self):
        r = await _mismatch_run()
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_two_legs_on_one_mismatching_row_are_one_critical(self):
        r = await _run(
            [_row(10, "MIS")], locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(5, "E-A"), (SYM, B): _entry(5, "E-B")},
            orderbook=[_entry_order("E-A", "CNC"), _entry_order("E-B", "CNC")],
        )
        assert _only(r.tracker) == []
        assert len([m for m in _critical(r) if "MISMATCH" in m]) == 1
        assert _summary(r)[1].count("reason=product mismatch") == 1
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_agreeing_entry_order_still_restores(self):
        r = await _run(
            [_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
            orderbook=[_entry_order("E-1", "MIS")],
        )
        assert [(p.strategy, p.product) for p in _only(r.tracker)] == [(A, "MIS")]
        assert [m for m in _critical(r) if "MISMATCH" in m] == []


class TestUnresolvedSummary:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("pnl,text", [(123.45, "123.45"), (0.0, "0.00"), (-7, "-7.00"), ("12.5", "12.50")])
    async def test_pnl_present_is_reported_as_a_number(self, pnl, text):
        r = await _run([{**_row(5, "NRML", symbol="SBIN"), "pnl": pnl}])
        level, line = _summary(r)
        assert level == "ERROR"
        assert f"broker unrealised P&L {text}" in line and "unavailable" not in line
        assert "reason=unknown product" in line and "SBIN" in line and "'NRML'" in line
        assert "'NSE'" in line and "qty=5" in line and "count=1" in line

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pnl", ["missing", None, "abc", float("nan"), float("inf"), True])
    async def test_pnl_missing_or_unparseable_is_unavailable_never_zero(self, pnl):
        row = _row(5, "NRML", symbol="SBIN")
        if pnl != "missing":
            row["pnl"] = pnl
        r = await _run([row])
        _, line = _summary(r)
        assert "unrealised P&L unavailable" in line
        assert "broker unrealised P&L" not in line and "0.00" not in line

    @pytest.mark.asyncio
    async def test_unattributed_canonical_row_with_pnl(self):
        r = await _run([{**_row(10, "CNC"), "pnl": 55.5}])
        level, line = _summary(r)
        assert level == "ERROR" and "reason=unattributed" in line
        assert "broker unrealised P&L 55.50" in line and "'CNC'" in line

    @pytest.mark.asyncio
    async def test_mixed_rows_one_line_with_count_and_reasons(self):
        r = await _run(
            [
                {**_row(5, "NRML", symbol="SBIN"), "pnl": 1.0},
                {**_row(10, "CNC", symbol="INFY"), "pnl": float("nan")},
                {**_row(10, "MIS"), "pnl": -3.25},
            ],
            locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
            orderbook=[_entry_order("E-1", "CNC")],
        )
        _, line = _summary(r)
        assert "count=3" in line
        for reason in ("unknown product", "unattributed", "product mismatch"):
            assert f"reason={reason}" in line
        assert "broker unrealised P&L -3.25" in line and "unrealised P&L unavailable" in line

    @pytest.mark.asyncio
    async def test_unresolved_rows_never_reach_the_tracker_or_the_books(self):
        r = await _run(
            [{**_row(5, "NRML", symbol="SBIN"), "pnl": 99.0}, {**_row(10, "CNC", symbol="INFY"), "pnl": 5.0}]
        )
        assert _only(r.tracker) == []
        _nothing_destructive(r)
        assert r.engine.open_positions_for("live") == 2  # pooled count only

    @pytest.mark.asyncio
    async def test_no_unresolved_rows_no_warning_summary(self):
        r = await _run([_row(10, "MIS")], locally=[_local(A)], today={(SYM, A): _entry(10)})
        assert [m for lvl, m in r.logs if m.startswith(SUMMARY) and lvl != "INFO"] == []


class TestLogLevels:
    @pytest.mark.asyncio
    async def test_canonical_unattributed_is_warning_and_no_critical(self):
        r = await _run([_row(10, "CNC")])
        assert _critical(r) == [], r.logs
        assert any(l == "WARNING" and "no entry trade in trades.db today" in m for l, m in r.logs)
        assert any(l == "WARNING" and m.startswith("RESTART: broker positions with no") for l, m in r.logs)

    @pytest.mark.asyncio
    async def test_canonical_unattributed_mis_row_is_warning(self):
        r = await _run([_row(10, "MIS")])
        assert _critical(r) == [], r.logs

    @pytest.mark.asyncio
    async def test_overnight_extended_path_is_warning(self):
        r = await _run(
            [_row(10, "CNC")], products={A: "CNC"},
            earlier={(SYM, A): _entry(99, "E-OLD", "2026-12-11T10:00:00")},
        )
        assert _critical(r) == [], r.logs
        assert any(l == "WARNING" and "cannot be attributed uniquely" in m for l, m in r.logs)

    @pytest.mark.asyncio
    async def test_unknown_product_is_critical_once(self):
        r = await _run([_row(5, "NRML", symbol="SBIN")])
        assert len(_critical(r)) == 1 and "unrecognised product" in _critical(r)[0]

    @pytest.mark.asyncio
    async def test_mismatch_is_critical_once_and_nothing_else_critical_for_the_row(self):
        r = await _mismatch_run()
        assert len(_critical(r)) == 1, r.logs

    @pytest.mark.asyncio
    async def test_several_strategies_row_is_critical_once_not_twice(self):
        r = await _run(
            [_row(7, "MIS")], locally=[_local(A), _local(B)],
            today={(SYM, A): _entry(5, "E-A"), (SYM, B): _entry(5, "E-B")},
        )
        assert _only(r.tracker) == []
        # The row is reported once. (The two trades.db legs get their own leg-level CRITICAL
        # from the hidden-leg pass: a different subject, the legs, not the broker row.)
        row_lines = [m for m in _critical(r) if m.startswith(("Tracker restore", "RESTART"))]
        assert len(row_lines) == 1, r.logs
        assert any(l == "WARNING" and m.startswith("RESTART: broker positions several") for l, m in r.logs)

    @pytest.mark.asyncio
    async def test_no_row_gets_two_criticals_in_a_mixed_book(self):
        r = await _run(
            [_row(5, "NRML", symbol="SBIN"), _row(10, "CNC", symbol="INFY"), _row(10, "MIS")],
            locally=[_local(A)], today={(SYM, A): _entry(10, "E-1")},
            orderbook=[_entry_order("E-1", "CNC")],
        )
        crit = _critical(r)
        assert len([m for m in crit if "SBIN" in m]) == 1
        assert len([m for m in crit if SYM in m]) == 1
        assert [m for m in crit if "INFY" in m] == []


class TestIdentityKeyedBookingExclusion:
    @pytest.mark.asyncio
    async def test_mis_leg_cnc_row_of_other_strategy_and_unknown_row_on_same_symbol(self):
        r = await _run(
            [_row(10, "CNC"), _row(5, "NRML")], locally=[_local(A)],
            today={(SYM, B): _entry(10, "E-B")}, products={B: "CNC"},
        )
        _nothing_destructive(r)  # nothing booked: the unknown row could be A's leg
        assert [(p.strategy, p.product) for p in _only(r.tracker)] == [(B, "CNC")]
        assert any(
            l == "WARNING" and A in m and "could be it" in m for l, m in r.logs
        ), r.logs
        _, line = _summary(r)
        assert "reason=unknown product" in line and "count=1" in line

    @pytest.mark.asyncio
    async def test_unknown_row_on_sbin_does_not_suppress_close_booking_on_reliance(self):
        r = await _run(
            [{**_row(0, "MIS"), "today_realized_pnl": -12.5, "ltp": 99.0}, _row(5, "NRML", symbol="SBIN")],
            locally=[_local(A)],
        )
        r.exits.assert_called_once()
        assert r.exits.call_args.args[1] == SYM
        r.closes.assert_called_once()
        assert r.calls == []
        assert len(_critical(r)) == 1 and "SBIN" in _critical(r)[0]

    @pytest.mark.asyncio
    async def test_unknown_row_does_not_suppress_booking_for_identifiable_other_product_row(self):
        # A (MIS) closed on RELIANCE: flat MIS row. B holds RELIANCE as CNC, identifiable. An
        # unknown row sits on SBIN only. A is booked; B is restored; the unknown row is reported.
        r = await _run(
            [
                {**_row(0, "MIS"), "today_realized_pnl": 20.0, "ltp": 101.0},
                _row(10, "CNC"),
                _row(5, "NRML", symbol="SBIN"),
            ],
            locally=[_local(A)], today={(SYM, B): _entry(10, "E-B")}, products={B: "CNC"},
        )
        r.exits.assert_called_once()
        assert r.exits.call_args.args[0] == A
        assert [(p.strategy, p.product) for p in _only(r.tracker)] == [(B, "CNC")]
        assert not any("could not be" in m or "no closing order" in m for _, m in r.logs)
        _, line = _summary(r)
        assert "SBIN" in line and "count=1" in line

    @pytest.mark.asyncio
    async def test_other_product_open_row_alone_does_not_authorize_a_close(self):
        # A is MIS and open locally; the only broker row of the symbol is CNC (open). No MIS row
        # speaks for A: nothing is booked.
        r = await _run(
            [_row(10, "CNC")], locally=[_local(A)], today={(SYM, B): _entry(10, "E-B")},
            products={B: "CNC"},
        )
        r.exits.assert_not_called()
        r.closes.assert_not_called()

    @pytest.mark.asyncio
    async def test_flat_row_of_another_product_does_not_authorize_a_close(self):
        r = await _run([{**_row(0, "CNC"), "today_realized_pnl": 9.0}], locally=[_local(A)])
        r.exits.assert_not_called()
        r.closes.assert_not_called()

    @pytest.mark.asyncio
    async def test_ambiguous_flat_rows_keep_the_unresolved_state(self):
        r = await _run(
            [{**_row(0, "MIS"), "today_realized_pnl": 1.0}, {**_row(0, "MIS"), "today_realized_pnl": 2.0}],
            locally=[_local(A)],
        )
        r.exits.assert_not_called()
        r.closes.assert_not_called()
        assert any(l == "WARNING" and "cannot tell which" in m for l, m in r.logs)

    @pytest.mark.asyncio
    async def test_mismatch_leg_is_not_booked_by_the_hidden_leg_pass(self):
        r = await _mismatch_run()
        # The orderbook holds the entry order only: nothing closes the leg, nothing is booked,
        # and the hidden-leg pass does not add a second CRITICAL for the row.
        r.exits.assert_not_called()
        assert len(_critical(r)) == 1


class TestOpenAlgoFailureIsNotAnEmptyBook:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [None, {"status": "error"}, "oops"])
    async def test_failure_with_open_legs_books_nothing_and_resets_nothing(self, bad):
        engine = _make_engine(trade_mode="live")
        engine.set_open_positions("live", 2)
        failing = AsyncMock(return_value=bad)
        with patch.object(engine, "set_open_positions") as setter:
            r = await _run(None, locally=[_local(A), _local(B, "SBIN")], positionbook=failing, engine=engine)
        failing.assert_awaited_once()
        setter.assert_not_called()
        assert r.engine.open_positions_for("live") == 2
        _nothing_destructive(r)
        assert _only(r.tracker) == []
        assert any(l == "WARNING" and "could not fetch positionbook" in m for l, m in r.logs)
        assert not any(m.startswith(SUMMARY) for _, m in r.logs)

    @pytest.mark.asyncio
    async def test_failure_with_empty_trades_db_logs_the_warning(self):
        failing = AsyncMock(return_value=None)
        r = await _run(None, positionbook=failing)
        assert any(l == "WARNING" and "could not fetch positionbook" in m for l, m in r.logs)
        _nothing_destructive(r)

    @pytest.mark.asyncio
    async def test_empty_book_is_a_real_book_unlike_failure(self):
        # [] is a book that was read: with a local open leg the broker "has no record" path runs
        # (a warning, still no close booked) - it is reached only because the fetch succeeded.
        r = await _run([], locally=[_local(A)])
        assert any("no record of it at all" in m for _, m in r.logs)
        assert not any("could not fetch positionbook" in m for _, m in r.logs)
        _nothing_destructive(r)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["exception", "non_success"])
    async def test_real_fetch_retries_three_times_with_two_second_sleeps(self, failure):
        from signal_engine.engine import api_client

        sleeps = []

        async def _sleep(seconds):
            sleeps.append(seconds)

        if failure == "exception":
            post = AsyncMock(side_effect=RuntimeError("down"))
        else:
            post = AsyncMock(return_value={"status": "error"})
        with (
            patch.object(api_client, "_post_json", post),
            patch.object(api_client, "_auth", return_value={}),
            patch.object(api_client.asyncio, "sleep", _sleep),
        ):
            result = await api_client.fetch_positionbook()
        assert result is None
        if failure == "exception":
            assert post.await_count == 3 and sleeps == [2.0, 2.0]
        else:
            assert post.await_count == 1 and sleeps == []  # a non-success answer is not retried

    @pytest.mark.asyncio
    async def test_reconcile_over_real_failing_fetch_changes_nothing(self):
        from signal_engine.engine import api_client

        async def _sleep(seconds):
            return None

        engine = _make_engine(trade_mode="live")
        engine.set_open_positions("live", 1)
        tracker = PositionTracker(engine)
        exits = MagicMock()
        with (
            patch("signal_engine.engine.db.fetch_all_open_positions", return_value=[_local(A)]),
            patch("signal_engine.engine.db.save_reconciled_exit", exits),
            patch.object(api_client, "_post_json", AsyncMock(side_effect=RuntimeError("down"))),
            patch.object(api_client, "_auth", return_value={}),
            patch.object(api_client.asyncio, "sleep", _sleep),
            patch.object(engine, "record_close") as closes,
        ):
            await startup.reconcile_open_positions(engine, tracker)
        exits.assert_not_called()
        closes.assert_not_called()
        assert engine.open_positions_for("live") == 1


def test_pnl_text_helper_is_finite_only():
    assert startup._pnl_text({"pnl": 0}) == "broker unrealised P&L 0.00"
    assert startup._pnl_text({"pnl": math.nan}) == "unrealised P&L unavailable"
    assert startup._pnl_text({}) == "unrealised P&L unavailable"
