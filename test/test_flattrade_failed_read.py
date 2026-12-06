"""A Flattrade book read that failed must not look like an empty book.

get_api_response used to hand a non-JSON reply (HTML gateway page, 502 body) back as
{"stat": "Not_Ok", ...}. The mapping layer turns every Not_Ok into an empty book, so
the order, position and trade book services answered 200 with an empty list and a
caller (the Signal Engine reconcile) read "no orders / no positions". A failed read now
comes back as {"status": "error", ...}, which the services answer with 500.

A genuine JSON {"stat": "Not_Ok", "emsg": "no data"} is Flattrade's own way of saying
the book is empty and stays an empty success.

Self-contained: the HTTP client is replaced, no broker call is made.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

HTML_502 = "<html><body><h1>502 Bad Gateway</h1></body></html>"
NO_DATA = '{"stat": "Not_Ok", "emsg": "no data"}'


class _Response:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code
        self.status = status_code

    def json(self):
        import json

        return json.loads(self.text)


class _Client:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def request(self, *args, **kwargs):
        self.calls += 1
        return self.response

    def post(self, *args, **kwargs):
        self.calls += 1
        return self.response


@pytest.fixture
def reply(monkeypatch):
    """Make every Flattrade call answer with the body the test chooses."""
    from broker.flattrade.api import order_api

    monkeypatch.setenv("BROKER_API_KEY", "FZ06120:::secret")
    monkeypatch.setattr(order_api.DATA_LIMITER, "acquire", lambda *a, **k: None)
    monkeypatch.setattr(order_api.ORDER_LIMITER, "acquire", lambda *a, **k: None)

    def _set(body, status=200):
        client = _Client(_Response(body, status))
        monkeypatch.setattr(order_api, "get_httpx_client", lambda: client)
        return client

    return _set


def _orderbook():
    from services.orderbook_service import get_orderbook_with_auth

    return get_orderbook_with_auth("tok", "flattrade", {"apikey": "k"})


def _positionbook():
    from services.positionbook_service import get_positionbook_with_auth

    return get_positionbook_with_auth("tok", "flattrade", {"apikey": "k"})


def _tradebook():
    from services.tradebook_service import get_tradebook_with_auth

    return get_tradebook_with_auth("tok", "flattrade", {"apikey": "k"})


# (a) a reply that is not JSON is an unreadable book


@pytest.mark.parametrize("body", [HTML_502, "", "not json"])
def test_orderbook_non_json_reply_is_a_500(reply, body):
    reply(body, 502)
    ok, payload, status = _orderbook()
    assert ok is False
    assert status == 500
    assert payload["status"] == "error"


@pytest.mark.parametrize("body", [HTML_502, "", "not json"])
def test_positionbook_non_json_reply_is_a_500(reply, body):
    reply(body, 502)
    ok, payload, status = _positionbook()
    assert ok is False
    assert status == 500
    assert payload["status"] == "error"


# (c) tradebook, both ways


@pytest.mark.parametrize("body", [HTML_502, "", "not json"])
def test_tradebook_non_json_reply_is_a_500(reply, body):
    reply(body, 502)
    ok, payload, status = _tradebook()
    assert ok is False
    assert status == 500
    assert payload["status"] == "error"


def test_get_api_response_error_shape(reply):
    from broker.flattrade.api import order_api

    reply(HTML_502, 502)
    result = order_api.get_order_book("tok")
    assert result["status"] == "error"
    assert "stat" not in result
    assert "log in to the broker again" in result["message"]


# (b) a valid JSON "no data" is still an empty success


def test_orderbook_json_no_data_is_an_empty_success(reply):
    reply(NO_DATA)
    ok, payload, status = _orderbook()
    assert (ok, status) == (True, 200)
    assert payload["status"] == "success"
    assert payload["data"]["orders"] == []


def test_positionbook_json_no_data_is_an_empty_success(reply):
    reply(NO_DATA)
    ok, payload, status = _positionbook()
    assert (ok, status) == (True, 200)
    assert payload["status"] == "success"
    assert payload["data"] == []


def test_tradebook_json_no_data_is_an_empty_success(reply):
    reply(NO_DATA)
    ok, payload, status = _tradebook()
    assert (ok, status) == (True, 200)
    assert payload["status"] == "success"
    assert payload["data"] == []


# (d) an order whose reply is not JSON is never a success


def test_place_order_html_reply_is_not_a_success(reply):
    from broker.flattrade.api import order_api

    client = reply(HTML_502, 502)
    payload = {
        "symbol": "SBIN",
        "exchange": "NSE",
        "action": "BUY",
        "quantity": "1",
        "pricetype": "MARKET",
        "product": "MIS",
        "price": "0",
        "trigger_price": "0",
    }
    orderid = None
    try:
        _res, response, orderid = order_api.place_order_api(dict(payload), "tok")
    except Exception:
        # Today the body fails to parse and the call raises: the service answers
        # an error, never a placed order.
        pass
    else:
        assert orderid is None
        assert response.get("stat") != "Ok"
    assert orderid is None
    assert client.calls >= 1


def test_smart_order_position_read_refuses_on_html_reply(reply):
    from utils.position_read import PositionReadError
    from broker.flattrade.api import order_api

    reply(HTML_502, 502)
    order_api._invalidate_position_cache("tok")
    with pytest.raises(PositionReadError):
        order_api._get_cached_positions("tok")
