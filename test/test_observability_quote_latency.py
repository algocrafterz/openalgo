"""Logging-only: SL/SL-M/LIMIT quote latency and slow Flattrade calls are logged; behaviour is not."""

from __future__ import annotations

import logging

import pytest
from test_gthread_sandbox_support import (
    prepare_databases,
    quote,
    release_sessions,
    reset_user,
    run_in_thread,
)

from broker.flattrade.api import data

USER = "obs_quote_latency"


@pytest.fixture
def fresh_account(monkeypatch):
    prepare_databases()
    reset_user(USER)
    release_sessions()
    from sandbox import order_manager as om

    getattr(om, "_inflight", {}).clear()
    monkeypatch.setattr(om, "_STAGE_LOG_THRESHOLD_MS", 0.0)
    yield
    getattr(om, "_inflight", {}).clear()
    release_sessions()


def _order(price_type, **extra):
    return {
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "action": "BUY",
        "quantity": 10,
        "price_type": price_type,
        "product": "CNC",
        "strategy": "",
        **extra,
    }


def _place_and_capture(monkeypatch, caplog, order):
    from sandbox.execution_engine import ExecutionEngine
    from sandbox.order_manager import OrderManager

    calls = []
    monkeypatch.setattr(
        ExecutionEngine, "_fetch_quote", lambda self, s, e: calls.append(s) or quote(2500)
    )
    with caplog.at_level(logging.WARNING, logger="sandbox.order_manager"):
        ok, response, code = run_in_thread(lambda: OrderManager(USER).place_order(order))
    line = next(
        r.getMessage() for r in caplog.records if "Slow sandbox place_order" in r.getMessage()
    )
    return (ok, response.get("status"), code), calls, line


@pytest.mark.parametrize(
    "order",
    [
        _order("SL-M", trigger_price=2400, price=0),
        _order("SL", trigger_price=2400, price=2410),
        _order("LIMIT", price=2600),
    ],
    ids=["SL-M", "SL", "LIMIT"],
)
def test_resting_order_quote_call_is_timed_and_behaviour_is_one_fetch(
    fresh_account, monkeypatch, caplog, order
):
    result, calls, line = _place_and_capture(monkeypatch, caplog, order)
    assert "quote_calls_ms=[none]" not in line
    assert len(calls) == 1  # one REST quote, same as before the instrumentation
    assert result[0] is True


def test_market_quote_timing_unchanged(fresh_account, monkeypatch, caplog):
    result, calls, line = _place_and_capture(monkeypatch, caplog, _order("MARKET"))
    assert "quote_calls_ms=[none]" not in line
    assert len(calls) == 1 and result[0] is True


class _Reply:
    text = '{"stat": "Ok"}'

    def json(self):
        return {"stat": "Ok", "lp": "1"}


class _Client:
    def request(self, *a, **k):
        return _Reply()

    post = request


def _clock(monkeypatch, elapsed):
    ticks = iter([100.0, 100.0 + elapsed] + [200.0] * 10)
    monkeypatch.setattr(data.time, "perf_counter", lambda: next(ticks))


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(data, "_apply_rate_limit", lambda: None)
    monkeypatch.setenv("BROKER_API_KEY", "uid123:::secretkey")
    monkeypatch.setattr(data, "get_httpx_client", lambda: _Client())
    monkeypatch.setattr(data.DATA_LIMITER, "record_latency", lambda s: None)


def _call_api():
    return data.get_api_response("/PiConnectAPI/GetQuotes", "tokenXYZ")


def _call_single():
    return data.BrokerData("tokenXYZ")._fetch_single_quote_sync(
        "RELIANCE", "NSE", "NSE", "2885", "uid123"
    )


@pytest.mark.parametrize("call", [_call_api, _call_single], ids=["get_api_response", "single"])
def test_call_over_five_seconds_warns_with_endpoint_and_seconds_only(
    broker, monkeypatch, caplog, call
):
    _clock(monkeypatch, 5.01)
    with caplog.at_level(logging.WARNING, logger=data.logger.name):
        call()
    msgs = [r.getMessage() for r in caplog.records if "Slow Flattrade call" in r.getMessage()]
    assert len(msgs) == 1
    assert "GetQuotes" in msgs[0] and "5.01s" in msgs[0]
    for secret in ("tokenXYZ", "secretkey", "uid123"):
        assert secret not in msgs[0]


@pytest.mark.parametrize("call", [_call_api, _call_single], ids=["get_api_response", "single"])
def test_call_under_five_seconds_logs_nothing(broker, monkeypatch, caplog, call):
    _clock(monkeypatch, 4.99)
    with caplog.at_level(logging.WARNING, logger=data.logger.name):
        call()
    assert not [r for r in caplog.records if "Slow Flattrade call" in r.getMessage()]


@pytest.mark.parametrize("call", [_call_api, _call_single], ids=["get_api_response", "single"])
def test_call_of_exactly_five_seconds_logs_nothing(broker, monkeypatch, caplog, call):
    # The threshold is "over five seconds" (code uses >): exactly 5.00 s is not slow.
    _clock(monkeypatch, 5.00)
    with caplog.at_level(logging.WARNING, logger=data.logger.name):
        call()
    assert not [r for r in caplog.records if "Slow Flattrade call" in r.getMessage()]


def test_return_value_unchanged_when_slow(broker, monkeypatch):
    _clock(monkeypatch, 9.0)
    assert _call_api() == {"stat": "Ok"}
