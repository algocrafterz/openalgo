"""Invariants of services/fill_accounting: overfill, MIS session boundary, CNC carry,
quantity and P&L reconciliation, and read-only database access.

    uv run pytest test/test_fill_accounting_invariants.py -q
"""

import sqlite3

import pytest
from fill_accounting_fixtures import at, attr_by_order, derive_paper, paper_db

from services import fill_accounting as fa


def test_overfill_is_excluded_and_flagged(tmp_path):
    # order o1 is for 215, filled twice (the 2026-09-17 SBIN shape)
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 215, 100, at(0), "MIS", 0, 215),
            ("o1", "A", "SBIN", "BUY", 215, 100, at(0.001), "MIS", 0, 215),
            ("o2", "A", "SBIN", "SELL", 215, 101, at(5)),
        ],
    )
    reasons = sorted(d["attributions"][e["exec_id"]]["reason"] for e in execs)
    assert reasons == ["strategy_tag", "strategy_tag", "unresolved:overfill"]
    assert [t["realized_pnl"] for t in d["strategy"]["trades"]] == [215.0]
    assert fa.check_invariants(execs, d) == []


def test_mis_open_at_session_end_is_residual_not_carried(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),  # never closed on day 0
            ("o2", "A", "SBIN", "SELL", 10, 90, at(0, day=1)),  # day 1: opens a short
            ("o3", "A", "SBIN", "BUY", 10, 95, at(5, day=1)),
        ],
    )
    res = d["strategy"]["residuals"]
    assert [(p["partition"], p["open_qty"]) for p in res] == [("2026-12-01", 10.0)]
    legs = d["strategy"]["trades"]
    assert [(t["trade_date"], t["realized_pnl"]) for t in legs] == [("2026-12-02", -50.0)]
    rel = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    assert rel[("A", "2026-12-01")]["executions_complete"] is False
    assert rel[("A", "2026-12-02")]["executions_complete"] is True
    assert fa.check_invariants(execs, d) == []


def test_cnc_carries_across_sessions(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "WIPRO", "BUY", 94, 200, at(0), "CNC"),
            ("o2", "A", "WIPRO", "SELL", 94, 210, at(0, day=3), "CNC"),
        ],
    )
    (leg,) = d["strategy"]["trades"]
    assert leg["overnight"] is True and leg["realized_pnl"] == 940.0
    assert d["strategy"]["residuals"] == []
    assert fa.check_invariants(execs, d) == []


def test_strategies_sum_to_account_on_a_clean_session(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
            ("o2", "B", "SBIN", "BUY", 5, 102, at(1)),
            ("o3", "A", "SBIN", "SELL", 10, 104, at(2)),
            ("sq", "", "SBIN", "SELL", 5, 101, at(3)),
        ],
    )
    strat = sum(t["realized_pnl"] for t in d["strategy"]["trades"])
    acct = sum(t["realized_pnl"] for t in d["account"]["trades"])
    assert strat == pytest.approx(35.0) and acct == pytest.approx(strat)
    assert attr_by_order(execs, d)["sq"]["ownership"] == "strategy:B"
    assert fa.check_invariants(execs, d) == []


def test_link_quantities_reconcile_and_violation_is_reported(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [("o1", "A", "SBIN", "BUY", 10, 100, at(0)), ("o2", "A", "SBIN", "SELL", 4, 101, at(1))],
    )
    assert fa.check_invariants(execs, d) == []
    d["strategy"]["links"][0]["qty_used"] += 1  # corrupt one link
    assert any(v.startswith("I3") for v in fa.check_invariants(execs, d))


def test_connections_are_read_only(tmp_path):
    path = paper_db(tmp_path / "sandbox.db", [("o1", "A", "SBIN", "BUY", 1, 1, at(0))])
    con = fa.connect_ro(path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        con.execute("DELETE FROM sandbox_trades")
    con.close()


def test_missing_database_is_an_error_not_an_empty_result(tmp_path):
    with pytest.raises(FileNotFoundError):
        fa.load_paper(str(tmp_path / "absent.db"))


# ---------------------------------------------------------------- integrity exceptions


def _kinds(d, strategy="A"):
    return [x for x in d["integrity"] if x["strategy"] == strategy]


def test_duplicate_suspect_is_counted_with_an_alternative_view(tmp_path):
    # exit resent after a timeout: two identical SELL 10 orders 20 s apart, the copy opens a short
    # that the untagged square-off closes
    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
            ("o2", "A", "SBIN", "SELL", 10, 110, at(10)),
            ("o3", "A", "SBIN", "SELL", 10, 110, at(10.34)),
            ("sq", "", "SBIN", "BUY", 10, 120, at(300)),
        ],
    )
    (dup,) = [x for x in _kinds(d) if x["kind"] == "duplicate_suspect"]
    assert dup["order_ids"] == ["o2", "o3"] and dup["headline"] == "counted"
    assert (dup["pnl_headline"], dup["pnl_alternative"]) == (0.0, 100.0)
    row = d["reliability"][0]
    assert row["fills_pnl"] == 0.0  # the genuine copy is not dropped from the headline
    assert row["integrity_status"] == "exceptions"
    assert row["integrity_exceptions"]["duplicate_suspect"] == 1
    assert any("duplicate_suspect" in t["integrity"] for t in d["strategy"]["trades"])
    assert fa.check_invariants(execs, d) == []


def test_identical_orders_far_apart_are_not_duplicate_suspects(tmp_path):
    fills = [
        ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
        ("o2", "A", "SBIN", "SELL", 10, 101, at(1)),
        ("o3", "A", "SBIN", "BUY", 10, 100, at(60)),
        ("o4", "A", "SBIN", "SELL", 10, 101, at(61)),
    ]
    _, d = derive_paper(tmp_path, fills)
    assert not [x for x in d["integrity"] if x["kind"] == "duplicate_suspect"]
    assert d["reliability"][0]["integrity_status"] == "clean"


def test_overfill_exposes_the_included_view(tmp_path):
    _, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 215, 100, at(0), "MIS", 0, 215),
            ("o1", "A", "SBIN", "BUY", 215, 100, at(0.001), "MIS", 0, 215),
            ("o2", "A", "SBIN", "SELL", 215, 101, at(5)),
        ],
    )
    (x,) = [x for x in _kinds(d) if x["kind"] == "overfill"]
    assert x["headline"] == "excluded" and len(x["exec_ids"]) == 2
    assert x["pnl_headline"] == x["pnl_alternative"] == 215.0  # included: 215 left open instead
    assert not d["reliability"][0]["executions_complete"]


def test_zero_price_fill_is_flagged_never_dropped_silently(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [("o1", "A", "SBIN", "BUY", 10, 0, at(0)), ("o2", "A", "SBIN", "SELL", 10, 101, at(1))],
    )
    assert attr_by_order(execs, d)["o1"]["reason"] == "unresolved:no_price_or_qty"
    assert [x["kind"] for x in _kinds(d) if x["kind"] == "no_price_or_qty"] == ["no_price_or_qty"]
    assert fa.check_invariants(execs, d) == []


def test_integrity_flags_do_not_change_accounting_labels(tmp_path):
    fills = [
        ("o1", "A", "SBIN", "BUY", 10, 100, at(0)),
        ("o2", "A", "SBIN", "SELL", 10, 110, at(10)),
        ("o3", "A", "SBIN", "SELL", 10, 110, at(10.34)),
    ]
    execs = fa.load_paper(paper_db(tmp_path / "s.db", fills))
    keep = ("fills_pnl", "legs", "executions_complete", "attribution_basis", "open_at_session_end")
    with_ = [{k: r[k] for k in keep} for r in fa.derive(execs)["reliability"]]
    without = [{k: r[k] for k in keep} for r in fa.derive(execs, integrity=False)["reliability"]]
    assert with_ == without
    kinds = {x["kind"] for x in fa.derive(execs)["integrity"]}
    assert {"duplicate_suspect", "missing_execution", "unknown_charges"} <= kinds


# ---------------------------------------------------------------- late-exec/1 and quarantine


def _f(oid, strat, side, qty, price, fill_min, order_min, ptype="MARKET", sym="SBIN"):
    return (
        oid,
        strat,
        sym,
        side,
        qty,
        price,
        at(fill_min),
        "MIS",
        0,
        qty,
        "NSE",
        ptype,
        at(order_min),
    )


def _late(d):
    return [x for x in d["integrity"] if x["kind"] == "late_or_unintended_execution"]


def test_late_stop_that_opens_a_position_after_flat_is_flagged_kept_and_traceable(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            _f("e1", "A", "BUY", 10, 100, 0, 0),
            _f("st", "A", "SELL", 10, 95, 30, 0.1, "SL-M"),  # stop placed while long 10
            _f("x1", "A", "SELL", 10, 105, 20, 20),  # market exit flattens first
            _f("c1", "A", "BUY", 10, 96, 40, 40),  # closes the short the stop opened
        ],
    )
    (x,) = _late(d)
    st = next(e for e in execs if e["order_id"] == "st")
    assert x["exec_ids"] == [st["exec_id"]] and x["order_ids"] == ["st"]
    assert x["fill_id"] == st["fill_id"] and x["order_type"] == "SL-M"
    assert x["order_ts"] == at(0.1).replace(" ", "T") and x["fill_ts"] == at(30).replace(" ", "T")
    assert x["unintended_qty"] == 10 and x["category"] == "late_or_unintended_execution"
    # headline counts the real fill (+50 long, -10 short); alternative cuts it out (+50)
    assert x["headline"] == "counted"
    assert (x["pnl_headline"], x["pnl_alternative"]) == (40.0, 50.0)
    assert d["reliability"][0]["fills_pnl"] == 40.0
    assert st["exec_id"] in {f["parent"] for f in d["inputs"]["strategy"]}  # never dropped
    assert any("late_or_unintended_execution" in t["integrity"] for t in d["strategy"]["trades"])
    row = d["reliability"][0]
    assert row["integrity_status"] == "exceptions" and row["executions_complete"]
    assert not x["also_duplicate_suspect"]
    assert fa.check_invariants(execs, d) == []


def test_order_superseded_by_a_later_order_is_flagged(tmp_path):
    _, d = derive_paper(
        tmp_path,
        [
            _f("e1", "A", "BUY", 10, 100, 0, 0),
            _f("x6", "A", "SELL", 6, 104, 12, 10),  # placed while long, filled after flat
            _f("x10", "A", "SELL", 10, 103, 11, 11),  # placed later, filled first: closes all
            _f("c6", "A", "BUY", 6, 101, 50, 50),
        ],
    )
    (x,) = _late(d)
    assert x["order_ids"] == ["x6"] and "reducing order" in x["detail"]
    assert not [k for k in d["integrity"] if k["kind"] == "duplicate_suspect"]


def test_ordinary_stop_out_and_partial_exit_are_not_flagged(tmp_path):
    _, d = derive_paper(
        tmp_path,
        [
            _f("e1", "A", "BUY", 10, 100, 0, 0),
            _f("p1", "A", "SELL", 4, 103, 10, 10),  # partial exit
            _f("st", "A", "SELL", 6, 98, 30, 0.1, "SL-M"),  # stop for the rest fires normally
            _f("e2", "B", "SELL", 5, 100, 0, 0, sym="INFY"),  # SL entry-side order not involved
            _f("s2", "B", "BUY", 5, 101, 20, 1, "SL-M", sym="INFY"),
        ],
    )
    assert _late(d) == []
    assert all(r["integrity_status"] == "clean" for r in d["reliability"])


def test_execution_matching_both_kinds_exposes_both_and_counts_rupees_once(tmp_path):
    execs, d = derive_paper(
        tmp_path,
        [
            _f("e1", "A", "BUY", 10, 100, 0, 0),
            _f("x1", "A", "SELL", 10, 110, 10.01, 10),  # exit sent twice (resend)
            _f("x2", "A", "SELL", 10, 110, 10.02, 10),
            _f("c1", "A", "BUY", 10, 120, 300, 300),  # closes the short the copy opened
        ],
    )
    (late,) = _late(d)
    (dup,) = [x for x in d["integrity"] if x["kind"] == "duplicate_suspect"]
    copy = next(e["exec_id"] for e in execs if e["order_id"] == "x2")
    assert late["exec_ids"] == [copy] and late["also_duplicate_suspect"]
    assert dup["also_late"] == [copy] and dup["category"] == "duplicate_order_or_execution"
    # headline 100 - 100 = 0; each alternative removes the copy once: +100, never +200
    assert late["pnl_headline"] == dup["pnl_headline"] == 0.0
    assert late["pnl_alternative_combined"] == dup["pnl_alternative_combined"] == 100.0
    ex = d["reliability"][0]["integrity_exceptions"]
    assert ex["duplicate_suspect"] == ex["late_or_unintended_execution"] == 1


def test_overfill_and_duplicate_share_one_category(tmp_path):
    _, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0), "MIS", 0, 10),
            ("o1", "A", "SBIN", "BUY", 10, 100, at(0.01), "MIS", 0, 10),
            ("o2", "A", "SBIN", "SELL", 10, 101, at(5)),
        ],
    )
    (ov,) = [x for x in d["integrity"] if x["kind"] == "overfill"]
    assert ov["category"] == "duplicate_order_or_execution" and ov["headline"] == "excluded"


def test_quarantined_session_is_marked_but_labels_unchanged(tmp_path):
    fills = [
        ("o1", "A", "TCS", "BUY", 10, 100, "2026-09-24 10:00:00"),
        ("o2", "A", "TCS", "SELL", 10, 101, "2026-09-24 11:00:00"),
        ("o3", "A", "TCS", "BUY", 10, 100, "2026-09-25 10:00:00"),
        ("o4", "A", "TCS", "SELL", 10, 101, "2026-09-25 11:00:00"),
    ]
    path = paper_db(tmp_path / "sandbox.db", fills)
    d = fa.derive(fa.load_paper(path))
    rows = {r["session"]: r for r in d["reliability"]}
    assert rows["2026-09-24"]["quarantine"] == "quarantined: cause of duplicate burst unknown"
    assert rows["2026-09-24"]["executions_complete"] is True  # label untouched
    assert rows["2026-09-24"]["attribution_basis"] == "tag-verified"
    assert rows["2026-09-25"]["quarantine"] is None
    (q,) = [x for x in d["integrity"] if x["kind"] == "quarantined"]
    assert q["session"] == "2026-09-24" and q["detail"].startswith("quarantined:")
    fa._page_cache.clear()
    dq = fa.data_quality("2026-09-24", "2026-09-25", path=path)
    sess = {r["session"]: r for r in dq["strategies"][0]["sessions"]}
    assert sess["2026-09-24"]["reliability"] == "incomplete-or-integrity"
    assert sess["2026-09-24"]["reasons"] == ["quarantined"]
    assert sess["2026-09-24"]["quarantine"].startswith("quarantined:")
    assert sess["2026-09-25"]["reliability"] == "tag-verified"
    fa._page_cache.clear()
