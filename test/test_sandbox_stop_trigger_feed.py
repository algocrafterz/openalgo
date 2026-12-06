"""BUG-007: a strategy-tagged sandbox SL/SL-M order checks its trigger against the live feed.

On 2026-12-04 a BHARTIARTL SL-M stop blocked place_order for 120 s (quote_calls_ms=[119922])
waiting on a REST quote, with the position lock held. When this process's feed is alive
(any tick in the last 30 s) a strategy-tagged stop now uses the symbol's own tick when it
is at most 5 s old and never calls the REST quote. With no usable tick it rests
"trigger pending". With no live feed in this process (gunicorn and Docker run the websocket
proxy in another process, so the cache is never filled) the REST quote path runs as before.
"""

from __future__ import annotations

import logging
import time
import types
from decimal import Decimal

import pytest
from test_gthread_sandbox_support import (
    prepare_databases,
    quote,
    release_sessions,
    reset_user,
    run_in_thread,
)

from sandbox import feed_price

USER = "bug007_stop_feed"
STRATEGY = "EVWAP-EARLY-PY"
NOW = 1_800_000_000.0


class FakeFeed:
    """Stands in for MarketDataService: a process-wide liveness answer and one cache entry."""

    def __init__(self, alive=True, ltp=2500.0, age=1.0, entry=True):
        self.alive = alive
        self.entry = (
            {"ltp": {"value": ltp, "timestamp": 0}, "last_update": NOW - age} if entry else {}
        )
        self.fresh_calls = []
        self.reads = 0
        self.safe_calls = 0
        self.raise_on_read = False

    def is_data_fresh(self, symbol=None, exchange=None, max_age_seconds=30):
        self.fresh_calls.append((symbol, exchange, max_age_seconds))
        return self.alive

    def get_all_data(self, symbol, exchange):
        self.reads += 1
        if self.raise_on_read:
            raise RuntimeError("cache read failed")
        return dict(self.entry)

    def is_trade_management_safe(self):
        self.safe_calls += 1
        return False, "Connection unhealthy: DISCONNECTED"


class RestQuotes:
    """Counts REST quote calls made by the order manager and the engine."""

    def __init__(self, monkeypatch, ltp=2500.0):
        from sandbox.execution_engine import ExecutionEngine

        self.calls = 0
        self.ltp = ltp
        outer = self

        def fetch(self_, symbol, exchange):
            outer.calls += 1
            return quote(outer.ltp)

        monkeypatch.setattr(ExecutionEngine, "_fetch_quote", fetch)


@pytest.fixture(autouse=True)
def fresh_account():
    prepare_databases()
    reset_user(USER)
    release_sessions()
    from sandbox import order_manager as om

    getattr(om, "_inflight", {}).clear()
    yield
    getattr(om, "_inflight", {}).clear()
    release_sessions()


@pytest.fixture
def rest(monkeypatch):
    return RestQuotes(monkeypatch)


def _use_feed(monkeypatch, fake):
    monkeypatch.setattr(feed_price, "get_market_data_service", lambda: fake)
    monkeypatch.setattr(feed_price, "time", types.SimpleNamespace(time=lambda: NOW))
    return fake


@pytest.fixture
def feed(monkeypatch):
    return _use_feed(monkeypatch, FakeFeed())


def _order(
    action="BUY", quantity=10, price_type="SL-M", trigger: float | None = 2400, price=None, **extra
):
    order = {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "action": action,
        "quantity": quantity,
        "price_type": price_type,
        "product": "CNC",
        "strategy": STRATEGY,
        "trigger_price": trigger,
        **extra,
    }
    if price is not None:
        order["price"] = price
    return order


def _place(order, prefetched_quote=None):
    from sandbox.order_manager import OrderManager

    return run_in_thread(lambda: OrderManager(USER).place_order(order, prefetched_quote))


def _open_long(rest, quantity=200):
    """A long position through the normal untagged REST entry path; the call is not counted."""
    ok, response, _ = _place({**_order(price_type="MARKET", quantity=quantity), "strategy": ""})
    assert ok, response
    rest.calls = 0


def _row(orderid):
    from database.sandbox_db import SandboxOrders, db_session

    db_session.remove()
    row = SandboxOrders.query.filter_by(orderid=orderid).first()
    out = (row.order_status, row.average_price, row.margin_blocked)
    db_session.remove()
    return out


def _stop_lines(caplog):
    return [r.getMessage() for r in caplog.records if "Stop trigger check" in r.getMessage()]


def _fresh_market_data_service():
    """A MarketDataService that never received a tick, as in a gunicorn or Docker worker."""
    from services.market_data_service import MarketDataService

    service = object.__new__(MarketDataService)
    service._initialized = False
    MarketDataService.__init__(service)
    service.health_monitor._running = False  # stop its 5 s loop; nothing else is needed
    return service


# -- feed alive: the tick decides, no REST quote --------------------------------------------


def test_fresh_tick_not_crossed_rests_without_a_rest_quote(feed, rest, caplog):
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2600))
    assert ok, response
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    (line,) = _stop_lines(caplog)
    assert "quote_source=feed" in line and "decision=rest reason=not-crossed" in line


def test_fresh_tick_crossed_sell_stop_fills_at_the_feed_price(feed, rest, caplog):
    _open_long(rest)
    feed.entry["ltp"]["value"] = 2490.5
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("SELL", quantity=154, trigger=2495))
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2490.50")
    assert rest.calls == 0
    (line,) = _stop_lines(caplog)
    assert "age_ms=1000 ltp=2490.5 trigger=2495 decision=fill reason=crossed" in line


def test_fresh_tick_crossed_buy_stop_fills_at_the_feed_price(feed, rest):
    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2500.00")
    assert rest.calls == 0


def test_placement_never_waits_on_a_blocking_rest_quote(feed, monkeypatch):
    from sandbox.execution_engine import ExecutionEngine

    def blocked(self_, symbol, exchange):
        time.sleep(30)
        raise AssertionError("REST quote must not be called")

    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", blocked)
    started = time.monotonic()
    ok, response, _ = _place(_order("BUY", trigger=2600))
    assert ok, response
    assert time.monotonic() - started < 5.0
    assert _row(response["orderid"])[0] == "trigger pending"


def test_tick_age_equal_to_the_bound_is_used(monkeypatch, rest):
    _use_feed(monkeypatch, FakeFeed(age=5.0))
    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "complete"
    assert rest.calls == 0


def test_tick_just_past_the_bound_rests_and_says_stale(monkeypatch, rest, caplog):
    _use_feed(monkeypatch, FakeFeed(age=5.0 + 1e-3))
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    (line,) = _stop_lines(caplog)
    assert "age_ms=5001 ltp=na" in line and "decision=rest reason=stale" in line


def test_future_tick_beyond_the_skew_tolerance_rests(monkeypatch, rest, caplog):
    _use_feed(monkeypatch, FakeFeed(age=-2.0))
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    assert "reason=clock" in _stop_lines(caplog)[0]


def test_future_tick_within_the_skew_tolerance_counts_as_age_zero(monkeypatch, rest):
    _use_feed(monkeypatch, FakeFeed(age=-0.5))
    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "complete"


@pytest.mark.parametrize("ltp", [0, None, -1, "x", float("nan"), True])
def test_unusable_tick_price_rests(monkeypatch, rest, caplog, ltp):
    _use_feed(monkeypatch, FakeFeed(ltp=ltp))
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2400))
    assert ok, response
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    assert "reason=bad-ltp" in _stop_lines(caplog)[0]


def test_feed_alive_but_no_tick_for_the_symbol_rests(monkeypatch, rest, caplog):
    _use_feed(monkeypatch, FakeFeed(entry=False))
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    assert "age_ms=na ltp=na" in _stop_lines(caplog)[0]
    assert "reason=no-tick" in _stop_lines(caplog)[0]


def test_cache_read_error_rests(feed, rest, caplog):
    feed.raise_on_read = True
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", trigger=2400))
    assert ok, response
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    assert "reason=error" in _stop_lines(caplog)[0]


def test_the_dead_trade_management_gate_is_not_used_on_the_stop_path(feed, rest):
    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "complete"
    assert feed.safe_calls == 0


def test_feed_quote_still_requires_a_healthy_feed(feed):
    """BUG-019 unchanged: feed_quote refuses while the health gate says unsafe."""
    assert feed_price.feed_quote("RELIANCE", "NSE", max_age=10.0) is None
    assert feed.safe_calls == 1


def test_liveness_is_the_process_wide_check_without_a_symbol(feed, rest):
    _place(_order("BUY", trigger=2600))
    assert feed.fresh_calls == [(None, None, 30.0)]


# -- SL (stop-limit) --------------------------------------------------------------------------


def test_sl_crossed_with_limit_met_fills_at_the_feed_price(feed, rest):
    ok, response, _ = _place(_order("BUY", price_type="SL", trigger=2400, price=2510))
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2500.00")
    assert rest.calls == 0


def test_sl_crossed_with_limit_not_met_starts_open_unfilled(feed, rest, caplog):
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("BUY", price_type="SL", trigger=2400, price=2450))
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "open" and avg is None
    assert rest.calls == 0
    assert "decision=open reason=crossed-limit-not-met" in _stop_lines(caplog)[0]


def test_sell_stop_not_crossed_rests_without_a_rest_quote(feed, rest, caplog):
    _open_long(rest)
    feed.entry["ltp"]["value"] = 2500.0
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(_order("SELL", quantity=154, trigger=2495))
    assert ok, response
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 0
    assert "decision=rest reason=not-crossed" in _stop_lines(caplog)[0]


def test_sl_sell_crossed_with_limit_met_fills_at_the_feed_price(feed, rest):
    _open_long(rest)
    feed.entry["ltp"]["value"] = 2490.5
    ok, response, _ = _place(
        _order("SELL", quantity=154, price_type="SL", trigger=2495, price=2480)
    )
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2490.50")
    assert rest.calls == 0


def test_sl_sell_crossed_with_limit_not_met_starts_open_unfilled(feed, rest, caplog):
    _open_long(rest)
    feed.entry["ltp"]["value"] = 2490.5
    with caplog.at_level(logging.INFO, logger="sandbox.order_manager"):
        ok, response, _ = _place(
            _order("SELL", quantity=154, price_type="SL", trigger=2495, price=2500)
        )
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "open" and avg is None
    assert rest.calls == 0
    assert "decision=open reason=crossed-limit-not-met" in _stop_lines(caplog)[0]


def test_whitespace_strategy_counts_as_tagged_current_behaviour(feed, rest):
    """Pins the current gate (any non-empty strategy string is tagged, even "   ").

    This records what the code does today. It is not an endorsement of that gate.
    """
    ok, response, _ = _place({**_order("BUY", trigger=2400), "strategy": "   "})
    assert ok, response
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2500.00")
    assert rest.calls == 0


# -- the REST path stays where the feed is not alive or the order is not in scope -------------


def test_feed_never_received_a_tick_uses_the_rest_quote_and_fills_as_before(monkeypatch, rest):
    fake = _use_feed(monkeypatch, FakeFeed(alive=False))
    rest.ltp = 2450.0
    ok, response, _ = _place(_order("BUY", trigger=2400))
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2450.00")
    assert rest.calls == 1
    assert fake.reads == 0


def test_rest_path_not_crossed_rests_as_before(monkeypatch, rest):
    _use_feed(monkeypatch, FakeFeed(alive=False))
    ok, response, _ = _place(_order("BUY", trigger=2600))
    assert _row(response["orderid"])[0] == "trigger pending"
    assert rest.calls == 1


def test_feed_stale_for_more_than_30s_uses_the_rest_quote(monkeypatch, rest):
    service = _fresh_market_data_service()
    service.health_monitor.last_data_timestamp = time.time() - 31
    monkeypatch.setattr(feed_price, "get_market_data_service", lambda: service)
    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "complete"
    assert rest.calls == 1


def test_subprocess_proxy_mode_process_has_no_ticks_and_keeps_the_rest_path(monkeypatch, rest):
    """Gunicorn (eventlet or gthread) runs the proxy as a child; this process never gets ticks."""
    from websocket_proxy import app_integration

    monkeypatch.setenv("WEBSOCKET_PROXY_MODE", "subprocess")
    assert app_integration.resolve_proxy_mode() == "subprocess"
    service = _fresh_market_data_service()
    monkeypatch.setattr(feed_price, "get_market_data_service", lambda: service)
    assert feed_price.process_feed_alive(30.0) is False

    ok, response, _ = _place(_order("BUY", trigger=2400))
    assert _row(response["orderid"])[0] == "complete"
    assert rest.calls == 1


def test_in_process_feed_with_a_real_tick_uses_the_feed(monkeypatch, rest):
    """Dev server: the proxy runs in-process and fills this process's market-data service."""
    service = _fresh_market_data_service()
    assert service.process_market_data(
        {"symbol": "RELIANCE", "exchange": "NSE", "mode": 1, "data": {"ltp": 2501.0}}
    )
    monkeypatch.setattr(feed_price, "get_market_data_service", lambda: service)
    ok, response, _ = _place(_order("BUY", trigger=2400))
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2501.00")
    assert rest.calls == 0


def test_untagged_stop_uses_the_rest_quote(feed, rest):
    ok, response, _ = _place({**_order("BUY", trigger=2400), "strategy": ""})
    assert _row(response["orderid"])[0] == "complete"
    assert rest.calls == 1
    assert feed.fresh_calls == [] and feed.reads == 0


def test_gtt_leg_stop_uses_the_rest_quote(feed, rest):
    ok, response, _ = _place({**_order("BUY", trigger=2400), "gtt_leg_id": "L1"})
    assert ok, response
    assert rest.calls == 1
    assert feed.reads == 0


@pytest.mark.parametrize(
    "order",
    [
        _order("BUY", price_type="MARKET", trigger=None),
        _order("BUY", price_type="LIMIT", trigger=None, price=2400),
    ],
    ids=["MARKET", "LIMIT"],
)
def test_market_and_limit_still_use_one_rest_quote(feed, rest, order):
    ok, response, _ = _place(order)
    assert ok, response
    assert rest.calls == 1
    assert feed.reads == 0


def test_a_prefetched_quote_still_wins(feed, rest):
    ok, response, _ = _place(_order("BUY", trigger=2400), prefetched_quote=quote(2420))
    status, avg, _ = _row(response["orderid"])
    assert status == "complete" and avg == Decimal("2420.00")
    assert rest.calls == 0
    assert feed.fresh_calls == [] and feed.reads == 0


# -- margin, duplicates, observability --------------------------------------------------------


def test_margin_is_computed_from_the_trigger_on_both_paths(monkeypatch, rest):
    _use_feed(monkeypatch, FakeFeed(ltp=2500.0))
    ok, feed_resp, _ = _place(_order("BUY", trigger=2600))
    feed_margin = _row(feed_resp["orderid"])[2]
    reset_user(USER)
    _use_feed(monkeypatch, FakeFeed(alive=False))
    ok, rest_resp, _ = _place(_order("BUY", trigger=2600))
    rest_margin = _row(rest_resp["orderid"])[2]
    assert feed_margin == rest_margin and feed_margin > 0


def test_duplicate_in_flight_guard_is_unaffected(feed, rest):
    from sandbox import order_manager as om
    from sandbox.order_manager import OrderManager

    order = _order("BUY", trigger=2600)
    claim, _ = om._inflight_claim(om._inflight_key(OrderManager(USER), order))
    assert claim is not None
    ok, response, status = _place(order)
    assert not ok and status == 409
    assert response["message"].startswith(om.INFLIGHT_REJECTION_PREFIX)
    assert feed.reads == 0


def test_slow_line_names_the_feed_source_and_age(feed, rest, monkeypatch, caplog):
    from sandbox import order_manager as om

    monkeypatch.setattr(om, "_STAGE_LOG_THRESHOLD_MS", 0.0)
    with caplog.at_level(logging.WARNING, logger="sandbox.order_manager"):
        _place(_order("BUY", trigger=2400))
    line = next(
        r.getMessage() for r in caplog.records if "Slow sandbox place_order" in r.getMessage()
    )
    assert "quote_calls_ms=[none] quote_source=feed age_ms=1000" in line


def test_slow_line_names_the_rest_source(monkeypatch, rest, caplog):
    from sandbox import order_manager as om

    _use_feed(monkeypatch, FakeFeed(alive=False))
    monkeypatch.setattr(om, "_STAGE_LOG_THRESHOLD_MS", 0.0)
    with caplog.at_level(logging.WARNING, logger="sandbox.order_manager"):
        _place(_order("BUY", trigger=2400))
    line = next(
        r.getMessage() for r in caplog.records if "Slow sandbox place_order" in r.getMessage()
    )
    assert "quote_source=rest" in line and "age_ms" not in line
    assert "quote_calls_ms=[none]" not in line


# -- a resting stop is still fired by the execution engines -----------------------------------


def _resting_sell_stop(rest):
    _open_long(rest)
    ok, response, _ = _place(_order("SELL", quantity=154, trigger=2495))
    assert ok, response
    assert _row(response["orderid"])[0] == "trigger pending"
    return response["orderid"]


def test_resting_stop_is_filled_by_the_websocket_tick_path(feed, rest):
    from sandbox.execution_engine import ExecutionEngine
    from sandbox.websocket_execution_engine import WebSocketExecutionEngine

    orderid = _resting_sell_stop(rest)
    engine = WebSocketExecutionEngine.__new__(WebSocketExecutionEngine)
    engine._execution_engine = ExecutionEngine()
    engine.notify_order_completed = lambda *a, **k: None
    run_in_thread(lambda: engine._check_and_execute_order(orderid, Decimal("2490")))
    status, avg, _ = _row(orderid)
    assert status == "complete" and avg == Decimal("2490.00")


def test_resting_stop_is_filled_by_the_polling_path(feed, rest, monkeypatch):
    from sandbox.execution_engine import ExecutionEngine

    orderid = _resting_sell_stop(rest)
    monkeypatch.setattr(
        ExecutionEngine,
        "_fetch_quotes_batch",
        lambda self, symbols: {("RELIANCE", "NSE"): quote(2489)},
    )
    run_in_thread(lambda: ExecutionEngine().check_and_execute_pending_orders())
    status, avg, _ = _row(orderid)
    assert status == "complete" and avg == Decimal("2489.00")


def test_polling_with_a_failed_batch_quote_does_not_fill(feed, rest, monkeypatch):
    from sandbox.execution_engine import ExecutionEngine

    orderid = _resting_sell_stop(rest)
    monkeypatch.setattr(ExecutionEngine, "_fetch_quotes_batch", lambda self, symbols: {})
    run_in_thread(lambda: ExecutionEngine().check_and_execute_pending_orders())
    assert _row(orderid)[0] == "trigger pending"


# -- the helper ------------------------------------------------------------------------------


def test_stop_trigger_tick_returns_price_age_and_reason(feed):
    assert feed_price.stop_trigger_tick("RELIANCE", "NSE", 5.0) == (2500.0, 1.0, "fresh")
    assert feed.safe_calls == 0
