"""Golden: services/fill_accounting on real paper fills of five sessions (static fixture), and an
optional read-only check of the whole real history (skipped when db/sandbox.db is absent).

Fixture: test/fixtures/fill_accounting_paper_days.json = sandbox_trades JOIN sandbox_orders for
2026-09-17 (overfill), 09-18 (open-at-end, same-side untagged), 10-21 (duplicate untagged
closes), 11-23 (opposing holders, offsetting residuals) and 12-09 (policy allocations).
Expected: test/golden/fill_accounting_paper_days.json, produced from the full history and
reconciled row by row against the round-3 review (v3_strategy_session.json).

    uv run pytest test/test_fill_accounting_golden.py -q
"""

import json
import sqlite3
from pathlib import Path

import pytest

from services import fill_accounting as fa

HERE = Path(__file__).parent
FIXTURE = HERE / "fixtures" / "fill_accounting_paper_days.json"
GOLDEN = HERE / "golden" / "fill_accounting_paper_days.json"
REAL_DB = HERE.parent / "db" / "sandbox.db"


def _fixture_db(tmp_path) -> str:
    path = tmp_path / "sandbox.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE sandbox_trades (id INTEGER PRIMARY KEY, tradeid TEXT, orderid TEXT, "
        "user_id TEXT, symbol TEXT, exchange TEXT, action TEXT, quantity INTEGER, price REAL, "
        "product TEXT, strategy TEXT, trade_timestamp TEXT, total_charges REAL)"
    )
    con.execute(
        "CREATE TABLE sandbox_orders (orderid TEXT PRIMARY KEY, strategy TEXT, quantity INTEGER, "
        "price_type TEXT, order_timestamp TEXT)"
    )
    data = json.loads(FIXTURE.read_text())
    orders = data.get("orders", {})  # orderid -> [price_type, order_timestamp]
    for row in data["rows"]:
        r = dict(zip(data["columns"], row, strict=True))
        con.execute(
            "INSERT INTO sandbox_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                int(r["id"]),
                r["tradeid"],
                r["orderid"],
                "u1",
                r["symbol"],
                r["exchange"],
                r["action"],
                int(r["quantity"]),
                float(r["price"]),
                r["product"],
                r["strategy"],
                r["trade_timestamp"],
                float(r["total_charges"] or 0),
            ),
        )
        con.execute(
            "INSERT OR IGNORE INTO sandbox_orders VALUES (?,?,?,?,?)",
            (
                r["orderid"],
                r["strategy"],
                int(r["order_qty"]),
                *orders.get(r["orderid"], (None, None)),
            ),
        )
    con.commit()
    con.close()
    return str(path)


def test_five_real_sessions_match_golden(tmp_path):
    execs = fa.load_paper(_fixture_db(tmp_path))
    d = fa.derive(execs)
    assert fa.check_invariants(execs, d) == []
    got = {(r["strategy"], r["session"]): r for r in d["reliability"]}
    want = {(r["strategy"], r["session"]): r for r in json.loads(GOLDEN.read_text())}
    assert set(got) == set(want)
    for key, w in want.items():
        g = got[key]
        assert g["fills_pnl"] == pytest.approx(w["fills_pnl"], abs=0.005), key
        for field in (
            "executions_complete",
            "attribution_basis",
            "overfill",
            "rule_single",
            "rule_policy",
            "legs",
        ):
            assert g[field] == w[field], (key, field)
        for field in ("open_at_session_end", "unresolved_candidate", "account_missing_close"):
            assert sorted(g[field]) == sorted(w[field]), (key, field)


def test_2026_12_09_per_strategy_totals(tmp_path):
    d = fa.derive(fa.load_paper(_fixture_db(tmp_path)))
    day = {r["strategy"]: r["fills_pnl"] for r in d["reliability"] if r["session"] == "2026-12-09"}
    assert day == pytest.approx(
        {
            "BREAKINGTRADE": 3649.35,
            "BREAKINGTRADE-RI": 3127.95,
            "EVWAP-EARLY-PY": -837.75,
            "EVWAP-EARLY-PY-CAP4": 3280.85,
            "ORB-PY": -532.40,
        },
        abs=0.005,
    )
    legs = [t for t in d["strategy"]["trades"] if t["trade_date"] == "2026-12-09"]
    assert len(legs) == 88
    assert sum(t["charges"] for t in legs) == pytest.approx(7117.68, abs=0.01)


def test_overfill_on_2026_09_17_is_flagged(tmp_path):
    execs = fa.load_paper(_fixture_db(tmp_path))
    d = fa.derive(execs)
    over = [e for e in execs if d["attributions"][e["exec_id"]]["reason"] == "unresolved:overfill"]
    assert [(e["order_id"], e["symbol"], e["qty"]) for e in over] == [
        ("26091720011685", "SBIN", 215.0)
    ]


@pytest.mark.skipif(not REAL_DB.is_file(), reason="real db/sandbox.db not present")
def test_real_history_read_only_matches_round_3_reference():
    execs = fa.load_paper(str(REAL_DB))  # opened ?mode=ro
    d = fa.derive(execs)
    assert fa.check_invariants(execs, d) == []
    b = d["buckets"]
    assert b["single_holder_close"]["fills"] >= 117
    hist = [r for r in d["reliability"] if r["session"] <= "2026-12-09"]
    labels = {}
    for r in hist:
        if r["evaluation_scope"] == "in-scope":
            k = (r["executions_complete"], r["attribution_basis"])
            labels[k] = labels.get(k, 0) + 1
    assert len(hist) == 234
    assert labels == {
        (True, "tag-verified"): 147,
        (True, "rule-attributed-single"): 34,
        (True, "rule-attributed-policy"): 35,
        (True, "unresolved-present"): 1,
        (False, "tag-verified"): 8,
        (False, "unresolved-present"): 4,
    }
