"""Estimated-charge fallback (STRATEGY_PNL_ESTIMATE_UNKNOWN_CHARGES, default on).

A Sandbox fill with no recorded charge is priced from the typical Sandbox rate card
(fill_accounting.estimate_leg_charge). Three states stay apart: recorded (exact), estimated
typical (fallback) and unknown (cannot be priced). Switch off must reproduce the old behaviour.

    uv run pytest test/test_strategy_estimated_charges.py -q
"""

import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from test_fill_accounting_golden import _fixture_db

from services import fill_accounting as fa
from services import performance_stats as ps
from services import strategy_trade_enrichment as ste

SWITCH = fa.ESTIMATE_SWITCH
REPO = Path(__file__).resolve().parent.parent
SANDBOX_DB = REPO / "db" / "sandbox.db"


@pytest.fixture
def paper_db(tmp_path, monkeypatch):
    path = _fixture_db(tmp_path)
    monkeypatch.setenv("SANDBOX_DATABASE_URL", f"sqlite:///{path}")
    return path


# ---------------------------------------------------------------- estimate_leg_charge


def _r2(x):
    """Round half up to the paisa, as a contract note does (float noise guarded)."""
    return math.floor(x * 100 + 0.5 + 1e-7) / 100


def _reference_charge(exchange, product, side, qty, price):
    """Independent hand calculation of the equity rate card (floats, own rounding)."""
    value = qty * price
    intraday = product == "MIS"
    flat, pct = 20.0, (0.1 if intraday else 2.5)
    brokerage = _r2(min(flat, value * pct / 100))
    stt_rate = 0.025 if intraday and side == "SELL" else (0.1 if not intraday else 0.0)
    stt = math.floor(value * stt_rate / 100 + 0.5)
    txn = {"NSE": 0.00307, "BSE": 0.00375}[exchange]
    levy = 0.0001 if exchange == "NSE" else 0.0
    exch = _r2(value * (txn - levy) / 100) + _r2(value * levy / 100)
    sebi = _r2(value * 0.0001 / 100)
    stamp_rate = (0.003 if intraday else 0.015) if side == "BUY" else 0.0
    stamp = math.floor(value * stamp_rate / 100 + 0.5)
    gst = _r2((brokerage + exch + sebi) * 0.18)
    return brokerage + stt + exch + sebi + stamp + gst


@pytest.mark.parametrize(
    "exchange,product,side,qty,price",
    [
        ("NSE", "MIS", "SELL", 100, 500.0),
        ("NSE", "MIS", "BUY", 100, 500.0),
        ("NSE", "MIS", "BUY", 3, 120.5),  # brokerage by percent, below the flat cap
        ("NSE", "CNC", "BUY", 40, 2500.0),
        ("NSE", "CNC", "SELL", 40, 2500.0),
        ("BSE", "MIS", "SELL", 250, 61.3),
    ],
)
def test_estimate_leg_charge_matches_independent_reference(exchange, product, side, qty, price):
    e = {"exchange": exchange, "product": product, "side": side, "qty": qty, "price": price}
    e["symbol"] = "RELIANCE"  # ends in nothing option-like
    assert fa.estimate_leg_charge(e) == pytest.approx(
        _reference_charge(exchange, product, side, qty, price), abs=0.011
    )


def test_estimate_leg_charge_pinned_known_value():
    e = {"exchange": "NSE", "product": "MIS", "side": "SELL", "qty": 100, "price": 500.0}
    e["symbol"] = "SBIN"
    # 20.00 brokerage + 13 STT + 1.54 exchange + 0.05 SEBI + 3.89 GST, worked by hand
    assert fa.estimate_leg_charge(e) == pytest.approx(38.48, abs=1e-9)


@pytest.mark.parametrize(
    "bad",
    [
        {"exchange": "NFO", "product": "NRML", "side": "BUY", "qty": 75, "price": 100.0},
        {"exchange": "NSE", "product": "MIS", "side": "BUY", "qty": 0, "price": 100.0},
        {"exchange": "NSE", "product": "MIS", "side": "BUY", "qty": 10, "price": 0.0},
        {"exchange": "MCX", "product": "MIS", "side": "BUY", "qty": 1, "price": 5.0},
    ],
)
def test_estimate_leg_charge_unpriceable_is_none_never_zero(bad):
    assert fa.estimate_leg_charge(dict(bad, symbol="X")) is None


def test_estimate_parity_with_recorded_sandbox_charges_real_db():
    """Recorded fills from 2026-12-08 onward were priced by the same rate card: the estimate
    must reproduce them within a paisa each (stated tolerance 0.011 per fill)."""
    if not SANDBOX_DB.exists():
        pytest.skip("sandbox db absent")
    with closing(sqlite3.connect(f"file:{SANDBOX_DB}?mode=ro", uri=True)) as con:
        try:
            rows = con.execute(
                "SELECT symbol, exchange, product, action, quantity, price, total_charges "
                "FROM sandbox_trades WHERE trade_timestamp >= '2026-12-08' AND total_charges > 0"
            ).fetchall()
        except sqlite3.Error:
            pytest.skip("sandbox_trades unreadable")
    rows = [r for r in rows if r[1] in ("NSE", "BSE")]
    if not rows:
        pytest.skip("no recorded fills from 2026-12-08")
    worst = 0.0
    for sym, exch, prod, side, qty, price, rec in rows:
        est = fa.estimate_leg_charge(
            {
                "symbol": sym,
                "exchange": exch,
                "product": prod,
                "side": str(side).upper(),
                "qty": qty,
                "price": price,
            }
        )
        assert est is not None
        worst = max(worst, abs(est - float(rec)))
    assert worst <= 0.011


# ---------------------------------------------------------------- charge_kind


def test_charge_kind_three_separate_states():
    base = {"source": "fill-derived"}
    assert (
        ste.charge_kind(dict(base, charges=12.0, charges_source="sandbox_recorded")) == "recorded"
    )
    assert (
        ste.charge_kind(dict(base, charges=12.0, charges_source=fa.ESTIMATE_SOURCE))
        == "estimated_typical"
    )
    assert ste.charge_kind(dict(base, charges=None, charges_source="none")) == "unknown"
    # a broker schedule estimate stays its own kind
    assert ste.charge_kind(dict(base, charges=5.0, charges_source="schedule:x@1")) == "estimated"


# ---------------------------------------------------------------- legs and rows


def _rows(paper_db):
    return fa.page_closed_trades(paper_db)


def test_switch_on_prices_unknown_legs_and_keeps_recorded(monkeypatch, paper_db):
    monkeypatch.delenv(SWITCH, raising=False)  # default on
    rows = _rows(paper_db)
    est = [r for r in rows if r["charges_source"] == fa.ESTIMATE_SOURCE]
    rec = [r for r in rows if r["charges_source"] == "sandbox_recorded"]
    assert est and rec
    assert all(r["charges"] is not None and r["charges"] > 0 for r in est)
    # a leg with a recorded debit is never overwritten by an estimate
    monkeypatch.setenv(SWITCH, "false")
    old = {(r["closed_at"], r["symbol"], r["strategy"]): r for r in _rows(paper_db)}
    for r in rec:
        assert old[(r["closed_at"], r["symbol"], r["strategy"])]["charges"] == pytest.approx(
            r["charges"]
        )


def test_switch_off_reproduces_old_behaviour(monkeypatch, paper_db):
    monkeypatch.setenv(SWITCH, "off")
    rows = _rows(paper_db)
    assert not [r for r in rows if r["charges_source"] == fa.ESTIMATE_SOURCE]
    unknown = [r for r in rows if r["charges"] is None]
    assert unknown and all(r["charges_source"] == "none" for r in unknown)
    enriched = ste.enrich_trades(rows, "2026-09-01", "2026-12-31")
    assert all(t["cost"] is None for t in enriched if t["charges"] is None)
    assert {t["cost_basis"] for t in enriched} == {"recorded", "unknown"}
    assert ste.charges_basis(enriched)["charges_basis"] == "partial"
    assert ste.summarize_costs(rows)["net_after_costs"] is None


def test_switch_on_mixed_basis_and_net_populates(monkeypatch, paper_db):
    monkeypatch.delenv(SWITCH, raising=False)
    rows = _rows(paper_db)
    basis = ste.charges_basis(
        [dict(r, cost_basis=ste.charge_kind(r)) for r in rows]  # same input shape as enrich
    )
    assert basis["charges_basis"] == "mixed"
    assert basis["charges_exact_legs"] > 0 and basis["charges_typical_estimate_legs"] > 0
    assert basis["charges_unknown_legs"] == 0
    assert basis["charges_exact_legs"] + basis["charges_typical_estimate_legs"] == len(rows)
    assert basis["charges_include_estimate"] is True
    assert basis["charges_estimate_first_date"] <= basis["charges_estimate_last_date"]
    costs = ste.summarize_costs(rows)
    assert costs["net_after_costs"] is not None and costs["est_costs"] > 0
    # charges deducted exactly once
    gross = sum(r["realized_pnl"] for r in rows)
    assert costs["net_after_costs"] == pytest.approx(gross - costs["est_costs"], abs=0.02)
    assert costs["est_costs"] == pytest.approx(sum(r["charges"] for r in rows), abs=0.02)
    # net series and equity populate for every day
    enriched = ste.enrich_trades(rows, "2026-09-01", "2026-12-31")
    days = sorted({r["trade_date"] for r in rows})
    daily = ste.net_daily_pnl([{"date": d, "pnl": 0.0} for d in days], enriched)
    assert all(p["pnl"] is not None for p in daily)
    curve, cov = ste.net_equity_curve([{"date": d, "value": 0.0} for d in days], enriched)
    assert cov["covered"] == cov["total"] == len(rows)
    note = ste.typical_estimate_note(enriched)
    assert (
        note
        and "typical sandbox charge rates" in note["text"]
        and "actual may differ" in note["text"]
    )


def test_all_estimated_basis_is_estimated_typical_not_recorded(monkeypatch, paper_db):
    monkeypatch.delenv(SWITCH, raising=False)
    rows = [r for r in _rows(paper_db) if r["charges_source"] == fa.ESTIMATE_SOURCE]
    enriched = ste.enrich_trades(rows, "2026-09-01", "2026-12-31")
    assert ste.charges_basis(enriched)["charges_basis"] == "estimated_typical"


def test_leg_with_recorded_and_estimated_fills_counts_each_once():
    fills = {
        "a": {"qty": 10.0, "rec_charge": 4.0, "est_charge": None},
        "b": {"qty": 10.0, "rec_charge": None, "est_charge": 6.0},
    }
    links = [
        {"fill_ref": "a", "qty_used": 5.0},
        {"fill_ref": "b", "qty_used": 5.0},
    ]
    t = {"realized_pnl": 100.0}
    fa._price_leg_with_estimate(t, links, fills)
    assert t["charges_exact_part"] == pytest.approx(2.0)
    assert t["charges_estimated_part"] == pytest.approx(3.0)
    assert t["charges"] == pytest.approx(5.0)
    assert t["net"] == pytest.approx(95.0)
    assert t["charges_source"] == fa.ESTIMATE_SOURCE
    # a fill that can be neither recorded nor priced makes the leg unknown, never partial or 0
    fills["b"]["est_charge"] = None
    t2 = {"realized_pnl": 100.0}
    fa._price_leg_with_estimate(t2, links, fills)
    assert (t2["charges"], t2["net"], t2["charges_basis"]) == (None, None, "unknown")


# ---------------------------------------------------------------- preliminary metrics


def _ref_sharpe(pnl, capital):
    r = [x / capital for x in pnl]
    m = sum(r) / len(r)
    var = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    return None if var == 0 else m / math.sqrt(var) * math.sqrt(252)


def _ref_sortino(pnl, capital):
    r = [x / capital for x in pnl]
    m = sum(r) / len(r)
    dd = math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / len(r))
    return None if dd == 0 else m / dd * math.sqrt(252)


PNL = [120.0, -40.0, 75.5, -90.25, 33.0, 210.0, -15.0, 60.0]


def test_preliminary_ratios_match_reference_and_validated_stay_gated():
    out = ps.preliminary_ratios(np.array(PNL), 100_000)
    assert out["sharpe_preliminary"] == pytest.approx(_ref_sharpe(PNL, 100_000), abs=0.006)
    assert out["sortino_preliminary"] == pytest.approx(_ref_sortino(PNL, 100_000), abs=0.006)
    assert out["preliminary_sessions"] == 8
    assert out["preliminary_label"] == "Preliminary, 8 sessions, not evidence of an edge"
    summary = ps.risk_adjusted_summary(np.array(PNL), 100_000)
    assert summary["sharpe_ratio"] is None and summary["sortino_ratio"] is None  # still gated
    assert summary["sharpe_preliminary"] == out["sharpe_preliminary"]
    assert summary["ratio_warning"]


def test_preliminary_ratios_edge_cases_never_inf_or_nan():
    flat = ps.preliminary_ratios(np.array([5.0, 5.0, 5.0]), 100_000)
    assert flat["sharpe_preliminary"] is None and flat["sharpe_preliminary_reason"]
    one = ps.preliminary_ratios(np.array([5.0]), 100_000)
    assert one["sharpe_preliminary"] is None and "at least 2" in one["sharpe_preliminary_reason"]
    wins = ps.preliminary_ratios(np.array([1.0, 2.0, 3.0]), 100_000)
    assert wins["sharpe_preliminary"] is not None
    assert wins["sortino_preliminary"] is None and "downside" in wins["sortino_preliminary_reason"]
    nan = ps.preliminary_ratios(np.array([1.0, float("nan")]), 100_000)
    assert nan["sharpe_preliminary"] is None


def test_preliminary_ratios_capital_invariant():
    a = ps.preliminary_ratios(np.array(PNL), 100_000)
    b = ps.preliminary_ratios(np.array(PNL), 200_000)
    assert a["sharpe_preliminary"] == pytest.approx(b["sharpe_preliminary"], abs=0.006)


def _t_crit_95(df):
    from math import sqrt

    # independent: bisection on the Student t CDF by numeric integration
    def pdf(x):
        c = math.gamma((df + 1) / 2) / (sqrt(df * math.pi) * math.gamma(df / 2))
        return c * (1 + x * x / df) ** (-(df + 1) / 2)

    def cdf(x, n=4000):
        h = x / n
        return 0.5 + h * (pdf(0) / 2 + sum(pdf(i * h) for i in range(1, n)) + pdf(x) / 2)

    lo, hi = 0.0, 50.0
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if cdf(mid) < 0.975 else (lo, mid)
    return lo


def test_preliminary_edge_matches_reference():
    nets = [50.0, -20.0, 35.0, 80.0, -45.0, 10.0]
    days = ["d1", "d1", "d2", "d3", "d3", "d4"]
    out = ps.preliminary_edge(nets, days)
    n = len(nets)
    mean = sum(nets) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in nets) / (n - 1))
    se = sd / math.sqrt(n)
    crit = _t_crit_95(n - 1)
    assert out["expectancy_preliminary"] == pytest.approx(mean, abs=0.006)
    assert out["t_stat_preliminary"] == pytest.approx(mean / se, abs=0.006)
    lo, hi = out["expectancy_ci95_preliminary"]
    assert lo == pytest.approx(mean - crit * se, abs=0.02)
    assert hi == pytest.approx(mean + crit * se, abs=0.02)
    day_tot = [30.0, 35.0, 35.0, 10.0]
    dm = sum(day_tot) / 4
    dsd = math.sqrt(sum((x - dm) ** 2 for x in day_tot) / 3)
    assert out["day_t_stat_preliminary"] == pytest.approx(dm / (dsd / 2), abs=0.006)
    assert out["edge_preliminary_days"] == 4
    assert out["edge_preliminary_label"] == "Preliminary, 6 trades, not evidence of an edge"
    # the validated verdict is untouched
    assert ps.edge_stats(nets, trade_dates=days)["edge_verdict"] == "insufficient_sample"


def test_preliminary_edge_degenerate_samples():
    assert ps.preliminary_edge([5.0])["t_stat_preliminary"] is None
    assert "at least 2" in ps.preliminary_edge([5.0])["edge_preliminary_reason"]
    flat = ps.preliminary_edge([5.0, 5.0, 5.0])
    assert flat["t_stat_preliminary"] is None and flat["expectancy_preliminary"] == 5.0
    assert flat["edge_preliminary_reason"]
    assert ps.preliminary_edge([1.0, float("inf")])["expectancy_preliminary"] is None


def test_preliminary_calmar_and_drawdown():
    values = np.array(PNL)
    out = ps.net_drawdown(values, [f"d{i}" for i in range(len(values))], 100_000, PNL)
    assert out["calmar_ratio"] is None
    cum, peak, dd = 0.0, 0.0, 0.0
    for v in PNL:
        cum += v
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    want = sum(PNL) * 252 / (len(PNL) * abs(dd))
    assert out["calmar_ratio_preliminary"] == pytest.approx(want, abs=0.006)
    assert "Preliminary, 8 sessions" in out["calmar_preliminary_label"]
    no_dd = ps.net_drawdown(np.array([1.0, 2.0]), ["a", "b"], 100_000, [1.0, 2.0])
    assert no_dd["calmar_ratio_preliminary"] is None


def test_preliminary_correlation():
    a = np.array([1.0, -2.0, 3.0, 0.5, -1.0])
    b = np.array([2.0, -1.0, 2.5, 1.0, -0.5])
    out = ps.daily_correlation({"A": a, "B": b})
    assert out["matrix"][0][1] is None  # validated needs 20 sessions
    want = float(np.corrcoef(a, b)[0, 1])
    sx, sy = a - a.mean(), b - b.mean()
    ref = float((sx * sy).sum() / math.sqrt((sx**2).sum() * (sy**2).sum()))
    assert ref == pytest.approx(want)
    assert out["matrix_preliminary"][0][1] == pytest.approx(ref, abs=0.001)
    assert out["correlation_preliminary_label"].startswith("Preliminary, 5 sessions")
    short = ps.daily_correlation({"A": a[:2], "B": b[:2]})
    assert short["matrix_preliminary"] is None and short["correlation_preliminary_reason"]
    flat = ps.daily_correlation({"A": a, "B": np.ones(5)})
    assert flat["matrix_preliminary"][0][1] is None


def test_preliminary_correlation_reason_is_accurate():
    a = np.array([1.0, -2.0, 3.0, 0.5, -1.0])
    b = np.array([2.0, -1.0, 2.5, 1.0, -0.5])
    # too few sessions: the reason says so, not "flat"
    short = ps.daily_correlation({"A": a[:2], "B": b[:2]})
    assert "at least 3 sessions" in short["correlation_preliminary_reason"]
    assert "flat" not in short["correlation_preliminary_reason"]
    # every pair has spread: no reason at all
    ok = ps.daily_correlation({"A": a, "B": b})
    assert ok["matrix_preliminary"][0][1] is not None
    assert ok["correlation_preliminary_reason"] is None
    # a flat series: the reason names it
    flat = ps.daily_correlation({"A": a, "B": np.ones(5)})
    assert "flat series" in flat["correlation_preliminary_reason"]
    # unreadable values are not called flat
    bad = ps.daily_correlation({"A": a, "B": np.array([1.0, np.nan, 2.0, 3.0, 4.0])})
    assert "could not be read" in bad["correlation_preliminary_reason"]
    assert "flat" not in bad["correlation_preliminary_reason"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_risk_adjusted_summary_unreadable_input_keeps_preliminary_keys(bad):
    out = ps.risk_adjusted_summary(np.array([10.0, bad, -5.0]), 100000.0)
    assert out["sharpe_ratio"] is None and out["sortino_ratio"] is None
    for key in (
        "sharpe_preliminary",
        "sortino_preliminary",
        "sharpe_preliminary_reason",
        "sortino_preliminary_reason",
        "preliminary_sessions",
        "preliminary_label",
    ):
        assert key in out, key
    assert out["sharpe_preliminary"] is None and out["sortino_preliminary"] is None
    assert out["sharpe_preliminary_reason"]
    # the keys the comparison table indexes are all present on the normal path too
    good = ps.risk_adjusted_summary(np.array([10.0, 20.0, -5.0]), 100000.0)
    assert set(out) == set(good)


def test_policy_split_execution_estimate_shares_sum_to_whole(tmp_path):
    from fill_accounting_fixtures import at, derive_paper

    execs, d = derive_paper(
        tmp_path,
        [
            ("o1", "A", "INFY", "BUY", 10, 100, at(0)),
            ("o2", "B", "INFY", "BUY", 30, 101, at(1)),
            ("sq", "", "INFY", "SELL", 40, 102, at(5)),
        ],
        charges="sandbox_recorded_estimated",
    )
    assert (
        d["attributions"][next(e["exec_id"] for e in execs if e["order_id"] == "sq")]["reason"]
        == "policy_allocation"
    )
    sq = next(e for e in execs if e["order_id"] == "sq")
    whole = fa.estimate_leg_charge(sq)
    assert whole is not None and whole > 0
    parts = [f for f in d["inputs"]["strategy"] if f["parent"] == sq["exec_id"]]
    assert {f["account"].split("|", 1)[1] for f in parts} == {"A", "B"}
    assert sum(f["est_charge"] for f in parts) == pytest.approx(whole)
    # the whole-account fill carries the whole estimate once
    acct = [f for f in d["inputs"]["account"] if f["parent"] == sq["exec_id"]]
    assert len(acct) == 1 and acct[0]["est_charge"] == pytest.approx(whole)


def test_env_switch_default_on(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    assert fa.estimate_unknown_enabled() is True
    for off in ("0", "false", "No", "OFF"):
        monkeypatch.setenv(SWITCH, off)
        assert fa.estimate_unknown_enabled() is False
    monkeypatch.setenv(SWITCH, "true")
    assert fa.estimate_unknown_enabled() is True
    assert os.environ[SWITCH] == "true"
