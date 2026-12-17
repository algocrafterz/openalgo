"""Shared metrics layer (services/performance_metrics.py): expectancy, drawdown from zero,
and Calmar withheld below 60 sessions. Expected values are worked by hand.

    uv run pytest test/test_performance_metrics.py -q
"""

import pytest

from services import performance_metrics as pm

# Daily totals of these trades: day 1 = -100, day 2 = +30 (20 + 10), day 3 = -40, day 4 = +90.
TRADES = [
    {"date": "2026-12-01", "gross": -90.0, "net": -100.0},
    {"date": "2026-12-02", "gross": 25.0, "net": 20.0},
    {"date": "2026-12-02", "gross": 15.0, "net": 10.0},
    {"date": "2026-12-03", "gross": -35.0, "net": -40.0},
    {"date": "2026-12-04", "gross": 100.0, "net": 90.0},
]


def test_expectancy_is_the_mean_net_pnl_per_trade():
    # (-100 + 20 + 10 - 40 + 90) / 5 = -4.0
    e = pm.expectancy([t["net"] for t in TRADES])
    assert e["value"] == -4.0
    assert (e["sample_included"], e["sample_total"], e["basis"]) == (5, 5, "net")


def test_expectancy_counts_break_evens_in_the_mean_unlike_the_old_formula():
    nets = [50.0, 0.0, 0.0, -20.0]
    assert pm.expectancy(nets)["value"] == 7.5  # (50 + 0 + 0 - 20) / 4
    # The old formula, win_rate * avg_win - (1 - win_rate) * avg_loss, took every
    # non-winner as a loser: 0.25 * 50 - 0.75 * 20 = -2.5. That is the defect.
    old = 0.25 * 50.0 - 0.75 * 20.0
    assert old == -2.5


def test_expectancy_is_withheld_when_a_net_is_unknown_and_shows_the_counts():
    # A mean over the known subset (30.0 before) is not the period's net per
    # trade, and counting the unknown as 0 ((100 - 40 + 0 + 0) / 4) is wrong too: withheld.
    e = pm.expectancy([100.0, None, -40.0, None])
    assert e["value"] is None
    assert (e["sample_included"], e["sample_total"]) == (2, 4)
    assert e["unavailable_reason"] == "charges are unknown for 2 of 4 trades"
    assert pm.expectancy([100.0, -40.0])["value"] == 30.0


def test_expectancy_has_no_value_when_no_trade_has_a_net():
    e = pm.expectancy([None, None])
    assert e["value"] is None and e["sample_included"] == 0 and e["sample_total"] == 2
    assert e["unavailable_reason"]
    empty = pm.expectancy([])
    assert empty["value"] is None and empty["sample_total"] == 0
    assert empty["unavailable_reason"] == "no completed trades"


def test_a_bool_is_not_a_known_value():
    assert pm.net_of(True, 1.0) is None
    assert pm.net_of(100.0, False) is None
    e = pm.expectancy([True, 10.0])
    assert (e["value"], e["sample_included"], e["sample_total"]) == (None, 1, 2)


def test_net_of_treats_unknown_charges_as_unknown_not_zero():
    assert pm.net_of(100.0, 12.5) == 87.5
    assert pm.net_of(100.0, None) is None
    assert pm.net_of(100.0, 0.0) == 100.0  # a known zero is still a known value


def test_drawdown_starts_from_zero_so_a_first_day_loss_counts():
    # cumulative net by day: -100, -70, -110, -20. Peak starts at 0 and never rises above it,
    # so the largest fall is 0 -> -110.
    dd = pm.drawdown(TRADES)
    assert dd["value"] == -110.0
    assert dd["basis"] == "net"
    assert (dd["sample_included"], dd["sample_total"]) == (5, 5)
    assert dd["percent_available"] is False


def test_drawdown_peak_to_trough_after_a_gain():
    trades = [
        {"date": "2026-12-01", "gross": 100.0, "net": 100.0},
        {"date": "2026-12-02", "gross": -30.0, "net": -30.0},
        {"date": "2026-12-03", "gross": -50.0, "net": -50.0},
        {"date": "2026-12-04", "gross": 40.0, "net": 40.0},
    ]
    # curve 100, 70, 20, 60: peak 100, trough 20
    assert pm.drawdown(trades)["value"] == -80.0
    assert pm.max_drawdown_from_zero([100.0, -30.0, -50.0, 40.0]) == -80.0
    assert pm.max_drawdown_from_zero([-100.0, 50.0]) == -100.0
    assert pm.max_drawdown_from_zero([10.0, 20.0]) == 0.0
    assert pm.max_drawdown_from_zero([]) == 0.0


def test_drawdown_is_withheld_when_a_net_is_unknown_and_says_so():
    trades = [
        {"date": "2026-12-01", "gross": 5.0, "net": None},
        {"date": "2026-12-02", "gross": -60.0, "net": -60.0},
    ]
    dd = pm.drawdown(trades)
    assert dd["value"] is None
    assert (dd["sample_included"], dd["sample_total"]) == (1, 2)
    assert dd["unavailable_reason"] == "charges are unknown for 1 of 2 trades"
    assert pm.drawdown(trades[1:])["value"] == -60.0
    none = pm.drawdown([{"date": "2026-12-01", "gross": 5.0, "net": None}])
    assert none["value"] is None and none["unavailable_reason"]


def test_calmar_is_withheld_at_59_sessions_and_available_at_60():
    # 60 sessions, one trade each: +10 on 59 sessions, -50 on one. Drawdown from zero: the
    # -50 session is the first, so the curve is -50, -40, ... and the max drawdown is -50.
    def trades(n):
        out = [{"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "net": 10.0} for i in range(n)]
        out[0]["net"] = -50.0
        for t in out:
            t["gross"] = t["net"]
        return out

    withheld = pm.calmar(trades(59), 59)
    assert withheld["value"] is None
    assert withheld["sessions"] == 59 and withheld["sessions_required"] == 60
    assert "60" in withheld["unavailable_reason"] and "59" in withheld["unavailable_reason"]

    t60 = trades(60)
    shown = pm.calmar(t60, 60)
    # total net = -50 + 59 * 10 = 540; per session 9.0; annual 9.0 * 252 = 2268; / 50 = 45.36
    assert shown["value"] == 45.36
    assert shown["sessions"] == 60 and shown["unavailable_reason"] is None
    assert shown["basis"] == "net"


def test_calmar_is_withheld_when_a_trade_has_unknown_charges():
    trades = [{"date": f"d{i:03d}", "gross": 10.0, "net": 10.0} for i in range(60)]
    trades[0]["net"] = -20.0
    trades[1]["net"] = None
    out = pm.calmar(trades, 60)
    assert out["value"] is None and out["unavailable_reason"]


def test_compute_performance_metrics_and_flat_fields_carry_sample_and_basis():
    perf = pm.compute_performance_metrics(TRADES, sessions=4)
    flat = pm.flat_fields(perf)
    assert flat["expectancy"] == -4.0 and flat["expectancy_basis"] == "net"
    assert (flat["expectancy_trades"], flat["expectancy_trades_total"]) == (5, 5)
    assert flat["max_drawdown"] == -110.0 and flat["max_drawdown_basis"] == "net"
    assert flat["calmar_ratio"] is None and flat["calmar_sessions"] == 4
    assert flat["calmar_sessions_required"] == 60
    assert flat["calmar_unavailable_reason"]


def test_strategy_and_discretionary_pages_use_this_layer():
    from services import discretionary_analytics as an
    from services.strategy_metrics_service import compute_metrics

    rows = [{"trade_date": t["date"], "realized_pnl": t["gross"]} for t in TRADES]
    costs = [t["gross"] - t["net"] for t in TRADES]
    m = compute_metrics(rows, "2026-12-01", "2026-12-04", costs=costs)
    assert m["expectancy"] == -4.0 and m["max_drawdown"] == -110.0
    assert m["calmar_ratio"] is None and m["calmar_sessions"] == 4

    daily = [
        {"period": "2026-12-01", "net_of_charges": -100.0},
        {"period": "2026-12-02", "net_of_charges": 30.0},
        {"period": "2026-12-03", "net_of_charges": -40.0},
        {"period": "2026-12-04", "net_of_charges": 90.0},
    ]
    assert an.max_drawdown_from_zero(daily) == -110.0

    unknown = compute_metrics(rows, "2026-12-01", "2026-12-04")  # no costs: net unknown
    assert unknown["expectancy"] is None and unknown["max_drawdown"] is None
    assert unknown["expectancy_trades"] == 0 and unknown["expectancy_trades_total"] == 5


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_values_are_unknown(bad):
    assert pm.net_of(bad, 1.0) is None
    assert pm.expectancy([bad, 10.0])["value"] is None
