"""Both charge bases on the Performance page, computed from the same fill-derived legs.

Flattrade (zero brokerage) is the dated-schedule estimate (`estimated_charges`); the strict
basis is the sandbox rate card's own cost. Existing fields must not change.

    uv run pytest test/test_strategy_charge_bases.py -q
"""

import pytest

from services import strategy_trade_enrichment as ste


def _leg(pnl, strict, flat, **extra):
    return {
        "strategy": "S",
        "symbol": "AAA",
        "exchange": "NSE",
        "product": "MIS",
        "mode": "analyze",
        "direction": "LONG",
        "broker": "sandbox",
        "closed_quantity": 10.0,
        "entry_price": 100.0,
        "exit_price": 101.0,
        "realized_pnl": pnl,
        "trade_date": "2026-12-30",
        "closed_at": "2026-12-30T10:00:00",
        "opened_at": "2026-12-30T09:30:00",
        "source": "fill-derived",
        "charges": strict,
        "charges_source": "sandbox_recorded",
        "estimated_charges": flat,
        **extra,
    }


def test_bases_use_the_same_gross_and_differ_in_charges():
    trades = [_leg(100.0, 30.0, 10.0), _leg(-50.0, 25.0, 8.0), _leg(40.0, 50.0, 12.0)]
    enriched = ste.enrich_trades(trades, "2026-12-30", "2026-12-30", db_path=None)
    out = ste.charge_bases(enriched)
    assert out["bases_legs"] == 3
    assert out["bases_gross"] == 90.0
    assert out["charges_flattrade_estimate"] == 30.0
    assert out["net_flattrade_estimate"] == 60.0
    assert out["charges_sandbox_strict"] == 105.0
    assert out["net_sandbox_strict"] == -15.0
    # win rate after charges: flattrade 100-10, 40-12 win; strict only 100-30 wins
    assert out["net_win_rate_flattrade_estimate"] == pytest.approx(66.67)
    assert out["net_win_rate_sandbox_strict"] == pytest.approx(33.33)


def test_existing_fields_unchanged_and_per_trade_fields_added():
    enriched = ste.enrich_trades(
        [_leg(100.0, 30.0, 10.0)], "2026-12-30", "2026-12-30", db_path=None
    )
    t = enriched[0]
    assert t["cost"] == 30.0 and t["cost_basis"] == "recorded"
    assert t["charges_flattrade_estimate"] == 10.0
    assert t["net_flattrade_estimate"] == 90.0
    assert t["charges_sandbox_strict"] == 30.0
    assert t["net_sandbox_strict"] == 70.0
    summary = ste.summarize_enrichment(enriched)
    assert summary["est_costs"] == 30.0 and summary["net_after_costs"] == 70.0


def test_unpriced_leg_withholds_that_basis_only():
    trades = [_leg(100.0, 30.0, None), _leg(10.0, 5.0, 4.0)]
    enriched = ste.enrich_trades(trades, "2026-12-30", "2026-12-30", db_path=None)
    out = ste.charge_bases(enriched)
    assert out["charges_flattrade_estimate"] is None
    assert out["net_flattrade_estimate"] is None
    assert out["net_win_rate_flattrade_estimate"] == 100.0  # the one priced leg
    assert out["charges_sandbox_strict"] == 35.0
    assert out["net_sandbox_strict"] == 75.0


def test_non_fill_derived_rows_have_no_second_basis():
    row = _leg(100.0, None, None)
    row.pop("source")
    row.pop("charges_source")
    row.pop("estimated_charges")
    enriched = ste.enrich_trades([row], "2026-12-30", "2026-12-30", db_path=None)
    out = ste.charge_bases(enriched)
    assert out["bases_legs"] == 0
    assert out["charges_flattrade_estimate"] is None
    assert enriched[0]["charges_flattrade_estimate"] is None


def test_flattrade_series_uses_the_flattrade_cost():
    trades = [_leg(100.0, 30.0, 10.0)]
    enriched = ste.enrich_trades(trades, "2026-12-30", "2026-12-30", db_path=None)
    curve, cov = ste.net_equity_curve(
        [{"date": "2026-12-30", "value": 100.0}], ste.flattrade_costed(enriched)
    )
    assert curve[-1]["value"] == 90.0
    assert cov == {"covered": 1, "total": 1}
    daily = ste.net_daily_pnl(
        [{"date": "2026-12-30", "pnl": 100.0}], ste.flattrade_costed(enriched)
    )
    assert daily[0]["pnl"] == 90.0


def test_real_breakingtrade_tail_2026_12_30():
    """Read-only check on the real ledger; skipped when the day is not present."""
    from services.fill_accounting import page_closed_trades

    try:
        legs = [
            t
            for t in page_closed_trades()
            if t["strategy"] == "BREAKINGTRADE-TAIL" and t["trade_date"] == "2026-12-30"
        ]
    except Exception as exc:  # no sandbox db in this environment
        pytest.skip(f"ledger unavailable: {exc}")
    if len(legs) != 25:
        pytest.skip("BREAKINGTRADE-TAIL 2026-12-30 not in this ledger")
    enriched = ste.enrich_trades(legs, "2026-12-30", "2026-12-30", db_path=None)
    out = ste.charge_bases(enriched)
    assert out["bases_gross"] == 1250.20
    assert out["charges_flattrade_estimate"] == 405.72
    assert out["net_flattrade_estimate"] == 844.48
    assert out["charges_sandbox_strict"] == 1569.86
    assert out["net_sandbox_strict"] == -319.66
