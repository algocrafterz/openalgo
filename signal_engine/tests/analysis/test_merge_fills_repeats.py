"""Two real fills can share every field when the broker row has no trade id.

Flattrade rows (since upstream #2464) carry no trade id: one order filled in two parts in the same
second at the same quantity and price gives two identical rows. `_merge_fills` must keep both on
the first run and not duplicate them on a re-run; a trade id is still deduped to one.
"""

from signal_engine.analysis import __main__ as analysis


def _row(qty=10, price=800.0, tradeid=""):
    row = {
        "action": "BUY", "average_price": price, "orderid": "O1", "quantity": qty,
        "symbol": "SBIN", "timestamp": "2026-10-22 10:05:01",
    }
    if tradeid:
        row["tradeid"] = tradeid
    return row


def test_identical_fills_without_trade_id_are_both_kept():
    merged = analysis._merge_fills([], [_row(), _row()])
    assert len(merged) == 2


def test_rerun_does_not_duplicate_them():
    first = analysis._merge_fills([], [_row(), _row()])
    again = analysis._merge_fills(first, [_row(), _row()])
    assert len(again) == 2


def test_later_fetch_adds_only_the_extra_copy():
    first = analysis._merge_fills([], [_row()])
    again = analysis._merge_fills(first, [_row(), _row()])
    assert len(again) == 2


def test_trade_id_still_dedupes():
    merged = analysis._merge_fills([_row(tradeid="T1")], [_row(tradeid="T1"), _row(tradeid="T1")])
    assert len(merged) == 1
    merged = analysis._merge_fills([], [_row(tradeid="T1"), _row(tradeid="T1")])
    assert len(merged) == 1
