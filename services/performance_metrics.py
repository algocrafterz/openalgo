"""Shared performance metrics for the strategy pages and the discretionary page.

Pure functions: no database, no broker, no clock, no logging. Every input arrives as an
argument.

Definitions (one place, so both pages agree):

* Expectancy is the mean NET P&L per completed trade. When any trade's net is unknown
  (charges unknown) the value is withheld with a reason: a mean over the known subset is not
  the net per trade of the period. ``included`` counts the trades with a known net and
  ``total`` all trades. Unknown is never treated as zero.
* Maximum drawdown is the largest peak-to-trough fall, in currency, of the cumulative NET
  P&L curve. The curve starts at zero and the starting peak is zero, so a loss on the first
  day is a drawdown. There is no percent drawdown: OpenAlgo stores no equity baseline. It is
  withheld, like expectancy, when any trade's net is unknown: a curve with trades missing is
  not the period's curve.
* Calmar is withheld until ``MIN_CALMAR_SESSIONS`` trading sessions of data exist.

Each metric carries its sample size and its basis (``net``), so a page can show them next
to the figure.
"""

from __future__ import annotations

import math

MIN_CALMAR_SESSIONS = 60
TRADING_SESSIONS_PER_YEAR = 252
BASIS_NET = "net"
BASIS_GROSS = "gross"


def _known(value) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) and math.isfinite(value)


def net_of(gross, charges) -> float | None:
    """Net P&L of one trade, or None when its charges are unknown."""
    if not _known(gross) or not _known(charges):
        return None
    return float(gross) - float(charges)


def unknown_charges_reason(known: int, total: int) -> str:
    """The reason a net figure is withheld: how many trades have an unknown charge."""
    missing = int(total) - int(known)
    noun = "trade" if int(total) == 1 else "trades"
    return f"charges are unknown for {missing} of {int(total)} {noun}"


def expectancy(net_values: list) -> dict:
    """Mean NET P&L per trade, withheld when any trade's net is unknown.

    ``net_values`` has one entry per completed trade; None marks an unknown net."""
    known = [float(v) for v in net_values if _known(v)]
    total = len(net_values)
    base = {
        "basis": BASIS_NET,
        "sample_included": len(known),
        "sample_total": total,
    }
    if not known:
        reason = "no completed trades" if total == 0 else "no completed trade has a known net P&L"
        return {**base, "value": None, "unavailable_reason": reason}
    if len(known) < total:
        return {
            **base,
            "value": None,
            "unavailable_reason": unknown_charges_reason(len(known), total),
        }
    return {**base, "value": round(sum(known) / len(known), 2), "unavailable_reason": None}


def max_drawdown_from_zero(period_net: list) -> float:
    """Max drawdown (<= 0) of the cumulative net P&L of ``period_net`` (in time order),
    curve and starting peak both at zero."""
    equity = 0.0
    peak = 0.0
    worst = 0.0
    for value in period_net:
        equity += float(value)
        peak = max(peak, equity)
        worst = min(worst, equity - peak)
    return round(worst, 2)


def _daily_net(trades: list[dict]) -> tuple[list[float], int]:
    """(net P&L per day in date order, count of trades with known net)."""
    by_day: dict[str, float] = {}
    known = 0
    for t in trades:
        if not _known(t.get("net")):
            continue
        known += 1
        by_day[str(t["date"])] = by_day.get(str(t["date"]), 0.0) + float(t["net"])
    return [by_day[d] for d in sorted(by_day)], known


def drawdown(trades: list[dict]) -> dict:
    """Net drawdown from zero over trades ``{"date", "net"}``; withheld when a net is unknown."""
    series, known = _daily_net(trades)
    base = {"basis": BASIS_NET, "sample_included": known, "sample_total": len(trades)}
    if not known:
        return {**base, "value": None, "unavailable_reason": "no trade has a known net P&L"}
    if known < len(trades):
        return {
            **base,
            "value": None,
            "unavailable_reason": unknown_charges_reason(known, len(trades)),
        }
    return {
        **base,
        "value": max_drawdown_from_zero(series),
        "unavailable_reason": None,
        "percent_available": False,
        "percent_unavailable_reason": "no equity baseline is stored",
    }


def calmar(trades: list[dict], sessions: int) -> dict:
    """Annualised mean net P&L per session over the absolute max drawdown.

    Withheld (value None, with a reason) below ``MIN_CALMAR_SESSIONS`` sessions."""
    base = {
        "basis": BASIS_NET,
        "sessions": int(sessions),
        "sessions_required": MIN_CALMAR_SESSIONS,
        "sample_included": 0,
        "sample_total": len(trades),
        "value_preliminary": None,
    }
    if sessions < MIN_CALMAR_SESSIONS:
        out = {
            **base,
            "value": None,
            "unavailable_reason": (
                f"needs {MIN_CALMAR_SESSIONS} trading sessions; {int(sessions)} so far"
            ),
        }
        if sessions >= 2:
            # Same formula on the real session count; only the gate is lifted.
            dd = drawdown(trades)
            if dd["value"] is not None and dd["sample_included"] == len(trades) and dd["value"] < 0:
                series, _ = _daily_net(trades)
                out["value_preliminary"] = round(
                    sum(series) / sessions * TRADING_SESSIONS_PER_YEAR / abs(dd["value"]), 2
                )
        return out
    dd = drawdown(trades)
    base["sample_included"] = dd["sample_included"]
    if dd["value"] is None:
        return {**base, "value": None, "unavailable_reason": dd["unavailable_reason"]}
    if dd["sample_included"] < len(trades):
        # A session total that leaves out unknown-net trades would mislead: withhold.
        return {**base, "value": None, "unavailable_reason": "some trades have unknown charges"}
    if dd["value"] >= 0:
        return {**base, "value": None, "unavailable_reason": "no drawdown in the period"}
    series, _ = _daily_net(trades)
    annual = sum(series) / sessions * TRADING_SESSIONS_PER_YEAR
    return {**base, "value": round(annual / abs(dd["value"]), 2), "unavailable_reason": None}


def compute_performance_metrics(trades: list[dict], sessions: int) -> dict:
    """Expectancy, drawdown and Calmar for ``trades`` = [{"date", "gross", "net"}].

    ``net`` is None when charges are unknown. ``sessions`` is the number of trading
    sessions in the period. Returns the three metric blocks, each with its sample size
    and basis."""
    return {
        "expectancy": expectancy([t.get("net") for t in trades]),
        "drawdown": drawdown(trades),
        "calmar": calmar(trades, sessions),
    }


def flat_fields(perf: dict) -> dict:
    """Flat response fields for the page payloads, from ``compute_performance_metrics``."""
    exp, dd, cal = perf["expectancy"], perf["drawdown"], perf["calmar"]
    return {
        "expectancy": exp["value"],
        "expectancy_basis": exp["basis"],
        "expectancy_trades": exp["sample_included"],
        "expectancy_trades_total": exp["sample_total"],
        "expectancy_unavailable_reason": exp["unavailable_reason"],
        "max_drawdown": dd["value"],
        "max_drawdown_basis": dd["basis"],
        "max_drawdown_trades": dd["sample_included"],
        "max_drawdown_trades_total": dd["sample_total"],
        "max_drawdown_unavailable_reason": dd["unavailable_reason"],
        "calmar_ratio": cal["value"],
        "calmar_basis": cal["basis"],
        "calmar_sessions": cal["sessions"],
        "calmar_sessions_required": cal["sessions_required"],
        "calmar_unavailable_reason": cal["unavailable_reason"],
        "calmar_ratio_preliminary": cal["value_preliminary"],
        "calmar_preliminary_label": (
            None
            if cal["value_preliminary"] is None
            else f"Preliminary, {cal['sessions']} sessions, not evidence of an edge"
        ),
    }
