"""Strategy Evaluation Score: one 0-100 decision-support score per strategy and mode.

Pure functions. No I/O, no logging, no clock. Every input arrives as an argument.
No metric formula lives here: profit factor, drawdown, concentration, slippage and the
edge check come from `services/performance_stats.py` and the band edges come from
`BENCHMARK_BANDS`. This module only maps those numbers to points, applies the sample and
guardrail caps and writes the plain-language assessment.

Rules (also documented in docs/strategy-daily-performance.md):

* Five components add to 100: Profitability 30, Risk 25, Consistency 20, Execution 15,
  Evidence 10. Basis is net after estimated charges.
* A graded sub-input earns max x fraction: poor 0, acceptable 0.4, good 0.75, excellent 1.
* A sub-input without data is removed. The component is then rescaled over the points that
  were available: points = earned / available x component max. When less than half of a
  component's points are available the component is Not assessed: it contributes 0 to the
  total and caps the verdict at Mixed.
* Fewer than 10 trades: not assessed at all (no total, no verdict).
* Caps never change the points. They only hold the verdict down.
* Sandbox and Live are scored separately. Live is always capped at Mixed.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from services import performance_stats as ps
from services.performance_insights_service import trade_rows
from services.strategy_metrics_service import REFERENCE_CAPITAL_PER_STRATEGY

MODE_LABELS = {"analyze": "Sandbox", "live": "Live"}

MIN_TRADES_TO_SCORE = 10
LOW_CONFIDENCE_BELOW_TRADES = 20
MIN_SESSIONS_FOR_ABOVE_PROMISING = 20
MIN_TRADES_FOR_STRONG = 30
MIN_COVERAGE = 0.8  # share of trades with R / slippage for those sub-inputs to count
NOT_ASSESSED_BELOW = 0.5  # share of a component's points that must be available

BAND_FRACTION = {"poor": 0.0, "acceptable": 0.4, "good": 0.75, "excellent": 1.0}

VERDICT_ORDER = ("Weak", "Mixed", "Promising", "Strong")
VERDICT_NOT_ASSESSED = "Not assessed"
VERDICT_EDGES = ((80, "Strong"), (65, "Promising"), (50, "Mixed"), (0, "Weak"))

# Guardrail thresholds.
MAX_DATA_FLAG_SHARE_PCT = 10.0
MAX_TIMEOUT_RATE = 0.05
MAX_ADVERSE_SLIPPAGE_BPS = 15.0

COMPONENT_MAX = {
    "profitability": 30,
    "risk": 25,
    "consistency": 20,
    "execution": 15,
    "evidence": 10,
}
COMPONENT_LABELS = {
    "profitability": "Profitability",
    "risk": "Risk",
    "consistency": "Consistency",
    "execution": "Execution",
    "evidence": "Evidence",
}


def mode_label(mode: str) -> str:
    return MODE_LABELS.get(mode, mode)


def _sub(
    key: str,
    label: str,
    max_points: float,
    points: float | None,
    value: Any = None,
    value_text: str | None = None,
    note: str | None = None,
) -> dict:
    """One sub-input. `points` None means no data: it is removed and the rest rescaled."""
    available = points is not None
    return {
        "name": key,
        "label": label,
        "points": round(float(points), 2) if available else 0.0,
        "max": max_points,
        "value": value,
        "value_text": value_text,
        "available": available,
        "note": note,
    }


def _band_points(metric: str, value: float | None, max_points: float) -> float | None:
    band = ps.grade_value(metric, value)
    return None if band is None else max_points * BAND_FRACTION[band]


def _pct_text(value: float | None, digits: int = 1) -> str | None:
    return None if value is None else f"{value:.{digits}f} pct"


def _num_text(value: float | None, digits: int = 2) -> str | None:
    return None if value is None else f"{value:.{digits}f}"


# ------------------------------------------------------------------ components


def _profitability(m: dict) -> list[dict]:
    net = m.get("net")
    pf = m.get("net_profit_factor")
    verdict = m.get("edge_verdict")
    if verdict is None:
        edge_points = None
    elif verdict == ps.VERDICT_SUPPORTED:
        edge_points = 10.0
    elif verdict == ps.VERDICT_POSITIVE_INCONCLUSIVE:
        edge_points = 6.0
    elif verdict == ps.VERDICT_INSUFFICIENT and net is not None and net > 0:
        edge_points = 3.0
    else:
        edge_points = 0.0
    gross = m.get("gross")
    share = m.get("charges_pct_of_gross")
    if gross is None:
        share_points, share_note = None, "Charges could not be estimated."
    elif gross <= 0:
        share_points, share_note = 0.0, "Gross result is not above zero, so charges score 0."
    elif share is None:
        share_points, share_note = None, "Charges could not be estimated."
    else:
        share_points, share_note = _band_points("cost_pct_of_gross", share, 5), None
    return [
        _sub(
            "net_profit_factor",
            "Net profit factor",
            15,
            _band_points("net_profit_factor", pf, 15),
            pf,
            _num_text(pf),
            None if pf is not None else "No losing trades, so the ratio is undefined.",
        ),
        _sub(
            "edge_check",
            "Edge check",
            10,
            edge_points,
            verdict,
            None if verdict is None else str(verdict).replace("_", " "),
            None if verdict is not None else "Edge check not available.",
        ),
        _sub(
            "charges_share",
            "Charges as a share of gross profit",
            5,
            share_points,
            share,
            _pct_text(share),
            share_note,
        ),
    ]


def _loss_day_points(streak: int | None) -> float | None:
    if streak is None:
        return None
    return 7.0 if streak <= 2 else 4.0 if streak <= 4 else 0.0


def _avg_loss_points(avg: float | None) -> float | None:
    if avg is None:
        return None
    return 8.0 if avg <= 1.0 else 5.0 if avg <= 1.25 else 2.0 if avg <= 1.5 else 0.0


def _risk(m: dict) -> list[dict]:
    net = m.get("net")
    rf = m.get("recovery_factor")
    if net is not None and net <= 0:
        rf_points, rf_note = 0.0, "Net is not above zero, so recovery scores 0."
    elif rf is None:
        rf_points, rf_note = None, "No drawdown recorded, so the ratio is undefined."
    else:
        rf_points, rf_note = _band_points("recovery_factor", rf, 10), None
    coverage = m.get("r_coverage")
    avg_loss = m.get("avg_loss_r")
    if coverage is None or coverage < MIN_COVERAGE:
        loss_points = None
        loss_note = "Fewer than 80 pct of trades have a recorded planned stop."
    elif avg_loss is None:
        loss_points, loss_note = None, "No losing trade has a recorded planned stop."
    else:
        loss_points, loss_note = _avg_loss_points(avg_loss), None
    streak = m.get("max_consecutive_losing_days")
    return [
        _sub("recovery_factor", "Recovery factor", 10, rf_points, rf, _num_text(rf), rf_note),
        _sub(
            "consecutive_losing_days",
            "Longest run of losing days",
            7,
            _loss_day_points(streak),
            streak,
            None if streak is None else f"{streak} days",
        ),
        _sub(
            "avg_loss_r",
            "Average loss in R",
            8,
            loss_points,
            avg_loss,
            _num_text(avg_loss),
            loss_note,
        ),
    ]


def _consistency(m: dict) -> list[dict]:
    share = m.get("profitable_day_share_pct")
    if share is None:
        share_points = None
    elif share >= 60:
        share_points = 8.0
    elif share >= 50:
        share_points = 6.0
    elif share >= 40:
        share_points = 3.0
    else:
        share_points = 0.0
    ex_best = m.get("net_ex_best_day")
    last20 = m.get("net_expectancy_last20")
    return [
        _sub(
            "profitable_day_share",
            "Profitable days",
            8,
            share_points,
            share,
            _pct_text(share),
        ),
        _sub(
            "positive_ex_best_day",
            "Still positive without the best day",
            6,
            None if ex_best is None else (6.0 if ex_best > 0 else 0.0),
            ex_best,
            None if ex_best is None else f"{ex_best:.2f} rupees",
        ),
        _sub(
            "net_expectancy_last20",
            "Net expectancy of the latest 20 trades",
            6,
            None if last20 is None else (6.0 if last20 > 0 else 0.0),
            last20,
            None if last20 is None else f"{last20:.2f} rupees per trade",
            None if last20 is not None else "Needs at least 20 trades.",
        ),
    ]


def _execution(m: dict) -> list[dict]:
    coverage = m.get("slippage_coverage")
    slip = m.get("adverse_slippage_bps")
    if coverage is None or coverage < MIN_COVERAGE or slip is None:
        slip_points = None
        slip_note = "Fewer than 80 pct of trades could be compared with the alert price."
    else:
        slip_points = 5.0 if slip <= 3 else 3.0 if slip <= 8 else 1.0 if slip <= 15 else 0.0
        slip_note = None
    rate = m.get("timeout_rate")
    if rate is None:
        t_points = None
        t_note = "Order time-out records are not available."
    else:
        t_points = 5.0 if rate <= 0 else 3.0 if rate <= 0.02 else 1.0 if rate <= 0.05 else 0.0
        t_note = None
    flag = m.get("data_flag_share_pct")
    if flag is None:
        f_points = None
    else:
        f_points = 5.0 if flag <= 0 else 3.0 if flag <= 2 else 1.0 if flag <= 5 else 0.0
    return [
        _sub(
            "entry_slippage",
            "Adverse entry slippage",
            5,
            slip_points,
            slip,
            None if slip is None else f"{slip:.2f} bps",
            slip_note,
        ),
        _sub(
            "timeout_rate",
            "Order time-out rate",
            5,
            t_points,
            rate,
            None if rate is None else f"{100.0 * rate:.1f} pct",
            t_note,
        ),
        _sub(
            "data_flag_share",
            "Trades with unreliable timestamps",
            5,
            f_points,
            flag,
            _pct_text(flag),
        ),
    ]


def _evidence(m: dict) -> list[dict]:
    trades = int(m.get("trades") or 0)
    sessions = int(m.get("own_sessions") or 0)
    t_points = (
        0.0
        if trades < 10
        else 1.0
        if trades < 20
        else 2.0
        if trades < 30
        else 3.0
        if trades < 50
        else 4.0
        if trades < 100
        else 5.0
    )
    s_points = 0.0 if sessions < 10 else 2.0 if sessions < 20 else 4.0 if sessions < 60 else 5.0
    return [
        _sub("trades", "Trades in the window", 5, t_points, trades, f"{trades} trades"),
        _sub(
            "own_sessions",
            "Sessions this strategy traded",
            5,
            s_points,
            sessions,
            f"{sessions} sessions",
        ),
    ]


_BUILDERS = {
    "profitability": _profitability,
    "risk": _risk,
    "consistency": _consistency,
    "execution": _execution,
    "evidence": _evidence,
}


def _component(key: str, m: dict, mode: str) -> dict:
    subs = _BUILDERS[key](m)
    if key == "execution" and mode == "live":
        for s in subs:
            s["unverified"] = True
            s["note"] = (s["note"] + " " if s["note"] else "") + (
                "Not yet verified against broker records."
            )
    comp_max = COMPONENT_MAX[key]
    available = sum(s["max"] for s in subs if s["available"])
    earned = sum(s["points"] for s in subs if s["available"])
    if available / comp_max < NOT_ASSESSED_BELOW:
        points, status = 0.0, "not_assessed"
    elif available < comp_max:
        points, status = earned * comp_max / available, "rescaled"
    else:
        points, status = earned, "assessed"
    return {
        "name": key,
        "label": COMPONENT_LABELS[key],
        "points": round(points, 2),
        "max": comp_max,
        "available_points": available,
        "rescaled": status == "rescaled",
        "status": status,
        "sub_inputs": subs,
    }


# ------------------------------------------------------------------ verdict


def _verdict_for(total: int) -> str:
    for edge, name in VERDICT_EDGES:
        if total >= edge:
            return name
    return "Weak"


def _cap(verdict: str, ceiling: str) -> str:
    return min(verdict, ceiling, key=VERDICT_ORDER.index)


def _confidence(trades: int, sessions: int, mode: str) -> str:
    if trades < MIN_TRADES_TO_SCORE:
        label = "Not assessed"
    elif trades < LOW_CONFIDENCE_BELOW_TRADES:
        label = "Low"
    elif trades >= 100 and sessions >= 60:
        label = "High"
    elif trades >= 50 and sessions >= 20:
        label = "Moderate"
    else:
        label = "Limited"
    if mode == "live" and label in ("Moderate", "High"):
        label = "Limited"
    return label


def _guardrail_caps(m: dict, mode: str, trades: int, sessions: int, comps: list[dict]) -> list:
    """(code, ceiling, reason) for each cap that applies. Points are never changed."""
    caps: list[tuple[str, str, str]] = []
    if trades < LOW_CONFIDENCE_BELOW_TRADES:
        caps.append(
            (
                "low_confidence",
                "Mixed",
                f"Low confidence: only {trades} trades, fewer than 20. "
                "Treat the score as a rough first look.",
            )
        )
    if sessions < MIN_SESSIONS_FOR_ABOVE_PROMISING:
        caps.append(
            (
                "few_sessions",
                "Promising",
                f"This strategy traded on fewer than 20 sessions ({sessions}) in this mode, "
                "so it cannot be rated above Promising.",
            )
        )
    if trades < MIN_TRADES_FOR_STRONG:
        caps.append(
            (
                "few_trades_for_strong",
                "Promising",
                f"Strong needs at least 30 trades and 20 sessions. This window has {trades} "
                "trades.",
            )
        )
    issues = m.get("execution_issue_rows")
    if issues:
        caps.append(
            (
                "execution_issue",
                "Mixed",
                f"{issues} order record(s) in this window are flagged as an execution problem "
                "(for example a stuck order or a lost broker session), so results may not "
                "reflect the strategy alone.",
            )
        )
    flag = m.get("data_flag_share_pct")
    if flag is not None and flag > MAX_DATA_FLAG_SHARE_PCT:
        caps.append(
            (
                "data_flags",
                "Mixed",
                f"{flag:.1f} pct of trades have unreliable timestamps (more than 10 pct).",
            )
        )
    rate = m.get("timeout_rate")
    if rate is not None and rate > MAX_TIMEOUT_RATE:
        caps.append(
            (
                "timeouts",
                "Mixed",
                f"{100.0 * rate:.1f} pct of orders timed out (more than 5 pct).",
            )
        )
    slip = m.get("adverse_slippage_bps")
    if slip is not None and slip > MAX_ADVERSE_SLIPPAGE_BPS:
        caps.append(
            (
                "slippage",
                "Mixed",
                f"Adverse entry slippage is {slip:.1f} bps (more than 15 bps).",
            )
        )
    for c in comps:
        if c["status"] == "not_assessed":
            caps.append(
                (
                    "component_not_assessed",
                    "Mixed",
                    f"{c['label']} could not be assessed: too little of its data is "
                    "available in this window.",
                )
            )
    net = m.get("net")
    if net is not None and net <= 0:
        caps.append(
            (
                "net_not_positive",
                "Mixed",
                "Net after estimated charges is negative in the selected window (or zero): "
                "not a promotion candidate for this period. The score itself is unchanged.",
            )
        )
    if mode == "live":
        caps.append(
            (
                "live_unverified",
                "Mixed",
                "Live data not yet verified against broker records.",
            )
        )
    return caps


# ------------------------------------------------------------------ text


def _strengths_concerns(comps: list[dict]) -> tuple[list[str], list[str]]:
    subs = [s for c in comps if c["status"] != "not_assessed" for s in c["sub_inputs"]]
    avail = [s for s in subs if s["available"] and s["value_text"] is not None]
    strong = sorted((s for s in avail if s["points"] >= s["max"]), key=lambda s: -s["max"])
    weak = sorted((s for s in avail if s["points"] <= 0), key=lambda s: -s["max"])
    return (
        [f"{s['label']}: {s['value_text']}" for s in strong[:4]],
        [f"{s['label']}: {s['value_text']}" for s in weak[:4]],
    )


def _assessment(
    name: str | None,
    mode: str,
    total: int | None,
    verdict: str,
    capped: str,
    trades: int,
    sessions: int,
    caps: list[tuple[str, str, str]],
    net: float | None,
) -> str:
    who = name or "This strategy"
    where = mode_label(mode)
    if total is None:
        return (
            f"{who} has {trades} trades in this window in {where}. At least 10 trades are "
            "needed before a score is shown, so it is not assessed yet."
        )
    parts = [
        f"{who} scores {total} of 100 in {where} ({capped}), on {trades} trades over "
        f"{sessions} sessions, measured net after estimated charges."
    ]
    if capped != verdict:
        parts.append(f"The points alone would read {verdict}, but the verdict is held at {capped}.")
    for _code, _ceiling, reason in caps:
        parts.append(reason)
    parts.append(
        "This score is decision support for the owner, not a trading signal. "
        "It does not predict future results."
    )
    return " ".join(parts)


# ------------------------------------------------------------------ public


def evaluate_strategy(
    metrics: dict, mode: str, *, strategy: str | None = None, window: dict | None = None
) -> dict:
    """Score one strategy in one mode from its measured inputs (see `build_inputs`)."""
    trades = int(metrics.get("trades") or 0)
    sessions = int(metrics.get("own_sessions") or 0)
    sample = {"trades": trades, "own_sessions": sessions, "window": window}
    base = {
        "strategy": strategy,
        "mode": mode,
        "mode_label": mode_label(mode),
        "basis": "net after estimated charges",
        "sample": sample,
        "confidence": _confidence(trades, sessions, mode),
    }
    warnings: list[str] = []
    if window and window.get("short"):
        warnings.append(
            "Short window: a few days of trading says little about a strategy. "
            "Use a longer period before relying on the score."
        )
    if trades < MIN_TRADES_TO_SCORE:
        return {
            **base,
            "total": None,
            "verdict": VERDICT_NOT_ASSESSED,
            "score_verdict": None,
            "components": [],
            "caps": [],
            "cap_codes": [],
            "strengths": [],
            "concerns": [],
            "warnings": warnings,
            "assessment": _assessment(
                strategy, mode, None, VERDICT_NOT_ASSESSED, "", trades, sessions, [], None
            ),
        }
    comps = [_component(k, metrics, mode) for k in COMPONENT_MAX]
    total = int(round(sum(c["points"] for c in comps)))
    score_verdict = _verdict_for(total)
    caps = _guardrail_caps(metrics, mode, trades, sessions, comps)
    verdict = score_verdict
    for _code, ceiling, _reason in caps:
        verdict = _cap(verdict, ceiling)
    strengths, concerns = _strengths_concerns(comps)
    if trades < LOW_CONFIDENCE_BELOW_TRADES:
        warnings.append("Low confidence: fewer than 20 trades.")
    return {
        **base,
        "total": total,
        "verdict": verdict,
        "score_verdict": score_verdict,
        "components": comps,
        "caps": [reason for _c, _l, reason in caps],
        "cap_codes": [code for code, _l, _r in caps],
        "strengths": strengths,
        "concerns": concerns,
        "warnings": warnings,
        "assessment": _assessment(
            strategy,
            mode,
            total,
            score_verdict,
            verdict,
            trades,
            sessions,
            caps,
            metrics.get("net"),
        ),
    }


def build_inputs(
    enriched: list[dict], sessions: list[str], edge: dict | None, timeouts: dict | None
) -> dict:
    """Measured inputs for `evaluate_strategy` from one strategy's enriched trades in one mode.

    `sessions` is the window's trading-day list, `edge` the existing edge-check result for
    the same trades (net of charges) and `timeouts` the result of
    `strategy_trade_enrichment.timeout_rate` (None or unavailable when not read).
    """
    rows = trade_rows(enriched)
    n = len(rows)
    nets = [r["net"] for r in rows]
    gross = sum(float(t["realized_pnl"]) for t in enriched)
    costs = sum(float(t.get("cost") or 0.0) for t in enriched)
    daily = ps.daily_totals(rows)
    values = ps.daily_pnl_values(daily, sessions)
    dd = ps.net_drawdown(
        values,
        sessions,
        float(REFERENCE_CAPITAL_PER_STRATEGY),
        [r["net"] for r in ps.ordered_trades(rows)],
    )
    conc = ps.concentration(rows) if rows else {}
    run = longest = 0
    for day in sorted(daily):
        run = run + 1 if daily[day] < 0 else 0
        longest = max(longest, run)
    rolling = ps.rolling_series(rows)
    last20 = next((p["exp20"] for p in reversed(rolling) if p["exp20"] is not None), None)
    r_values = [r["net_r"] for r in rows if r["net_r"] is not None]
    losses_r = [-v for v in r_values if v < 0]
    slip = ps.slippage_summary(enriched) if enriched else {}
    flagged = sum(1 for r in rows if r.get("data_flag"))
    to = timeouts if timeouts and timeouts.get("available") else None
    return {
        "trades": n,
        "own_sessions": len(daily),
        "gross": gross,
        "net": gross - costs,
        "net_profit_factor": ps.profit_factor(nets),
        "edge_verdict": edge.get("edge_verdict") if edge else None,
        "charges_pct_of_gross": ps.pct(costs, gross) if gross > 0 else None,
        "recovery_factor": dd["recovery_factor"],
        "max_consecutive_losing_days": longest if daily else None,
        "avg_loss_r": float(np.mean(losses_r)) if losses_r else None,
        "r_coverage": (len(r_values) / n) if n else None,
        "profitable_day_share_pct": conc.get("profitable_days_pct"),
        "net_ex_best_day": conc.get("net_ex_best_day"),
        "net_expectancy_last20": last20,
        "adverse_slippage_bps": slip.get("adverse_bps"),
        "slippage_coverage": ps.slippage_coverage(rows),
        "timeout_rate": to["rate"] if to else None,
        "timeouts": to["timeouts"] if to else None,
        "execution_issue_rows": to["execution_issue_rows"] if to else None,
        "data_flag_share_pct": (100.0 * flagged / n) if n else None,
    }
