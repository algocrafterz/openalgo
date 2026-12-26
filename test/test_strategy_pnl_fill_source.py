"""Phase 2 (flag default OFF): STRATEGY_PNL_FILL_ACCOUNTING makes the paper strategy pages read the
fill-derived accounting. Off: the strategy book path is unchanged. On (analyze only): same response
shape, values from fills, a data_quality block, and a read-only GET (no reconcile, no DB write).

    uv run pytest test/test_strategy_pnl_fill_source.py -q
"""

import json
import os
from datetime import date
from pathlib import Path

import pytest
from flask import Flask
from test_fill_accounting_golden import GOLDEN, _fixture_db

import blueprints.auth as auth_bp_module
import blueprints.strategy_pnl as strategy_pnl_module
import services.strategy_daily_performance_service as svc
import services.strategy_performance_service as perf
from limiter import limiter
from services import fill_accounting as fa
from utils.single_flight import SingleFlight

FLAG = "STRATEGY_PNL_FILL_ACCOUNTING"
BOOK_ROW = {
    "strategy": "ORB",
    "symbol": "AAA",
    "exchange": "NSE",
    "product": "MIS",
    "mode": "analyze",
    "direction": "LONG",
    "broker": "flattrade",
    "closed_quantity": 10.0,
    "entry_price": 100.0,
    "exit_price": 112.0,
    "realized_pnl": 120.0,
    "trade_date": "2026-12-09",
    "opened_at": "2026-12-09T09:30:00",
    "closed_at": "2026-12-09T10:00:00",
}


@pytest.fixture(autouse=True)
def _stubs(monkeypatch, tmp_path):
    import utils.session as session_utils

    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(svc, "_today", lambda: date(2026, 12, 10))
    monkeypatch.setattr(svc, "_current_mode", lambda: "analyze")
    monkeypatch.setattr(
        "services.strategy_trade_enrichment.SIGNAL_TRADES_DB", tmp_path / "absent.db"
    )
    monkeypatch.setattr("services.strategy_metrics_service.LEDGER_RELIABLE_SINCE", date(2020, 1, 1))
    monkeypatch.setattr(strategy_pnl_module, "get_auth_token", lambda _u: "tok")
    monkeypatch.setattr(strategy_pnl_module, "get_api_key_for_tradingview", lambda _u: "key")
    monkeypatch.setattr(strategy_pnl_module, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(strategy_pnl_module, "get_data_health", lambda mode: {"status": "ok"})
    monkeypatch.setattr(strategy_pnl_module, "_pnl_flights", SingleFlight(5.0, 60.0))
    fa._page_cache.clear()


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    path = _fixture_db(tmp_path)
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    return path


def _get(url):
    import utils.session as session_utils

    app = Flask(__name__)
    app.secret_key = "t"
    app.register_blueprint(strategy_pnl_module.strategy_pnl_bp)
    app.register_blueprint(auth_bp_module.auth_bp)
    with app.test_client() as client:
        with client.session_transaction() as s:
            s.update(user="u", logged_in=True, login_time="2026-01-01T09:00:00+05:30")
            s["broker"] = "flattrade"
        r = client.get(url)
        return r.status_code, r.get_json()


def _canon(body):
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------- flag OFF: unchanged


def test_flag_off_wrapper_is_transparent_and_never_touches_fills(monkeypatch):
    calls = []
    monkeypatch.setattr(strategy_pnl_module, "schedule_reconcile", lambda m, c: calls.append(m))
    monkeypatch.setattr(svc, "_book_closed_trades", lambda **kw: [dict(BOOK_ROW)])
    for name in ("page_closed_trades", "data_quality", "page_derivation", "page_legs"):
        monkeypatch.setattr(fa, name, lambda *a, **k: pytest.fail("fill source read with flag off"))
    url = "/api/strategy-pnl/daily?period=all"
    status, via_wrapper = _get(url)
    # the pre-change binding: get_closed_trades imported straight from the strategy book
    monkeypatch.setattr(svc, "get_closed_trades", lambda **kw: [dict(BOOK_ROW)])
    monkeypatch.setattr(strategy_pnl_module, "_pnl_flights", SingleFlight(5.0, 60.0))
    status2, direct = _get(url)
    assert status == status2 == 200
    assert _canon(via_wrapper) == _canon(direct)
    assert "data_quality" not in via_wrapper and via_wrapper["data_health"] == {"status": "ok"}
    assert calls == ["analyze", "analyze"]  # the old reconcile still runs with the flag off


def test_flag_on_in_live_mode_changes_nothing(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    assert not fa.page_source_enabled("live") and fa.page_source_enabled("analyze")
    monkeypatch.setattr(svc, "_book_closed_trades", lambda **kw: ["book"])
    assert svc.get_closed_trades(mode="live") == ["book"]


# ---------------------------------------------------------------- flag ON: fill-derived paper


def test_flag_on_daily_reproduces_phase1_new_gross(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    want = {r["strategy"]: r["fills_pnl"] for r in json.loads(GOLDEN.read_text())}
    for day in ("2026-09-17", "2026-09-18", "2026-10-21", "2026-11-23", "2026-12-09"):
        ok, body, _ = svc.get_daily_performance(None, "custom", start=day, end=day)
        assert ok
        got = {}
        for t in body["trades"]:
            assert t["source"] == "fill-derived"
            got[t["strategy"]] = got.get(t["strategy"], 0.0) + t["realized_pnl"]
        want = {
            r["strategy"]: r["fills_pnl"]
            for r in json.loads(GOLDEN.read_text())
            if r["session"] == day and r["legs"]
        }
        assert got == pytest.approx(want, abs=0.01), day
        assert body["data_quality"]["source"] == "fill-derived"


def test_flag_on_data_quality_block_counts(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    # Updated for the estimated-charge fallback (default on): this test pins the OLD unknown-charge
    # behaviour, so it runs with the fallback switched off. Assertions are unchanged; the
    # fallback-on shapes are asserted in test_strategy_estimated_charges.py.
    monkeypatch.setenv(fa.ESTIMATE_SWITCH, "false")
    q = fa.data_quality("2026-09-17", "2026-12-09")
    assert q["default_evaluation_start"] == "2026-09-25" and "SMOKE_TEST" in q["excluded"]
    s = {x["strategy"]: x for x in q["strategies"]}
    bo = s["BREAKOUT"]
    assert bo["incomplete_sessions"] == ["2026-09-17", "2026-09-18"]
    rows = {r["session"]: r for r in bo["sessions"]}
    assert rows["2026-09-17"]["reliability"] == "incomplete-or-integrity"
    assert "overfill" in rows["2026-09-17"]["reasons"]
    assert rows["2026-09-17"]["in_default_window"] is False  # visible, marked outside
    (ov,) = [x for x in bo["integrity_exceptions"] if x["kind"] == "overfill"]
    assert ov["order_ids"] == ["26091720011685"] and ov["headline"] == "excluded"
    orb = {r["session"]: r for r in s["ORB"]["sessions"]}
    assert "duplicate-suspect" in orb["2026-09-18"]["reasons"]  # FEDERALBNK BUY 92 x2
    assert s["EVWAP-EARLY-PY"]["unresolved"] == {"count": 1, "rupees": -372.69}
    br = s["BREAKINGTRADE"]
    assert (
        br["policy_allocation"]["rupees"] != 0 and "not proven" in br["policy_allocation"]["label"]
    )
    assert br["pnl_policy_allocated"] == br["policy_allocation"]["rupees"]
    for x in q["strategies"]:  # counts per category add up; P&L split adds up to gross
        assert sum(x["session_counts"].values()) == x["sessions_total"] == len(x["sessions"])
        assert x["fully_reliable_sessions"] == x["session_counts"]["tag-verified"]
        split = x["pnl_tag_verified"] + x["pnl_single_holder"] + x["pnl_policy_allocated"]
        assert split == pytest.approx(x["gross"], abs=0.02)
        for r in x["sessions"]:
            if r["unknown_charge_fills"]:  # unknown charges: net withheld, never zero
                assert r["net"] is None and r["charges_note"] == "net n/a (charges unknown)"
            assert r["reliability"] in fa.SESSION_CATEGORIES
            # unknown charges alone never make a session a reliability failure
            assert (r["reliability"] == "incomplete-or-integrity") == bool(
                r["reasons"] or not r["executions_complete"]
            )
    one = fa.data_quality("2026-12-09", "2026-12-09")
    for x in one["strategies"]:
        assert x["charges"]["unknown_fills"] == 0 and x["charges"]["net"] is not None
    early = s["ORB"]["charges"]
    assert early["unknown_fills"] > 0 and early["net"] is None
    assert early["net_note"] == "net n/a (charges unknown)" and early["unknown_share"] > 0


def test_flag_on_get_is_read_only(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(
        strategy_pnl_module, "schedule_reconcile", lambda *a: pytest.fail("reconcile on GET")
    )
    monkeypatch.setattr(
        "database.strategy_book_db.apply_fill", lambda *a, **k: pytest.fail("book write on GET")
    )
    before = (os.stat(paper_db).st_mtime_ns, Path(paper_db).read_bytes())
    os.chmod(paper_db, 0o444)
    try:
        status, body = _get("/api/strategy-pnl/daily?period=custom&start=2026-12-09&end=2026-12-09")
    finally:
        os.chmod(paper_db, 0o644)
    assert status == 200 and "data_health" not in body
    assert body["data_quality"]["source"] == "fill-derived"
    assert (os.stat(paper_db).st_mtime_ns, Path(paper_db).read_bytes()) == before


def test_flag_on_main_page_legs_from_fills(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(perf, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(perf, "get_api_key_for_tradingview", lambda _u: "key")
    monkeypatch.setattr(perf, "get_positionbook", lambda **kw: (True, {"data": []}, 200))
    monkeypatch.setattr(perf, "get_holdings", lambda **kw: (True, {"data": {}}, 200))
    monkeypatch.setattr(perf, "get_trading_session_date", lambda: "2026-12-09")
    monkeypatch.setattr(perf, "get_last_session", lambda mode: None)
    monkeypatch.setattr(
        perf, "get_strategy_legs", lambda **kw: pytest.fail("strategy book read with flag on")
    )
    ok, body, _ = perf.get_strategy_performance("u", "tok", "flattrade")
    assert ok
    today = {s["strategy"]: round(s["today_realized"], 2) for s in body["strategies"]}
    assert today == {
        "BREAKINGTRADE": 3649.35,
        "BREAKINGTRADE-RI": 3127.95,
        "EVWAP-EARLY-PY": -837.75,
        "EVWAP-EARLY-PY-CAP4": 3280.85,
        "ORB-PY": -532.4,
    }
    assert body["data_quality"]["start"] == body["data_quality"]["end"] == "2026-12-09"


def test_old_and_new_stay_independently_identifiable(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    rows = fa.page_closed_trades()
    assert rows and {r["source"] for r in rows} == {"fill-derived"}
    assert {"exit_reason", "integrity"} <= set(rows[0])
    monkeypatch.delenv(FLAG)
    monkeypatch.setattr(svc, "_book_closed_trades", lambda **kw: [dict(BOOK_ROW)])
    assert "source" not in svc.get_closed_trades(mode="analyze")[0]


# ---------------------------------------------------------------- Phase 2b page validation

DAILY_FAMILY = (
    "/api/strategy-pnl/daily?period=all",
    "/api/strategy-pnl/daily?period=1d",
    "/api/strategy-pnl/daily?period=all&strategy=ORB",
    "/api/strategy-pnl/compare?period=all",
    "/api/strategy-pnl/daily/excursions?period=all",
    "/api/strategy-pnl/trades/export?period=all",
)


def _collect(urls):
    out = {}
    for url in urls:
        strategy_pnl_module._pnl_flights = SingleFlight(5.0, 60.0)
        status, body = _get(url)
        out[url] = (status, _canon(body) if body is not None else None)
    return out


def test_flag_off_daily_family_byte_identical_to_old_binding(monkeypatch):
    monkeypatch.setattr(strategy_pnl_module, "schedule_reconcile", lambda m, c: False)
    for name in ("page_closed_trades", "data_quality", "page_derivation", "page_legs"):
        monkeypatch.setattr(fa, name, lambda *a, **k: pytest.fail("fill source read with flag off"))
    monkeypatch.setattr(svc, "_book_closed_trades", lambda **kw: [dict(BOOK_ROW)])
    via_wrapper = _collect(DAILY_FAMILY)
    monkeypatch.setattr(svc, "get_closed_trades", lambda **kw: [dict(BOOK_ROW)])  # old binding
    direct = _collect(DAILY_FAMILY)
    assert via_wrapper == direct
    assert all(status == 200 for status, _ in via_wrapper.values())


def _main_page_stubs(monkeypatch, legs):
    monkeypatch.setattr(perf, "get_analyze_mode", lambda: True)
    monkeypatch.setattr(perf, "get_api_key_for_tradingview", lambda _u: "key")
    monkeypatch.setattr(perf, "get_positionbook", lambda **kw: (True, {"data": []}, 200))
    monkeypatch.setattr(perf, "get_holdings", lambda **kw: (True, {"data": {}}, 200))
    monkeypatch.setattr(perf, "get_trading_session_date", lambda: "2026-12-09")
    monkeypatch.setattr(perf, "get_last_session", lambda mode: None)
    monkeypatch.setattr(perf, "get_strategy_legs", lambda **kw: [dict(x) for x in legs])


BOOK_LEG = {
    "strategy": "ORB",
    "symbol": "AAA",
    "exchange": "NSE",
    "product": "MIS",
    "mode": "analyze",
    "quantity": 0.0,
    "average_price": 0.0,
    "realized_pnl": 120.0,
    "today_realized_pnl": 120.0,
    "trade_date": "2026-12-09",
    "updated_at": "2026-12-09T10:00:00",
}


def test_flag_off_main_page_is_the_old_body_and_rollback_restores_it(monkeypatch, paper_db):
    _main_page_stubs(monkeypatch, [BOOK_LEG])
    from services.strategy_pnl_service import pnl_from_book

    old_body = {
        "status": "success",
        "mode": "analyze",
        "strategies": list(pnl_from_book([dict(BOOK_LEG)], []).values()),
        "count": 1,
        "last_session": None,
    }
    ok, off1, _ = perf.get_strategy_performance("u", "tok", "flattrade")
    assert ok and _canon(off1) == _canon(old_body)
    monkeypatch.setenv(FLAG, "true")  # enable in-process
    _, on, _ = perf.get_strategy_performance("u", "tok", "flattrade")
    assert "data_quality" in on and _canon(on) != _canon(off1)
    monkeypatch.setenv(FLAG, "false")  # rollback in the same process
    _, off2, _ = perf.get_strategy_performance("u", "tok", "flattrade")
    assert _canon(off2) == _canon(off1)


def test_rollback_daily_family_same_process(monkeypatch, paper_db):
    monkeypatch.setattr(strategy_pnl_module, "schedule_reconcile", lambda m, c: False)
    monkeypatch.setattr(svc, "_book_closed_trades", lambda **kw: [dict(BOOK_ROW)])
    before = _collect(DAILY_FAMILY)
    monkeypatch.setenv(FLAG, "on")
    during = _collect(DAILY_FAMILY)
    assert during != before
    assert '"data_quality"' in during["/api/strategy-pnl/daily?period=all"][1]
    monkeypatch.delenv(FLAG)
    assert _collect(DAILY_FAMILY) == before


def test_flag_on_matches_cli_to_the_paisa_per_strategy_and_session(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    d = fa.derive(fa.load_paper(paper_db))
    want = {
        (r["strategy"], r["session"]): round(r["fills_pnl"], 2)
        for r in d["reliability"]
        if r["legs"] and r["evaluation_scope"] == "in-scope"
    }
    ok, body, _ = svc.get_daily_performance(None, "all")
    got: dict = {}
    for day in sorted({k[1] for k in want}):
        _, b, _ = svc.get_daily_performance(None, "custom", start=day, end=day)
        for t in b["trades"]:
            k = (t["strategy"], t["trade_date"])
            got[k] = got.get(k, 0.0) + t["realized_pnl"]
    assert {k: round(v, 2) for k, v in got.items()} == want
    assert ok and body["net_profit"] == pytest.approx(sum(want.values()), abs=0.01)
    dq = fa.data_quality("2026-09-08", "2026-12-09")
    for x in dq["strategies"]:
        for r in x["sessions"]:
            assert round(r["gross"], 2) == want.get((x["strategy"], r["session"]), 0.0)


def test_flag_on_unresolved_and_incomplete_sessions_stay_visible(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    for day in ("2026-09-17", "2026-09-18"):  # the daily payload lists trades per single day
        _, b, _ = svc.get_daily_performance("BREAKOUT", "custom", start=day, end=day)
        assert b["trades"] and {t["trade_date"] for t in b["trades"]} == {day}
    _, b, _ = svc.get_daily_performance("BREAKOUT", "custom", start="2026-09-17", end="2026-09-18")
    (x,) = b["data_quality"]["strategies"]
    assert [r["reliability"] for r in x["sessions"]] == ["incomplete-or-integrity"] * 2
    _, b2, _ = svc.get_daily_performance(None, "custom", start="2026-11-23", end="2026-11-23")
    dq = {s["strategy"]: s for s in b2["data_quality"]["strategies"]}
    # INFY 27 left unresolved (opposing holders), so EVWAP's INFY also stays open at session end
    assert dq["EVWAP-EARLY-PY"]["sessions"][0]["reasons"] == ["unresolved", "missing-execution"]
    # ORB-PY: the 14:46 exit copies (duplicate suspects), the reversed positions left open, and it
    # is the other candidate holder of the unresolved INFY 27
    assert set(dq["ORB-PY"]["sessions"][0]["reasons"]) == {
        "unresolved",
        "duplicate-suspect",
        "missing-execution",
    }


def test_flag_on_real_days_show_duplicates_and_no_false_late_flags(monkeypatch, paper_db):
    # real order types/times from the fixture: 09-18 FEDERALBNK exit + stop is a duplicate
    # suspect; ordinary stop-outs on these days (incl. 12-09 SL exits) are not late/unintended
    monkeypatch.setenv(FLAG, "true")
    d = fa.page_derivation(paper_db)
    assert not [x for x in d["integrity"] if x["kind"] == "late_or_unintended_execution"]
    _, b, _ = svc.get_daily_performance(None, "custom", start="2026-09-18", end="2026-09-18")
    orb = {s["strategy"]: s for s in b["data_quality"]["strategies"]}["ORB"]
    (dup,) = [
        x
        for x in orb["integrity_exceptions"]
        if x["kind"] == "duplicate_suspect" and x["symbol"] == "FEDERALBNK"
    ]
    assert dup["category"] == "duplicate_order_or_execution" and dup["exec_ids"]
    assert dup["pnl_headline"] is not None and dup["pnl_alternative"] is not None


def test_flag_on_late_execution_visible_in_page_response(monkeypatch, tmp_path):
    from fill_accounting_fixtures import paper_db as make_db

    def f(oid, side, qty, price, fill_ts, order_ts, ptype="MARKET"):
        return (
            oid,
            "EVWAP",
            "HINDALCO",
            side,
            qty,
            price,
            fill_ts,
            "MIS",
            1.0,
            qty,
            "NSE",
            ptype,
            order_ts,
        )

    path = make_db(
        tmp_path / "s.db",
        [
            f("e1", "BUY", 319, 700, "2026-10-14 10:35:59", "2026-10-14 10:35:59"),
            f("st", "SELL", 319, 699, "2026-10-14 11:16:07", "2026-10-14 10:36:14", "SL-M"),
            f("x1", "SELL", 319, 701, "2026-10-14 11:00:16", "2026-10-14 11:00:16"),
            f("c1", "BUY", 319, 698, "2026-10-14 12:05:18", "2026-10-14 12:05:18"),
        ],
    )
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv(FLAG, "true")
    fa._page_cache.clear()
    _, b, _ = svc.get_daily_performance(None, "custom", start="2026-10-14", end="2026-10-14")
    assert round(sum(t["realized_pnl"] for t in b["trades"]), 2) == round(319 * 1 + 319 * 1, 2)
    (s,) = b["data_quality"]["strategies"]
    (r,) = s["sessions"]
    assert r["reliability"] == "incomplete-or-integrity" and r["reasons"] == ["late-or-unintended"]
    assert r["executions_complete"] is True  # flagged, not incomplete
    (x,) = s["integrity_exceptions"]
    assert x["kind"] == "late_or_unintended_execution" and x["order_ids"] == ["st"]
    assert (x["pnl_headline"], x["pnl_alternative"]) == (638.0, 319.0)
    fa._page_cache.clear()


def test_flag_on_daily_charges_are_the_recorded_debit_not_the_schedule_estimate(
    monkeypatch, paper_db
):
    """The fill-derived page shows the simulator's recorded charges, equal to the accounting
    report's known_charges per strategy, never the broker-schedule estimate (2026-12-09: the
    page showed Rs 6,702.83 estimated against Rs 7,117.68 recorded)."""
    monkeypatch.setenv(FLAG, "true")
    day = "2026-12-09"
    ok, body, _ = svc.get_daily_performance(None, "custom", start=day, end=day)
    assert ok
    recorded = {
        s["strategy"]: s["charges"]["known_charges"]
        for s in body["data_quality"]["strategies"]
        if s["charges"]["unknown_fills"] == 0
    }
    assert recorded
    page = {}
    for t in body["trades"]:
        assert t["charges_source"] == "sandbox_recorded"
        assert t["cost"] == t["charges"]
        page[t["strategy"]] = page.get(t["strategy"], 0.0) + t["cost"]
    assert {k: page[k] for k in recorded} == pytest.approx(recorded, abs=0.011)
    assert body["est_costs"] == pytest.approx(sum(page.values()), abs=0.011)


def test_recorded_charge_unknown_is_none_never_estimated_or_zero(monkeypatch, paper_db):
    """The real unknown shape: fill_accounting emits charges=None with charges_source "none" for a
    leg whose fills recorded 0 (D2). It was once built here as charges_source "sandbox_recorded",
    which production never emits, so the schedule estimate on the real shape went untested."""
    from services.strategy_trade_enrichment import charges_basis, enrich_trades

    # Updated for the estimated-charge fallback (default on): this pins the OLD behaviour, so the
    # switch is off here. Assertions are unchanged; the fallback-on shape is tested in
    # test_strategy_estimated_charges.py.
    monkeypatch.setenv(fa.ESTIMATE_SWITCH, "false")
    rows = fa.page_closed_trades(paper_db)
    unknown = next(r for r in rows if r["trade_date"] == "2026-10-21")
    recorded = next(r for r in rows if r["trade_date"] == "2026-12-09")
    assert (unknown["charges"], unknown["charges_source"]) == (None, "none")
    out = enrich_trades([unknown, recorded], "2026-10-21", "2026-12-09")
    assert [t["cost"] for t in out] == [None, recorded["charges"]]
    assert [t["cost_basis"] for t in out] == ["unknown", "recorded"]
    assert charges_basis(out)["charges_unknown_legs"] == 1


# ------------------------------------------------ the session patch must not leak


@pytest.fixture(scope="module", autouse=True)
def _session_expiry_check_is_restored_after_module():
    """_get() once assigned is_session_expiry_disabled with no restore, which broke later files.

    A module-scoped teardown runs after every function-scoped monkeypatch has unwound,
    so it errors if any test in this file leaves the replacement behind.
    """
    import utils.session as session_utils

    original = session_utils.is_session_expiry_disabled
    yield
    assert session_utils.is_session_expiry_disabled is original
