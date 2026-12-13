"""Stage 1 accounting remediation: charges never depend on the login, dated estimate rates,
recorded / estimated / unknown kept apart, one edge-gated verdict, incomplete and
policy-allocated sessions left out of the verdict only, and one set of 2026-12-09 figures for
the page service, the API and the CLI.

Every leg here is produced by the production path (load_paper, derive, page rows, the services)
from real Sandbox fills of five sessions (test/fixtures/fill_accounting_paper_days.json):
2026-12-09 has recorded charges on every fill; the other sessions recorded 0 (unknown, D2).

    uv run pytest test/test_charges_and_verdict_basis.py -q
"""

import json

import pytest
from flask import Flask, session
from test_fill_accounting_golden import _fixture_db
from test_strategy_pnl_fill_source import FLAG, _stubs  # noqa: F401  (autouse page stubs)

import blueprints.auth as auth_bp_module
import blueprints.strategy_pnl as strategy_pnl_module
import services.strategy_daily_performance_service as svc
from services import fill_accounting as fa
from services import fill_accounting_diff as fad
from services import performance_stats as ps
from services.performance_insights_service import build_insights
from services.performance_verdict import MIN_SESSIONS, MIN_TRADES, strategy_verdict
from services.strategy_trade_enrichment import (
    charge_kind,
    charges_basis,
    estimated_scenario,
    summarize_costs,
    trade_costs,
)

DAY = "2026-12-09"
UNKNOWN_DAY = "2026-10-21"
SCHEDULE_START = "2026-10-01"  # the first dated schedule's effective date (see A below)


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    path = _fixture_db(tmp_path)
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    return path


def _canon(body) -> str:
    return json.dumps(body, sort_keys=True, default=str)


def _services(broker: str | None):
    """Daily (full window and 2026-12-09) and comparison bodies, optionally inside a request
    whose session carries `broker`."""
    fa._page_cache.clear()

    def run():
        out = {}
        for name, call in (
            ("daily", lambda: svc.get_daily_performance(None, "all")),
            ("day", lambda: svc.get_daily_performance(None, "custom", start=DAY, end=DAY)),
            ("compare", lambda: svc.get_strategy_comparison("all")),
        ):
            ok, body, _ = call()
            assert ok, body
            out[name] = body
        return out

    if broker is None:
        return run()
    app = Flask(__name__)
    app.secret_key = "t"
    with app.test_request_context("/"):
        session["broker"] = broker
        return run()


# ------------------------------------------------ (a) charges never depend on the login


def test_same_fills_give_identical_charges_whoever_is_logged_in(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    runs = {b: _services(b) for b in (None, "flattrade", "zerodha", "unknown")}
    base = runs[None]
    for broker, got in runs.items():
        for name in ("daily", "day", "compare"):
            assert _canon(got[name]) == _canon(base[name]), (broker, name)
    # per-trade charges and the totals, stated explicitly
    day = base["day"]
    for got in runs.values():
        assert [t["cost"] for t in got["day"]["trades"]] == [t["cost"] for t in day["trades"]]
        assert got["day"]["est_costs"] == day["est_costs"] == 7117.68
        assert got["daily"]["charges_estimate"] == base["daily"]["charges_estimate"]
    # the rows carry the fills' own broker, never the session's
    assert {t["broker"] for t in day["trades"]} == {"sandbox"}


def test_page_rows_carry_no_session_state(monkeypatch, paper_db):
    plain = fa.page_closed_trades(paper_db)
    app = Flask(__name__)
    app.secret_key = "t"
    fa._page_cache.clear()
    with app.test_request_context("/"):
        session["broker"] = "flattrade"
        inside = fa.page_closed_trades(paper_db)
    assert _canon(plain) == _canon(inside)


def test_api_payload_is_identical_for_two_logged_in_brokers(monkeypatch, paper_db):
    import utils.session as session_utils

    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    bodies = []
    for broker in ("flattrade", "dhan"):
        fa._page_cache.clear()
        monkeypatch.setattr(
            strategy_pnl_module, "_pnl_flights", strategy_pnl_module.SingleFlight(5.0, 60.0)
        )
        app = Flask(__name__)
        app.secret_key = "t"
        app.register_blueprint(strategy_pnl_module.strategy_pnl_bp)
        app.register_blueprint(auth_bp_module.auth_bp)
        with app.test_client() as client:
            with client.session_transaction() as s:
                s.update(user="u", logged_in=True, login_time="2026-01-01T09:00:00+05:30")
                s["broker"] = broker
            r = client.get("/api/strategy-pnl/compare?period=all")
            assert r.status_code == 200
            bodies.append(r.get_json())
    assert _canon(bodies[0]) == _canon(bodies[1])


# ------------------------------------------------ (b) dated rates, priced by trade date


def _estimated(paper_db) -> dict:
    return fa.derive(fa.load_paper(paper_db), "flattrade_schedule")


def test_a_later_rate_change_never_reprices_an_earlier_session(monkeypatch, paper_db):
    before = _estimated(paper_db)["strategy"]["trades"]
    newer = dict(fa.CHARGE_SCHEDULES[0], id="test@2026-12-01", effective_from="2026-12-01")
    newer["MIS"] = dict(newer["MIS"], stt_sell=newer["MIS"]["stt_sell"] * 2)
    monkeypatch.setattr(fa, "CHARGE_SCHEDULES", (*fa.CHARGE_SCHEDULES, newer))
    after = _estimated(paper_db)["strategy"]["trades"]
    assert len(before) == len(after)
    changed = 0
    for old, new in zip(before, after, strict=True):
        assert fa._leg_key(old) == fa._leg_key(new)
        if new["trade_date"] < SCHEDULE_START:  # before the first entry: never priced
            assert new["charges"] is None and old["charges"] is None
            assert new["charges_schedule"] is None and new["charges_basis"] == "unknown"
        elif new["trade_date"] < "2026-12-01":
            assert new["charges"] == old["charges"]
            assert new["charges_schedule"] == "flattrade@2026-10-01"
            assert new["charges_effective_from"] == SCHEDULE_START
        else:
            assert new["charges_schedule"] == "test@2026-12-01"
            assert new["charges_effective_from"] == "2026-12-01"
            assert new["charges_source"] == "schedule:test@2026-12-01"
            changed += new["charges"] > old["charges"]
    assert changed == sum(t["trade_date"] == DAY for t in after) == 88


def test_schedule_lookup_boundaries():
    assert fa.schedule_in_force("2026-09-07") is None  # before the first entry: not priced
    assert fa.schedule_in_force(fa.EVALUATION_START) is None  # never backdated to 2026-09-08
    assert fa.schedule_in_force("2026-09-30") is None
    assert fa.schedule_in_force(SCHEDULE_START)["id"] == "flattrade@2026-10-01"
    later = {"id": "x", "effective_from": "2027-01-01"}
    table = (*fa.CHARGE_SCHEDULES, later)
    assert fa.schedule_in_force("2026-12-31", table)["id"] == "flattrade@2026-10-01"
    assert fa.schedule_in_force("2027-01-01", table)["id"] == "x"


def test_dated_rates_equal_the_published_flattrade_intraday_schedule():
    """The dated entry was copied from portfolio.costs on 2026-10-01. If this fails, the generic
    schedule changed: add a new dated entry, never edit the old one."""
    from datetime import datetime

    from portfolio.costs import india_intraday

    for exchange in ("NSE", "BSE"):
        mine = fa.estimate_schedule(exchange, "MIS", "x", datetime(2026, 12, 9, 10, 0))
        ref = india_intraday(exchange, broker="flattrade")
        for buy, sell, orders in ((100000.0, 0.0, 1), (0.0, 250000.0, 1), (100000.0, 100000.0, 2)):
            a, b = mine.breakdown(buy, sell, orders), ref.breakdown(buy, sell, orders)
            assert a["total"] == pytest.approx(b["total"], abs=1e-9)
    assert fa.estimate_schedule("NSE", "CNC", "x", datetime(2026, 12, 9, 10, 0)) is None
    assert fa.estimate_schedule("NFO", "MIS", "x", datetime(2026, 12, 9, 10, 0)) is None


# ------------------------------------------------ (c) recorded, estimated and unknown kept apart


def test_unknown_legs_stay_unknown_and_out_of_the_default_net(monkeypatch, paper_db):
    rows = fa.page_closed_trades(paper_db)
    unknown = [r for r in rows if r["trade_date"] == UNKNOWN_DAY]
    recorded = [r for r in rows if r["trade_date"] == DAY]
    # the real shape production emits for a leg whose recorded charge is 0 or NULL (D2)
    assert unknown and all(
        (r["charges"], r["charges_source"], r["source"]) == (None, "none", "fill-derived")
        for r in unknown
    )
    assert all(charge_kind(r) == "unknown" for r in unknown)
    assert trade_costs(unknown) == [None] * len(unknown)  # never estimated, never 0
    mixed = summarize_costs(unknown + recorded)
    assert mixed["charges_basis"] == "partial"
    assert (mixed["charges_recorded_legs"], mixed["charges_unknown_legs"]) == (88, len(unknown))
    assert mixed["charges_estimated_legs"] == 0
    assert mixed["est_costs"] is None and mixed["net_after_costs"] is None  # net withheld
    rec = summarize_costs(recorded)
    assert (rec["charges_basis"], rec["est_costs"], rec["net_after_costs"]) == (
        "recorded",
        7117.68,
        1570.32,
    )
    # the Sandbox group is never priced on a broker's fees, whatever broker is logged in
    (group,) = mixed["by_broker"]
    assert group["broker"] == "sandbox" and group["assumed"] is False
    assert group["attention"] is None and mixed["fee_basis_assumed"] is False


def test_estimated_scenario_is_separate_and_labelled(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    ok, body, _ = svc.get_daily_performance(None, "all")
    assert ok
    assert body["charges_basis"] == "partial" and body["est_costs"] is None
    est = body["charges_estimate"]
    assert est["basis"] == "estimated" and est["confirmed"] is False
    assert "unconfirmed" in est["label"].lower() and "UNCONFIRMED" in est["note"]
    rows = fa.page_closed_trades(paper_db)
    early = sum(r["trade_date"] < SCHEDULE_START for r in rows)
    assert early > 0  # the 2026-09-17 and 2026-09-18 sessions of the fixture
    assert est["legs"] == body["trades_count"]
    assert est["priced_legs"] == body["trades_count"] - early and est["unpriced_legs"] == early
    assert est["charges"] is None and est["net"] is None  # not every leg priced: no total
    assert est["schedules"] == [
        {
            "source": "schedule:flattrade@2026-10-01",
            "effective_from": SCHEDULE_START,
            "legs": body["trades_count"] - early,
        }
    ]
    # recorded charges are not part of the scenario, and the scenario is not part of `cost`
    day = [r for r in rows if r["trade_date"] == DAY]
    assert sum(r["charges"] for r in day) == pytest.approx(7117.68, abs=0.005)
    assert estimated_scenario(day)["charges"] == round(sum(r["estimated_charges"] for r in day), 2)
    assert estimated_scenario(day)["charges"] != 7117.68
    # the CLI's estimated view (--charges flattrade_schedule) prices the same legs the same way
    cli = [t for t in _estimated(paper_db)["strategy"]["trades"] if t["trade_date"] == DAY]
    assert round(sum(t["charges"] for t in cli), 2) == estimated_scenario(day)["charges"]
    # strategy-book and live rows have no separate scenario: they are estimated already
    assert estimated_scenario([dict(r, source=None) for r in day]) is None


# ------------------------------------------------ (d) one verdict, gated by the edge check


def _rows(n=40, sessions=12, net=5.0):
    return [{"trade_date": f"2026-10-{(i % sessions) + 1:02d}", "net": net} for i in range(n)]


@pytest.mark.parametrize(
    ("edge", "state"),
    [
        (ps.VERDICT_SUPPORTED, "positive"),
        (ps.VERDICT_NEGATIVE, "negative"),
        (ps.VERDICT_POSITIVE_INCONCLUSIVE, "no_clear_edge"),
        (ps.VERDICT_INCONCLUSIVE, "no_clear_edge"),
        (ps.VERDICT_INSUFFICIENT, "no_clear_edge"),
        (None, "no_clear_edge"),
    ],
)
def test_positive_or_negative_only_with_the_matching_supported_edge(edge, state):
    for net in (5.0, -5.0):
        v = strategy_verdict(_rows(net=net), 40, edge)
        assert v["state"] == state and v["edge_verdict"] == edge


def test_sample_gate_still_comes_first():
    assert (
        strategy_verdict(_rows(MIN_TRADES - 1), 40, ps.VERDICT_SUPPORTED)["state"] == "preliminary"
    )
    rows = _rows(40, sessions=MIN_SESSIONS - 1)
    assert strategy_verdict(rows, 40, ps.VERDICT_NEGATIVE)["state"] == "preliminary"


def _book_trades(nets_by_day: dict[str, list[float]]) -> list[dict]:
    out = []
    for day, nets in nets_by_day.items():
        for i, net in enumerate(nets):
            out.append(
                {
                    "strategy": "S",
                    "symbol": f"X{i}",
                    "trade_date": day,
                    "closed_at": f"{day}T10:{i:02d}:00",
                    "realized_pnl": net + 1.0,
                    "cost": 1.0,
                }
            )
    return out


def test_profitable_but_unproven_trades_are_never_positive():
    """Net expectancy above 0 and net profit factor above 1, but the t-stat is below the critical
    value: the old rule said Positive; the edge-gated rule says No clear edge."""
    days = [f"2026-10-{d:02d}" for d in range(1, 13)]
    nets = {day: [30.0, -25.0, 28.0] for day in days}
    trades = _book_trades(nets)
    edge = svc._edge_from_costs(trades, [t["cost"] for t in trades])
    assert edge["edge_verdict"] == ps.VERDICT_POSITIVE_INCONCLUSIVE
    out = build_insights(trades, days, None, None, edge)
    v = out["verdict"]
    assert v["trades"] == edge["edge_trades"] == 36 and v["sessions"] == 12
    assert v["state"] == "no_clear_edge" and v["edge_verdict"] == edge["edge_verdict"]
    assert out["net_profit_factor"] > 1
    strong = _book_trades({day: [30.0 + i, 28.0, 31.0 - i / 2, 29.5] for i, day in enumerate(days)})
    strong_edge = svc._edge_from_costs(strong, [t["cost"] for t in strong])
    assert strong_edge["edge_verdict"] == ps.VERDICT_SUPPORTED
    assert build_insights(strong, days, None, None, strong_edge)["verdict"]["state"] == "positive"


# ------------------------------------------------ (e) incomplete and policy sessions


def test_incomplete_and_policy_sessions_leave_the_verdict_but_not_the_money(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    rows = fa.page_closed_trades(paper_db)
    incomplete = [r for r in rows if r["session_executions_complete"] is False]
    policy = [
        r
        for r in rows
        if r["session_executions_complete"] is not False
        and r["session_attribution_basis"] == "rule-attributed-policy"
    ]
    assert incomplete and policy
    ok, body, _ = svc.get_daily_performance(None, "all")
    assert ok
    # money totals keep every leg
    assert body["trades_count"] == len(rows)
    assert body["net_profit"] == pytest.approx(round(sum(r["realized_pnl"] for r in rows), 2))
    v = body["verdict"]
    assert v["trades_total"] == len(rows)
    assert v["excluded"]["incomplete_session_trades"] == len(incomplete)
    assert v["excluded"]["policy_allocated_session_trades"] == len(policy)
    assert v["excluded"]["incomplete_sessions"] == len(
        {(r["strategy"], r["trade_date"]) for r in incomplete}
    )
    assert v["excluded"]["policy_allocated_sessions"] == len(
        {(r["strategy"], r["trade_date"]) for r in policy}
    )
    kept = [r for r in rows if r not in incomplete and r not in policy and r["charges"] is not None]
    assert v["trades"] == len(kept) == body["edge_trades"]
    assert body["edge_excluded"] == v["excluded"]
    # 2026-12-09: the money is all 88 legs, the verdict only the one tag-verified session
    ok, day, _ = svc.get_daily_performance(None, "custom", start=DAY, end=DAY)
    assert (day["trades_count"], day["est_costs"], day["net_after_costs"]) == (88, 7117.68, 1570.32)
    assert day["verdict"]["trades"] == 1
    assert day["verdict"]["excluded"]["policy_allocated_session_trades"] == 87
    assert day["verdict"]["excluded"]["policy_allocated_sessions"] == 4


def test_compare_rows_expose_the_same_exclusions(monkeypatch, paper_db):
    monkeypatch.setenv(FLAG, "true")
    ok, body, _ = svc.get_strategy_comparison("all")
    assert ok
    rows = fa.page_closed_trades(paper_db)
    for row in body["strategies"]:
        mine = [r for r in rows if r["strategy"] == row["strategy"]]
        assert row["trades_count"] == len(mine)
        ex = row["verdict"]["excluded"]
        out = sum(
            ex[k]
            for k in (
                "unknown_charge_trades",
                "incomplete_session_trades",
                "policy_allocated_session_trades",
            )
        )
        assert row["verdict"]["trades"] + out == len(mine)
        assert row["verdict"]["state"] in ("not_assessed", "preliminary")  # five sessions only


# ------------------------------------------------ (f) page, API and CLI agree on 2026-12-09


def test_page_api_and_cli_agree_on_2026_12_09(monkeypatch, paper_db, tmp_path):
    import utils.session as session_utils

    monkeypatch.setenv(FLAG, "true")
    want = {"legs": 88, "gross": 8688.0, "charges": 7117.68, "net": 1570.32, "quantity": 12617.0}
    ok, page, _ = svc.get_daily_performance(None, "custom", start=DAY, end=DAY)
    assert ok
    got_page = {
        "legs": page["trades_count"],
        "gross": page["net_profit"],
        "charges": page["est_costs"],
        "net": page["net_after_costs"],
        "quantity": sum(t["closed_quantity"] for t in page["trades"]),
    }
    monkeypatch.setattr(session_utils, "is_session_expiry_disabled", lambda: True)
    fa._page_cache.clear()
    app = Flask(__name__)
    app.secret_key = "t"
    app.register_blueprint(strategy_pnl_module.strategy_pnl_bp)
    app.register_blueprint(auth_bp_module.auth_bp)
    with app.test_client() as client:
        with client.session_transaction() as s:
            s.update(user="u", logged_in=True, login_time="2026-01-01T09:00:00+05:30")
            s["broker"] = "flattrade"
        r = client.get(f"/api/strategy-pnl/daily?period=custom&start={DAY}&end={DAY}")
    assert r.status_code == 200
    api = r.get_json()
    got_api = {
        "legs": api["trades_count"],
        "gross": api["net_profit"],
        "charges": api["est_costs"],
        "net": api["net_after_costs"],
        "quantity": sum(t["closed_quantity"] for t in api["trades"]),
    }
    # the CLI end to end; the old book is not part of this comparison, so it reads as empty
    monkeypatch.setattr(fad.fa, "load_old_closed_trades", lambda *a, **k: [])
    code = fad.main(["--day", DAY, "--db", paper_db, "--out-dir", str(tmp_path), "--run-date", "x"])
    assert code in (0, fad.EXIT_UNEXPLAINED, fad.EXIT_TOO_FEW_SESSIONS)
    fills = json.loads((tmp_path / "x-analyze.json").read_text())["fills"]
    got_cli = {k: fills[k] for k in want}
    assert got_page == got_api == got_cli == want
    assert fills["open_positions"] == 0 and fills["charges_basis"] == "recorded"
    assert api["data_quality"]["strategies"]  # the banner reads the same derivation
    dq_charges = round(
        sum(s["charges"]["known_charges"] for s in api["data_quality"]["strategies"]), 2
    )
    assert dq_charges == 7117.68


# ------------------------------------------------ resolved decision A: schedule effective date


def test_every_schedule_id_carries_its_own_effective_date_and_stays_unconfirmed():
    """The id names the date the rates took effect, and that is the date they apply from. The
    first entry starts on 2026-10-01, the date the rates were read and recorded
    (portfolio/broker_fees.py verified_on); nothing earlier is on record (D10: unconfirmed)."""
    for entry in fa.CHARGE_SCHEDULES:
        assert entry["id"] == f"{entry['broker']}@{entry['effective_from']}"
        assert entry["confirmed"] is False
    first = min(fa.CHARGE_SCHEDULES, key=lambda e: e["effective_from"])
    assert first["effective_from"] == SCHEDULE_START
    from portfolio.broker_fees import BROKER_FEES

    assert BROKER_FEES["flattrade"].verified_on == SCHEDULE_START


def test_legs_before_the_first_schedule_are_not_estimated_never_backdated(monkeypatch, paper_db):
    rows = fa.page_closed_trades(paper_db)
    early = [r for r in rows if r["trade_date"] < SCHEDULE_START]
    later = [r for r in rows if r["trade_date"] >= SCHEDULE_START]
    assert early and later
    assert {r["trade_date"] for r in early} == {"2026-09-17", "2026-09-18"}
    for r in early:  # not priced, not zero, no schedule named
        assert r["estimated_charges"] is None
        assert r["estimated_charges_source"] == "none"
        assert r["estimated_charges_effective_from"] is None
    assert all(r["estimated_charges"] is not None for r in later)
    assert {r["estimated_charges_effective_from"] for r in later} == {SCHEDULE_START}
    # the scenario over the early sessions alone has no total and says why
    est = estimated_scenario(early)
    assert (est["priced_legs"], est["unpriced_legs"]) == (0, len(early))
    assert est["charges"] is None and est["net"] is None and est["schedules"] == []
    # the recorded view of the same legs does not change: the scenario never feeds it
    assert all(charge_kind(r) in ("recorded", "unknown") for r in early)
    # the CLI's estimated view leaves them unknown too, with no net
    cli = [
        t for t in _estimated(paper_db)["strategy"]["trades"] if t["trade_date"] < SCHEDULE_START
    ]
    assert len(cli) == len(early)
    assert all(
        (t["charges"], t["net"], t["charges_basis"], t["charges_source"])
        == (None, None, "unknown", "none")
        for t in cli
    )


# ------------------------------------------------ resolved decision B: the three verdict states


def test_three_verdict_states_at_the_existing_thresholds():
    """Preliminary: fewer than 30 assessed trades or fewer than 10 sessions, whatever the edge.
    No clear edge: enough sample, no supported edge. Positive / Negative: enough sample and the
    edge check supports that sign. Counts are of assessed trades (after exclusions)."""
    assert (MIN_TRADES, MIN_SESSIONS) == (30, 10)
    for edge in (ps.VERDICT_SUPPORTED, ps.VERDICT_NEGATIVE, ps.VERDICT_POSITIVE_INCONCLUSIVE):
        assert strategy_verdict(_rows(29, 10), 29, edge)["state"] == "preliminary"
        assert strategy_verdict(_rows(30, 9), 30, edge)["state"] == "preliminary"
    assert strategy_verdict(_rows(30, 10), 30, ps.VERDICT_SUPPORTED)["state"] == "positive"
    assert strategy_verdict(_rows(30, 10), 30, ps.VERDICT_NEGATIVE)["state"] == "negative"
    for edge in (ps.VERDICT_POSITIVE_INCONCLUSIVE, ps.VERDICT_INCONCLUSIVE, None):
        assert strategy_verdict(_rows(30, 10), 30, edge)["state"] == "no_clear_edge"
    # the thresholds read the assessed rows, not the strategy's total
    v = strategy_verdict(_rows(29, 10), 500, ps.VERDICT_SUPPORTED)
    assert (v["state"], v["trades"], v["trades_total"]) == ("preliminary", 29, 500)


def test_each_excluded_trade_is_counted_once_under_its_first_reason():
    """Rule: incomplete session first, then policy-allocated session, then unknown charge. A
    trade matching several reasons is counted once, so kept + excluded = total."""
    from services.performance_verdict import assessable

    base = {"strategy": "S", "trade_date": "2026-10-05", "cost": 1.0}
    rows = [
        dict(
            base,
            session_executions_complete=False,
            session_attribution_basis="rule-attributed-policy",
            cost=None,
        ),
        dict(base, session_attribution_basis="rule-attributed-policy", cost=None),
        dict(base, trade_date="2026-10-06", cost=None),
        dict(base, trade_date="2026-10-06"),
    ]
    kept, ex = assessable(rows)
    assert len(kept) == 1
    assert ex == {
        "unknown_charge_trades": 1,
        "incomplete_session_trades": 1,
        "policy_allocated_session_trades": 1,
        "incomplete_sessions": 1,
        "policy_allocated_sessions": 1,
    }
    trade_counts = sum(v for k, v in ex.items() if k.endswith("_trades"))
    assert len(kept) + trade_counts == len(rows)
