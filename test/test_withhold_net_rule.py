"""One withhold-net rule for unknown charges on every P&L display.

A charge is recorded, estimated or unknown (charge_kind). A net figure is given only when every
charge in its scope is known; otherwise it is None (shown as a dash), never computed with the
unknown charge counted as 0 and never replaced by the gross. A scope with no trades is a genuine
zero.

Every leg here comes from the production path (load_paper, derive, page rows, the services) over
real Sandbox fills of five sessions (test/fixtures/fill_accounting_paper_days.json): 2026-12-09
has recorded charges on every fill; the other sessions recorded 0, which is unknown (D2).

Optional checks against a copy of the real sandbox.db run when OPENALGO_LIMITED_DB_COPY names
the copy; they skip otherwise (the real trades are never committed).

    uv run pytest test/test_withhold_net_rule.py -q
"""

import csv
import io
import os
import re
from pathlib import Path

import pytest
from flask import Flask, session
from test_fill_accounting_golden import _fixture_db
from test_strategy_pnl_fill_source import FLAG, _get, _stubs  # noqa: F401  (autouse page stubs)

import services.strategy_daily_performance_service as svc
import services.strategy_performance_report_service as report
from services import fill_accounting as fa
from services import performance_metrics as pm
from services.performance_insights_service import charges_complete, comparison_extras
from services.strategy_trade_enrichment import net_daily_pnl, summarize_costs, with_export_fields
from signal_engine.analysis import pages_vs_fills as pvf

DAY = "2026-12-09"
UNKNOWN_DAY = "2026-10-21"


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    path = _fixture_db(tmp_path)
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    monkeypatch.setenv(FLAG, "true")
    fa._page_cache.clear()
    return path


def _ok(result):
    ok, body, status = result
    assert ok and status == 200, body
    return body


# ------------------------------------------------ unknown charges: withheld everywhere


def test_full_history_withholds_every_net_and_never_shows_zero(paper_db):
    daily = _ok(svc.get_daily_performance(None, "all"))
    compare = _ok(svc.get_strategy_comparison("all"))
    rows = fa.page_closed_trades(paper_db)
    gross = round(sum(float(r["realized_pnl"]) for r in rows), 2)
    assert any(r["charges"] is None for r in rows)

    # headline: net, net per trade and the net drawdown are withheld with a reason
    assert daily["net_after_costs"] is None and daily["charges_basis"] == "partial"
    assert daily["expectancy"] is None and daily["max_drawdown"] is None
    assert re.fullmatch(
        r"charges are unknown for \d+ of \d+ trades", daily["expectancy_unavailable_reason"]
    )
    assert daily["max_drawdown_unavailable_reason"] == daily["expectancy_unavailable_reason"]

    # Detail > Combined portfolio (D2): no net from the recorded subset, gross labelled apart
    p = compare["portfolio"]
    assert p["net"] is None and p["charges_known"] is False
    assert p["net_profit_factor"] is None and p["max_drawdown"] is None
    assert p["gross"] == pytest.approx(gross, abs=0.01)
    assert p["trades"] == len(rows) and p["net_trades"] < p["trades"]
    assert compare["correlation"] is None

    # contribution: a strategy with an unknown charge has no net, never Rs 0.00
    contribution = {c["strategy"]: c for c in compare["contribution"]}
    assert contribution
    for name, c in contribution.items():
        legs = [r for r in rows if r["strategy"] == name]
        unknown = any(r["charges"] is None for r in legs)
        assert c["charges_known"] is (not unknown)
        if unknown:
            assert c["net"] is None
        assert c["share_of_net_pct"] is None and c["drawdown_change"] is None
        assert c["portfolio_dd_with"] is None and c["portfolio_dd_without"] is None
        assert c["gross"] == pytest.approx(sum(float(r["realized_pnl"]) for r in legs), abs=0.01)

    # Section 6 and the Sandbox versus Live table: the same rule for the same rows
    sides = {r["strategy"]: r["sandbox"] for r in compare["mode_comparison"]["rows"]}
    for row in compare["strategies"]:
        side = sides[row["strategy"]]
        if row["charges_unknown_legs"]:
            assert row["net_after_costs"] is None and row["charges_known"] is False
            assert row["net_per_trade"] is None and row["net_win_rate"] is None
            assert row["net_profit_factor"] is None and row["max_drawdown"] is None
            assert side["net_pnl"] is None and side["net_per_trade"] is None
            assert side["charges_per_trade"] is None and side["charges_known"] is False
        assert side["gross_per_trade"] == pytest.approx(
            round(row["net_profit"] / row["trades_count"], 2), abs=0.01
        )

    # the monthly table: a month with an unknown charge has no net total
    for m in daily["insights"]["monthly"]:
        assert m["trades_total"] >= m["trades"]
        assert (m["net"] is None) is (m["trades"] < m["trades_total"])

    # the daily net series: a day with an unknown charge is None, never 0
    net_days = {p["date"]: p["pnl"] for p in daily["daily_pnl_net"]}
    assert net_days[UNKNOWN_DAY] is None
    assert net_days[DAY] == pytest.approx(1570.32, abs=0.01)


def test_recorded_day_gives_one_net_on_every_table(paper_db):
    daily = _ok(svc.get_daily_performance(None, "custom", start=DAY, end=DAY))
    compare = _ok(svc.get_strategy_comparison("custom", start=DAY, end=DAY))
    # the 2026-12-09 baseline
    assert (daily["net_profit"], daily["est_costs"], daily["net_after_costs"]) == (
        8688.0,
        7117.68,
        1570.32,
    )
    assert daily["trades_count"] == 88 and daily["charges_basis"] == "recorded"
    assert daily["expectancy"] == pytest.approx(1570.32 / 88, abs=0.01)
    assert daily["max_drawdown"] is not None

    p = compare["portfolio"]
    assert p["charges_known"] is True and p["net"] == pytest.approx(1570.32, abs=0.01)
    assert p["gross"] == 8688.0 and p["trades"] == p["net_trades"] == 88
    assert sum(c["net"] for c in compare["contribution"]) == pytest.approx(1570.32, abs=0.02)

    sides = {r["strategy"]: r["sandbox"] for r in compare["mode_comparison"]["rows"]}
    assert sum(r["net_after_costs"] for r in compare["strategies"]) == pytest.approx(
        1570.32, abs=0.02
    )
    for row in compare["strategies"]:
        # Section 6 net per trade reconciles with its own Net P&L and Trades columns
        assert row["net_per_trade"] == round(row["net_after_costs"] / row["trades_count"], 2)
        assert row["charges_known"] is True
        # the Sandbox versus Live table shows the same net for the same strategy and day
        assert sides[row["strategy"]]["net_pnl"] == row["net_after_costs"]
        assert sides[row["strategy"]]["charges_known"] is True
        # the edge check keeps its own basis and count, separate from net per trade
        assert row["edge_trades_total"] == row["trades_count"]
        assert row["edge_trades"] <= row["trades_count"]


def test_net_per_trade_is_not_the_assessed_mean_when_trades_are_left_out(paper_db):
    compare = _ok(svc.get_strategy_comparison("custom", start=DAY, end=DAY))
    partial = [r for r in compare["strategies"] if r["edge_trades"] < r["trades_count"]]
    assert partial, "the fixture day has strategies whose trades are partly left out of the verdict"
    for row in partial:
        assert row["net_per_trade"] == round(row["net_after_costs"] / row["trades_count"], 2)


def test_comparison_extras_rule_on_synthetic_legs():
    known = {"strategy": "A", "trade_date": DAY, "realized_pnl": 100.0, "cost": 10.0}
    unknown = {"strategy": "B", "trade_date": DAY, "realized_pnl": -50.0, "cost": None}
    out = comparison_extras({"A": [known], "B": [unknown]}, [DAY], {}, {})
    assert out["portfolio"]["net"] is None and out["portfolio"]["gross"] == 50.0
    by = {c["strategy"]: c for c in out["contribution"]}
    assert by["A"]["net"] == 90.0 and by["B"]["net"] is None
    assert by["B"]["net"] != 0.0 and by["A"]["share_of_net_pct"] is None
    assert out["per_strategy"]["B"]["net_profit_factor"] is None
    both_known = comparison_extras({"A": [known], "B": [dict(unknown, cost=5.0)]}, [DAY], {}, {})
    assert both_known["portfolio"]["net"] == 35.0 and both_known["portfolio"]["charges_known"]
    assert charges_complete([]) is True  # no trades: a genuine zero, nothing unknown


# ------------------------------------------------ verified zero and no-trade days


def test_no_trade_day_is_a_genuine_zero_and_an_empty_scope_has_no_unknown():
    daily = [{"date": DAY, "pnl": 0.0}]
    assert net_daily_pnl(daily, []) == [{"date": DAY, "pnl": 0.0}]
    assert pm.expectancy([])["unavailable_reason"] == "no completed trades"
    assert pm.expectancy([12.5, -2.5])["value"] == 5.0
    leg = {
        "strategy": "A",
        "trade_date": DAY,
        "realized_pnl": 100.0,
        "entry_price": 100.0,
        "exit_price": 110.0,
        "closed_quantity": 10.0,
        "broker": "sandbox",
        "source": "fill-derived",
        "charges": None,
        "charges_source": "none",
    }
    # a recorded 0 is not a verified zero (D2): it stays unknown and the net is withheld
    assert summarize_costs([leg])["net_after_costs"] is None
    recorded = dict(leg, charges=12.5, charges_source="sandbox_recorded")
    assert summarize_costs([recorded])["net_after_costs"] == 87.5


# ------------------------------------------------ CSV export


def test_csv_export_leaves_an_unknown_net_empty_never_zero(paper_db):
    status, _ = _get("/api/strategy-pnl/daily?period=all")
    assert status == 200
    app = Flask(__name__)
    app.secret_key = "t"
    import blueprints.auth as auth_bp_module
    import blueprints.strategy_pnl as strategy_pnl_module

    app.register_blueprint(strategy_pnl_module.strategy_pnl_bp)
    app.register_blueprint(auth_bp_module.auth_bp)
    with app.test_client() as client:
        with client.session_transaction() as s:
            s.update(user="u", logged_in=True, login_time="2026-01-01T09:00:00+05:30")
        r = client.get(
            f"/api/strategy-pnl/trades/export?period=custom&start={UNKNOWN_DAY}&end={DAY}"
        )
    assert r.status_code == 200
    rows = list(csv.DictReader(io.StringIO(r.get_data(as_text=True))))
    unknown = [x for x in rows if x["charges_basis"] == "unknown"]
    recorded = [x for x in rows if x["charges_basis"] == "recorded"]
    assert unknown and recorded
    assert all(x["est_cost"] == "" and x["net_pnl"] == "" for x in unknown)
    for x in recorded:
        assert float(x["net_pnl"]) == pytest.approx(
            float(x["realized_pnl"]) - float(x["est_cost"]), abs=0.01
        )
    day = [x for x in recorded if x["trade_date"] == DAY]
    assert len(day) == 88
    assert sum(float(x["closed_quantity"]) for x in day) == 12617.0
    assert sum(float(x["realized_pnl"]) for x in day) == pytest.approx(8688.0, abs=0.01)
    assert sum(float(x["est_cost"]) for x in day) == pytest.approx(7117.68, abs=0.01)
    assert with_export_fields([])[:1] == []


# ------------------------------------------------ Daily Workflow figure = Performance figure


def test_close_day_figure_is_the_performance_page_figure(paper_db):
    for day in (DAY, UNKNOWN_DAY):
        lines = pvf.performance_page_lines(day, "analyze", Path(str(paper_db)))
        total = next(x for x in lines if x.startswith("ALL STRATEGIES"))
        page = _ok(svc.get_daily_performance(None, "custom", start=day, end=day))
        assert lines[0].startswith("source Sandbox fills")
        if page["net_after_costs"] is None:
            assert total.endswith("net withheld") and "charges unknown" in total
        else:
            net = float(total.rsplit("net", 1)[1].replace(",", ""))
            assert net == page["net_after_costs"]
            charges = float(total.split("charges", 1)[1].split("(")[0].replace(",", ""))
            assert charges == page["est_costs"]
    report_text = pvf.Result(day=DAY, mode="analyze", performance_page=["x"]).report()
    assert "Performance page figure" in report_text


# ------------------------------------------------ weekly report text


def test_weekly_report_withholds_a_net_with_an_unknown_charge(monkeypatch, tmp_path):
    import services.strategy_trade_enrichment as ste

    trades = [
        {
            "strategy": "ALPHA",
            "symbol": "AAA",
            "exchange": "NSE",
            "product": "MIS",
            "mode": "analyze",
            "direction": "LONG",
            "closed_quantity": 10.0,
            "entry_price": 100.0,
            "exit_price": 90.0,
            "realized_pnl": -100.0,
            "trade_date": DAY,
            "opened_at": f"{DAY}T10:00:00",
            "closed_at": f"{DAY}T11:00:00",
        }
    ]
    monkeypatch.setattr(
        ste,
        "enrich_trades",
        lambda rows, *a, **k: [dict(r, cost=None, r_multiple=None) for r in rows],
    )
    w = report._window_stats(trades, [DAY], tmp_path / "none.db")
    assert w["net"] is None and w["charges"] is None and w["expectancy_net"] is None
    d = {
        "status": "ok",
        "mode": "paper",
        "floor": DAY,
        "cutoff": DAY,
        "recent_days": [DAY],
        "inactive": [],
        "strategies": {
            "ALPHA": {"windows": {"recent": w}, "own_sessions": 1, "trend": "n/a", "exits": []}
        },
    }
    text = report._summary(d) + report._comparison(d) + "".join(report._issues(d))
    assert f"<b>ALPHA</b></td><td>1</td><td>{report.NET_NA}</td>" in text
    assert "Total net P&amp;L" in text and f"{report.NET_NA} for 1 of 1 strategies" in text
    assert "paper" not in text.lower()


# ------------------------------------------------ optional: a copy of the real sandbox.db

DB_COPY = os.environ.get("OPENALGO_LIMITED_DB_COPY")
needs_copy = pytest.mark.skipif(not DB_COPY or not Path(DB_COPY).exists(), reason="no DB copy")


@needs_copy
def test_real_copy_baseline_is_login_independent_and_matches_the_close_day_figure(monkeypatch):
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{DB_COPY}")
    monkeypatch.setenv(FLAG, "true")
    fa._page_cache.clear()
    bodies = []
    for broker in (None, "zerodha"):
        app = Flask(__name__)
        app.secret_key = "t"
        with app.test_request_context("/"):
            if broker:
                session["broker"] = broker
            bodies.append(_ok(svc.get_daily_performance(None, "custom", start=DAY, end=DAY)))
    a, b = bodies
    for body in bodies:
        assert (body["net_profit"], body["est_costs"], body["net_after_costs"]) == (
            8688.0,
            7117.68,
            1570.32,
        )
        assert body["trades_count"] == 88
        assert sum(float(t["closed_quantity"]) for t in body["trades"]) == 12617.0
    assert a["net_after_costs"] == b["net_after_costs"]
    lines = pvf.performance_page_lines("2026-12-14", "analyze", Path(str(DB_COPY)))
    assert any(x.startswith("ALL STRATEGIES") and x.endswith("-17,471.69") for x in lines)
    full_daily = _ok(svc.get_daily_performance(None, "all"))
    (december,) = [m for m in full_daily["insights"]["monthly"] if m["month"] == "2026-12"]
    assert december["net"] is None and december["trades"] < december["trades_total"]
    full = _ok(svc.get_strategy_comparison("all"))
    assert full["portfolio"]["net"] is None
    assert all(c["net"] != 0.0 for c in full["contribution"])
