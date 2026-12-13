"""Flattrade order book: a missing or malformed filled quantity is UNKNOWN, never zero (BUG-084).

The mapped row carries filled_quantity = None (key present) when "fillshares" is absent, empty,
None or malformed; an explicit "0" stays 0. pending_quantity is None in the unknown case.
Self-contained: the symbol lookups are replaced, no database or broker call.
"""

from __future__ import annotations

import sys

import pytest

# No sys.path edit: the caller's PYTHONPATH decides which order_data.py is imported.
from broker.flattrade.mapping import order_data as od  # noqa: E402

print("order_data under test:", od.__file__, file=sys.stderr)


def _raw(**extra):
    row = {
        "token": "1", "exch": "NSE", "tsym": "RAW-SYM", "prd": "I", "trantype": "B",
        "norenordno": "42", "qty": "100", "prc": "10.0", "prctyp": "MKT", "status": "CANCELED",
        "norentm": "10:00:00 01-12-2026", "avgprc": "0",
    }
    row.update(extra)
    return row


@pytest.fixture(autouse=True)
def _lookups(monkeypatch):
    monkeypatch.setattr(od, "get_symbol", lambda token, exchange: "OA-SYM")
    monkeypatch.setattr(od, "get_oa_symbol", lambda symbol, exchange: "OA-SYM")


def _mapped(row):
    return od.transform_order_data([row])[0]


def test_present_positive_is_that_number():
    out = _mapped(_raw(fillshares="40"))
    assert out["filled_quantity"] == 40 and out["pending_quantity"] == 60


def test_present_zero_string_is_a_readable_zero():
    out = _mapped(_raw(fillshares="0"))
    assert out["filled_quantity"] == 0 and out["pending_quantity"] == 100


def test_missing_key_is_unknown_not_zero():
    row = _raw()
    assert "fillshares" not in row
    out = _mapped(row)
    assert "filled_quantity" in out and out["filled_quantity"] is None
    assert out["pending_quantity"] is None


@pytest.mark.parametrize("value", ["", "   ", None, "abc", "1x", "-5", "nan", "inf", "4.5", True])
def test_empty_none_or_malformed_is_unknown(value):
    out = _mapped(_raw(fillshares=value))
    assert out["filled_quantity"] is None, value
    assert out["pending_quantity"] is None, value


def test_integral_float_text_is_accepted():
    assert _mapped(_raw(fillshares="40.0"))["filled_quantity"] == 40
    assert _mapped(_raw(fillshares=40))["filled_quantity"] == 40


def test_unknown_fill_does_not_break_other_fields():
    out = _mapped(_raw())
    assert out["quantity"] == "100" and out["orderid"] == "42" and out["order_status"] == "cancelled"


def test_the_polled_snapshot_diff_tolerates_none():
    """order_adapter.PollingOrderUpdateAdapter diffs (status, int(filled_quantity or 0))."""
    out = _mapped(_raw())
    assert int(out["filled_quantity"] or 0) == 0
    assert int(out["pending_quantity"] or 0) == 0
