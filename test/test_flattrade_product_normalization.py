"""Flattrade product-code normalisation in the order, trade and position book mappers.

The product code (I / C / M) is converted independently of the symbol lookup.
Symbol and trantype conversion stay inside the lookup branch.
Self-contained: both symbol lookups are replaced, no database or broker call.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

# No sys.path edit: the caller's PYTHONPATH decides which order_data.py is imported
# (the overlay copy or the repo one); the path is printed below (see pytest -s).
from broker.flattrade.mapping import order_data as od  # noqa: E402

print("order_data under test:", od.__file__, file=sys.stderr)


def _row(exch, prd, trantype="B"):
    return {
        "token": "1",
        "exch": exch,
        "tsym": "RAW-SYM",
        "prd": prd,
        "trantype": trantype,
        "norenordno": "1",
    }


@pytest.fixture
def lookup(monkeypatch):
    """Return a setter: lookup(True) -> symbols found, lookup(False) -> None."""

    def set_found(found):
        value = "OA-SYM" if found else None
        monkeypatch.setattr(od, "get_symbol", lambda token, exchange: value)
        monkeypatch.setattr(od, "get_oa_symbol", lambda symbol, exchange: value)

    return set_found


def _order(row):
    return od.map_order_data([row])[0]


def _trade(row):
    return od.map_trade_data([row])[0]


def _position(row):
    return od.map_position_data([row])[0]


MAPPERS = {"trade": _trade, "position": _position}
CASES = [("NSE", "I", "MIS"), ("NSE", "C", "CNC"), ("NFO", "M", "NRML")]


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("name", sorted(MAPPERS))
@pytest.mark.parametrize("exch,code,expected", CASES)
def test_known_codes_normalised_regardless_of_lookup(lookup, found, name, exch, code, expected):
    lookup(found)
    out = MAPPERS[name](_row(exch, code))
    assert out["prd"] == expected


@pytest.mark.parametrize("found", [True, False])
def test_trade_symbol_and_trantype_follow_lookup(lookup, found):
    lookup(found)
    out = _trade(_row("NSE", "I", "S"))
    if found:
        assert out["tsym"] == "OA-SYM"
        assert out["trantype"] == "SELL"
    else:
        assert out["tsym"] == "RAW-SYM"
        assert out["trantype"] == "S"
    out = _trade(_row("NSE", "I", "B"))
    assert out["trantype"] == ("BUY" if found else "B")


@pytest.mark.parametrize("found", [True, False])
def test_position_symbol_follows_lookup(lookup, found):
    lookup(found)
    out = _position(_row("NSE", "I", "B"))
    assert out["tsym"] == ("OA-SYM" if found else "RAW-SYM")
    # the position mapper never touched trantype
    assert out["trantype"] == "B"


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("name", sorted(MAPPERS))
@pytest.mark.parametrize("exch", ["NSE", "NFO"])
@pytest.mark.parametrize("code", ["B", "X", ""])
def test_unknown_and_empty_codes_preserved(lookup, found, name, exch, code):
    lookup(found)
    out = MAPPERS[name](_row(exch, code))
    assert out["prd"] == code


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("name", sorted(MAPPERS))
def test_m_on_cash_exchange_follows_orderbook_rule(lookup, found, name):
    """Existing orderbook rule: M becomes NRML only on NFO/MCX/BFO/CDS; NSE/BSE stay M."""
    lookup(found)
    assert MAPPERS[name](_row("NSE", "M"))["prd"] == "M"
    assert MAPPERS[name](_row("BSE", "M"))["prd"] == "M"


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("name", sorted(MAPPERS))
def test_c_on_derivative_exchange_unchanged(lookup, found, name):
    lookup(found)
    assert MAPPERS[name](_row("NFO", "C"))["prd"] == "C"


EXCHANGES = ["NSE", "BSE", "NFO", "BFO", "MCX", "CDS", "NCDEX", "", "XYZ"]
CODES = ["I", "C", "M", "B", "X", "", "i", "CNC", "MIS", "NRML"]

# Orderbook product output captured from the pristine mapper (rule at order_data.py:107-114).
def _expected_orderbook(exch, code):
    if exch in ("NSE", "BSE") and code == "C":
        return "CNC"
    if code == "I":
        return "MIS"
    if exch in ("NFO", "MCX", "BFO", "CDS") and code == "M":
        return "NRML"
    return code


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("exch", EXCHANGES)
@pytest.mark.parametrize("code", CODES)
def test_orderbook_regression_and_three_book_consistency(lookup, found, exch, code):
    lookup(found)
    row = _row(exch, code)
    expected = _expected_orderbook(exch, code)
    assert _order(copy.deepcopy(row))["prd"] == expected
    assert _trade(copy.deepcopy(row))["prd"] == expected
    assert _position(copy.deepcopy(row))["prd"] == expected
