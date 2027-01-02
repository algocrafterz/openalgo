"""Per-trade enrichment for the Strategy Performance page: estimated charges,
R multiples and per-symbol P&L.

Nothing here invents data. A trade whose stop cannot be identified gets no R,
a trade on an instrument the cost schedule does not model gets no cost, and
both summaries report how many trades they cover so the page can show it.

R needs the stop the trade was planned with. The strategy book does not store
one, but the signal engine records entry and stop for every signal it
executes, so each closed trade is matched to that signal by strategy, symbol,
direction, session date and price. No match, or two matches that disagree,
means no R for that trade.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text

from database.engine_factory import create_db_engine
from portfolio.broker_fees import attention_for, fees_for
from portfolio.costs import india_delivery, india_intraday
from services.fill_accounting import ESTIMATE_SOURCE, SCHEDULE_NOTE, net_rupees, rupees
from utils.logging import get_logger
from utils.thread_safe_cache import LockedTTLCache

logger = get_logger(__name__)

SIGNAL_TRADES_DB = Path(__file__).resolve().parent.parent / "signal_engine" / "data" / "trades.db"

# A ledger entry is the sandbox/broker fill; the signal's entry is the alert
# price. They differ by slippage, never by anything near this.
_PRICE_MATCH_TOLERANCE = 0.005
_IST = timezone(timedelta(hours=5, minutes=30))

_engines: dict[str, Any] = {}


def _engine_for(path: Path):
    key = str(path)
    if key not in _engines:
        _engines[key] = create_db_engine(f"sqlite:///{key}")
    return _engines[key]


def _schedule_for(trade: dict):
    """The cost schedule for a trade's instrument, or None when it is not modelled."""
    exchange = str(trade.get("exchange", "")).upper()
    product = str(trade.get("product", "")).upper()
    if exchange not in ("NSE", "BSE"):
        return None
    broker = trade.get("broker")
    if product == "MIS":
        return india_intraday(exchange, broker=broker)
    if product == "CNC":
        return india_delivery(exchange, broker=broker)
    return None


def _dp_charge(trade: dict, schedule) -> float:
    """DP charge on a delivery sell (a closed LONG CNC), with GST; 0 otherwise.

    The broker charges it per scrip debit, however many shares sold, so a position sold in
    several legs on one day pays it once (see estimate_trade_costs).
    """
    if str(trade.get("product", "")).upper() != "CNC" or trade.get("direction") != "LONG":
        return 0.0
    return fees_for(trade.get("broker")).dp_charge * (1.0 + schedule.tax_rate)


def estimate_trade_cost(trade: dict) -> float | None:
    """Estimated statutory charges plus brokerage for one round trip, or None
    when the instrument is not one the cost schedules model."""
    schedule = _schedule_for(trade)
    if schedule is None:
        return None

    qty = float(trade["closed_quantity"])
    entry_value = float(trade["entry_price"]) * qty
    exit_value = float(trade["exit_price"]) * qty
    if trade.get("direction") == "LONG":
        buy_value, sell_value = entry_value, exit_value
    else:
        buy_value, sell_value = exit_value, entry_value
    return round(schedule.charge(buy_value, sell_value, orders=2) + _dp_charge(trade, schedule), 2)


def _entry_order_charge(trade: dict, schedule) -> float:
    """What the entry order alone costs in brokerage plus the GST on it."""
    entry_value = float(trade["entry_price"]) * float(trade["closed_quantity"])
    # One order, entry side only: the per-order cap then applies to that order's own value.
    brokerage = schedule.breakdown(entry_value, 0.0, orders=1).get("brokerage", 0.0)
    return brokerage * (1.0 + schedule.tax_rate)


def _has_recorded_charges(trade: dict) -> bool:
    """True for a fill-derived leg: its charges are the simulator's recorded debit, or None."""
    return trade.get("charges_source") == "sandbox_recorded"


def _recorded_cost(trade: dict) -> float | None:
    """The recorded charge of a fill-derived leg; None when a fill's charge is unknown (never 0)."""
    charges = trade.get("charges")
    return None if charges is None else float(charges)


# The basis of one leg's charge. Every leg is exactly one of these, and bases are never mixed
# within one leg: a leg whose recorded charge is unknown is never priced from a schedule here.
CHARGE_RECORDED = "recorded"
CHARGE_ESTIMATED = "estimated"
CHARGE_UNKNOWN = "unknown"
# A fill-derived Sandbox leg with no recorded debit, priced from the typical Sandbox rate card
# (fill_accounting.estimate_leg_charge). Kept apart from CHARGE_ESTIMATED (a broker schedule) and
# from CHARGE_RECORDED: the three states are counted and shown separately, never merged.
CHARGE_ESTIMATED_TYPICAL = "estimated_typical"
# The "Charges by broker" group for fill-derived Sandbox legs.
SANDBOX_GROUP = "sandbox"


def _fill_derived(trade: dict) -> bool:
    return trade.get("source") == "fill-derived" or "charges_source" in trade


def charge_kind(trade: dict) -> str:
    """recorded: a fill-derived leg with the Sandbox's recorded debit (D3). estimated: a
    strategy-book or live row (priced from its own broker's schedule), or a fill-derived leg of the
    dated schedule view. unknown: a fill-derived leg with no recorded charge (D2: never 0, never
    estimated in the default view)."""
    if not _fill_derived(trade):
        return CHARGE_ESTIMATED
    if trade.get("charges") is None:
        return CHARGE_UNKNOWN
    source = str(trade.get("charges_source") or "")
    if source == "sandbox_recorded":
        return CHARGE_RECORDED
    if source == ESTIMATE_SOURCE:
        return CHARGE_ESTIMATED_TYPICAL
    return CHARGE_ESTIMATED if source.startswith("schedule:") else CHARGE_UNKNOWN


def trade_costs(trades: list[dict]) -> list[float | None]:
    """The charge of each leg on its own basis (see charge_kind), in input order.

    A fill-derived leg carries its own charge (recorded, or the dated schedule view's estimate)
    or None when unknown. Only strategy-book and live rows go through estimate_trade_costs, which
    prices them from the broker stamped on each row when it was written.
    """
    book = [i for i, t in enumerate(trades) if not _fill_derived(t)]
    estimated = estimate_trade_costs([trades[i] for i in book])
    costs: list[float | None] = [
        None if charge_kind(t) == CHARGE_UNKNOWN else _recorded_cost(t) for t in trades
    ]
    for i, cost in zip(book, estimated, strict=True):
        costs[i] = cost
    return costs


def estimate_trade_costs(trades: list[dict]) -> list[float | None]:
    """Estimated charges per closed-trade row, counting each entry order once.

    A closed-trade row is one exit leg. A position closed in several legs sent a single
    entry order, so only its first leg (by closing time) carries the entry brokerage; later
    legs carry the exit only. Legs of one position share (strategy, symbol, mode, date,
    direction, entry price). Charging every row a full entry+exit pair overstated brokerage
    on partial exits (2026-10-01: Rs 5,734 estimated against Rs 5,574 from the real order
    count). Output order matches the input.
    """
    costs: list[float | None] = [
        _recorded_cost(t) if _has_recorded_charges(t) else estimate_trade_cost(t) for t in trades
    ]
    groups: dict[tuple, list[int]] = {}
    for i, t in enumerate(trades):
        if _has_recorded_charges(t):
            continue  # a recorded debit is already per leg: no entry-order dedupe
        key = (
            t.get("strategy"),
            t.get("symbol"),
            t.get("mode"),
            t.get("trade_date"),
            t.get("direction"),
            round(float(t.get("entry_price") or 0), 4),
        )
        groups.setdefault(key, []).append(i)
    for indexes in groups.values():
        if len(indexes) < 2:
            continue
        indexes.sort(key=lambda i: trades[i].get("closed_at") or "")
        for i in indexes[1:]:
            schedule = _schedule_for(trades[i])
            if costs[i] is not None and schedule is not None:
                # later legs: no second entry order, and no second DP debit that day
                saved = _entry_order_charge(trades[i], schedule) + _dp_charge(trades[i], schedule)
                costs[i] = round(costs[i] - saved, 2)
    return costs


def _load_signal_stops(
    start_date: str, end_date: str, db_path: Path | None
) -> dict[tuple, set[tuple[float, float]]]:
    """(strategy, symbol, direction, mode, date) -> {(entry, sl), ...} for every
    executed entry signal in the range. Empty if the signal DB is unavailable."""
    path = Path(db_path) if db_path else SIGNAL_TRADES_DB
    if not path.exists():
        logger.debug(f"Signal trades DB not found at {path}; R multiples unavailable")
        return {}
    try:
        with _engine_for(path).connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT strategy, symbol, direction, trade_mode, "
                    "substr(executed_at, 1, 10) AS d, entry, sl FROM trades "
                    "WHERE status = 'SUCCESS' AND direction IN ('LONG', 'SHORT') "
                    "AND sl IS NOT NULL AND sl > 0 AND entry IS NOT NULL AND entry > 0 "
                    "AND substr(executed_at, 1, 10) BETWEEN :s AND :e"
                ),
                {"s": start_date, "e": end_date},
            ).all()
    except Exception:
        logger.exception("Could not read signal stops for R multiples")
        return {}

    index: dict[tuple, set[tuple[float, float]]] = {}
    for strategy, symbol, direction, mode, day, entry, sl in rows:
        index.setdefault((strategy, symbol, direction, mode, day), set()).add(
            (float(entry), float(sl))
        )
    return index


def timeout_rate(
    strategy: str, mode: str, start_date: str, end_date: str, db_path: Path | None = None
) -> dict[str, Any]:
    """Order time-outs for one strategy in one mode and date window, from the signal DB.

    Counts rows of `trades` by `status` for the strategy and `trade_mode` (`analyze` or
    `live`), over `substr(executed_at, 1, 10)` between the dates (inclusive, the same IST
    local date the R-multiple lookup uses). `rate` is timeouts / (success + timeouts), or
    None when there are no such rows. `execution_issue_rows` counts rows the engine
    flagged `data_quality = 'execution_issue'` in the same slice. The file is opened
    read-only and closed before returning. `available` is False when the file or table is
    missing or unreadable; the counts are then None.
    """
    unavailable = {
        "available": False,
        "timeouts": None,
        "success": None,
        "rate": None,
        "execution_issue_rows": None,
    }
    path = Path(db_path) if db_path else SIGNAL_TRADES_DB
    if not path.exists():
        return unavailable
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        rows = conn.execute(
            "SELECT status, data_quality, COUNT(*) FROM trades "
            "WHERE strategy = ? AND trade_mode = ? "
            "AND substr(executed_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY status, data_quality",
            (strategy, mode, start_date, end_date),
        ).fetchall()
    except sqlite3.Error:
        logger.exception("Could not read order time-outs from the signal database")
        return unavailable
    finally:
        if conn is not None:
            conn.close()
    timeouts = sum(n for status, _q, n in rows if status == "TIMEOUT")
    success = sum(n for status, _q, n in rows if status == "SUCCESS")
    issues = sum(n for _s, quality, n in rows if quality == "execution_issue")
    attempted = timeouts + success
    return {
        "available": True,
        "timeouts": timeouts,
        "success": success,
        "rate": (timeouts / attempted) if attempted else None,
        "execution_issue_rows": issues,
    }


def _match_stop(trade: dict, index: dict) -> tuple[float, float] | None:
    candidates = index.get(
        (
            trade["strategy"],
            trade["symbol"],
            trade["direction"],
            trade["mode"],
            trade["trade_date"],
        ),
        set(),
    )
    entry_price = float(trade["entry_price"])
    near = {
        (entry, sl)
        for entry, sl in candidates
        if entry_price > 0 and abs(entry - entry_price) / entry_price <= _PRICE_MATCH_TOLERANCE
    }
    return next(iter(near)) if len(near) == 1 else None


def _entry_slippage(trade: dict, signal_entry: float) -> float:
    """Adverse entry slippage in rupees: the fill against the signal's alert price.

    Positive means the fill was worse than the alert (a LONG bought higher, a SHORT sold
    lower), negative means better. It is already inside the realized P&L, so it is
    reported, never deducted again.
    """
    per_share = float(trade["entry_price"]) - signal_entry
    if trade.get("direction") == "SHORT":
        per_share = -per_share
    return round(per_share * float(trade["closed_quantity"]), 2)


# Why a trade has no R multiple.
R_NO_SIGNAL_DATA = "no_signal_data"
R_NO_UNIQUE_MATCH = "no_unique_signal_match"
R_ZERO_STOP_DISTANCE = "zero_stop_distance"

# Records whose timestamps cannot support holding-time or excursion statistics.
FLAG_OVERNIGHT_MIS = "overnight_mis"
FLAG_MISSING_ENTRY_TIME = "missing_entry_time"


def trade_data_flag(trade: dict) -> str | None:
    """Why this trade's timing is unreliable, or None.

    An intraday (MIS) position cannot legitimately span two sessions, and a trade without
    an entry time has no holding period. Both keep their realized P&L in every profit
    figure; only holding-time and excursion statistics leave them out.
    """
    opened, closed = _parse_naive(trade.get("opened_at")), _parse_naive(trade.get("closed_at"))
    if opened is None:
        return FLAG_MISSING_ENTRY_TIME
    if (
        str(trade.get("product", "")).upper() == "MIS"
        and closed is not None
        and opened.date() != closed.date()
    ):
        return FLAG_OVERNIGHT_MIS
    return None


def flag_counts(trades: list[dict]) -> dict[str, int]:
    """How many trades carry each data flag."""
    counts: dict[str, int] = {}
    for t in trades:
        flag = trade_data_flag(t)
        if flag:
            counts[flag] = counts.get(flag, 0) + 1
    return counts


def enrich_trades(
    trades: list[dict], start_date: str, end_date: str, db_path: Path | None = None
) -> list[dict]:
    """Copies of `trades` with `cost`, `risk_amount`, `r_multiple`, `entry_slippage` and
    `signal_sl` (the matched signal stop price)
    added (each None when it cannot be determined).

    `r_multiple` is gross (before charges); `net_r_multiple` is the same risk after the
    charges (None when either the R or the cost is unknown). A trade with no R carries
    `r_exclusion` (why) and a trade with unreliable timestamps carries `data_flag`.
    `cost_basis` says where `cost` came from: recorded, estimated or unknown (see charge_kind).
    """
    index = _load_signal_stops(start_date, end_date, db_path)
    costs = trade_costs(trades)
    enriched = []
    for trade, cost in zip(trades, costs, strict=True):
        stop = _match_stop(trade, index) if index else None
        risk_amount = r_multiple = net_r_multiple = entry_slippage = signal_sl = None
        signal_entry = None
        r_exclusion = (
            None if stop is not None else (R_NO_SIGNAL_DATA if not index else R_NO_UNIQUE_MATCH)
        )
        if stop is not None:
            signal_sl = stop[1]
            signal_entry = stop[0]
            entry_slippage = _entry_slippage(trade, stop[0])
            risk_per_share = abs(stop[0] - stop[1])
            risk_amount = round(risk_per_share * float(trade["closed_quantity"]), 2)
            if risk_amount > 0:
                r_multiple = round(float(trade["realized_pnl"]) / risk_amount, 4)
                if cost is not None:
                    net_r_multiple = round((float(trade["realized_pnl"]) - cost) / risk_amount, 4)
            else:
                risk_amount = None
                r_exclusion = R_ZERO_STOP_DISTANCE
        enriched.append(
            {
                **trade,
                "cost": cost,
                "cost_basis": charge_kind(trade),
                **with_leg_bases({**trade, "cost": cost}),
                "risk_amount": risk_amount,
                "r_multiple": r_multiple,
                "net_r_multiple": net_r_multiple,
                "r_exclusion": r_exclusion,
                "data_flag": trade_data_flag(trade),
                "entry_slippage": entry_slippage,
                "signal_sl": signal_sl,
                "signal_entry": signal_entry,
            }
        )
    return enriched


def _load_exit_rows(start_date: str, end_date: str, db_path: Path | None) -> dict[tuple, list]:
    """(strategy, symbol, mode, date) -> [(exit_fill, context dict), ...] for the signal
    engine's EXIT rows in the range. Read-only; empty if the DB is missing or unreadable."""
    path = Path(db_path) if db_path else SIGNAL_TRADES_DB
    if not path.exists():
        return {}
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        rows = conn.execute(
            "SELECT strategy, symbol, trade_mode, substr(executed_at, 1, 10), fill_price, context "
            "FROM trades WHERE direction = 'EXIT' AND status = 'SUCCESS' "
            "AND substr(executed_at, 1, 10) BETWEEN ? AND ?",
            (start_date, end_date),
        ).fetchall()
    except sqlite3.Error:
        logger.exception("Could not read exit reasons from the signal database")
        return {}
    finally:
        if conn is not None:
            conn.close()
    index: dict[tuple, list] = {}
    for strategy, symbol, mode, day, fill, context in rows:
        try:
            payload = json.loads(context) if context else {}
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict) or fill is None:
            continue
        index.setdefault((strategy, symbol, mode, day), []).append((float(fill), payload))
    return index


def _num(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _exit_fields(payload: dict | None) -> dict[str, Any]:
    payload = payload or {}
    types = payload.get("exit_types")
    return {
        "exit_types": [str(x) for x in types] if isinstance(types, list) else None,
        "exit_class": payload.get("exit_class") or None,
        "exit_cause": payload.get("reason") or None,
        "exit_detail": payload.get("detail") or None,
        "signal_price": _num(payload.get("signal_entry")),
        "slippage_r": _num(payload.get("slippage_r")),
    }


def add_exit_info(
    trades: list[dict], start_date: str, end_date: str, db_path: Path | None = None
) -> list[dict]:
    """Copies of `trades` with `exit_types`, `exit_class`, `exit_cause`, `exit_detail`,
    `signal_price` and `slippage_r`, read from the signal engine's recorded EXIT rows.

    Display only. An EXIT row is matched on strategy, symbol, mode and date, and on the exit
    fill equal to the trade's exit price; when several rows match equally well the trade
    gets no exit reason rather than a guess. Every field is None when unknown.
    `signal_price` falls back to the matched entry signal's alert price (`signal_entry`).
    """
    index = _load_exit_rows(start_date, end_date, db_path)
    out = []
    for trade in trades:
        payload = None
        cands = index.get(
            (
                trade.get("strategy"),
                trade.get("symbol"),
                trade.get("mode"),
                trade.get("trade_date"),
            ),
            [],
        )
        price = _num(trade.get("exit_price"))
        if price is not None and cands:
            tol = max(0.02, price * 0.0005)
            near = sorted(
                ((abs(fill - price), i) for i, (fill, _p) in enumerate(cands) if abs(fill - price) <= tol)
            )
            if near and (len(near) == 1 or near[0][0] < near[1][0]):
                payload = cands[near[0][1]][1]
            elif near:
                labels = {json.dumps(cands[i][1].get("exit_types")) for _d, i in near}
                payload = cands[near[0][1]][1] if len(labels) == 1 else None
        fields = _exit_fields(payload)
        if fields["signal_price"] is None:
            fields["signal_price"] = _num(trade.get("signal_entry"))
        out.append({**trade, **fields})
    return out


def trades_broker(rows: list) -> str:
    """The broker name the first trade in a group recorded (for messages about assumed rates)."""
    return str(rows[0][0].get("broker") or "") if rows else ""


def _by_broker(trades: list[dict], costs: list[float | None]) -> list[dict]:
    """Charges isolated per broker, so a change of broker never blends two fee schedules.

    A trade with no recorded broker (or one this system has no published fees for) is priced on
    the assumed default schedule and reported under "default" with `assumed` true. Fill-derived
    Sandbox legs are not priced from any broker's fees: they form one "sandbox" group whatever
    broker is logged in.
    """
    groups: dict[str, list[tuple[dict, float | None]]] = {}
    for trade, cost in zip(trades, costs, strict=True):
        key = SANDBOX_GROUP if _fill_derived(trade) else fees_for(trade.get("broker")).key
        groups.setdefault(key, []).append((trade, cost))
    out = []
    for key, rows in sorted(groups.items()):
        sandbox = key == SANDBOX_GROUP
        fees = None if sandbox else fees_for(key)
        gross = sum(float(t["realized_pnl"]) for t, _ in rows)
        all_costed = all(c is not None for _, c in rows)
        est = round(sum(c for _, c in rows), 2) if all_costed else None
        out.append(
            {
                "broker": key,
                "label": "Sandbox" if fees is None else fees.label,
                "assumed": False if fees is None else fees.assumed,
                "source": "" if fees is None else fees.source,
                # why these charges need a look (assumed rates, or fees read long ago), else None
                "attention": None
                if fees is None
                else attention_for(key if not fees.assumed else trades_broker(rows)),
                "trades": len(rows),
                "gross": round(gross, 2),
                "est_costs": est,
                "net_after_costs": round(gross - est, 2) if est is not None else None,
                "charges_pct_of_gross": (
                    round(100.0 * est / gross, 2) if est is not None and gross > 0 else None
                ),
            }
        )
    return out


def charges_basis(trades: list[dict]) -> dict:
    """Where the charges of these closed-trade legs come from, with a count per basis.

    Each leg is recorded, estimated or unknown (charge_kind). `charges_basis` is "recorded" or
    "estimated" when every leg has that basis, "unknown" when no leg has a known charge,
    "partial" when some legs are known and some unknown (net is then withheld), "mixed" when
    recorded and estimated legs meet with none unknown, and "estimated" for an empty list.
    """
    kinds = [charge_kind(t) for t in trades]
    total = len(kinds)
    recorded = kinds.count(CHARGE_RECORDED)
    estimated = kinds.count(CHARGE_ESTIMATED)
    typical = kinds.count(CHARGE_ESTIMATED_TYPICAL)
    unknown = kinds.count(CHARGE_UNKNOWN)
    if total == 0 or estimated == total:
        basis = "estimated"
    elif recorded == total:
        basis = "recorded"
    elif unknown == total:
        basis = "unknown"
    elif unknown:
        basis = "partial"
    elif typical == total:
        basis = "estimated_typical"
    else:
        basis = "mixed"
    dates = sorted(
        str(t["trade_date"])
        for t, kind in zip(trades, kinds, strict=True)
        if kind == CHARGE_ESTIMATED_TYPICAL and t.get("trade_date")
    )
    return {
        "charges_basis": basis,
        "charges_recorded_legs": recorded,
        "charges_exact_legs": recorded,
        "charges_estimated_legs": estimated,
        "charges_typical_estimate_legs": typical,
        "charges_unknown_legs": unknown,
        "charges_total_legs": total,
        # True when any leg's charge is a typical-rate estimate, so a net figure carries "est.".
        "charges_include_estimate": typical > 0,
        "charges_estimate_first_date": dates[0] if dates else None,
        "charges_estimate_last_date": dates[-1] if dates else None,
    }


def typical_estimate_note(trades: list[dict]) -> dict | None:
    """The page-level note for figures that include typical-rate charge estimates, or None.

    Names how many legs are estimated, the first and last estimated session and the basis, so
    a trader sees which dates rest on estimates and that actual charges may differ.
    """
    basis = charges_basis(trades)
    legs = basis["charges_typical_estimate_legs"]
    if not legs:
        return None
    first, last = basis["charges_estimate_first_date"], basis["charges_estimate_last_date"]
    return {
        "legs": legs,
        "total_legs": basis["charges_total_legs"],
        "exact_legs": basis["charges_exact_legs"],
        "unknown_legs": basis["charges_unknown_legs"],
        "first_date": first,
        "last_date": last,
        "text": (
            f"Charges on {legs} of {basis['charges_total_legs']} trade legs "
            f"({first} to {last}) are estimated from typical sandbox charge rates; "
            "actual may differ. Net figures that include them are marked est."
        ),
    }


def _net_trade_stats(trades: list[dict], costs: list[float | None]) -> dict:
    """Gross per trade and the net win rate over trades whose charge is known.

    A trade with an unknown charge has no net result: it is left out and the coverage says so.
    """
    known = [
        float(t["realized_pnl"]) - float(c)
        for t, c in zip(trades, costs, strict=True)
        if c is not None
    ]
    gross = sum(float(t["realized_pnl"]) for t in trades)
    return {
        "gross_per_trade": round(gross / len(trades), 2) if trades else None,
        "net_win_rate": round(100.0 * sum(1 for v in known if v > 0) / len(known), 2)
        if known
        else None,
        "net_trades": len(known),
    }


def _charge_metrics(trades: list[dict], costs: list[float | None]) -> dict:
    """Estimated charges and how much of the profit and turnover they take.

    Every figure is None unless every trade could be costed: a partial total would read as
    cheaper than the day really was.
    """
    all_costed = bool(trades) and all(c is not None for c in costs)
    gross = sum(float(t["realized_pnl"]) for t in trades)
    turnover = sum(
        (float(t["entry_price"]) + float(t["exit_price"])) * float(t["closed_quantity"])
        for t in trades
    )
    # One rounding rule with the banner and the Sandbox vs Live table (fill_accounting.rupees).
    est_costs = rupees(sum(costs)) if all_costed else None
    return {
        **charges_basis(trades),
        **_net_trade_stats(trades, costs),
        "est_costs": est_costs,
        "net_after_costs": net_rupees(gross, sum(costs)) if est_costs is not None else None,
        # Share of the gross P&L (winners less losers, before charges) the charges take, not of
        # the gross profit (winners only). Undefined without a positive gross P&L (a losing day
        # has nothing for charges to "eat"); above 100 means charges exceed the gross P&L.
        "charges_pct_of_gross": (
            round(100.0 * est_costs / gross, 2) if est_costs is not None and gross > 0 else None
        ),
        "turnover": round(turnover, 2),
        "charges_pct_of_turnover": (
            round(100.0 * est_costs / turnover, 4)
            if est_costs is not None and turnover > 0
            else None
        ),
        "avg_charge_per_trade": round(est_costs / len(trades), 2)
        if est_costs is not None
        else None,
        "by_broker": _by_broker(trades, costs),
        # True when any trade was priced on a stand-in schedule rather than its broker's own
        "fee_basis_assumed": any(
            fees_for(t.get("broker")).assumed for t in trades if not _fill_derived(t)
        ),
    }


def summarize_costs(trades: list[dict]) -> dict:
    """Charge metrics for raw closed trades, without the signal-DB R lookup (comparison rows)."""
    return _charge_metrics(trades, trade_costs(trades))


ESTIMATE_LABEL = "Estimated charges (Flattrade schedule, unconfirmed)"


def estimated_scenario(trades: list[dict]) -> dict | None:
    """The estimated-charge scenario for fill-derived legs, kept apart from recorded charges.

    Every leg is priced from the dated schedule (`estimated_charges` on each page row); recorded
    charges are not mixed in. `charges` and `net` are None unless every leg was priced, and the
    counts say how many were. None when no leg is fill-derived: strategy-book and live rows are
    already on an estimated basis.
    """
    legs = [t for t in trades if t.get("source") == "fill-derived"]
    if not legs:
        return None
    priced = [t for t in legs if t.get("estimated_charges") is not None]
    gross = sum(float(t["realized_pnl"]) for t in legs)
    all_priced = len(priced) == len(legs)
    charges = round(sum(float(t["estimated_charges"]) for t in priced), 2)
    schedules: dict[tuple, int] = {}
    for t in priced:
        key = (t.get("estimated_charges_source"), t.get("estimated_charges_effective_from"))
        schedules[key] = schedules.get(key, 0) + 1
    return {
        "basis": "estimated",
        "confirmed": False,
        "label": ESTIMATE_LABEL,
        "note": SCHEDULE_NOTE,
        "legs": len(legs),
        "priced_legs": len(priced),
        "unpriced_legs": len(legs) - len(priced),
        "gross": round(gross, 2),
        "charges": charges if all_priced else None,
        "net": round(gross - charges, 2) if all_priced else None,
        "schedules": [
            {"source": source, "effective_from": since, "legs": n}
            for (source, since), n in sorted(schedules.items(), key=lambda kv: str(kv[0]))
        ],
    }


FLATTRADE_BASIS_LABEL = "Flattrade (zero brokerage)"
SANDBOX_STRICT_BASIS_LABEL = "Sandbox rate card (strict)"


def _is_ledger_leg(trade: dict) -> bool:
    """A fill-derived leg: the only rows that carry both charge bases from the same fills."""
    return trade.get("source") == "fill-derived"


def _leg_bases(trade: dict) -> tuple[float | None, float | None]:
    """(flattrade estimate, strict) charge of one fill-derived leg, each None when unknown.

    Flattrade is the dated-schedule estimate of the same fill (`estimated_charges`, zero
    brokerage). Strict is the leg's own `cost`: the sandbox's recorded debit (0.1% brokerage
    per order capped at Rs 20, rounded STT and stamp), or the typical-rate stand-in when the
    page's estimate switch is on and none was recorded.
    """
    flat = trade.get("estimated_charges")
    strict = trade.get("cost") if "cost" in trade else trade.get("charges")
    return (
        None if flat is None else float(flat),
        None if strict is None else float(strict),
    )


def with_leg_bases(trade: dict) -> dict:
    """The per-trade fields of both charge bases (all None for a row that is not fill-derived)."""
    flat, strict = _leg_bases(trade) if _is_ledger_leg(trade) else (None, None)
    pnl = float(trade["realized_pnl"])
    return {
        "charges_flattrade_estimate": None if flat is None else round(flat, 2),
        "net_flattrade_estimate": None if flat is None else net_rupees(pnl, flat),
        "charges_sandbox_strict": None if strict is None else round(strict, 2),
        "net_sandbox_strict": None if strict is None else net_rupees(pnl, strict),
    }


def _basis_totals(
    trades: list[dict], index: int
) -> tuple[float | None, float | None, float | None]:
    """(charges, net, net win rate) of the legs under one basis (0 flattrade, 1 strict).

    Charges and net are None unless every leg is priced: a partial sum would read cheaper
    than the day was. The win rate covers the priced legs, as the page's net win rate does.
    """
    pairs = [(float(t["realized_pnl"]), _leg_bases(t)[index]) for t in trades]
    priced = [(pnl, c) for pnl, c in pairs if c is not None]
    wins = sum(1 for pnl, c in priced if pnl - c > 0)
    win_rate = round(100.0 * wins / len(priced), 2) if priced else None
    if not pairs or len(priced) != len(pairs):
        return None, None, win_rate
    charges = sum(c for _, c in priced)
    return rupees(charges), net_rupees(sum(p for p, _ in priced), charges), win_rate


def charge_bases(enriched: list[dict]) -> dict:
    """Both charge bases over the same fill-derived legs, as flat, clearly named fields.

    `charges_flattrade_estimate` / `net_flattrade_estimate`: Flattrade schedule with zero
    brokerage (an estimate, unconfirmed). `charges_sandbox_strict` / `net_sandbox_strict`: the
    sandbox rate card. Both come from the same legs, so their gross is identical. Every value is
    None when there is no fill-derived leg (strategy-book and live rows have one estimated
    basis only). The existing `est_costs` / `net_after_costs` fields are not changed.
    """
    legs = [t for t in enriched if _is_ledger_leg(t)]
    if not legs:
        return {
            "bases_legs": 0,
            "bases_gross": None,
            "charges_flattrade_estimate": None,
            "net_flattrade_estimate": None,
            "net_win_rate_flattrade_estimate": None,
            "charges_sandbox_strict": None,
            "net_sandbox_strict": None,
            "net_win_rate_sandbox_strict": None,
        }
    flat_charges, flat_net, flat_win = _basis_totals(legs, 0)
    strict_charges, strict_net, strict_win = _basis_totals(legs, 1)
    return {
        "bases_legs": len(legs),
        "bases_gross": rupees(sum(float(t["realized_pnl"]) for t in legs)),
        "charges_flattrade_estimate": flat_charges,
        "net_flattrade_estimate": flat_net,
        "net_win_rate_flattrade_estimate": flat_win,
        "charges_sandbox_strict": strict_charges,
        "net_sandbox_strict": strict_net,
        "net_win_rate_sandbox_strict": strict_win,
    }


def flattrade_costed(enriched: list[dict]) -> list[dict]:
    """Copies of `enriched` whose `cost` is the Flattrade estimate, for the net series.

    A fill-derived leg with no estimate gets cost None (never 0); other rows keep their cost.
    """
    return [{**t, "cost": _leg_bases(t)[0]} if _is_ledger_leg(t) else t for t in enriched]


def _slippage_metrics(enriched: list[dict]) -> dict:
    """Measured entry slippage over the trades whose signal could be matched.

    Informational: the fills the P&L is built on already carry it. The basis in basis points
    is the entry turnover of the same covered trades, so a partial match is not diluted by
    trades that have no figure.
    """
    measured = [t for t in enriched if t.get("entry_slippage") is not None]
    if not measured:
        return {
            "entry_slippage": None,
            "entry_slippage_bps": None,
            "slippage_covered": 0,
            "slippage_total": len(enriched),
        }
    total = sum(t["entry_slippage"] for t in measured)
    entry_value = sum(float(t["entry_price"]) * float(t["closed_quantity"]) for t in measured)
    return {
        "entry_slippage": round(total, 2),
        "entry_slippage_bps": round(10000.0 * total / entry_value, 2) if entry_value > 0 else None,
        "slippage_covered": len(measured),
        "slippage_total": len(enriched),
    }


def summarize_enrichment(enriched: list[dict]) -> dict:
    """Estimated charges, net-after-charges and expectancy in R, with coverage."""
    r_values = [t["r_multiple"] for t in enriched if t["r_multiple"] is not None]
    net_r_values = [t["net_r_multiple"] for t in enriched if t.get("net_r_multiple") is not None]
    r_excluded: dict[str, int] = {}
    for t in enriched:
        if t["r_multiple"] is None:
            reason = t.get("r_exclusion") or R_NO_UNIQUE_MATCH
            r_excluded[reason] = r_excluded.get(reason, 0) + 1
    return {
        **_charge_metrics(enriched, [t["cost"] for t in enriched]),
        **_slippage_metrics(enriched),
        "expectancy_r": round(sum(r_values) / len(r_values), 2) if r_values else None,
        "total_r": round(sum(r_values), 2) if r_values else None,
        "r_covered": len(r_values),
        "r_total": len(enriched),
        "r_excluded": r_excluded,
        "expectancy_net_r": round(sum(net_r_values) / len(net_r_values), 2)
        if net_r_values
        else None,
        "total_net_r": round(sum(net_r_values), 2) if net_r_values else None,
        "net_r_covered": len(net_r_values),
    }


def symbol_breakdown(trades: list[dict]) -> list[dict]:
    """Net P&L, trade count and win rate per symbol, best first."""
    by_symbol: dict[str, list[float]] = {}
    for t in trades:
        by_symbol.setdefault(t["symbol"], []).append(float(t["realized_pnl"]))
    rows = [
        {
            "symbol": symbol,
            "trades": len(pnls),
            "net_pnl": round(sum(pnls), 2),
            "win_rate": round(100.0 * sum(1 for p in pnls if p > 0) / len(pnls), 2),
        }
        for symbol, pnls in by_symbol.items()
    ]
    rows.sort(key=lambda r: r["net_pnl"], reverse=True)
    return rows


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _bucket_row(key: str, label, pnls: list[float]) -> dict:
    """One breakdown row. Every caller passes gross realized P&L (before charges), so `net_pnl`
    is gross despite its name; the key stays for compatibility and `basis` says so."""
    return {
        key: label,
        "trades": len(pnls),
        "net_pnl": round(sum(pnls), 2),
        "basis": "gross",
        "win_rate": round(100.0 * sum(1 for p in pnls if p > 0) / len(pnls), 2),
    }


def hour_breakdown(trades: list[dict]) -> list[dict]:
    """Trades, gross P&L (before charges, key `net_pnl`) and win rate by EXIT hour (IST, from
    closed_at), hour ascending.

    Trades with no parseable closed_at are left out. See entry_hour_breakdown for entry hour.
    """
    buckets: dict[int, list[float]] = {}
    for t in trades:
        closed_at = t.get("closed_at") or ""
        try:
            hour = int(closed_at[11:13])
        except ValueError:
            continue
        if not 0 <= hour <= 23:
            continue
        buckets.setdefault(hour, []).append(float(t["realized_pnl"]))
    return [_bucket_row("hour", h, buckets[h]) for h in sorted(buckets)]


def weekday_breakdown(trades: list[dict]) -> list[dict]:
    """Trades, gross P&L (key `net_pnl`) and win rate by weekday of trade_date, Mon first,
    present days only."""
    buckets: dict[int, list[float]] = {}
    for t in trades:
        try:
            wd = date.fromisoformat(t["trade_date"]).weekday()
        except (ValueError, TypeError, KeyError):
            continue
        buckets.setdefault(wd, []).append(float(t["realized_pnl"]))
    return [_bucket_row("weekday", _WEEKDAYS[w], buckets[w]) for w in sorted(buckets)]


def _parse_naive(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T")[:19])
    except (ValueError, TypeError):
        return None


def hold_minutes(trade: dict) -> float | None:
    """Minutes between opened_at and closed_at; None when either is missing,
    unparseable, or the result is negative."""
    opened, closed = _parse_naive(trade.get("opened_at")), _parse_naive(trade.get("closed_at"))
    if opened is None or closed is None:
        return None
    minutes = (closed - opened).total_seconds() / 60.0
    return round(minutes, 2) if minutes >= 0 else None


def with_hold_minutes(trades: list[dict]) -> list[dict]:
    """Copies of `trades` with `hold_min` added (None when it cannot be determined)."""
    return [{**t, "hold_min": hold_minutes(t)} for t in trades]


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile (q in 0..1) of an ascending, non-empty list."""
    pos = q * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (pos - low)


def _mean_or_none(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def hold_stats(trades: list[dict]) -> dict:
    """Holding-time summary in minutes over trades that have an entry time.

    Winners are realized_pnl > 0, losers < 0. Every figure is None when no trade is covered.
    Trades with a data flag (see trade_data_flag) are left out and counted in `excluded`."""
    holds = [
        (hold_minutes(t), float(t["realized_pnl"])) for t in trades if trade_data_flag(t) is None
    ]
    holds = [(m, p) for m, p in holds if m is not None]
    minutes = sorted(m for m, _ in holds)
    stats = {
        "avg_min": None,
        "median_min": None,
        "p90_min": None,
        "winners_avg_min": _mean_or_none([m for m, p in holds if p > 0]),
        "losers_avg_min": _mean_or_none([m for m, p in holds if p < 0]),
        "covered": len(minutes),
        "total": len(trades),
        "excluded": flag_counts(trades),
    }
    if minutes:
        stats["avg_min"] = _mean_or_none(minutes)
        stats["median_min"] = round(_percentile(minutes, 0.5), 1)
        stats["p90_min"] = round(_percentile(minutes, 0.9), 1)
    return stats


def entry_hour_breakdown(trades: list[dict]) -> list[dict]:
    """Trades, gross P&L (key `net_pnl`), win rate and average hold by ENTRY hour (from
    opened_at), ascending.
    Trades without an entry time are left out."""
    buckets: dict[int, list[dict]] = {}
    for t in trades:
        opened = _parse_naive(t.get("opened_at"))
        if opened is not None:
            buckets.setdefault(opened.hour, []).append(t)
    rows = []
    for hour in sorted(buckets):
        group = buckets[hour]
        row = _bucket_row("hour", hour, [float(t["realized_pnl"]) for t in group])
        row["avg_hold_min"] = _mean_or_none(
            [
                m
                for m in (hold_minutes(t) for t in group if trade_data_flag(t) is None)
                if m is not None
            ]
        )
        rows.append(row)
    return rows


HOLD_BUCKETS = ("<15 min", "15-60 min", "1-3 h", "3 h+ same day", "Overnight")


def _hold_bucket(trade: dict) -> str | None:
    minutes = hold_minutes(trade)
    if minutes is None:
        return None
    if _parse_naive(trade["opened_at"]).date() != _parse_naive(trade["closed_at"]).date():
        return "Overnight"
    if minutes < 15:
        return HOLD_BUCKETS[0]
    if minutes < 60:
        return HOLD_BUCKETS[1]
    if minutes < 180:
        return HOLD_BUCKETS[2]
    return HOLD_BUCKETS[3]


def hold_bucket_breakdown(trades: list[dict]) -> list[dict]:
    """Trades, gross P&L (key `net_pnl`), win rate and average P&L by holding-time bucket, in fixed order,
    only buckets with trades. Overnight means the entry and exit dates differ."""
    buckets: dict[str, list[float]] = {}
    for t in trades:
        name = _hold_bucket(t) if trade_data_flag(t) is None else None
        if name is not None:
            buckets.setdefault(name, []).append(float(t["realized_pnl"]))
    rows = []
    for name in HOLD_BUCKETS:
        if name in buckets:
            row = _bucket_row("bucket", name, buckets[name])
            row["avg_pnl"] = round(sum(buckets[name]) / len(buckets[name]), 2)
            rows.append(row)
    return rows


def net_equity_curve(
    equity_curve: list[dict], enriched: list[dict]
) -> tuple[list[dict], dict[str, int]]:
    """Cumulative P&L after charges, on the same dates as `equity_curve`.

    Only trades whose charge is known add to the curve: a trade with an unknown charge has no
    net result and is left out, never counted as zero cost. Coverage reports how many trades
    were included.
    """
    net_by_day: dict[str, float] = {}
    covered = 0
    for t in enriched:
        if t.get("cost") is not None:
            covered += 1
            net_by_day[t["trade_date"]] = (
                net_by_day.get(t["trade_date"], 0.0) + float(t["realized_pnl"]) - float(t["cost"])
            )
    curve = []
    net = 0.0
    for point in equity_curve:
        net += net_by_day.get(point["date"], 0.0)
        curve.append({"date": point["date"], "value": round(net, 2)})
    return curve, {"covered": covered, "total": len(enriched)}


def net_daily_pnl(daily_pnl: list[dict], enriched: list[dict]) -> list[dict]:
    """Net P&L per calendar day on the dates of `daily_pnl`.

    A day with no trade is a genuine 0. A day on which any trade's charge is unknown has no net
    result: its `pnl` is None, never the known subset and never 0.
    """
    net_by_day: dict[str, float] = {}
    unknown_days: set[str] = set()
    for t in enriched:
        if t.get("cost") is None:
            unknown_days.add(t["trade_date"])
            continue
        net_by_day[t["trade_date"]] = (
            net_by_day.get(t["trade_date"], 0.0) + float(t["realized_pnl"]) - float(t["cost"])
        )
    return [
        {
            "date": p["date"],
            "pnl": None if p["date"] in unknown_days else round(net_by_day.get(p["date"], 0.0), 2),
        }
        for p in daily_pnl
    ]


def _load_signal_entries(
    start_date: str, end_date: str, db_path: Path | None
) -> dict[tuple, set[tuple[float, str]]]:
    """(strategy, symbol, direction, mode, date) -> {(entry, executed_at), ...}."""
    path = Path(db_path) if db_path else SIGNAL_TRADES_DB
    if not path.exists():
        return {}
    with _engine_for(path).connect() as conn:
        rows = conn.execute(
            text(
                "SELECT strategy, symbol, direction, trade_mode, substr(executed_at, 1, 10), "
                "entry, executed_at FROM trades "
                "WHERE status = 'SUCCESS' AND direction IN ('LONG', 'SHORT') "
                "AND entry IS NOT NULL AND entry > 0 AND executed_at IS NOT NULL "
                "AND substr(executed_at, 1, 10) BETWEEN :s AND :e"
            ),
            {"s": start_date, "e": end_date},
        ).all()
    index: dict[tuple, set[tuple[float, str]]] = {}
    for strategy, symbol, direction, mode, day, entry, executed_at in rows:
        index.setdefault((strategy, symbol, direction, mode, day), set()).add(
            (float(entry), str(executed_at))
        )
    return index


def _match_entry_time(trade: dict, index: dict) -> str | None:
    key = (
        trade["strategy"],
        trade["symbol"],
        trade["direction"],
        trade["mode"],
        trade["trade_date"],
    )
    entry_price = float(trade["entry_price"])
    near = {
        e
        for e in index.get(key, set())
        if entry_price > 0 and abs(e[0] - entry_price) / entry_price <= _PRICE_MATCH_TOLERANCE
    }
    return next(iter(near))[1] if len(near) == 1 else None


def _to_epoch(naive_ist: str) -> int:
    parsed = datetime.fromisoformat(naive_ist.replace(" ", "T")[:19])
    return int(parsed.replace(tzinfo=_IST).timestamp())


def _default_bar_reader(symbol: str, exchange: str, start_ts: int, end_ts: int):
    from database.historify_db import get_ohlcv

    return get_ohlcv(symbol, exchange, "1m", start_ts, end_ts)


# A closed session's excursions never change, and the single-session view polls.
_EXCURSION_CACHE = LockedTTLCache(maxsize=5000, ttl=6 * 3600)


def _trade_excursion(trade: dict, executed_at: str, bar_reader) -> tuple[float, float] | None:
    entry_ts = _to_epoch(executed_at) // 60 * 60  # the entry minute's bar overlaps the entry
    exit_ts = _to_epoch(trade["closed_at"])
    if exit_ts < entry_ts:
        return None
    bars = bar_reader(trade["symbol"], trade["exchange"], entry_ts, exit_ts)
    if bars is None or len(bars) == 0:
        return None
    high, low = float(bars["high"].max()), float(bars["low"].min())
    entry_price, qty = float(trade["entry_price"]), float(trade["closed_quantity"])
    if trade.get("direction") == "SHORT":
        mfe, mae = entry_price - low, high - entry_price
    else:
        mfe, mae = high - entry_price, entry_price - low
    return round(max(mfe, 0.0) * qty, 2), round(max(mae, 0.0) * qty, 2)


def add_excursions(
    trades: list[dict],
    start_date: str,
    end_date: str,
    db_path: Path | None = None,
    bar_reader=None,
) -> tuple[list[dict], int, int]:
    """Copies of `trades` with `mfe` and `mae` in rupees (times closed quantity).

    Upper bound, not exact: the path is every 1-minute Historify bar overlapping
    [entry time, closed_at], where entry time is the trade's own opened_at, or the
    signal executed_at when opened_at is missing, and full-bar highs and lows are used, so
    ticks before the real fill or after the real exit within the edge bars are
    included. LONG: mfe = max high - entry, mae = entry - min low; SHORT mirrored;
    both floored at 0. A trade with no unique signal match, no bars or any error
    gets None for both. Never raises; one exception is logged per call.
    Returns (trades, covered, total).
    """
    reader = bar_reader or _default_bar_reader
    # Only the real reader is cached: an injected one (tests) must see every call.
    cache = _EXCURSION_CACHE if bar_reader is None else None
    today = date.today().isoformat()
    try:
        index = _load_signal_entries(start_date, end_date, db_path)
    except Exception:
        logger.exception("Could not read signal entry times for excursions")
        index = {}
    out, covered, logged = [], 0, False
    for trade in trades:
        mfe = mae = None
        try:
            # The trade's own entry time wins; the signal-db match is the fallback.
            executed_at = trade.get("opened_at") or (
                _match_entry_time(trade, index) if index else None
            )
            if executed_at and trade.get("closed_at"):
                key = (
                    trade["symbol"],
                    trade["exchange"],
                    trade.get("direction"),
                    executed_at,
                    str(trade["closed_at"]),
                    float(trade["entry_price"]),
                    float(trade["closed_quantity"]),
                )
                result = cache.get(key) if cache is not None else None
                if result is None:
                    result = _trade_excursion(trade, executed_at, reader)
                    # A past session's bars are final; today's may still be arriving.
                    if result is not None and cache is not None and trade["trade_date"] < today:
                        cache[key] = result
                if result is not None:
                    mfe, mae = result
                    covered += 1
        except Exception:
            if not logged:
                logger.exception("Could not compute trade excursion")
                logged = True
        out.append({**trade, "mfe": mfe, "mae": mae})
    return out, covered, len(out)


def with_export_fields(trades: list[dict]) -> list[dict]:
    """Copies of enriched `trades` with the derived CSV columns added: `net_pnl`
    (realized - cost, None when cost unknown, never 0), `charges_basis`, `return_pct` (realized over entry
    notional, 4 dp), `sl_price`, `entry_hour` (IST) and `weekday`. The timestamps
    become ISO 8601 with an explicit +05:30 offset."""
    out = []
    for t in trades:
        pnl = float(t["realized_pnl"])
        cost = t.get("cost")
        notional = float(t["entry_price"]) * float(t["closed_quantity"])
        opened, closed = _parse_naive(t.get("opened_at")), _parse_naive(t.get("closed_at"))
        day = _parse_naive(t.get("trade_date"))
        out.append(
            {
                **t,
                "opened_at": opened.isoformat() + "+05:30" if opened else None,
                "closed_at": closed.isoformat() + "+05:30" if closed else None,
                "net_pnl": round(pnl - float(cost), 2) if cost is not None else None,
                # recorded | estimated | unknown: the basis of this leg's charge (charge_kind).
                "charges_basis": charge_kind(t),
                "return_pct": round(pnl / notional * 100.0, 4) if notional > 0 else None,
                "sl_price": round(float(t["signal_sl"]), 4)
                if t.get("signal_sl") is not None
                else None,
                "entry_hour": opened.hour if opened else None,
                "weekday": _WEEKDAYS[day.weekday()] if day else None,
            }
        )
    return out
