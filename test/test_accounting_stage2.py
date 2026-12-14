"""Stage 2 accounting remediation: the banner reason for a session without closed trades, one
named definition per session count, and one rounding rule for the three places that show the
2026-12-09 charges and net.

Every leg comes from the production path over real Sandbox fills
(test/fixtures/fill_accounting_paper_days.json, the same fixture as the Stage 1 tests).

    uv run pytest test/test_accounting_stage2.py -q
"""

import sqlite3

import pytest
from fill_accounting_fixtures import at, live_db
from test_fill_accounting_golden import _fixture_db
from test_strategy_pnl_fill_source import FLAG, _stubs  # noqa: F401  (autouse page stubs)

import services.strategy_daily_performance_service as svc
from services import fill_accounting as fa
from services import performance_stats as ps
from services import performance_verdict as pv

DAY = "2026-12-09"
#: The exit fill of ORB-PY on 2026-12-09 (TATAPOWER BUY 242 at 325.75, charges 28.55).
ORB_PY_EXIT_FILL_ID = 4847


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    path = _fixture_db(tmp_path)
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    return path


# ------------------------------------------------ unit 2: the banner reason


def test_a_session_with_fills_and_no_closed_trade_is_not_called_charges_unknown(paper_db):
    con = sqlite3.connect(paper_db)
    con.execute("DELETE FROM sandbox_trades WHERE id = ?", (ORB_PY_EXIT_FILL_ID,))
    con.commit()
    con.close()
    fa._page_cache.clear()

    dq = fa.data_quality(DAY, DAY, strategies=["ORB-PY"], path=paper_db)
    (orb,) = dq["strategies"]
    (row,) = orb["sessions"]
    assert row["fills"] == 1 and row["legs"] == 0 and row["unknown_charge_fills"] == 0
    assert row["net"] is None
    assert row["charges_note"] == fa.NET_NOTE_NO_CLOSED_TRADES
    assert "charges unknown" not in orb["charges"]["net_note"]
    assert orb["charges"]["net_note"] == "net n/a (open or incomplete positions on 1 session)"


def test_an_unknown_charge_still_reads_charges_unknown(paper_db):
    dq = fa.data_quality("2026-11-23", "2026-11-23", strategies=["ORB"], path=paper_db)
    (orb,) = dq["strategies"]
    assert orb["sessions"][0]["unknown_charge_fills"] > 0
    assert orb["sessions"][0]["charges_note"] == fa.NET_NOTE_CHARGES_UNKNOWN
    assert orb["charges"]["net_note"] == fa.NET_NOTE_CHARGES_UNKNOWN


# ------------------------------------------------ unit 2: one named definition per count


def test_each_session_count_names_what_it_counts(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    ok, body, _ = svc.get_daily_performance(None, "all")
    assert ok
    for s in body["data_quality"]["strategies"]:
        assert s["sessions_definition"] == fa.SESSIONS_WITH_FILLS
    insights = body["insights"]
    assert insights["verdict"]["sessions_definition"] == pv.SESSIONS_DEFINITION
    assert insights["validation"]["sessions_definition"] == ps.WINDOW_SESSIONS_DEFINITION
    assert insights["grading"]["sample"]["sessions_definition"] == ps.WINDOW_SESSIONS_DEFINITION
    # the three counts differ on this data, which is why each is named
    banner = sum(s["sessions_total"] for s in body["data_quality"]["strategies"])
    assert insights["verdict"]["sessions"] <= insights["validation"]["sessions"]
    assert banner != insights["verdict"]["sessions"]


# ------------------------------------------------ unit 3: one rounding rule


def test_rupees_rounds_a_half_paisa_once_half_to_even():
    assert fa.rupees(3238.555) == 3238.56
    assert fa.rupees(2275.885) == 2275.88
    assert fa.rupees(0.1 + 0.2) == 0.3
    assert fa.net_rupees(-837.745, 3238.555) == round(fa.rupees(-837.745) - 3238.56, 2)


def test_2026_12_09_charges_and_net_agree_exactly_at_every_site(monkeypatch, paper_db):
    """The tie rows: EVWAP-EARLY-PY and EVWAP-EARLY-PY-CAP4 charges end on a half paisa, and
    the cards, the Sandbox vs Live table and the banner showed them a paisa apart."""
    monkeypatch.setenv(FLAG, "true")
    ok, comp, _ = svc.get_strategy_comparison("custom", start=DAY, end=DAY)
    assert ok
    ok, day, _ = svc.get_daily_performance(None, "custom", start=DAY, end=DAY)
    assert ok
    cards = {r["strategy"]: (r["est_costs"], r["net_after_costs"]) for r in comp["strategies"]}
    mode = {r["strategy"]: r["sandbox"]["net_pnl"] for r in comp["mode_comparison"]["rows"]}
    banner = {
        s["strategy"]: (s["charges"]["known_charges"], s["charges"]["net"])
        for s in day["data_quality"]["strategies"]
    }
    assert set(cards) == set(mode) == set(banner) and len(cards) == 5
    for name, (charges, net) in cards.items():
        assert banner[name] == (charges, net), name
        assert mode[name] == net, name
    assert cards["EVWAP-EARLY-PY"] == (3238.56, -4076.31)
    assert cards["EVWAP-EARLY-PY-CAP4"] == (2275.88, 1004.97)
    # the day total is unchanged: gross 8688.00, recorded charges 7117.68, net 1570.32
    assert (day["est_costs"], day["net_after_costs"]) == (7117.68, 1570.32)


# ------------------------------------------------ unit 4a: an unknown product fails closed


@pytest.mark.parametrize("product", ["NRML", "", "mis"])
def test_a_product_other_than_mis_or_cnc_is_unresolved_and_flagged(paper_db, product):
    before = fa.data_quality(DAY, DAY, path=paper_db)
    con = sqlite3.connect(paper_db)
    con.execute(
        "UPDATE sandbox_trades SET product = ? WHERE strategy = 'ORB-PY' "
        "AND trade_timestamp LIKE '2026-12-09%'",
        (product,),
    )
    con.commit()
    con.close()
    fa._page_cache.clear()

    d = fa.page_derivation(paper_db)
    reasons = {
        a["reason"] for i, a in d["attributions"].items() if i in {"paper:4823", "paper:4847"}
    }
    assert reasons == {"unresolved:product_unverified"}
    assert not [
        t for t in d["strategy"]["trades"] if t["strategy"] == "ORB-PY" and t["trade_date"] == DAY
    ]
    assert not [p for p in d["strategy"]["positions"] if p["symbol"] == "TATAPOWER"]
    flagged = [x for x in d["integrity"] if x["kind"] == "product_unverified"]
    assert sorted(x["exec_ids"][0] for x in flagged) == ["paper:4823", "paper:4847"]

    after = fa.data_quality(DAY, DAY, path=paper_db)
    (orb,) = [s for s in after["strategies"] if s["strategy"] == "ORB-PY"]
    (row,) = orb["sessions"]
    assert row["reliability"] == "incomplete-or-integrity"
    assert "product-unverified" in row["reasons"] and row["legs"] == 0 and row["net"] is None
    # MIS accounting of every other strategy is untouched
    keep = lambda dq: {  # noqa: E731
        s["strategy"]: (s["gross"], s["charges"]["known_charges"], s["charges"]["net"])
        for s in dq["strategies"]
        if s["strategy"] != "ORB-PY"
    }
    assert keep(after) == keep(before)


# ------------------------------------------------ unit 5b: the live discretionary comparison


MANUAL_FILLS = [
    ("o3", "manual", None, "INFY", "BUY", 5, 200, at(2)),
    ("o4", "ui_manual", None, "INFY", "SELL", 5, 210, at(3)),
    ("o5", "manual", None, "SBIN", "BUY", 10, 100, at(4)),
    ("o6", "manual", None, "SBIN", "SELL", 10, 98, at(5)),
]


def test_live_discretionary_comparison_shows_charges_and_net_when_every_leg_is_known(tmp_path):
    execs = fa.load_live(live_db(tmp_path / "openalgo.db", MANUAL_FILLS))
    out = fa.compare_discretionary_mis(execs)
    for side in (out["as_is"], out["mis_partitioned"]):
        assert side["legs"] == 2 and side["charges_unknown_legs"] == 0
        assert side["charges"] == side["charges_known_subtotal"] > 0
        assert side["net"] == round(side["gross"] - side["charges"], 2)


def test_live_discretionary_comparison_withholds_the_total_when_a_charge_is_unknown(
    tmp_path, monkeypatch
):
    import services.discretionary_charges as dc

    monkeypatch.setattr(dc, "schedule_for", lambda *_a, **_k: None)
    execs = fa.load_live(live_db(tmp_path / "openalgo.db", MANUAL_FILLS))
    out = fa.compare_discretionary_mis(execs)
    for side in (out["as_is"], out["mis_partitioned"]):
        assert side["charges_unknown_legs"] == 2
        assert side["charges"] is None and side["net"] is None  # never unknown counted as 0
        assert side["charges_known_subtotal"] == 0.0 and side["gross"] == 30.0
