"""Live Tail performance: ONE pure function computes every number the PERFORMANCE section shows.

Input: trade-log rows (dicts from live_tail_trades). Only CLOSED trades with a realised P&L enter the
metrics; OPEN / NOFILL / unknown-P&L trades are counted separately. DRY_RUN trades are excluded
unless include_dry is True.

Definitions (all on realised rupees / R of the trade log):
  win        realised_pnl > 0           (a 0 P&L trade is neither win nor loss)
  win_rate   wins / closed trades
  profit_factor  gross profit / gross loss; None when there are no losing trades (shown as n/a)
  equity     running sum of realised_pnl over trades ordered by (day, exit_time, id), starting at 0
  max_drawdown   largest peak-to-trough fall of that equity curve, peak including the starting 0
                 (reported as a positive rupee number; max_drawdown_r is the same on the R curve)
  avg_slippage_r / avg_slippage   mean adverse entry slippage (fill vs planned entry), in R and in price
  R          realised_pnl / (fill_qty * |limit_price - planned_sl|)  (set by the reconcile step)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _hour_of(t: dict) -> str:
    raw = t.get("exit_time") or t.get("opened_at") or ""
    # entry hour is what the trader decides on: use the open time when we have it
    raw = t.get("opened_at") or raw
    try:
        return f"{int(str(raw)[11:13]):02d}"
    except ValueError:
        return "?"


def _bucket(trades: list[dict]) -> dict:
    n = len(trades)
    pnl = sum(_f(t["realised_pnl"]) for t in trades)
    r = sum(_f(t["realised_r"]) for t in trades)
    wins = sum(1 for t in trades if _f(t["realised_pnl"]) > 0)
    return {
        "trades": n,
        "wins": wins,
        "win_rate": round(wins / n * 100, 2) if n else None,
        "pnl": round(pnl, 2),
        "r": round(r, 3),
        "avg_r": round(r / n, 3) if n else None,
    }


def _breakdown(trades: list[dict], keyfn) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        groups[str(keyfn(t) or "?")].append(t)
    out = [{"key": k, **_bucket(v)} for k, v in sorted(groups.items())]
    return out


def drawdown(values: list[float]) -> float:
    """Max peak-to-trough fall of the cumulative sum of values, peak starting at 0."""
    eq = peak = dd = 0.0
    for v in values:
        eq += v
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dd


def compute_performance(
    trades: list[dict], day_from: str, day_to: str, include_dry: bool = False
) -> dict:
    rows = [t for t in trades if day_from <= str(t.get("day")) <= day_to]
    dry_n = sum(1 for t in rows if t.get("mode") != "LIVE")
    if not include_dry:
        rows = [t for t in rows if t.get("mode") == "LIVE"]
    closed = [t for t in rows if t.get("status") == "CLOSED" and t.get("realised_pnl") is not None]
    closed.sort(
        key=lambda t: (
            str(t.get("day")),
            str(t.get("exit_time") or t.get("closed_at") or ""),
            int(t.get("id") or 0),
        )
    )
    counts = {
        "open": sum(1 for t in rows if t.get("status") == "OPEN"),
        "no_fill": sum(1 for t in rows if t.get("status") == "NOFILL"),
        "unknown_pnl": sum(
            1 for t in rows if t.get("status") == "CLOSED" and t.get("realised_pnl") is None
        ),
        "dry_run_excluded": 0 if include_dry else dry_n,
    }
    base = _bucket(closed)
    pnls = [_f(t["realised_pnl"]) for t in closed]
    rs = [_f(t["realised_r"]) for t in closed]
    gp = sum(p for p in pnls if p > 0)
    gl = -sum(p for p in pnls if p < 0)
    slip_r = [_f(t["slippage_r"]) for t in closed if t.get("slippage_r") is not None]
    slip_rs = [
        _f(t["slippage"]) * _f(t.get("fill_qty")) for t in closed if t.get("slippage") is not None
    ]
    best = max(closed, key=lambda t: _f(t["realised_pnl"]), default=None)
    worst = min(closed, key=lambda t: _f(t["realised_pnl"]), default=None)

    def brief(t):
        return (
            None
            if t is None
            else {
                "symbol": t["symbol"],
                "day": t["day"],
                "pnl": round(_f(t["realised_pnl"]), 2),
                "r": round(_f(t["realised_r"]), 3),
            }
        )

    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in closed:
        by_day[str(t["day"])].append(t)
    equity = 0.0
    equity_r = 0.0
    days = []
    for d in sorted(by_day):
        b = _bucket(by_day[d])
        equity += b["pnl"]
        equity_r += b["r"]
        days.append(
            {
                "day": d,
                "trades": b["trades"],
                "pnl": b["pnl"],
                "r": b["r"],
                "equity": round(equity, 2),
                "equity_r": round(equity_r, 3),
            }
        )

    return {
        "from": day_from,
        "to": day_to,
        "include_dry_run": include_dry,
        "empty": not closed,
        "counts": counts,
        "trades": base["trades"],
        "wins": base["wins"],
        "losses": sum(1 for p in pnls if p < 0),
        "win_rate": base["win_rate"],
        "total_pnl": base["pnl"],
        "total_r": base["r"],
        "avg_r": base["avg_r"],
        "profit_factor": round(gp / gl, 3) if gl > 0 else None,
        "gross_profit": round(gp, 2),
        "gross_loss": round(gl, 2),
        "max_drawdown": round(drawdown(pnls), 2),
        "max_drawdown_r": round(drawdown(rs), 3),
        "best": brief(best),
        "worst": brief(worst),
        "avg_slippage_r": round(sum(slip_r) / len(slip_r), 3) if slip_r else None,
        "avg_slippage_rupees": round(sum(slip_rs) / len(slip_rs), 2) if slip_rs else None,
        "by_grade": _breakdown(closed, lambda t: t.get("grade")),
        "by_tpo": _breakdown(closed, lambda t: t.get("tpo")),
        "by_side": _breakdown(closed, lambda t: t.get("side")),
        "by_hour": _breakdown(closed, _hour_of),
        "by_param_version": _breakdown(closed, lambda t: t.get("param_hash")),
        "days": days,
        "trade_log": [
            {
                k: t.get(k)
                for k in (
                    "id",
                    "day",
                    "symbol",
                    "side",
                    "tpo",
                    "grade",
                    "size_mult",
                    "mode",
                    "planned_entry",
                    "planned_sl",
                    "planned_tp1",
                    "limit_price",
                    "qty",
                    "fill_qty",
                    "fill_price",
                    "exit_price",
                    "exit_time",
                    "exit_reason",
                    "realised_pnl",
                    "realised_r",
                    "slippage",
                    "slippage_r",
                    "risk_rupees",
                    "capital",
                    "entry_order_id",
                    "sl_order_id",
                    "exit_order_id",
                    "signal_id",
                    "status",
                    "param_hash",
                    "grade_snapshot_hash",
                    "grade_config_version",
                )
            }
            for t in rows
        ],
    }


def resolve_range(
    preset: str | None, start: str | None, end: str | None, today: str
) -> tuple[str, str]:
    """Date range for the page: presets today / 7d / 30d (inclusive, ending today) or a custom start-end."""
    t = datetime.strptime(today, "%Y-%m-%d").date()
    if preset == "7d":
        return (t - timedelta(days=6)).isoformat(), today
    if preset == "30d":
        return (t - timedelta(days=29)).isoformat(), today
    if preset == "custom" and start and end:
        a, b = _parse_day(start), _parse_day(end)
        if a > b:
            a, b = b, a
        return a.isoformat(), b.isoformat()
    return today, today


def _parse_day(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()
