"""Phase 1 read-only comparison helpers of services/fill_accounting: compare_old keeps the OLD
strategy book and the NEW fill accounting in separate columns; allow_policy=False is a
sensitivity view that leaves multi-holder exact closes unresolved.

    uv run pytest test/test_fill_accounting_compare_old.py -q
"""

import sqlite3
from contextlib import closing

import pytest
from fill_accounting_fixtures import at, attr_by_order, derive_paper

from services import fill_accounting as fa

# A and B both long SBIN; one untagged sell closes both (policy); A trades INFY tagged.
FILLS = [
    ("a1", "A", "SBIN", "BUY", 10, 100, at(0)),
    ("b1", "B", "SBIN", "BUY", 5, 100, at(1)),
    ("a2", "A", "INFY", "BUY", 2, 50, at(2)),
    ("a3", "A", "INFY", "SELL", 2, 60, at(3)),
    ("sq", "", "SBIN", "SELL", 15, 102, at(300)),
]


def _old_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE strategy_closed_trades (id INTEGER PRIMARY KEY, strategy TEXT, symbol TEXT, "
        "exchange TEXT, product TEXT, mode TEXT, direction TEXT, closed_quantity REAL, "
        "entry_price REAL, exit_price REAL, realized_pnl REAL, trade_date TEXT, closed_at TEXT, "
        "opened_at TEXT)"
    )
    for i, (strategy, symbol, mode, pnl, day) in enumerate(rows, 1):
        con.execute(
            "INSERT INTO strategy_closed_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                i,
                strategy,
                symbol,
                "NSE",
                "MIS",
                mode,
                "LONG",
                1,
                1,
                1,
                pnl,
                day,
                f"{day} 10:00:00",
                f"{day} 09:30:00",
            ),
        )
    con.commit()
    con.close()
    return str(path)


def test_compare_old_keeps_old_and_new_separate(tmp_path):
    _, d = derive_paper(tmp_path, FILLS)
    old = fa.load_old_closed_trades(
        _old_db(
            tmp_path / "openalgo.db",
            [
                ("A", "INFY", "analyze", 20.0, "2026-12-01"),  # old booked only the tagged leg
                ("C", "TCS", "analyze", 7.0, "2026-12-01"),  # ledger row with no fills
                ("A", "INFY", "live", 999.0, "2026-12-01"),  # other mode: excluded
            ],
        )
    )
    assert len(old) == 2  # mode filter
    rows = {(r["strategy"], r["session"]): r for r in fa.compare_old(d, old)}
    a = rows[("A", "2026-12-01")]
    assert (a["old_gross"], a["old_rows"], a["new_gross"]) == (20.0, 1, 40.0)
    assert a["difference"] == -20.0
    assert a["new_attribution_basis"] == "rule-attributed-policy"
    b = rows[("B", "2026-12-01")]
    assert (b["old_gross"], b["new_gross"], b["old_rows"]) == (0.0, 10.0, 0)
    c = rows[("C", "2026-12-01")]
    assert (c["old_gross"], c["new_gross"], c["new_attribution_basis"]) == (7.0, 0.0, "no-fills")


def test_old_book_is_opened_read_only(tmp_path):
    path = _old_db(tmp_path / "openalgo.db", [("A", "X", "analyze", 1.0, "2026-12-01")])
    with closing(fa.connect_ro(path)) as con, pytest.raises(sqlite3.OperationalError):
        con.execute("DELETE FROM strategy_closed_trades")


def test_policy_sensitivity_leaves_multi_holder_close_unresolved(tmp_path):
    execs, d = derive_paper(tmp_path, FILLS)
    assert attr_by_order(execs, d)["sq"]["reason"] == "policy_allocation"
    dnp = fa.derive(execs, allow_policy=False)
    a = attr_by_order(execs, dnp)["sq"]
    assert (a["ownership"], a["reason"]) == ("unresolved", "unresolved:policy_not_applied")
    assert [c["strategy"] for c in a["candidates"]] == ["A", "B"]
    rel = {r["strategy"]: r for r in dnp["reliability"]}
    assert rel["A"]["fills_pnl"] == 20.0 and not rel["A"]["executions_complete"]
    assert fa.check_invariants(execs, dnp) == []


def test_policy_sensitivity_does_not_touch_single_holder_close(tmp_path):
    fills = [("a1", "A", "SBIN", "BUY", 10, 100, at(0)), ("sq", "", "SBIN", "SELL", 10, 101, at(5))]
    execs, _ = derive_paper(tmp_path, fills)
    dnp = fa.derive(execs, allow_policy=False)
    assert attr_by_order(execs, dnp)["sq"]["reason"] == "single_holder_close"
