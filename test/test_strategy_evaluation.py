"""Strategy Evaluation Score: pure scorer, input builder and timeout-rate reader.

Expected values are worked out by hand in each test from the rules in the spec, never by
calling a helper of the module under test.

Run with: PYTHONPATH=. uv run pytest test/test_strategy_evaluation.py -q -p no:cacheprovider
"""

import re
import sqlite3

import pytest

from services.strategy_evaluation import build_inputs, evaluate_strategy
from services.strategy_trade_enrichment import timeout_rate

WINDOW = {"start": "2026-10-01", "end": "2026-11-30", "label": "all", "short": False}


def base(**over):
    """Inputs that earn all 100 points in Sandbox."""
    m = {
        "trades": 100,
        "own_sessions": 60,
        "gross": 1200.0,
        "net": 1000.0,
        "net_profit_factor": 2.5,
        "edge_verdict": "positive_supported",
        "charges_pct_of_gross": 5.0,
        "recovery_factor": 4.0,
        "max_consecutive_losing_days": 1,
        "avg_loss_r": 0.8,
        "r_coverage": 1.0,
        "profitable_day_share_pct": 70.0,
        "net_ex_best_day": 500.0,
        "net_expectancy_last20": 10.0,
        "adverse_slippage_bps": 1.0,
        "slippage_coverage": 1.0,
        "timeout_rate": 0.0,
        "execution_issue_rows": 0,
        "data_flag_share_pct": 0.0,
    }
    m.update(over)
    return m


def run(mode="analyze", **over):
    return evaluate_strategy(base(**over), mode, strategy="T", window=WINDOW)


def sub(result, name):
    for c in result["components"]:
        for s in c["sub_inputs"]:
            if s["name"] == name:
                return s
    raise KeyError(name)


def comp(result, name):
    return next(c for c in result["components"] if c["name"] == name)


def test_full_marks_is_strong_with_no_caps():
    r = run()
    assert r["total"] == 100
    assert r["verdict"] == "Strong"
    assert r["caps"] == []
    assert r["basis"] == "net after estimated charges"
    assert r["sample"] == {"trades": 100, "own_sessions": 60, "window": WINDOW}


# ---- band edges: (value, expected points). Fractions 0 / 0.4 / 0.75 / 1.0 of the max.
@pytest.mark.parametrize(
    "value,points",
    [(0.99, 0), (1.0, 6.0), (1.29, 6.0), (1.3, 11.25), (2.0, 11.25), (2.01, 15.0)],
)
def test_net_profit_factor_edges(value, points):
    assert sub(run(net_profit_factor=value), "net_profit_factor")["points"] == points


@pytest.mark.parametrize(
    "value,points",
    [(9.99, 5.0), (10.0, 3.75), (19.99, 3.75), (20.0, 2.0), (30.0, 2.0), (30.01, 0)],
)
def test_charges_share_edges(value, points):
    assert sub(run(charges_pct_of_gross=value), "charges_share")["points"] == points


def test_charges_share_zero_when_gross_not_positive():
    s = sub(run(gross=0.0, charges_pct_of_gross=None), "charges_share")
    assert s["available"] and s["points"] == 0


@pytest.mark.parametrize(
    "verdict,net,points",
    [
        ("positive_supported", 100, 10),
        ("positive_inconclusive", 100, 6),
        ("insufficient_sample", 100, 3),
        ("insufficient_sample", -1, 0),
        ("insufficient_sample", 0, 0),
        ("negative", 100, 0),
        ("inconclusive", 100, 0),
    ],
)
def test_edge_check_points(verdict, net, points):
    assert sub(run(edge_verdict=verdict, net=net), "edge_check")["points"] == points


@pytest.mark.parametrize(
    "value,points",
    [(0.99, 0), (1.0, 4.0), (1.99, 4.0), (2.0, 7.5), (3.0, 7.5), (3.01, 10.0)],
)
def test_recovery_factor_edges(value, points):
    assert sub(run(recovery_factor=value), "recovery_factor")["points"] == points


def test_recovery_factor_zero_when_net_not_positive():
    assert sub(run(net=0.0), "recovery_factor")["points"] == 0
    assert sub(run(net=-5.0), "recovery_factor")["points"] == 0


@pytest.mark.parametrize("days,points", [(0, 7), (2, 7), (3, 4), (4, 4), (5, 0), (9, 0)])
def test_consecutive_losing_days(days, points):
    assert sub(run(max_consecutive_losing_days=days), "consecutive_losing_days")["points"] == points


@pytest.mark.parametrize(
    "avg,points",
    [(0.5, 8), (1.0, 8), (1.01, 5), (1.25, 5), (1.26, 2), (1.5, 2), (1.51, 0)],
)
def test_avg_loss_r_edges(avg, points):
    assert sub(run(avg_loss_r=avg), "avg_loss_r")["points"] == points


def test_avg_loss_r_needs_80_pct_r_coverage():
    assert sub(run(r_coverage=0.79), "avg_loss_r")["available"] is False
    assert sub(run(r_coverage=0.8), "avg_loss_r")["available"] is True


@pytest.mark.parametrize(
    "share,points", [(60.0, 8), (59.9, 6), (50.0, 6), (49.9, 3), (40.0, 3), (39.9, 0)]
)
def test_profitable_day_share_edges(share, points):
    assert sub(run(profitable_day_share_pct=share), "profitable_day_share")["points"] == points


def test_positive_after_best_day_removed():
    assert sub(run(net_ex_best_day=0.01), "positive_ex_best_day")["points"] == 6
    assert sub(run(net_ex_best_day=0.0), "positive_ex_best_day")["points"] == 0
    assert sub(run(net_ex_best_day=-3.0), "positive_ex_best_day")["points"] == 0


def test_latest_20_expectancy():
    assert sub(run(net_expectancy_last20=0.5), "net_expectancy_last20")["points"] == 6
    assert sub(run(net_expectancy_last20=0.0), "net_expectancy_last20")["points"] == 0
    assert sub(run(net_expectancy_last20=None), "net_expectancy_last20")["available"] is False


@pytest.mark.parametrize(
    "bps,points", [(0.0, 5), (3.0, 5), (3.01, 3), (8.0, 3), (8.01, 1), (15.0, 1), (15.01, 0)]
)
def test_adverse_slippage_edges(bps, points):
    assert sub(run(adverse_slippage_bps=bps), "entry_slippage")["points"] == points


def test_slippage_needs_80_pct_coverage():
    assert sub(run(slippage_coverage=0.79), "entry_slippage")["available"] is False
    assert sub(run(slippage_coverage=0.80), "entry_slippage")["available"] is True


@pytest.mark.parametrize(
    "rate,points", [(0.0, 5), (0.001, 3), (0.02, 3), (0.0201, 1), (0.05, 1), (0.0501, 0)]
)
def test_timeout_rate_edges(rate, points):
    assert sub(run(timeout_rate=rate), "timeout_rate")["points"] == points


def test_timeout_unavailable_when_not_read():
    assert sub(run(timeout_rate=None), "timeout_rate")["available"] is False


@pytest.mark.parametrize(
    "share,points", [(0.0, 5), (0.01, 3), (2.0, 3), (2.01, 1), (5.0, 1), (5.01, 0)]
)
def test_data_flag_share_edges(share, points):
    assert sub(run(data_flag_share_pct=share), "data_flag_share")["points"] == points


@pytest.mark.parametrize(
    "trades,points",
    [(10, 1), (19, 1), (20, 2), (29, 2), (30, 3), (49, 3), (50, 4), (99, 4), (100, 5), (400, 5)],
)
def test_evidence_trades_edges(trades, points):
    assert sub(run(trades=trades), "trades")["points"] == points


@pytest.mark.parametrize(
    "sessions,points",
    [(0, 0), (9, 0), (10, 2), (19, 2), (20, 4), (59, 4), (60, 5), (200, 5)],
)
def test_evidence_sessions_edges(sessions, points):
    assert sub(run(own_sessions=sessions), "own_sessions")["points"] == points


# ---- sample size rules
def test_nine_trades_is_not_assessed_but_keeps_sample():
    r = run(trades=9, own_sessions=3)
    assert r["total"] is None
    assert r["verdict"] == "Not assessed"
    assert r["components"] == []
    assert r["sample"]["trades"] == 9 and r["sample"]["own_sessions"] == 3
    assert "not assessed" in r["assessment"]


@pytest.mark.parametrize("trades", [10, 19])
def test_ten_to_nineteen_trades_low_confidence_capped_at_mixed(trades):
    r = run(trades=trades)
    assert r["total"] is not None
    assert r["confidence"] == "Low"
    assert r["verdict"] == "Mixed"
    assert "low_confidence" in r["cap_codes"]
    assert any("fewer than 20 trades" in w for w in r["warnings"])


def test_twenty_trades_is_not_low_confidence():
    r = run(trades=20)
    assert "low_confidence" not in r["cap_codes"]
    assert r["confidence"] != "Low"


def test_nineteen_sessions_caps_at_promising_with_wording():
    r = run(own_sessions=19)
    assert r["verdict"] == "Promising"
    assert "fewer than 20 sessions (19)" in r["assessment"]
    assert "few_sessions" in r["cap_codes"]


def test_twenty_sessions_not_capped():
    r = run(own_sessions=20)
    assert "few_sessions" not in r["cap_codes"]
    assert r["verdict"] == "Strong"


def test_strong_needs_30_trades():
    low = run(trades=29)
    assert low["score_verdict"] == "Strong" and low["verdict"] == "Promising"
    assert run(trades=30)["verdict"] == "Strong"


# ---- rescaling and Not assessed components
def test_missing_sub_input_rescales_component():
    # slippage unavailable: execution has 10 of 15 available, 5 + 5 = 10 earned -> 15 of 15.
    r = run(slippage_coverage=0.1)
    e = comp(r, "execution")
    assert e["status"] == "rescaled" and e["available_points"] == 10
    assert e["points"] == 15.0
    # same, with a 3-point flag share: earned 5 + 3 = 8 of 10 -> 12.0
    r = run(slippage_coverage=0.1, data_flag_share_pct=1.0)
    assert comp(r, "execution")["points"] == 12.0
    assert r["total"] == 97


def test_component_at_exactly_half_is_rescaled_not_dropped():
    # no profit factor: profitability has 15 of 30 available; 10 + 5 earned -> 30
    r = run(net_profit_factor=None)
    p = comp(r, "profitability")
    assert p["status"] == "rescaled" and p["points"] == 30.0
    assert "component_not_assessed" not in r["cap_codes"]


def test_component_under_half_is_not_assessed_and_caps_verdict():
    # slippage and time-outs both missing: 5 of 15 available (33 pct) -> not assessed, 0 pts
    r = run(slippage_coverage=0.0, timeout_rate=None)
    e = comp(r, "execution")
    assert e["status"] == "not_assessed" and e["points"] == 0.0
    assert r["total"] == 85  # 100 - 15
    assert r["score_verdict"] == "Strong" and r["verdict"] == "Mixed"
    assert "component_not_assessed" in r["cap_codes"]


# ---- guardrails: each holds the verdict at Mixed and leaves the points alone
@pytest.mark.parametrize(
    "over,code,total",
    [
        ({"execution_issue_rows": 1}, "execution_issue", 100),
        ({"data_flag_share_pct": 10.01}, "data_flags", 95),
        ({"timeout_rate": 0.0501}, "timeouts", 95),
        ({"adverse_slippage_bps": 15.01}, "slippage", 95),
    ],
)
def test_guardrail_caps(over, code, total):
    r = run(**over)
    assert r["total"] == total
    assert r["verdict"] == "Mixed" and r["score_verdict"] == "Strong"
    assert code in r["cap_codes"]
    assert len(r["caps"]) == len(r["cap_codes"])


@pytest.mark.parametrize(
    "over",
    [{"data_flag_share_pct": 10.0}, {"timeout_rate": 0.05}, {"adverse_slippage_bps": 15.0}],
)
def test_guardrails_do_not_fire_at_the_limit(over):
    assert run(**over)["cap_codes"] == []


def test_net_negative_caps_verdict_and_leaves_points_alone():
    # Net -5: recovery scores 0 by rule (10 pts lost); every other point is untouched.
    r = run(net=-5.0)
    assert r["total"] == 90
    assert r["score_verdict"] == "Strong" and r["verdict"] == "Mixed"
    assert "net_not_positive" in r["cap_codes"]
    assert "not a promotion candidate for this period" in r["assessment"]


def test_net_zero_is_capped_too():
    assert "net_not_positive" in run(net=0.0)["cap_codes"]


def test_cap_never_lifts_a_weak_score():
    r = run(
        net=-5.0,
        net_profit_factor=0.8,
        edge_verdict="negative",
        profitable_day_share_pct=30.0,
        max_consecutive_losing_days=6,
        avg_loss_r=2.0,
        net_ex_best_day=-1.0,
        net_expectancy_last20=-1.0,
    )
    assert r["total"] < 50 and r["verdict"] == "Weak"


def test_live_is_always_capped_at_mixed_and_flags_execution_unverified():
    r = run("live")
    assert r["total"] == 100
    assert r["verdict"] == "Mixed" and r["score_verdict"] == "Strong"
    assert "Live data not yet verified against broker records" in " ".join(r["caps"])
    execution = comp(r, "execution")["sub_inputs"]
    assert all(s["unverified"] for s in execution)
    assert not any(s.get("unverified") for s in comp(r, "profitability")["sub_inputs"])
    assert r["mode_label"] == "Live"


def test_sandbox_has_no_unverified_flag_or_live_cap():
    r = run("analyze")
    assert not any(s.get("unverified") for s in comp(r, "execution")["sub_inputs"])
    assert "live_unverified" not in r["cap_codes"]
    assert r["mode_label"] == "Sandbox"


_POOR_PF = {"net_profit_factor": 0.5}  # -15
_NO_EDGE = {"edge_verdict": "negative"}  # -10
_POOR_RECOVERY = {"recovery_factor": 0.5}  # -10
_LOSING_DAYS = {"max_consecutive_losing_days": 6}  # -7
_BIG_LOSS_R = {"avg_loss_r": 2.0}  # -8
_FLAGS_6PCT = {"data_flag_share_pct": 6.0}  # -5, under the 10 pct cap
_FIFTY_TRADES = {"trades": 50}  # evidence 5 -> 4, -1


@pytest.mark.parametrize(
    "parts,total,verdict",
    [
        ([_POOR_PF, _FLAGS_6PCT], 80, "Strong"),
        ([_POOR_PF, _FLAGS_6PCT, _FIFTY_TRADES], 79, "Promising"),
        ([_POOR_PF, _NO_EDGE, _POOR_RECOVERY], 65, "Promising"),
        ([_POOR_PF, _NO_EDGE, _POOR_RECOVERY, _FIFTY_TRADES], 64, "Mixed"),
        ([_POOR_PF, _NO_EDGE, _POOR_RECOVERY, _LOSING_DAYS, _BIG_LOSS_R], 50, "Mixed"),
        (
            [_POOR_PF, _NO_EDGE, _POOR_RECOVERY, _LOSING_DAYS, _BIG_LOSS_R, _FIFTY_TRADES],
            49,
            "Weak",
        ),
    ],
)
def test_verdict_band_edges(parts, total, verdict):
    over = {}
    for part in parts:
        over.update(part)
    r = run(**over)
    assert r["total"] == total
    assert r["score_verdict"] == verdict


# ---- text
def test_assessment_never_uses_forbidden_words():
    for r in (run(), run("live"), run(net=-1.0), run(trades=9), run(own_sessions=3)):
        text = r["assessment"] + " ".join(r["caps"] + r["strengths"] + r["concerns"])
        assert not re.search(r"\barm(ed|ing|s)?\b", text, re.I)
        assert "paper" not in text.lower()
        assert all(ord(ch) < 128 for ch in text)


def test_strengths_and_concerns_come_from_the_data():
    r = run(net_profit_factor=0.5, charges_pct_of_gross=40.0)
    assert any(s.startswith("Net profit factor: 0.50") for s in r["concerns"])
    assert any(s.startswith("Recovery factor: 4.00") for s in r["strengths"])


# ---- build_inputs against hand-worked numbers
def _t(day, pnl, cost, net_r, closed, flag=None):
    return {
        "strategy": "T",
        "symbol": "X",
        "trade_date": day,
        "opened_at": f"{day} 09:30:00",
        "closed_at": f"{day} {closed}",
        "direction": "LONG",
        "entry_price": 100.0,
        "closed_quantity": 1,
        "realized_pnl": pnl,
        "cost": cost,
        "net_r_multiple": net_r,
        "entry_slippage": None,
        "data_flag": flag,
    }


def test_build_inputs_matches_hand_calculation():
    days = ["2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08", "2026-10-09"]
    trades = [
        _t(days[0], 300.0, 10.0, 1.5, "10:00:00"),  # net 290
        _t(days[0], -100.0, 10.0, -0.8, "11:00:00"),  # net -110
        _t(days[1], -200.0, 10.0, -1.2, "10:00:00"),  # net -210
        _t(days[2], -50.0, 10.0, -0.4, "10:00:00"),  # net -60
        _t(days[3], 500.0, 20.0, 2.0, "10:00:00"),  # net 480
        _t(days[4], 100.0, 10.0, None, "10:00:00", flag="missing_entry_time"),  # net 90
    ]
    edge = {"edge_verdict": "positive_inconclusive"}
    to = {"available": True, "timeouts": 1, "success": 19, "rate": 0.05, "execution_issue_rows": 2}
    m = build_inputs(trades, days, edge, to)
    # daily nets 180, -210, -60, 480, 90; total 480; gross 550; charges 70
    assert m["trades"] == 6 and m["own_sessions"] == 5
    assert m["gross"] == 550.0 and m["net"] == pytest.approx(480.0)
    assert m["net_profit_factor"] == pytest.approx(860 / 380)
    assert m["charges_pct_of_gross"] == pytest.approx(100 * 70 / 550, abs=0.01)
    assert m["max_consecutive_losing_days"] == 2  # days 2 and 3
    assert m["profitable_day_share_pct"] == pytest.approx(60.0)
    assert m["net_ex_best_day"] == pytest.approx(0.0)  # 480 - best day 480
    assert m["recovery_factor"] == pytest.approx(480 / 270, abs=0.01)  # peak 180, trough -90
    assert m["avg_loss_r"] == pytest.approx((0.8 + 1.2 + 0.4) / 3)
    assert m["r_coverage"] == pytest.approx(5 / 6)
    assert m["net_expectancy_last20"] is None  # fewer than 20 trades
    assert m["slippage_coverage"] == pytest.approx(0.0)  # none of the 5 reliable trades matched
    assert m["data_flag_share_pct"] == pytest.approx(100 / 6)
    assert m["timeout_rate"] == 0.05 and m["execution_issue_rows"] == 2
    assert m["edge_verdict"] == "positive_inconclusive"


def test_build_inputs_without_signal_db_leaves_time_out_inputs_empty():
    days = ["2026-10-05"]
    m = build_inputs([_t(days[0], 100.0, 0.0, None, "10:00:00")], days, None, {"available": False})
    assert m["timeout_rate"] is None and m["execution_issue_rows"] is None
    assert m["edge_verdict"] is None


# ---- timeout_rate on a real temp trades.db
def _make_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE trades (strategy TEXT, status TEXT, trade_mode TEXT, "
        "executed_at TEXT, data_quality TEXT)"
    )
    conn.executemany("INSERT INTO trades VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_timeout_rate_counts_by_strategy_mode_and_inclusive_dates(tmp_path):
    db = tmp_path / "trades.db"
    rows = [
        ("S", "SUCCESS", "analyze", "2026-10-04T23:59:59", None),  # before window
        ("S", "TIMEOUT", "analyze", "2026-10-04T23:59:59", None),  # before window
        ("S", "SUCCESS", "analyze", "2026-10-05T00:00:00", None),  # first instant, in
        ("S", "SUCCESS", "analyze", "2026-10-06T10:00:00", "execution_issue"),
        ("S", "SUCCESS", "analyze", "2026-10-07T23:59:59.9", None),  # last day, in
        ("S", "TIMEOUT", "analyze", "2026-10-07T15:00:00", None),
        ("S", "DECLINED", "analyze", "2026-10-06T10:00:00", None),  # not in the rate
        ("S", "TIMEOUT", "analyze", "2026-10-08T00:00:00", None),  # after window
        ("S", "TIMEOUT", "live", "2026-10-06T10:00:00", None),  # other mode
        ("OTHER", "TIMEOUT", "analyze", "2026-10-06T10:00:00", None),  # other strategy
    ]
    _make_db(db, rows)
    r = timeout_rate("S", "analyze", "2026-10-05", "2026-10-07", db_path=db)
    assert r["available"] is True
    assert (r["timeouts"], r["success"]) == (1, 3)
    assert r["rate"] == pytest.approx(0.25)
    assert r["execution_issue_rows"] == 1
    live = timeout_rate("S", "live", "2026-10-05", "2026-10-07", db_path=db)
    assert (live["timeouts"], live["success"], live["rate"]) == (1, 0, 1.0)


def test_timeout_rate_no_attempts_has_no_rate(tmp_path):
    db = tmp_path / "trades.db"
    _make_db(db, [("S", "DECLINED", "analyze", "2026-10-05T10:00:00", None)])
    r = timeout_rate("S", "analyze", "2026-10-05", "2026-10-05", db_path=db)
    assert r["available"] is True and r["rate"] is None and r["timeouts"] == 0


def test_timeout_rate_unavailable_when_file_or_table_missing(tmp_path):
    missing = timeout_rate("S", "analyze", "2026-10-05", "2026-10-07", db_path=tmp_path / "no.db")
    assert missing["available"] is False and missing["rate"] is None
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    r = timeout_rate("S", "analyze", "2026-10-05", "2026-10-07", db_path=empty)
    assert r["available"] is False and r["timeouts"] is None


def test_timeout_rate_leaves_the_file_unchanged_and_unlocked(tmp_path):
    db = tmp_path / "trades.db"
    _make_db(db, [("S", "SUCCESS", "analyze", "2026-10-05T10:00:00", None)])
    before = db.read_bytes()
    timeout_rate("S", "analyze", "2026-10-05", "2026-10-05", db_path=db)
    assert db.read_bytes() == before
    conn = sqlite3.connect(db, timeout=0.1)  # a leaked reader would not block, but a lock would
    conn.execute("INSERT INTO trades VALUES ('S','SUCCESS','analyze','2026-10-06T10:00:00',NULL)")
    conn.commit()
    conn.close()
