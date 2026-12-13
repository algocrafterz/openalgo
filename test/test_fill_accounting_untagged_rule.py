"""Untagged-close rule (untagged-close/1) of services/fill_accounting.resolve_ownership.

uv run pytest test/test_fill_accounting_untagged_rule.py -q
"""

from fill_accounting_fixtures import at, attr_by_order, derive_paper

from services import fill_accounting as fa


def test_single_holder_exact_close_is_single_holder_close(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [("o1", "A", "SBIN", "BUY", 10, 100, at(0)), ("sq", "", "SBIN", "SELL", 10, 103, at(5))],
    )
    a = attr_by_order(execs, d)["sq"]
    assert (a["ownership"], a["reason"], a["rule_version"]) == (
        "strategy:A",
        "single_holder_close",
        "untagged-close/1",
    )
    assert a["origin"] == "unknown"  # an untagged '' order: origin is not guessed
    assert a["candidates"] == [{"strategy": "A", "qty": 10.0}]
    leg = d["strategy"]["trades"][0]
    assert leg["strategy"] == "A" and leg["realized_pnl"] == 30.0
    assert leg["exit_reason"] == "single_holder_close"


def test_auto_square_off_origin_is_system(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "SELL", 5, 100, at(0)),
            ("sq", "AUTO_SQUARE_OFF", "SBIN", "BUY", 5, 99, at(1)),
        ],
    )
    a = attr_by_order(execs, d)["sq"]
    assert a["origin"] == "system" and a["reason"] == "single_holder_close"


def test_multi_holder_same_side_exact_sum_is_policy_allocation_full_positions(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "INFY", "BUY", 10, 100, at(0)),
            ("o2", "B", "INFY", "BUY", 30, 101, at(1)),
            ("sq", "", "INFY", "SELL", 40, 102, at(5)),
        ],
    )
    a = attr_by_order(execs, d)["sq"]
    assert a["reason"] == "policy_allocation"
    assert a["allocations"] == [("A", 10.0), ("B", 30.0)]  # full positions, never partial
    pnl = {t["strategy"]: t["realized_pnl"] for t in d["strategy"]["trades"]}
    assert pnl == {"A": 20.0, "B": 30.0}
    assert {t["exit_reason"] for t in d["strategy"]["trades"]} == {"policy_allocation"}


def _unresolved(tmp_path, fills, order="sq"):
    execs, d = derive_paper(tmp_path, fills)
    a = attr_by_order(execs, d)[order]
    assert a["ownership"] == "unresolved"
    assert not any("#" in t["closing_fill"] for t in d["strategy"]["trades"])  # nothing split
    return a, d


def test_no_holder_is_unresolved(tmp_path):
    a, _ = _unresolved(tmp_path, [("sq", "", "SBIN", "SELL", 10, 100, at(0))])
    assert a["reason"] == "unresolved:no_holder" and a["candidates"] == []


def test_quantity_mismatch_is_unresolved_never_partial(tmp_path):
    a, d = _unresolved(
        tmp_path,
        [("o1", "A", "SBIN", "BUY", 10, 100, at(0)), ("sq", "", "SBIN", "SELL", 6, 101, at(1))],
    )
    assert a["reason"] == "unresolved:qty_mismatch"
    assert d["strategy"]["residuals"][0]["open_qty"] == 10.0  # holder untouched


def test_opposing_holders_are_unresolved(tmp_path):
    a, _ = _unresolved(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
            ("o2", "B", "SBIN", "SELL", 10, 100, at(1)),
            ("sq", "", "SBIN", "SELL", 10, 101, at(2)),
        ],
    )
    assert a["reason"] == "unresolved:opposing_holders"
    assert {c["strategy"] for c in a["candidates"]} == {"A", "B"}


def test_same_side_holder_is_unresolved(tmp_path):
    a, _ = _unresolved(
        tmp_path,
        [("o1", "A", "SBIN", "BUY", 10, 100, at(0)), ("sq", "", "SBIN", "BUY", 10, 101, at(1))],
    )
    assert a["reason"] == "unresolved:same_side_holders"


def test_prior_unresolved_on_key_blocks_later_exact_match(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
            ("x1", "", "SBIN", "SELL", 4, 100, at(1)),  # mismatch -> unresolved
            ("x2", "", "SBIN", "SELL", 10, 100, at(2)),  # would match A, but key is dirty
        ],
    )
    assert attr_by_order(execs, d)["x2"]["reason"] == "unresolved:prior_unresolved"


def test_different_product_is_a_different_key(tmp_path):
    a, _ = _unresolved(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0), "CNC"),
            ("sq", "", "SBIN", "SELL", 10, 101, at(1), "MIS"),
        ],
    )
    assert a["reason"] == "unresolved:no_holder"


def test_unknown_rule_version_is_refused():
    import pytest

    with pytest.raises(ValueError):
        fa.resolve_ownership([], rule_version="untagged-close/2")


def test_non_equity_exchange_is_unresolved_multiplier_unverified(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [("o1", "A", "CRUDEOIL", "BUY", 1, 5000, at(0), "NRML", 0, 1, "MCX")],
    )
    assert attr_by_order(execs, d)["o1"]["reason"] == "unresolved:multiplier_unverified"
    assert d["strategy"]["trades"] == [] and d["inputs"]["strategy"] == []
