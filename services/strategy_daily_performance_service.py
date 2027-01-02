"""
Orchestration for the Strategy Daily Performance page (day-by-day metrics,
extends the real-time Strategy P&L page - see
docs/strategy-daily-performance.md).

Resolves live/analyze mode the same way
`services/strategy_performance_service.py` does (`get_analyze_mode()` - the
client never passes mode), reads the closed-trade ledger from
`database/strategy_book_db.py`, and hands it to
`services/strategy_metrics_service.py` for the actual math.
"""

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from database.market_calendar_db import is_market_holiday
from database.settings_db import get_analyze_mode
from database.strategy_book_db import get_closed_trades as _book_closed_trades
from services import fill_accounting
from services.performance_insights_service import (
    build_insights,
    comparison_extras,
    excursion_report,
)
from services.performance_stats import preliminary_edge, trading_sessions
from services.performance_verdict import assessable
from services.strategy_metrics_service import (
    LEDGER_RELIABLE_SINCE,
    REFERENCE_CAPITAL_PER_STRATEGY,
    compute_capital_view,
    compute_metrics,
    edge_stats,
    last_session_date,
    resolve_period,
)
from services.strategy_trade_enrichment import (
    add_excursions,
    add_exit_info,
    charge_bases,
    charges_basis,
    enrich_trades,
    entry_hour_breakdown,
    estimate_trade_costs,
    estimated_scenario,
    flattrade_costed,
    hold_bucket_breakdown,
    hold_stats,
    hour_breakdown,
    net_daily_pnl,
    net_equity_curve,
    summarize_costs,
    summarize_enrichment,
    symbol_breakdown,
    trade_costs,
    typical_estimate_note,
    weekday_breakdown,
    with_export_fields,
    with_hold_minutes,
)
from utils.logging import get_logger

logger = get_logger(__name__)

# Above this many trades the export skips MFE/MAE: the bar reads are per trade.
EXPORT_EXCURSION_MAX_TRADES = 2000

VALID_PERIODS = {"1d", "7d", "15d", "30d", "90d", "ytd", "all", "custom"}


def get_closed_trades(mode: str | None = None, **filters) -> list[dict]:
    """Closed trades for the strategy pages: the fill-derived paper ledger when
    STRATEGY_PNL_FILL_ACCOUNTING is on and mode is analyze, else the strategy book (unchanged).
    """
    if not filters and fill_accounting.page_source_enabled(mode):
        return fill_accounting.page_closed_trades()
    return _book_closed_trades(mode=mode, **filters)


def _current_mode() -> str:
    return "analyze" if get_analyze_mode() else "live"


def _today() -> date:
    return datetime.now().date()


def _resolve(
    period: str, trades: list[dict], start: str | None, end: str | None
) -> tuple[str, str] | dict[str, Any]:
    """The [start, end] window, or an error body for a bad period or range."""
    if period not in VALID_PERIODS:
        return {"status": "error", "message": f"Invalid period: {period}"}
    try:
        return resolve_period(period, trades, today=_today(), start=start, end=end)
    except ValueError as exc:
        return {"status": "error", "message": str(exc)}


def _in_range(trades: list[dict], start_date: str, end_date: str) -> list[dict]:
    return [t for t in trades if start_date <= t["trade_date"] <= end_date]


def _select(
    trades: list[dict],
    include: set[str] | list[str] | None,
    exclude: set[str] | list[str] | None,
) -> list[dict]:
    """Trades of the chosen strategies. An empty include list means every
    strategy; a name in both lists is excluded."""
    include_set = set(include or ())
    exclude_set = set(exclude or ())
    return [
        t
        for t in trades
        if (not include_set or t["strategy"] in include_set) and t["strategy"] not in exclude_set
    ]


def _include_set(strategy: str | None, include: list[str] | None) -> set[str]:
    """The single `strategy` argument and the `include` list, as one set."""
    names = set(include or ())
    if strategy:
        names.add(strategy)
    return names


def _sessions(start_date: str, end_date: str, trades: list[dict]) -> list[str]:
    """NSE trading sessions in the window: weekdays that are not exchange holidays, plus any
    date a trade closed on. A calendar lookup that fails falls back to weekdays."""
    return trading_sessions(
        start_date,
        end_date,
        traded_dates=[t["trade_date"] for t in trades],
        is_holiday=lambda day: is_market_holiday(day, "NSE"),
    )


def _assumed_capital(capital: float | None, strategies: int) -> float:
    """Assumed allocated capital behind the daily returns: the amount per strategy (the
    configured control, else the reference amount) times the strategies selected."""
    return float(capital or REFERENCE_CAPITAL_PER_STRATEGY) * max(1, strategies)


def _edge_from_costs(trades: list[dict], costs: list[float | None]) -> dict:
    """Net-of-charges edge statistics over the trades the verdict judges.

    Those are `performance_verdict.assessable` trades: a trade with an unknown charge has no net
    result and is left out, never counted as zero, and so is every trade of an incomplete or
    policy-allocated strategy-session. `edge_excluded` gives the counts.
    """
    kept, excluded = assessable([dict(t, cost=c) for t, c in zip(trades, costs, strict=True)])
    net = [float(t["realized_pnl"]) - float(t["cost"]) for t in kept]
    result = edge_stats(
        net,
        costed=len(kept),
        trade_dates=[t["trade_date"] for t in kept],
    )
    # Small-sample figures in their own fields (never the validated ones): see
    # performance_stats.preliminary_edge.
    result.update(preliminary_edge(net, [t["trade_date"] for t in kept]))
    result["edge_trades_total"] = len(trades)
    result["edge_excluded"] = excluded
    return result


def get_daily_performance(
    strategy: str | None,
    period: str,
    start: str | None = None,
    end: str | None = None,
    *,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    capital: float | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """Metrics + daily P&L series + equity curve for one strategy, or the
    pooled portfolio (every strategy's closed trades combined) if `strategy`
    is omitted. `include` adds more strategies to `strategy`; `exclude`
    removes strategies (exclusion wins). Pooled figures are always computed
    from the filtered trades.

    The window is resolved against every strategy's trades in the mode, so
    1D names the same last session whichever strategies are selected.

    `capital` (validated by the caller, rupees) adds one `capital_view` key with
    a scaled what-if of the rupee metrics at that capital per strategy. Without it the response
    is unchanged.
    """
    mode = _current_mode()
    all_trades = get_closed_trades(mode=mode) if period in VALID_PERIODS else []
    window = _resolve(period, all_trades, start, end)
    if isinstance(window, dict):
        return False, window, 400
    start_date, end_date = window

    trades = _select(all_trades, _include_set(strategy, include), exclude)
    trades_in_range = _in_range(trades, start_date, end_date)

    enriched = enrich_trades(trades_in_range, start_date, end_date)
    included = sorted({t["strategy"] for t in trades_in_range})
    sessions = _sessions(start_date, end_date, trades_in_range)
    edge = _edge_from_costs(trades_in_range, [t["cost"] for t in enriched])
    metrics = compute_metrics(
        trades_in_range,
        start_date,
        end_date,
        costs=[t["cost"] for t in enriched],
        sessions=sessions,
        capital=_assumed_capital(capital, len(included)),
    )
    response = {
        "status": "success",
        "mode": mode,
        "strategy": strategy,
        "period": period,
        "included": included,
        "excluded": sorted(set(exclude or ())),
        **metrics,
        **summarize_enrichment(enriched),
        **edge,
        "by_symbol": symbol_breakdown(trades_in_range),
        "by_hour": hour_breakdown(trades_in_range),
        "by_weekday": weekday_breakdown(trades_in_range),
        "hold_stats": hold_stats(trades_in_range),
        "by_entry_hour": entry_hour_breakdown(trades_in_range),
        "by_hold_bucket": hold_bucket_breakdown(trades_in_range),
        "insights": build_insights(
            enriched, sessions, metrics["sharpe_ratio"], metrics["sortino_ratio"], edge, mode
        ),
    }
    response["equity_curve_net"], response["equity_net_cost_coverage"] = net_equity_curve(
        metrics["equity_curve"], enriched
    )
    response["daily_pnl_net"] = net_daily_pnl(metrics["daily_pnl"], enriched)
    # Both charge bases over the same fills, as added fields; the fields above keep their meaning.
    response.update(charge_bases(enriched))
    flattrade_legs = flattrade_costed(enriched)
    response["equity_curve_net_flattrade_estimate"], response["equity_net_flattrade_coverage"] = (
        net_equity_curve(metrics["equity_curve"], flattrade_legs)
    )
    response["daily_pnl_net_flattrade_estimate"] = net_daily_pnl(
        metrics["daily_pnl"], flattrade_legs
    )
    response["verdict"] = response["insights"]["verdict"]
    if capital is not None:
        response["capital_view"] = compute_capital_view(
            response, capital, max(1, len(response.get("included") or []))
        )
    if start_date == end_date:
        # Ratios like Sharpe mean nothing over one day; the trades themselves
        # are what a single-session view shows.
        with_excursions, covered, total = add_excursions(
            add_exit_info(with_hold_minutes(enriched), start_date, end_date),
            start_date,
            end_date,
        )
        response["trades"] = sorted(
            with_excursions, key=lambda t: t["closed_at"] or "", reverse=True
        )
        response["excursion_covered"] = covered
        response["excursion_total"] = total
    if fill_accounting.page_source_enabled(mode):
        response["data_quality"] = fill_accounting.data_quality(
            start_date, end_date, included or None
        )
        response["charges_estimate"] = estimated_scenario(trades_in_range)
    response["charges_estimate_note"] = typical_estimate_note(enriched)
    return True, response, 200


def _mode_side(enriched: list[dict]) -> dict:
    """Sample, net result, charges and entry slippage of one strategy's trades in one mode.

    Net figures follow the page-wide rule: they are given only when every trade's charge is
    known (`charges_known`), and are None otherwise, never a figure over the known subset or
    with an unknown charge counted as 0. `net_trades` is the count with a known charge. Gross
    per trade covers every trade. Slippage is the entry fill against the signal's alert price,
    over trades whose signal was matched.
    """
    known = [t for t in enriched if t.get("cost") is not None]
    complete = bool(enriched) and len(known) == len(enriched)
    net_total = sum(float(t["realized_pnl"]) - float(t["cost"]) for t in known)
    charges = sum(float(t["cost"]) for t in known)
    gross = sum(float(t["realized_pnl"]) for t in enriched)
    slipped = [t["entry_slippage"] for t in enriched if t.get("entry_slippage") is not None]
    basis = charges_basis(enriched)
    return {
        "trades": len(enriched),
        "net_trades": len(known),
        "charges_known": complete,
        # One rounding rule with the cards and the banner (fill_accounting.net_rupees).
        "net_pnl": fill_accounting.net_rupees(gross, charges) if complete else None,
        "net_per_trade": round(net_total / len(known), 2) if complete else None,
        "gross_per_trade": round(gross / len(enriched), 2) if enriched else None,
        "charges_per_trade": round(charges / len(known), 2) if complete else None,
        "charges_basis": basis["charges_basis"],
        "charges_include_estimate": basis["charges_include_estimate"],
        "charges_typical_estimate_legs": basis["charges_typical_estimate_legs"],
        "slippage_per_trade": round(sum(slipped) / len(slipped), 2) if slipped else None,
        "slippage_covered": len(slipped),
        "slippage_total": len(enriched),
    }


def _mode_comparison(
    current_mode: str,
    current_enriched: dict[str, list[dict]],
    include: list[str] | None,
    exclude: list[str] | None,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    """Sandbox and Live side by side per strategy, for the same window and strategy filter.

    Each mode is read from its own ledger and never pooled with the other. A strategy with no
    trades in a mode has `None` for that side, so the page can say so instead of showing zero.
    """
    sides: dict[str, dict[str, list[dict]]] = {}
    for label, mode_name in (("sandbox", "analyze"), ("live", "live")):
        if mode_name == current_mode:
            sides[label] = current_enriched
            continue
        try:
            trades = _in_range(
                _select(get_closed_trades(mode=mode_name), include, exclude), start_date, end_date
            )
            grouped: dict[str, list[dict]] = defaultdict(list)
            for t in enrich_trades(trades, start_date, end_date):
                grouped[t["strategy"]].append(t)
            sides[label] = dict(grouped)
        except Exception:
            logger.exception("Could not read the %s ledger for the mode comparison", mode_name)
            sides[label] = {}
    names = sorted(set(sides["sandbox"]) | set(sides["live"]))
    rows = [
        {
            "strategy": name,
            **{
                label: (_mode_side(sides[label][name]) if sides[label].get(name) else None)
                for label in ("sandbox", "live")
            },
        }
        for name in names
    ]
    return {
        "rows": rows,
        "sandbox_trades": sum(len(v) for v in sides["sandbox"].values()),
        "live_trades": sum(len(v) for v in sides["live"].values()),
    }


def get_strategy_comparison(
    period: str,
    start: str | None = None,
    end: str | None = None,
    *,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """The same metrics, condensed, for every strategy in the current mode
    side by side - the "bird's eye view" comparison table. `include` and
    `exclude` narrow the rows; `all_strategies` always lists every strategy.

    One ledger read for the mode, grouped here, rather than one per strategy.
    """
    mode = _current_mode()
    all_trades = get_closed_trades(mode=mode) if period in VALID_PERIODS else []
    window = _resolve(period, all_trades, start, end)
    if isinstance(window, dict):
        return False, window, 400
    start_date, end_date = window
    base = {
        "status": "success",
        "mode": mode,
        "period": period,
        "start_date": start_date,
        "end_date": end_date,
    }

    by_strategy: dict[str, list[dict]] = defaultdict(list)
    all_in_range = _in_range(_select(all_trades, include, exclude), start_date, end_date)
    for t in all_in_range:
        by_strategy[t["strategy"]].append(t)

    # Strategies come from the trades themselves: one whose position row was
    # reset or pruned still has history worth comparing.
    # One calendar lookup and one signal lookup for the window, shared by every row.
    sessions = _sessions(start_date, end_date, all_in_range)
    enriched_all = enrich_trades(all_in_range, start_date, end_date)
    enriched_by_strategy: dict[str, list[dict]] = defaultdict(list)
    for t in enriched_all:
        enriched_by_strategy[t["strategy"]].append(t)
    ratios: dict[str, tuple[float | None, float | None]] = {}
    edges: dict[str, dict] = {}
    rows = []
    for name in sorted(by_strategy):
        trades_in_range = by_strategy[name]
        trade_costs = [t["cost"] for t in enriched_by_strategy[name]]
        m = compute_metrics(
            trades_in_range,
            start_date,
            end_date,
            costs=trade_costs,
            sessions=sessions,
            capital=_assumed_capital(None, 1),
        )
        ratios[name] = (m["sharpe_ratio"], m["sortino_ratio"])
        costs = summarize_costs(trades_in_range)
        holds = hold_stats(trades_in_range)
        edge = _edge_from_costs(trades_in_range, trade_costs)
        edges[name] = edge
        rows.append(
            {
                "strategy": name,
                "est_costs": costs["est_costs"],
                "net_after_costs": costs["net_after_costs"],
                "charges_pct_of_gross": costs["charges_pct_of_gross"],
                "charges_per_trade": costs["avg_charge_per_trade"],
                "gross_per_trade": costs["gross_per_trade"],
                # The table shows no coverage count, so a rate over a subset is withheld.
                "net_win_rate": costs["net_win_rate"]
                if costs["net_after_costs"] is not None
                else None,
                "net_trades": costs["net_trades"],
                "charges_basis": costs["charges_basis"],
                "charges_recorded_legs": costs["charges_recorded_legs"],
                "charges_estimated_legs": costs["charges_estimated_legs"],
                "charges_unknown_legs": costs["charges_unknown_legs"],
                "charges_total_legs": costs["charges_total_legs"],
                "charges_exact_legs": costs["charges_exact_legs"],
                "charges_typical_estimate_legs": costs["charges_typical_estimate_legs"],
                "charges_include_estimate": costs["charges_include_estimate"],
                "charges_estimate_first_date": costs["charges_estimate_first_date"],
                "charges_estimate_last_date": costs["charges_estimate_last_date"],
                "trades_count": m["trades_count"],
                "win_rate": m["win_rate"],
                "profit_factor": m["profit_factor"],
                "net_profit": m["net_profit"],
                "expectancy": m["expectancy"],
                "sharpe_ratio": m["sharpe_ratio"],
                "sortino_ratio": m["sortino_ratio"],
                "ratio_warning": m["ratio_warning"],
                "sharpe_preliminary": m["sharpe_preliminary"],
                "sortino_preliminary": m["sortino_preliminary"],
                "sharpe_preliminary_reason": m["sharpe_preliminary_reason"],
                "sortino_preliminary_reason": m["sortino_preliminary_reason"],
                "preliminary_sessions": m["preliminary_sessions"],
                "preliminary_label": m["preliminary_label"],
                "calmar_ratio": m["calmar_ratio"],
                "calmar_ratio_preliminary": m["calmar_ratio_preliminary"],
                "calmar_preliminary_label": m["calmar_preliminary_label"],
                "calmar_unavailable_reason": m["calmar_unavailable_reason"],
                "max_drawdown": m["max_drawdown"],
                "best_win_streak": m["best_win_streak"],
                "best_loss_streak": m["best_loss_streak"],
                "avg_hold_min": holds["avg_min"],
                "median_hold_min": holds["median_min"],
                # Net P&L divided by every trade in the row, so it reconciles with the Net P&L
                # and Trades columns; None whenever the net is withheld (an unknown charge).
                "net_per_trade": (
                    round(costs["net_after_costs"] / m["trades_count"], 2)
                    if costs["net_after_costs"] is not None and m["trades_count"]
                    else None
                ),
                "charges_known": costs["net_after_costs"] is not None,
                # The edge check's mean over the assessed trades only (see edge_trades).
                "net_expectancy": edge["net_expectancy"],
                "edge_trades": edge["edge_trades"],
                "edge_trades_total": edge["edge_trades_total"],
                "t_stat": edge["t_stat"],
                "edge_verdict": edge["edge_verdict"],
                "expectancy_preliminary": edge["expectancy_preliminary"],
                "t_stat_preliminary": edge["t_stat_preliminary"],
                "day_t_stat_preliminary": edge["day_t_stat_preliminary"],
                "expectancy_ci95_preliminary": edge["expectancy_ci95_preliminary"],
                "edge_preliminary_trades": edge["edge_preliminary_trades"],
                "edge_preliminary_reason": edge["edge_preliminary_reason"],
                "edge_preliminary_label": edge["edge_preliminary_label"],
                "charges_estimate": estimated_scenario(trades_in_range),
                **charge_bases(enriched_by_strategy[name]),
            }
        )

    # Best net_profit first - the comparison table's default sort answers
    # "which strategy is doing best" at a glance.
    portfolio_metrics = compute_metrics(
        all_in_range,
        start_date,
        end_date,
        costs=[t["cost"] for t in enriched_all],
        sessions=sessions,
        capital=_assumed_capital(None, len(by_strategy)),
    )
    ratios["__portfolio__"] = (
        portfolio_metrics["sharpe_ratio"],
        portfolio_metrics["sortino_ratio"],
    )
    edges["__portfolio__"] = _edge_from_costs(all_in_range, [t["cost"] for t in enriched_all])
    extras = comparison_extras(dict(enriched_by_strategy), sessions, ratios, edges, mode)
    for row in rows:
        row.update(extras["per_strategy"].get(row["strategy"], {}))
    rows.sort(key=lambda r: r["net_profit"], reverse=True)

    portfolio = extras["portfolio"]
    if portfolio is not None:
        portfolio = {**portfolio, **charge_bases(enriched_all)}
    mode_comparison = _mode_comparison(
        mode, enriched_by_strategy, include, exclude, start_date, end_date
    )

    floor = LEDGER_RELIABLE_SINCE.isoformat()
    all_strategies = sorted({t["strategy"] for t in all_trades if t["trade_date"] >= floor})
    return (
        True,
        {
            **base,
            "included": sorted(by_strategy),
            "excluded": sorted(set(exclude or ())),
            "strategies": rows,
            "portfolio": portfolio,
            "correlation": extras["correlation"],
            "contribution": extras["contribution"],
            "mode_comparison": mode_comparison,
            "all_strategies": all_strategies,
            "charges_estimate_note": typical_estimate_note(enriched_all),
        },
        200,
    )


def get_excursion_quality(
    strategy: str | None,
    period: str,
    start: str | None = None,
    end: str | None = None,
    *,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """MAE/MFE quality for the chosen trades. Separate from the daily report because it
    reads one-minute bars per trade; a past session's excursions are cached for hours.
    Above EXPORT_EXCURSION_MAX_TRADES trades it is skipped and says so."""
    mode = _current_mode()
    all_trades = get_closed_trades(mode=mode) if period in VALID_PERIODS else []
    window = _resolve(period, all_trades, start, end)
    if isinstance(window, dict):
        return False, window, 400
    start_date, end_date = window
    pool = _select(all_trades, _include_set(strategy, include), exclude)
    in_range = _in_range(pool, start_date, end_date)
    body: dict[str, Any] = {
        "status": "success",
        "mode": mode,
        "start_date": start_date,
        "end_date": end_date,
        "excursions": None,
    }
    if len(in_range) > EXPORT_EXCURSION_MAX_TRADES:
        body["message"] = "Too many trades in this range to read price bars for each one."
        return True, body, 200
    enriched = enrich_trades(in_range, start_date, end_date)
    with_excursions, _covered, _total = add_excursions(enriched, start_date, end_date)
    body["excursions"] = excursion_report(with_excursions)
    return True, body, 200


def get_session_charge_bases(mode: str, session_date: str) -> dict[str, Any] | None:
    """Both charge bases for the closed legs of one session, per strategy and combined.

    For the live P&L page. Only the fill-derived Sandbox ledger carries both bases from the
    same fills; any other source, or a read failure, gives None and the page shows none.
    """
    try:
        if not fill_accounting.page_source_enabled(mode):
            return None
        day = [t for t in get_closed_trades(mode=mode) if t["trade_date"] == session_date]
        priced = [{**t, "cost": c} for t, c in zip(day, trade_costs(day), strict=True)]
        by_strategy: dict[str, list[dict]] = defaultdict(list)
        for t in priced:
            by_strategy[t["strategy"]].append(t)
        return {
            "date": session_date,
            "strategies": {name: charge_bases(rows) for name, rows in sorted(by_strategy.items())},
            "total": charge_bases(priced),
        }
    except Exception:
        logger.exception("Could not compute the charge bases of the session")
        return None


def get_last_session(mode: str | None = None) -> dict[str, Any] | None:
    """Realized P&L of the most recent session with closed trades (on or before
    today, inside the reliable ledger window), or None when there is none or the
    ledger cannot be read. Reporting only."""
    try:
        trades = get_closed_trades(mode=mode or _current_mode())
        day = last_session_date(trades, _today())
        if day is None:
            return None
        iso = day.isoformat()
        rows = [t for t in trades if t["trade_date"] == iso]
        strategies: dict[str, float] = defaultdict(float)
        for t in rows:
            strategies[t["strategy"]] += float(t["realized_pnl"])
        return {
            "date": iso,
            "strategies": {k: round(v, 2) for k, v in sorted(strategies.items())},
            "total": round(sum(strategies.values()), 2),
            "trades_count": len(rows),
        }
    except Exception:
        logger.exception("Could not compute the last session summary")
        return None


def get_trades_for_export(
    strategy: str | None,
    period: str,
    start: str | None = None,
    end: str | None = None,
    *,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """Enriched closed trades in the resolved range, oldest first, for CSV export.
    MFE/MAE are added for ranges of up to EXPORT_EXCURSION_MAX_TRADES trades only.
    On success the body holds start_date, end_date and trades."""
    mode = _current_mode()
    all_trades = get_closed_trades(mode=mode) if period in VALID_PERIODS else []
    window = _resolve(period, all_trades, start, end)
    if isinstance(window, dict):
        return False, window, 400
    start_date, end_date = window
    pool = _select(all_trades, _include_set(strategy, include), exclude)
    in_range = _in_range(pool, start_date, end_date)
    enriched = with_hold_minutes(enrich_trades(in_range, start_date, end_date))
    enriched.sort(key=lambda t: t["closed_at"] or "")
    if len(enriched) <= EXPORT_EXCURSION_MAX_TRADES:
        enriched, _covered, _total = add_excursions(enriched, start_date, end_date)
    enriched = with_export_fields(enriched)
    return (
        True,
        {"status": "success", "start_date": start_date, "end_date": end_date, "trades": enriched},
        200,
    )
