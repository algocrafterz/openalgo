"""/orderstatus average_price is the quantity-weighted average over every fill of the order.

Since upstream #2464 the Flattrade tradebook lists one row per fill at that fill's own price, so
taking only the first matching row gave a single fill's price for a multi-fill order.
"""

import pytest

from services import orderstatus_service as svc

ORDER_ID = "261117000004"


def _trade(orderid, qty, price):
    return {"orderid": orderid, "symbol": "SBIN", "quantity": qty, "average_price": price}


def _run(monkeypatch, trades, order_status="complete"):
    monkeypatch.setattr(svc, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(svc.log_executor, "submit", lambda *a, **k: None)

    book = {
        "status": "success",
        "data": {"orders": [{"orderid": ORDER_ID, "symbol": "SBIN", "order_status": order_status}]},
    }
    import services.orderbook_service as orderbook_service

    monkeypatch.setattr(orderbook_service, "get_orderbook", lambda **k: (True, book, 200))
    monkeypatch.setattr(
        svc, "get_tradebook", lambda **k: (True, {"status": "success", "data": trades}, 200)
    )
    ok, resp, code = svc.get_order_status_with_auth(
        {"orderid": ORDER_ID}, "tok", "flattrade", {"apikey": "k", "orderid": ORDER_ID}
    )
    assert ok and code == 200
    return resp["data"]["average_price"]


def test_two_fills_give_quantity_weighted_average(monkeypatch):
    trades = [_trade(ORDER_ID, 5, 105.0), _trade(ORDER_ID, 20, 100.0)]
    assert _run(monkeypatch, trades) == pytest.approx(101.0)


def test_single_fill_is_unchanged(monkeypatch):
    assert _run(monkeypatch, [_trade(ORDER_ID, 25, 2433.5)]) == 2433.5


def test_no_matching_rows_gives_zero(monkeypatch):
    assert _run(monkeypatch, [_trade("999", 10, 50.0)]) == 0.0


def test_rows_of_other_orders_are_ignored(monkeypatch):
    trades = [
        _trade("999", 100, 500.0),
        _trade(ORDER_ID, 5, 105.0),
        _trade("888", 7, 1.0),
        _trade(ORDER_ID, 20, 100.0),
    ]
    assert _run(monkeypatch, trades) == pytest.approx(101.0)


def test_zero_quantity_rows_fall_back_to_first_row_price(monkeypatch):
    assert _run(monkeypatch, [_trade(ORDER_ID, 0, 77.5)]) == 77.5
