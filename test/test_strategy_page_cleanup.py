"""Page cleanup: charges basis, one net verdict, unknown charges left out, Sandbox versus Live."""

from datetime import date

import pytest

import services.strategy_daily_performance_service as svc
from services.performance_insights_service import build_insights, comparison_extras
from services.performance_verdict import MIN_SESSIONS, MIN_TRADES, strategy_verdict
from services.strategy_metrics_service import compute_metrics
from services.strategy_trade_enrichment import (
    charges_basis,
    net_daily_pnl,
    summarize_costs,
)


def _trade(day="2026-10-26", pnl=10.0, cost: float | None = 2.0, source=None, strategy="ORB", **kw):
    base = {
        "strategy": strategy,
        "symbol": "INFY",
        "exchange": "NSE",
        "product": "MIS",
        "mode": "analyze",
        "direction": "LONG",
        "closed_quantity": 10.0,
        "entry_price": 100.0,
        "exit_price": 100.0 + pnl / 10,
        "realized_pnl": pnl,
        "trade_date": day,
        "closed_at": f"{day}T10:40:00",
        "cost": cost,
    }
    if source:
        base["charges_source"] = source
        base["charges"] = cost
    base.update(kw)
    return base


def _rows(n, net=5.0, sessions=None):
    sessions = sessions or n
    return [{"trade_date": f"2026-10-{(i % sessions) + 1:02d}", "net": net} for i in range(n)]


class TestChargesBasis:
    def test_recorded_when_every_leg_is_recorded(self):
        legs = [_trade(source="sandbox_recorded"), _trade(source="sandbox_recorded")]
        # Updated: charges_basis() gained the typical-estimate keys; the original five keys and
        # their values are asserted unchanged and the new ones say nothing is estimated.
        assert charges_basis(legs) == {
            "charges_basis": "recorded",
            "charges_recorded_legs": 2,
            "charges_estimated_legs": 0,
            "charges_unknown_legs": 0,
            "charges_total_legs": 2,
            "charges_exact_legs": 2,
            "charges_typical_estimate_legs": 0,
            "charges_include_estimate": False,
            "charges_estimate_first_date": None,
            "charges_estimate_last_date": None,
        }

    def test_estimated_when_none_is_recorded(self):
        assert charges_basis([_trade(), _trade()])["charges_basis"] == "estimated"

    def test_mixed_reports_the_counts(self):
        out = charges_basis([_trade(source="sandbox_recorded"), _trade(), _trade()])
        # Updated for the new typical-estimate keys (see test above); original keys unchanged.
        assert out == {
            "charges_basis": "mixed",
            "charges_recorded_legs": 1,
            "charges_estimated_legs": 2,
            "charges_unknown_legs": 0,
            "charges_total_legs": 3,
            "charges_exact_legs": 1,
            "charges_typical_estimate_legs": 0,
            "charges_include_estimate": False,
            "charges_estimate_first_date": None,
            "charges_estimate_last_date": None,
        }

    def test_empty_is_estimated(self):
        assert charges_basis([])["charges_basis"] == "estimated"

    def test_comparison_costs_carry_the_basis_and_net_win_rate(self):
        legs = [_trade(source="sandbox_recorded", pnl=10.0, cost=2.0)]
        out = summarize_costs(legs)
        assert out["charges_basis"] == "recorded"
        assert out["gross_per_trade"] == 10.0
        assert out["net_win_rate"] == 100.0 and out["net_trades"] == 1


class TestVerdict:
    # Owner decision O2/O3: Positive and Negative need the matching supported edge result.
    def test_no_known_charge_is_not_assessed(self):
        assert strategy_verdict([], 3, None)["state"] == "not_assessed"

    def test_small_sample_is_preliminary_even_when_profitable(self):
        v = strategy_verdict(_rows(MIN_TRADES - 1), MIN_TRADES - 1, "positive_supported")
        assert v["state"] == "preliminary" and v["label"] == "Preliminary"

    def test_few_sessions_is_preliminary(self):
        rows = _rows(MIN_TRADES + 10, sessions=MIN_SESSIONS - 1)
        v = strategy_verdict(rows, MIN_TRADES + 10, "positive_supported")
        assert v["state"] == "preliminary"

    def test_enough_sample_positive_and_negative(self):
        pos = strategy_verdict(_rows(40, net=5.0, sessions=12), 40, "positive_supported")
        assert pos["state"] == "positive" and pos["trades"] == 40 and pos["sessions"] == 12
        neg = strategy_verdict(_rows(40, net=-5.0, sessions=12), 40, "negative")
        assert neg["state"] == "negative"

    def test_zero_expectancy_is_no_clear_edge(self):
        rows = _rows(40, net=5.0, sessions=12)
        for r in rows[::2]:
            r["net"] = -5.0
        assert strategy_verdict(rows, 40, "inconclusive")["state"] == "no_clear_edge"

    def test_sample_shows_how_many_trades_were_left_out(self):
        v = strategy_verdict(_rows(5), 9, None)
        assert v["trades"] == 5 and v["trades_total"] == 9


class TestUnknownChargeIsNeverZero:
    def test_sharpe_inputs_leave_out_a_trade_with_unknown_charge(self):
        trades = [_trade(day="2026-10-26", pnl=100.0), _trade(day="2026-10-27", pnl=100.0)]
        m = compute_metrics(trades, "2026-10-26", "2026-10-27", costs=[10.0, None])
        assert m["ratio_trades"] == 1 and m["ratio_trades_total"] == 2

    def test_all_known_counts_every_trade(self):
        trades = [_trade(day="2026-10-26"), _trade(day="2026-10-27")]
        m = compute_metrics(trades, "2026-10-26", "2026-10-27", costs=[1.0, 1.0])
        assert m["ratio_trades"] == 2

    def test_edge_check_excludes_unknown_and_reports_total(self):
        trades = [_trade(pnl=100.0), _trade(pnl=100.0)]
        edge = svc._edge_from_costs(trades, [10.0, None])
        assert edge["edge_trades"] == 1 and edge["edge_trades_total"] == 2
        assert edge["net_expectancy"] == 90.0

    def test_insights_exclude_unknown_and_show_coverage(self):
        enriched = [_trade(pnl=100.0, cost=10.0), _trade(pnl=100.0, cost=None)]
        out = build_insights(enriched, ["2026-10-26"], None, None)
        assert out["cost_coverage"] == {"costed": 1, "total": 2}
        assert out["verdict"]["trades"] == 1 and out["verdict"]["trades_total"] == 2
        assert out["concentration"]["best_day"] == 90.0

    def test_comparison_row_carries_one_verdict_and_sessions(self):
        enriched = {"ORB": [_trade(cost=1.0)]}
        extras = comparison_extras(enriched, ["2026-10-26"], {"ORB": (None, None)})
        row = extras["per_strategy"]["ORB"]
        assert row["verdict"]["state"] == "preliminary" and row["sessions"] == 1

    def test_net_daily_pnl_withholds_a_day_with_an_unknown_charge(self):
        # A day with an unknown charge has no net (None), never the known subset
        # (90.0 before) and never 0; a day with no trade is a genuine 0.
        daily = [{"date": "2026-10-26", "pnl": 200.0}, {"date": "2026-10-27", "pnl": 0.0}]
        enriched = [_trade(pnl=100.0, cost=10.0), _trade(pnl=100.0, cost=None)]
        out = net_daily_pnl(daily, enriched)
        assert out[0] == {"date": "2026-10-26", "pnl": None}
        assert out[1] == {"date": "2026-10-27", "pnl": 0.0}
        known = net_daily_pnl(daily, [_trade(pnl=100.0, cost=10.0)])
        assert known[0] == {"date": "2026-10-26", "pnl": 90.0}


class TestModeComparison:
    @pytest.fixture(autouse=True)
    def _stubs(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            "services.strategy_trade_enrichment.SIGNAL_TRADES_DB", tmp_path / "absent.db"
        )
        monkeypatch.setattr(svc, "_today", lambda: date(2026, 11, 1))
        monkeypatch.setattr(
            "services.strategy_metrics_service.LEDGER_RELIABLE_SINCE", date(2020, 1, 1)
        )

    def _compare(self, monkeypatch, sandbox, live):
        def fake(mode=None, **kw):
            return [dict(t) for t in (sandbox if mode == "analyze" else live)]

        monkeypatch.setattr(svc, "get_closed_trades", fake)
        monkeypatch.setattr(svc, "_current_mode", lambda: "analyze")
        ok, body, _ = svc.get_strategy_comparison("all")
        assert ok
        return body

    def _sandbox(self):
        return [
            {k: v for k, v in _trade(day="2026-10-26", pnl=100.0).items() if k != "cost"},
            {k: v for k, v in _trade(day="2026-10-27", pnl=-20.0).items() if k != "cost"},
        ]

    def test_live_with_no_trades_is_none_not_zero(self, monkeypatch):
        body = self._compare(monkeypatch, self._sandbox(), [])
        mc = body["mode_comparison"]
        assert mc["live_trades"] == 0 and mc["sandbox_trades"] == 2
        row = mc["rows"][0]
        assert row["strategy"] == "ORB" and row["live"] is None
        assert row["sandbox"]["trades"] == 2 and row["sandbox"]["net_trades"] == 2

    def test_both_sides_are_read_from_their_own_ledger(self, monkeypatch):
        live = [
            {
                **{k: v for k, v in _trade(day="2026-10-28", pnl=50.0).items() if k != "cost"},
                "mode": "live",
            }
        ]
        body = self._compare(monkeypatch, self._sandbox(), live)
        row = body["mode_comparison"]["rows"][0]
        assert row["sandbox"]["trades"] == 2 and row["live"]["trades"] == 1
        assert row["live"]["slippage_per_trade"] is None  # no signal database: not measured
        assert row["live"]["slippage_covered"] == 0 and row["live"]["slippage_total"] == 1

    def test_comparison_rows_have_the_new_fields(self, monkeypatch):
        body = self._compare(monkeypatch, self._sandbox(), [])
        row = body["strategies"][0]
        for key in (
            "charges_basis",
            "charges_per_trade",
            "gross_per_trade",
            "net_win_rate",
            "net_profit_factor",
            "verdict",
        ):
            assert key in row
        assert row["verdict"]["state"] == "preliminary"
