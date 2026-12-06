"""Orchestration for the Strategy Evaluation Score (read-only).

Reads the closed-trade ledger for each requested mode on its own, enriches the trades with
the existing helpers, adds the signal-database time-out rate and hands the numbers to the
pure scorer in `services/strategy_evaluation.py`. Modes are never combined: each mode gets
its own strategy list and no total across modes exists.

The mode comes in as an argument. `get_daily_performance` and the other existing functions
keep reading the app toggle and are not touched.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from database.strategy_book_db import get_closed_trades
from services.strategy_daily_performance_service import (
    VALID_PERIODS,
    _current_mode,
    _edge_from_costs,
    _in_range,
    _include_set,
    _resolve,
    _select,
    _sessions,
)
from services.strategy_evaluation import build_inputs, evaluate_strategy, mode_label
from services.strategy_trade_enrichment import enrich_trades, timeout_rate
from utils.logging import get_logger

logger = get_logger(__name__)

VALID_MODES = ("analyze", "live")
SHORT_PERIODS = ("1d", "7d", "15d")
SHORT_CUSTOM_DAYS = 15


def resolve_modes(requested: str | None) -> list[str] | None:
    """The modes to score: the app toggle when `requested` is blank, both for `both`, or one
    of `analyze` / `live`. None for anything else."""
    value = (requested or "").strip().lower()
    if not value:
        return [_current_mode()]
    if value == "both":
        return list(VALID_MODES)
    return [value] if value in VALID_MODES else None


def _is_short(period: str, start_date: str, end_date: str) -> bool:
    if period in SHORT_PERIODS:
        return True
    if period != "custom":
        return False
    from datetime import date

    span = (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1
    return span <= SHORT_CUSTOM_DAYS


def _evaluate_mode(
    mode: str,
    all_in_range: list[dict],
    start_date: str,
    end_date: str,
    window: dict,
    timeouts_reader=None,
) -> dict[str, Any]:
    """Scored strategies for one mode from that mode's ledger rows in the window."""
    if not all_in_range:
        return {
            "mode": mode,
            "mode_label": mode_label(mode),
            "strategies": [],
            "note": f"No {mode_label(mode)} trades in this period.",
        }
    sessions = _sessions(start_date, end_date, all_in_range)
    enriched_all = enrich_trades(all_in_range, start_date, end_date)
    grouped: dict[str, list[dict]] = defaultdict(list)
    for t in enriched_all:
        grouped[t["strategy"]].append(t)
    out = []
    for name in sorted(grouped):
        items = grouped[name]
        edge = _edge_from_costs(items, [t["cost"] for t in items])
        reader = timeouts_reader or timeout_rate
        timeouts = reader(name, mode, start_date, end_date)
        metrics = build_inputs(items, sessions, edge, timeouts)
        result = evaluate_strategy(metrics, mode, strategy=name, window=window)
        result["inputs"] = metrics
        out.append(result)
    return {"mode": mode, "mode_label": mode_label(mode), "strategies": out, "note": None}


def get_strategy_evaluation(
    modes: list[str],
    period: str,
    start: str | None = None,
    end: str | None = None,
    *,
    strategy: str | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """Evaluation score for every strategy in each of `modes`, independently.

    One window for the response. For a single mode it resolves against that mode's ledger,
    exactly like the daily route. For both modes it resolves against both ledgers so 1D
    names the same session in each; rows are still read and scored one mode at a time.
    """
    ledgers = {m: get_closed_trades(mode=m) if period in VALID_PERIODS else [] for m in modes}
    pooled = [t for rows in ledgers.values() for t in rows]
    resolved = _resolve(period, pooled, start, end)
    if isinstance(resolved, dict):
        return False, resolved, 400
    start_date, end_date = resolved
    window = {
        "start": start_date,
        "end": end_date,
        "label": period,
        "short": _is_short(period, start_date, end_date),
    }
    names = _include_set(strategy, include)
    result: dict[str, Any] = {}
    for mode in modes:
        in_range = _in_range(_select(ledgers[mode], names, exclude), start_date, end_date)
        result[mode] = _evaluate_mode(mode, in_range, start_date, end_date, window)
    body = {
        "status": "success",
        "mode": modes[0] if len(modes) == 1 else "both",
        "period": {"start": start_date, "end": end_date, "label": period},
        "included": sorted(names),
        "excluded": sorted(set(exclude or ())),
        "basis": "net after estimated charges",
        "modes": result,
    }
    return True, body, 200
